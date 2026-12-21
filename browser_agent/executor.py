#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""命令批执行 — 逐步执行命令、失败诊断与自愈、token 预算与事件广播。

只认运行态（app_state.STATE）与 BrowserProxy 的接口，不认识 HTTP：路由层把已校验的
请求体交给这里，拿回一份报告字典。意外的崩溃在这里兜底：完整 traceback 落服务日志，
调用方拿到一行可读的原因（业务端点恒 200 的契约不破）。
"""
from __future__ import annotations

import asyncio
import base64
import json
import re
import time
import traceback
from datetime import datetime
from typing import Optional

from . import app_state
from . import logs
from . import site_patterns
from .reports import write_check_report, write_run_report
from .logs import service as _log   # 服务日志：stdout + 全生命周期日志文件（单点实现在 logs）
from .batch_macros import MACRO_RUNNERS, first_line, result_ok
from .timeouts import (BAD_TIMEOUT, clue_in, net_failure, net_suggestion, of_proxy, reported_cause,
                        step_timeout_ms, sub_step_timeout_s)
from .utils import AUTO_NAV_TIMEOUT_MS, BATCH_MACROS, command_needs_page, no_page_result


def crash_report(what: str) -> str:
    """命令批 / 检验意外崩溃的收尾：完整 traceback 以 ERROR 级落服务日志（排障要靠它），
    给调用方一行可读的原因。只把 traceback 的倒数第二行回给调用方、服务日志里
    什么都没有的话，出错了就查不到在哪错的。"""
    tb = traceback.format_exc()
    logs.log(f"{what}意外崩溃:\n{tb}", "error")
    lines = [ln for ln in tb.strip().splitlines() if ln.strip()]
    print(f"[服务] ⚠️ {what}意外崩溃: {lines[-1] if lines else '未知异常'}", flush=True)
    return f"{what}崩溃: {lines[-1] if lines else '未知异常'}"


# ─────────────────────────────────────────────────────────
# 执行工具
# ─────────────────────────────────────────────────────────
def _timeout_hint(err_msg: str, selector, current_url: str, base_url: str) -> dict:
    """超时类失败的原因与对策：timeout 写坏了就说参数；报文里带着 Playwright 的线索（被遮挡、
    不可见、未启用……）就按它说，线索见 timeouts.PLAYWRIGHT_CLUES；说不清根因时按「选择器失效
    或页面还没加载完」给。"""
    if err_msg == BAD_TIMEOUT:
        return {"possible_cause": "timeout 参数写得不对",
                "suggestion": "timeout 是毫秒数，写成正数（如 5000），或者不写"}
    clue = clue_in(err_msg)
    if clue:
        return {"possible_cause": clue.cause, "suggestion": clue.suggestion}
    hints = ["先调用 wait_for_stable 确认页面就绪"]
    if selector:
        hints.append(f"尝试用 get_page_summary 查看当前页面结构后重新定位 '{selector}'")
    if current_url != base_url:
        hints.append(f"页面已跳转到 {current_url}，原选择器可能不再存在")
    return {"possible_cause": "选择器失效或页面尚未完成加载", "suggestion": "；".join(hints)}


# 失败提示里的截图最多等多久（毫秒）。截图要等页面稳定下来；页面卡在一次导航里（目标迟迟不
# 回应）时不设上限，就一路等到 Playwright 的缺省超时——navigate 带上 timeout 正是为了早点拿到
# 结论，不能让这张图再把失败拖上几十秒。等不到就不附图。
# 这个值另有一层用处，有测试守着：截图在页面卡着导航时会等满它，主循环里调用方的重试因此
# 落在「紧挨着重试同一地址会被浏览器中止」的窗口（实测 3 秒左右）之外，被当成一次新的导航。
# 调小它之前先看 AGENTS.md「步骤时限必须比命令自己的超时长」一条
FAILURE_SHOT_TIMEOUT_MS = 5000


async def _build_error_hint(proxy, action: str, err_msg: str, selector: str = None) -> dict:
    """根据错误类型和当前页面状态生成面向 AI 的结构化诊断提示。"""
    hint = {}
    try:
        current_url = proxy._page.url if proxy and proxy._page else ""
        page_title = await proxy._page.title() if proxy and proxy._page else ""
        hint["current_url"] = current_url
        hint["page_title"] = page_title

        err_lower = err_msg.lower()
        if "timeout" in err_lower or "超时" in err_lower:
            hint.update(_timeout_hint(err_msg, selector, current_url, proxy.base_url if proxy else ""))
        elif (clue := clue_in(err_msg)):      # 不是超时，但报文里带着说明根因的线索
            hint["possible_cause"], hint["suggestion"] = clue.cause, clue.suggestion
        elif (net := net_failure(err_msg)):    # 目标没打开：原因在错误码里，地址在报文里（不是页面当前停着的地址）
            hint["possible_cause"], hint["suggestion"] = net.cause, net_suggestion(net.suggestion, net.url)
        elif "net::err" in err_lower or "connection" in err_lower:
            hint["possible_cause"] = "网络连接失败或目标服务未启动"
            hint["suggestion"] = "检查目标地址是否可访问，或是否需要 VPN/代理"
        elif "security" in err_lower or "cors" in err_lower:
            hint["possible_cause"] = "跨域安全限制"
            hint["suggestion"] = "eval_js 操作被同源策略阻止，尝试直接操作 DOM 元素而非通过 JS"
        elif "not found" in err_lower or "未知命令" in err_lower:
            hint["possible_cause"] = "使用了不存在的命令名称"
            hint["suggestion"] = "调用 get_page_summary 查看当前状态，检查命令拼写是否正确"
        else:
            hint["possible_cause"] = err_msg          # 认不出类型：报错那句就比「未知错误」有用
            hint["suggestion"] = "调用 get_page_summary 了解当前页面状态后重新规划下一步"

        # 自动截图，让 AI 直接看到失败现场（仅截 viewport，排除全页以控制大小）；最多等
        # FAILURE_SHOT_TIMEOUT_MS，页面卡着时不为这张图久等
        try:
            screenshot_bytes = await proxy._page.screenshot(full_page=False,
                                                             timeout=FAILURE_SHOT_TIMEOUT_MS)
            hint["screenshot_base64"] = base64.b64encode(screenshot_bytes).decode()
        except Exception:
            pass
    except Exception:
        pass
    return hint


def _apply_token_budget(step_record: dict, max_chars: int) -> dict:
    """截断过大的响应数据，保护 AI 上下文窗口。截断时添加 truncation_notice 通知。"""
    try:
        data = step_record.get("data")
        if not isinstance(data, dict):
            return step_record
        serialized = json.dumps(data, ensure_ascii=False)
        if len(serialized) <= max_chars:
            return step_record
        # 找最大的列表字段进行截断
        truncated = {}
        for key, val in data.items():
            if isinstance(val, list) and len(val) > 3:
                original_len = len(val)
                kept = val[:3]
                truncated[key] = {
                    "original_count": original_len,
                    "shown": kept,
                    "truncated": True,
                    "ai_hint": f"原始 {original_len} 条，已截断至 3 条以控制响应大小。设置更大的 max_response_chars 参数可获取更多数据。"
                }
            elif isinstance(val, dict) and val.get("items") and isinstance(val["items"], list) and len(val["items"]) > 3:
                original_len = len(val["items"])
                val_copy = dict(val)
                val_copy["items"] = val["items"][:3]
                val_copy["truncated"] = True
                val_copy["original_count"] = original_len
                val_copy["ai_hint"] = f"原始 {original_len} 条，已截断至 3 条。增大 max_response_chars 获取完整数据。"
                truncated[key] = val_copy
            else:
                truncated[key] = val
        step_record = dict(step_record)
        step_record["data"] = truncated
        step_record["token_budget_applied"] = True
        step_record["token_budget_chars"] = max_chars
    except Exception:
        pass
    return step_record


async def execute_commands(commands: list, out_dir: str, compact: bool = False,
                           generate_report: bool = True, session_id: str = "unknown") -> dict:
    app_state.STATE.inflight += 1
    t0 = time.monotonic()
    _log(f"命令批开始: 会话 {session_id}，{len(commands)} 条")
    try:
        return await _execute_commands_inner(commands, out_dir, compact, generate_report, session_id)
    finally:
        _log(f"命令批结束: 会话 {session_id}，耗时 {int((time.monotonic() - t0) * 1000)}ms")
        # 批完成后顺手做页级空闲回收（事件驱动、节流；活跃会话场景比纯心跳
        # 轮询更及时，零流量场景由全局空闲回收兜底）。先扫后减：扫描（含
        # page.close）期间仍计在途，关停排水不会扫到一半被 SIGTERM 打断
        await sweep_idle_tabs(session_id)
        app_state.STATE.inflight -= 1


# 页级回收扫描节流：默认每 ≤30s 搭一次批的便车；阈值越小扫描越勤
_TAB_SWEEP = {"last": 0.0}


async def sweep_idle_tabs(session_id: str) -> None:
    if app_state.TAB_IDLE_SEC <= 0:
        return
    throttle = max(1.0, min(30.0, app_state.TAB_IDLE_SEC / 10))
    now = time.monotonic()
    if now - _TAB_SWEEP["last"] < throttle:
        return
    _TAB_SWEEP["last"] = now
    try:
        await app_state.STATE.recycle_idle_tabs(exclude_sid=session_id)
    except Exception as e:
        _log(f"页级空闲回收异常（忽略）: {e}")


class _PageGate:
    """命令批的惰性建页闸：到本批第一条用到页面的命令，才为会话开页。

    哪些命令需要页面见 utils.command_needs_page。只用得到文件、标签页登记的批全程
    不开页。开不了页不在这里报错：命令照常下发，由 BrowserProxy._dispatch 回一句
    「无可用页面」；本批不重试。

    批里的 adopt_tab 没成功时（`adopt_failed`）：后面用到页面的命令一律不执行——这个批
    是冲着那一页来的，落到别的页上都不是用户要的；后来又有一次成功的收养才解除。
    降级链（if_error_then）里的命令不受这条拦阻，但不落在收养的用户标签页上；链全部
    成功、并且确实在会话自己的一页上跑过（ran_on_own_page）时，后面的命令才在那一页
    上继续。
    """

    # 本批里自己选定操作目标的命令：目标页还在这儿的时候不做空白页的自动导航
    # （刚开的页留给后面的命令自己处置——load_profile 的 navigate:false 就是明确不要导航）
    _PICKS_PAGE = frozenset({"new_tab", "new_shared_session", "new_isolated_session",
                             "switch_tab", "adopt_tab", "load_profile", "check_auth"})

    def __init__(self, sess: Optional[app_state.Session], commands: list):
        self.sess = sess
        self.has_nav = any(c.get("action") == "navigate" for c in commands)
        self.opened = False
        self.picked_tab = None        # 本批里某条命令选定的操作目标（页键）
        self.last_tab = app_state.STATE.proxy._tab() if app_state.STATE.proxy else None
        self.adopt_failed = False     # 本批里最近一次 adopt_tab 没成功
        self.in_fallback = False      # 正在执行降级链
        self.ran_on_own_page = False  # 降级链在会话自己的一页上跑过用到页面的命令

    def note(self, cmd: dict, ok: bool, current_tab: Optional[str]) -> None:
        """每条命令有了结果之后调用（current_tab = 此刻路由指着的页键）。"""
        action = cmd.get("action", "")
        if action == "adopt_tab":
            # 每一次 adopt_tab 都是一个新的开始：成功的收养解除拦阻；没成功的重新拦上，
            # 之前那条降级链「在自己的一页上跑过」不算数（否则之后一条只用页的降级链
            # 也能解除拦阻，后面的命令落到用户的页上）
            self.adopt_failed = not ok
            self.ran_on_own_page = False
        if ok and action in self._PICKS_PAGE and (action != "check_auth" or current_tab != self.last_tab):
            self.picked_tab = current_tab       # check_auth 不带 name 时不换页，不算选定了页
        self.last_tab = current_tab

    def page_picked(self) -> bool:
        """本批当前的操作目标是不是批里某条命令自己选的——选完又被关掉就不算了。"""
        proxy = app_state.STATE.proxy
        return self.picked_tab is not None and proxy is not None and proxy._tab() == self.picked_tab

    def refusal(self, cmd: dict) -> Optional[dict]:
        """收养没成功之后，这个批里用到页面的命令拿到的那份失败结果（不执行）。

        例外只有降级链（if_error_then）里的命令，而且要此刻落在会话自己的一页上：
        链里的命令要页、会话自己的页却开不出来时，路由还停在收养的用户标签页上——
        照样不执行（见 before）。
        """
        if not (self.adopt_failed and command_needs_page(cmd)):
            return None
        if self.in_fallback and not app_state.STATE.operating_on_adopted_tab():
            return None
        return no_page_result(adopt_failed=True)

    async def before(self, cmd: dict) -> Optional[dict]:
        """用到页面的命令执行前调用：没有页就开一页。返回需要先执行的一条命令（刚开出来
        的是空白页、本批又没有 navigate：先导航到 base_url），没有则 None。

        降级链里两种命令自带去向，不做自动导航：navigate，以及 load_profile。
        收养没成功之后的降级链用的是会话自己的一页，不碰收养的用户标签页；开不出
        会话自己的页就原地不动，由 refusal 把这条命令拦下。
        """
        if self.sess is None or not command_needs_page(cmd):
            return None
        if self.adopt_failed and not self.in_fallback:
            return None               # 命令不会执行（见 refusal），更不为它开页
        if self.adopt_failed:
            if self.opened and not app_state.STATE.operating_on_adopted_tab():
                self.ran_on_own_page = True       # 已经在会话自己的页上了
                return None
            tab = await app_state.STATE.ensure_own_page(self.sess)
            if tab is None:
                return None           # 开不出会话自己的页：命令留在收养页上，由 refusal 拦
            self.ran_on_own_page = True           # 降级链在会话自己的一页上跑过了
        elif self.opened:
            return None
        else:
            tab = await app_state.STATE.ensure_page(self.sess)
        self.opened = True
        if tab is not None and not self.has_nav and not self.page_picked() \
                and cmd.get("action") != "load_profile" \
                and not (self.in_fallback and cmd.get("action") == "navigate") \
                and app_state.STATE.page_is_blank(tab):
            # 等到页面的 load 事件就放手：这一步只是给后面的命令垫个底，不等网络安静
            # （持续轮询的页面永远等不到 networkidle）；load 比 DOM 可用更完整——样式、
            # 脚本、图片都已就位，紧跟着的读取命令不容易读到骨架屏
            return {"action": "navigate", "url": app_state.STATE.effective_config()["base_url"],
                    "wait_until": "load", "timeout": AUTO_NAV_TIMEOUT_MS,
                    "comment": "空白页：先导航到 base_url"}
        return None


def _sync_session_tab(sess: Optional[app_state.Session], proxy) -> None:
    """命令可能切换了操作目标页（new_tab / switch_tab / adopt_tab / load_profile…）：
    同步回会话，让该会话的下一个批从离开的地方继续。宏指令的子命令、降级链里的命令
    同样算。顺带刷新会话的活跃时间：降级链可以比一步长得多，不该被空闲回收腰斩。"""
    if sess is None or proxy is None:
        return
    current = proxy._tab()
    if current:
        sess.active_tab = current
        app_state.STATE.note_own_tab(sess.sid, current)   # 停在自建页上：之后回落到这一页
    sess.touch()


def _failure_details(result) -> dict:
    """命令自己给出的失败细节（候选清单、可用项、ai_hint…），去掉成败标志与那句 error。"""
    if not isinstance(result, dict):
        return {}
    return {k: v for k, v in result.items() if k not in ("success", "ok", "error")}



# ── 一步失败之后：if_error_then 降级链，再看 stop_on_error ─────────────────

async def _run_fallbacks(proxy, gate: "_PageGate", cmd: dict, step_no: int, err_msg: str,
                         steps: list, errors: list, screenshots: list) -> Optional[bool]:
    """执行命令的 if_error_then 降级链（步骤失败之后调用）。

    返回 None = 没有降级链；True = 降级命令全部成功；False = 执行了但没有全部成功。
    全部成功时原步骤的失败从 errors 里去掉（批的 ok 只看 errors）；没有全部成功时换成
    一条「降级未完全成功」。

    对「收养没成功之后不执行用到页面的命令」这条约束：链内的命令不受它拦阻，但只用
    会话自己的一页，不落在收养的用户标签页上；链跑完约束恢复——除非链里又有一次成功
    的收养（降级命令与普通命令一样过 _PageGate.note），或者降级链全部成功、并且把会话
    带到了它自己的一页上（比如降级命令导航到了别处），那后面的命令就在那一页上继续。
    """
    fallback_cmds = cmd.get("if_error_then")
    if not fallback_cmds or not isinstance(fallback_cmds, list):
        return None
    _log(f"  ↩️ 触发 if_error_then，执行 {len(fallback_cmds)} 条备用指令")
    errors.pop()                     # 已走降级，从 errors 里移除原失败记录避免重复计
    gate.in_fallback = True
    try:
        all_ok = await _run_fallback_commands(proxy, gate, fallback_cmds, step_no, steps,
                                               screenshots)
    finally:
        gate.in_fallback = False
    if not all_ok:
        errors.append({"step": step_no, "action": cmd.get("action", ""),
                       "error": f"原步骤失败且 if_error_then 降级未完全成功: {err_msg}"})
        return False
    if gate.adopt_failed and gate.ran_on_own_page:
        # 链里没有成功的收养（成功的收养由 note 解除拦阻），但降级链在会话自己的一页上
        # 跑完且全部成功：后面的命令可以在那一页上继续。只用页的链不算——会话停在
        # 哪一页不由它决定，拦阻照旧
        gate.adopt_failed = False
    return True


async def _run_fallback_commands(proxy, gate: "_PageGate", fallback_cmds: list,
                                 step_no: int, steps: list, screenshots: list) -> bool:
    """依次执行降级链里的命令，返回是否全部成功。与普通命令同一套记账：要用页而本批
    还没开过页就在这里开，空白页先导航到 base_url；换了操作目标页同步回会话；每条
    命令的结果过 _PageGate.note（链里成功的 adopt_tab 选定的那一页，后面的命令就落在
    它上面）；截图记进批的截图清单。服务插入的空白页自动导航不算进成败：base_url
    打不开只说明这一页停在空白页。"""
    all_ok = True
    for j, fb_cmd in enumerate(fallback_cmds):
        # 宏指令只在批的主循环里执行（它们绕过分发器）：降级链里轮不到用页，不为它开
        is_macro = fb_cmd.get("action") in BATCH_MACROS
        injected = None if is_macro else await gate.before(fb_cmd)
        pending = [fb_cmd] if injected is None else [injected, fb_cmd]
        for item in pending:
            record = await _run_fallback_item(proxy, gate, item, f"{step_no}fb{j + 1}",
                                              auto=item is injected)
            _sync_session_tab(gate.sess, proxy)
            gate.note(item, record["ok"], proxy._tab())
            if item.get("action") == "screenshot" and isinstance(record.get("data"), dict) \
                    and record["data"].get("path"):
                screenshots.append(record["data"]["path"])
            if item is not injected:
                all_ok = all_ok and record["ok"]
            steps.append(record)
            await _broadcast("step", record)
    return all_ok


_FALLBACK_FLOOR_S = 30.0             # 降级命令的时限下限（秒）


async def _run_fallback_item(proxy, gate: "_PageGate", cmd: dict, label: str,
                             auto: bool = False) -> dict:
    """执行一条降级命令并返回它的步骤记录（各限至少 30 秒，命令自己的超时更长时跟着放长，
    见 timeouts.sub_step_timeout_s；服务插入的自动导航不套这个下限——与它在主循环里同一个
    时限，步骤带 auto）。收养没成功之后它要用页、会话自己的页却开不出来时
    不下发：路由还停在收养的用户标签页上（见 _PageGate.refusal）。"""
    comment = cmd.get("comment") or cmd.get("action", "")
    record = {"step": label, "action": cmd.get("action", ""), "comment": "[降级] " + comment,
              "duration_ms": 0}
    if auto:
        record["auto"] = True
    refused = gate.refusal(cmd)
    if refused is not None:
        record.update(ok=False, error=refused["error"], data=refused)
        return record
    try:
        limit = sub_step_timeout_s(cmd, cmd.get("action", ""), 0.0 if auto else _FALLBACK_FLOOR_S,
                                   of_proxy(proxy))
        result = await asyncio.wait_for(proxy._dispatch(cmd), timeout=limit)
        record.update(ok=result_ok(result), data=result)
    except asyncio.TimeoutError:
        record.update(ok=False, error=f"操作超时 (>{int(limit * 1000)}ms)")
    except Exception as e:
        record.update(ok=False, error=first_line(e))
    return record


async def _after_failed_step(proxy, gate: "_PageGate", cmd: dict, step_no: int, err_msg: str,
                             steps: list, errors: list, screenshots: list) -> bool:
    """一步失败之后的收尾：先走 if_error_then，再看 stop_on_error。返回是否中止后面的
    命令——命令带 stop_on_error，且没有降级链、或降级链没有全部成功时中止。"""
    outcome = await _run_fallbacks(proxy, gate, cmd, step_no, err_msg, steps, errors, screenshots)
    return bool(cmd.get("stop_on_error", False)) and outcome is not True


class _BatchRun:
    """一个命令批的执行现场：操作目标（proxy / 会话 / 惰性建页的闸）与三份记账。

    执行器里每一步的函数都拿它当上下文，不必逐个传 steps / errors / screenshots。
    """

    def __init__(self, session_id: str, commands: list):
        self.session_id = session_id
        self.proxy = app_state.STATE.proxy
        self.sess = app_state.STATE.sessions.get(session_id)
        self.gate = _PageGate(self.sess, commands)
        self.steps: list = []
        self.screenshots: list = []
        self.errors: list = []

    async def stop_after_failure(self, cmd: dict, step_no: int, err_msg: str, is_auto: bool) -> bool:
        """一步失败之后要不要中止后面的命令：先走 if_error_then，再看 stop_on_error。

        服务插入的自动导航不是调用方的命令：它失败既不计入 errors，也不触发这两样。
        """
        if is_auto:
            return False
        return await _after_failed_step(self.proxy, self.gate, cmd, step_no, err_msg,
                                        self.steps, self.errors, self.screenshots)


def _elapsed_ms(t0: float) -> int:
    return int((time.monotonic() - t0) * 1000)


def _begin_step(sess, cmd: dict, index: int, total: int) -> float:
    """一步开始：刷新会话的活跃时间——单步长命令（如 watch_for_change 数分钟）期间会话
    仍算活跃，不会被空闲回收腰斩正在执行的批。打一行日志，返回这一步的起点时刻。"""
    if sess is not None:
        sess.touch()
    comment = cmd.get("comment", "")
    _log(f"步骤 {index}/{total}: {cmd.get('action', '')}" + (f" ({comment})" if comment else ""))
    return time.monotonic()


def _step_limit_ms(run: "_BatchRun", cmd: dict) -> float:
    """这一步的时限（毫秒）。它是兜住「底层抛不出错误」的熔断，必须比命令自己的超时长——
    规则与数字见 timeouts.step_timeout_ms。"""
    return step_timeout_ms(cmd, cmd.get("action", ""), of_proxy(run.proxy))


async def _dispatch_within_limit(run: "_BatchRun", cmd: dict) -> dict:
    """在步骤时限内分发一条命令。先算时限再建协程：timeout 写坏了的命令在这里抛出一句原因，
    不留下没等到 await 的协程。"""
    limit_s = _step_limit_ms(run, cmd) / 1000.0
    return await asyncio.wait_for(run.proxy._dispatch(cmd), timeout=limit_s)


async def _execute_commands_inner(commands, out_dir, compact, generate_report,
                                   session_id) -> dict:
    run = _BatchRun(session_id, commands)

    # 空白页的自动导航是插进队列的一步：按下标走这个可变队列，不遍历原始命令数组
    queue = list(commands)
    injected = None                # 服务插入的那一步（空白页先导航到 base_url）：下一轮就执行它
    i = -1
    while i + 1 < len(queue):
        i += 1
        cmd = queue[i]
        # 服务自己插入的步骤不是调用方的命令：它失败（base_url 打不开，页面停在空白页）
        # 不计入批的 errors——批的 ok 与退出码只看调用方的命令
        is_auto = cmd is injected
        injected = None
        inj = await run.gate.before(cmd)
        if inj:
            queue.insert(i, inj)
            i -= 1                 # 下一轮先走这条插入的命令，再回到当前命令
            injected = inj
            continue
        t0 = _begin_step(run.sess, cmd, i + 1, len(queue))
        if cmd.get("action", "") in BATCH_MACROS:
            stop = await _run_macro_step(run, cmd, i + 1, t0)
        else:
            stop = await _run_command_step(run, cmd, i + 1, t0, is_auto)
        if stop:
            break
    return await _batch_report(run, out_dir, compact, generate_report)


async def _run_macro_step(run: _BatchRun, cmd: dict, step_no: int, t0: float) -> bool:
    """执行一条批级宏指令（loop / multi_page_batch），它在分发器之外执行。返回是否中止
    后面的命令。"""
    proxy, gate = run.proxy, run.gate
    action, comment = cmd.get("action", ""), cmd.get("comment", "")
    # 宏指令不走分发器那条路：收养没成功之后的「不执行」要在这里单独拦
    refused = gate.refusal(cmd)
    ok, data, failure = ((False, {}, {"error": refused["error"], "ai_hint": refused["ai_hint"]})
                         if refused else await MACRO_RUNNERS[action](proxy, cmd))
    _sync_session_tab(run.sess, proxy)    # 子命令里可能换了操作目标页
    gate.note(cmd, ok, proxy._tab() if proxy else None)
    record = {"step": step_no, "action": action, "comment": comment, "ok": ok, "data": data,
              "duration_ms": _elapsed_ms(t0), **(failure or {})}
    run.steps.append(record)
    await _broadcast("step", record)
    if ok:
        return False
    # 宏指令自己失败，或它的子命令 / 某个 URL 失败：都是失败的一步（批的 ok 看 errors）
    err = failure["error"] if failure else (data.get("ai_hint") or f"{action} 有子步骤失败")
    run.errors.append({"step": step_no, "action": action, "error": err})
    return await run.stop_after_failure(cmd, step_no, err, is_auto=False)


async def _run_command_step(run: _BatchRun, cmd: dict, step_no: int, t0: float,
                            is_auto: bool) -> bool:
    """执行一条普通命令并记账。返回是否中止后面的命令（stop_on_error）。

    结果的两种写法（success / ok）都认。命令报的失败与步骤超时走同一条收尾：先看能不能
    自愈，再记失败的一步（命令抛异常的收尾见 _handle_step_exception）。
    """
    proxy, gate = run.proxy, run.gate
    action = cmd.get("action", "")
    try:
        refused = gate.refusal(cmd)       # 收养没成功之后：不执行，也不碰任何页——先于算时限
        result = refused or await _dispatch_within_limit(run, cmd)
        dur = _elapsed_ms(t0)
        _sync_session_tab(run.sess, proxy)
        is_ok = result_ok(result)
        if action == "screenshot" and isinstance(result, dict) and result.get("path"):
            run.screenshots.append(result["path"])
        gate.note(cmd, is_ok, proxy._tab())
        if is_ok:
            record = await _ok_step_record(run, cmd, step_no, result, dur, is_auto)
            run.steps.append(record)
            await _broadcast("step", record)
            return False
        err_msg = (result.get("error", "操作返回了失败状态但未提供详细信息")
                   if isinstance(result, dict) else "")
        # 命令自己报的超时（Playwright 到点抛出，被分发器包成失败结果）同样走自愈
        if not refused and await _try_self_heal(run, cmd, step_no, t0, err_msg):
            return False
        return await _record_failed_step(run, cmd, step_no, err_msg, dur, is_auto, refused=refused,
                                         details=_failure_details(result),
                                         reported=isinstance(result, dict) and not {"success", "error"} >= set(result))
    except (asyncio.TimeoutError, Exception) as e:
        return await _handle_step_exception(run, cmd, step_no, t0, is_auto, e)


async def _ok_step_record(run: _BatchRun, cmd: dict, step_no: int, result, dur: int,
                          is_auto: bool) -> dict:
    """成功的一步：navigate 之后附带页面摘要与站点经验提示；按 max_response_chars 截断。"""
    record = {"step": step_no, "action": cmd.get("action", ""), "comment": cmd.get("comment", ""),
              "ok": True, "data": result, "duration_ms": dur, "session_id": run.session_id}
    if record["action"] == "navigate" and run.proxy and run.proxy._page:
        await _attach_navigation_context(run.proxy, result, record["data"])
    budget = cmd.get("max_response_chars", 0)
    if budget > 0:
        record = _apply_token_budget(record, budget)
    if is_auto:
        record["auto"] = True
    return record


async def _attach_navigation_context(proxy, result, data) -> None:
    """navigate 后自动附加页面摘要（让 AI 就地知道当前在哪里），以及站点经验提示：
    目标域名已有积累的经验时指引先读取先验。两段各自尽力而为，失败不影响这一步。"""
    try:
        data["page_summary"] = await proxy.get_page_summary()
    except Exception:
        pass
    try:
        hit = site_patterns.match_site(result.get("url") or "")
        if hit.get("matched"):
            data["site_experience"] = {
                "domain": hit["domain"],
                "match_type": hit.get("match_type"),
                "updated": hit.get("updated"),
                "ai_hint": "该站点已有经验记录，建议先执行 read_site 获取先验（平台特征/有效模式/已知陷阱）",
            }
    except Exception:
        pass


async def _record_failed_step(run: _BatchRun, cmd: dict, step_no: int, err_msg: str,
                              dur: int, is_auto: bool, refused=None, details=None, reported=False) -> bool:
    """记下失败的一步；reported：这句 error 是命令自己报的。返回是否中止后面的命令。"""
    # 被拦下不执行的命令不碰任何页：失败提示只带命令自己给的那句
    hint = {} if refused else await _build_error_hint(
        run.proxy, cmd.get("action", ""), err_msg, cmd.get("selector"))
    cause = reported_cause(err_msg) if reported and not refused else None    # 被拦下的命令只带它自己那句
    if cause is not None:
        hint["possible_cause"] = cause              # 命令自己报的：原因就是它这句，不按关键词猜
    # 命令自己给出的细节（候选清单、可用项、ai_hint）留在步骤里：只留一句 error，
    # 「列了候选让调用方指认」就送不到调用方手上
    if details and details.get("ai_hint"):
        hint["suggestion"] = details["ai_hint"]
    _log(f"  ✗ {err_msg}")
    if not is_auto:
        run.errors.append({"step": step_no, "action": cmd.get("action", ""), "error": err_msg})
    record = {"step": step_no, "action": cmd.get("action", ""), "comment": cmd.get("comment", ""),
              "ok": False, "error": err_msg, "hint": hint, "duration_ms": dur,
              **({"data": details} if details else {})}
    if is_auto:
        record["auto"] = True
    run.steps.append(record)
    await _broadcast("step", record)
    # 命令报失败同样走 if_error_then：分发器把命令内部的异常都包成结果字典，只有走到
    # 这里，「失败时的备用命令链」才对普通的命令失败也成立
    return await run.stop_after_failure(cmd, step_no, err_msg, is_auto)


async def _handle_step_exception(run: _BatchRun, cmd: dict, step_no: int, t0: float,
                                is_auto: bool, error: BaseException) -> bool:
    """命令抛了异常或步骤超时：先看能不能自愈，不能就记失败的一步。"""
    err_msg = (str(error) if not isinstance(error, asyncio.TimeoutError)
               else f"操作超时 (>{_step_limit_ms(run, cmd)}ms)")
    if await _try_self_heal(run, cmd, step_no, t0, err_msg):
        return False
    run.gate.note(cmd, False, run.proxy._tab() if run.proxy else None)
    return await _record_failed_step(run, cmd, step_no, err_msg, _elapsed_ms(t0), is_auto)


# 能自愈的命令：选择器写的是文字（text= / has-text=），页面上有这个文字就降级重试
_HEALABLE_ACTIONS = frozenset({"click", "type", "fill", "hover"})
# 选择器里的文字：引号内的整段；不带引号的到链式组合符（>>）或闭合括号为止。text= 是独立的
# 一整段选择器（开头，或 >> 之后），所以只认每一段的开头——[data-text="x"]、?text= 不算；
# has-text= 可以带在别的选择器后面，但前面不能紧挨着标识符里的字符
_TEXT_SELECTOR = re.compile(r"""text=(?:(['"])(.+?)\1|([^>\]\)]+))""")
_HAS_TEXT_SELECTOR = re.compile(r"""(?<![\w-])has-text=(?:(['"])(.+?)\1|([^>\]\)]+))""")


def _split_chain(selector: str) -> list:
    """按链式组合符 >> 切开选择器；引号里的 >> 是文字。"""
    parts, current, quote, i = [], [], "", 0
    while i < len(selector):
        char = selector[i]
        if not quote and selector.startswith(">>", i):
            parts.append("".join(current))
            current, i = [], i + 1
        elif char in "'\"" and (not quote or char == quote):
            quote = "" if quote else char
            current.append(char)
        else:
            current.append(char)
        i += 1
    parts.append("".join(current))
    return parts


def _selector_text(selector: str) -> str:
    """text= / has-text= 选择器里的文字；不是这两种写法时返回空串。链式选择器里两种都有时取
    text= 那一段——操作目标是它（div[has-text='Orders'] >> text="Export"）。"""
    for part in _split_chain(selector):             # text=Log In、css=li >> text="Log In"
        match = _TEXT_SELECTOR.match(part.strip())
        if match:
            return match.group(2) if match.group(1) else match.group(3).strip()
    has_text = _HAS_TEXT_SELECTOR.search(selector)  # input[has-text='Sign up']
    if has_text:
        return has_text.group(2) if has_text.group(1) else has_text.group(3).strip()
    return ""


async def _try_self_heal(run: _BatchRun, cmd: dict, step_no: int, t0: float,
                         err_msg: str) -> bool:
    """点击 / 输入类命令因文本选择器超时——步骤到点也好、Playwright 自己报的也好：页面上
    找得到这个文字，就把选择器换成 text= 重试一次（就地改写调用方的命令）。自愈成功时
    记一步并返回 True；不适用、没找到、重试也没成，都返回 False，照常走失败的收尾。"""
    if cmd.get("action", "") not in _HEALABLE_ACTIONS or "selector" not in cmd:
        return False
    if "Timeout" not in err_msg and "超时" not in err_msg:
        return False
    fuzzy = _selector_text(cmd["selector"])
    if not fuzzy or cmd["selector"] == f"text={fuzzy}":
        return False        # 不是文字选择器；或改写后与原选择器相同，重试没有意义
    _log(f"  ✗ {err_msg} - 尝试 AI 自愈: 降级搜索文本 '{fuzzy}'")
    try:
        loc = run.proxy._page.get_by_text(fuzzy)
        if await loc.count() == 0:
            return False
        cmd["selector"] = f"text={fuzzy}"
        _log(f"  ✓ 【AI 自愈】已将其纠正为 text={fuzzy} 并重试")
        action = cmd.get("action", "")
        result = await _dispatch_within_limit(run, cmd)
        if not result_ok(result):
            return False
        record = {"step": step_no, "action": action, "comment": "[AI自愈] " + str(cmd.get("comment", "")),
                  "ok": True, "data": result, "duration_ms": _elapsed_ms(t0),
                  "healed_selector": cmd["selector"]}
        run.steps.append(record)
        await _broadcast("step", record)
        return True
    except Exception:
        return False


_VIDEO_PATH_TIMEOUT_SEC = 0.01     # 录屏文件路径只顺手取一下：取不到不耽误出报告


async def _batch_report(run: _BatchRun, out_dir, compact: bool, generate_report: bool) -> dict:
    """批跑完的结果：摘要、落盘的报告文件、精简输出。批的 ok 只看 errors。"""
    proxy = run.proxy
    video_path = ""
    if proxy and proxy.record_video_dir and proxy._page and proxy._page.video:
        try:
            video_path = await asyncio.wait_for(proxy._page.video.path(), timeout=_VIDEO_PATH_TIMEOUT_SEC)
        except Exception:
            pass

    ok_count = sum(1 for s in run.steps if s["ok"])
    summary = (f"执行了 {len(run.steps)} 步，{ok_count} 步成功"
               + (f"，{len(run.errors)} 步失败。" if run.errors else "。"))
    auto_failed = sum(1 for s in run.steps if s.get("auto") and not s["ok"])
    if auto_failed:
        summary += f" 其中 {auto_failed} 步是服务插入的空白页自动导航，没打开 base_url（页面停在空白页，不计入失败）。"
    report_path = ""
    if generate_report:
        report_path = write_run_report(run.session_id, run.steps, run.screenshots, run.errors,
                                       summary, out_dir, video_path)
    result = {
        "ok": not run.errors,
        "session_id": run.session_id,
        "executed_at": datetime.now().isoformat(),
        "steps": run.steps,
        "screenshots": run.screenshots,
        "errors": run.errors,
        "summary": summary,
    }
    if generate_report:
        result["report_file"] = report_path
    if compact:
        result["steps"] = _compact_steps(run.steps)
        result["screenshots"] = []
    return result


def _compact_steps(steps: list) -> list:
    return [
        {"step": s["step"], "action": s["action"], "ok": s["ok"], "duration_ms": s.get("duration_ms"),
         **({"auto": True} if s.get("auto") else {})}
        for s in steps
    ]


async def execute_check(check_type: str, out_dir: str, session_id: str = "unknown") -> dict:
    from .run_check import (
        check_full_screenshot, check_panels, check_dom,
        check_perf, check_a11y, check_interact,
    )
    proxy = app_state.STATE.proxy
    screenshots, data = [], {}
    from .run_check import CHECK_TYPES
    if check_type not in CHECK_TYPES:
        return {"ok": False, "error": f"未知类型: {check_type}，可用: {sorted(CHECK_TYPES)}"}

    if check_type in ("full", "all"):
        p = await check_full_screenshot(proxy, out_dir)
        screenshots.append(p); data["full_screenshot"] = p
    if check_type in ("panels", "all"):
        paths = await check_panels(proxy, out_dir)
        screenshots.extend(paths.values()); data["panels"] = paths
    if check_type in ("dom", "all"):
        data["dom"] = await check_dom(proxy)
    if check_type in ("perf", "all"):
        data["perf"] = await check_perf(proxy)
    if check_type in ("a11y", "all"):
        data["a11y"] = await check_a11y(proxy)
    if check_type in ("interact", "all"):
        data["interact"] = await check_interact(proxy)

    summary = f"检验 [{check_type}] 完成，截图 {len(screenshots)} 张。"
    report_path = write_check_report(session_id, check_type, screenshots, data, out_dir)
    return {
        "ok": True, "session_id": session_id, "check_type": check_type,
        "executed_at": datetime.now().isoformat(),
        "screenshots": screenshots, "data": data,
        "summary": summary, "report_file": report_path,
    }


# ─────────────────────────────────────────────────────────
# aiohttp 路由处理器


# ── 事件广播（/stream 的订阅者）──────────────────────────
async def _broadcast(event: str, data: dict):
    if not app_state.STATE.stream_clients: return
    disconnected = set()
    msg = f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
    for client in list(app_state.STATE.stream_clients):
        try:
            await client.write(msg.encode("utf-8"))
        except Exception:
            disconnected.add(client)
    for c in disconnected:
        app_state.STATE.stream_clients.discard(c)
