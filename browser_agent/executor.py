#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""命令批执行 — 逐步执行命令、失败诊断与自愈、token 预算、执行报告与事件广播。

只认运行态（app_state.STATE）与 BrowserProxy 的接口，不认识 HTTP：路由层把已校验的
请求体交给这里，拿回一份报告字典。意外的崩溃在这里兜底：完整 traceback 落服务日志，
调用方拿到一行可读的原因（业务端点恒 200 的契约不破）。
"""
from __future__ import annotations

import asyncio
import json
import os
import time
import traceback
from datetime import datetime
from typing import Optional

from . import app_state
from . import logs
from . import site_patterns
from .logs import service as _log   # 服务日志：stdout + 全生命周期日志文件（单点实现在 logs）
from .utils import BATCH_MACROS, command_needs_page, no_page_result


def crash_report(what: str) -> str:
    """命令批 / 检验意外崩溃的收尾：完整 traceback 以 ERROR 级落服务日志（排障要靠它），
    给调用方一行可读的原因。以前只把 traceback 的倒数第二行回给调用方、
    服务日志里什么都没有——出错了却查不到在哪错的。"""
    tb = traceback.format_exc()
    logs.log(f"{what}意外崩溃:\n{tb}", "error")
    lines = [ln for ln in tb.strip().splitlines() if ln.strip()]
    print(f"[服务] ⚠️ {what}意外崩溃: {lines[-1] if lines else '未知异常'}", flush=True)
    return f"{what}崩溃: {lines[-1] if lines else '未知异常'}"


# ─────────────────────────────────────────────────────────
# 执行工具
# ─────────────────────────────────────────────────────────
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
            hint["possible_cause"] = "选择器失效或页面尚未完成加载"
            hints = ["先调用 wait_for_stable 确认页面就绪"]
            if selector:
                hints.append(f"尝试用 get_page_summary 查看当前页面结构后重新定位 '{selector}'")
            if current_url != (proxy.base_url if proxy else ""):
                hints.append(f"页面已跳转到 {current_url}，原选择器可能不再存在")
            hint["suggestion"] = "；".join(hints)
        elif "net::err" in err_lower or "connection" in err_lower:
            hint["possible_cause"] = "网络连接失败或目标服务未启动"
            hint["suggestion"] = f"检查目标地址 {current_url} 是否可访问，或是否需要 VPN/代理"
        elif "security" in err_lower or "cors" in err_lower:
            hint["possible_cause"] = "跨域安全限制"
            hint["suggestion"] = "eval_js 操作被同源策略阻止，尝试直接操作 DOM 元素而非通过 JS"
        elif "not found" in err_lower or "未知命令" in err_lower:
            hint["possible_cause"] = "使用了不存在的命令名称"
            hint["suggestion"] = "调用 get_page_summary 查看当前状态，检查命令拼写是否正确"
        else:
            hint["possible_cause"] = "未知错误"
            hint["suggestion"] = "调用 get_page_summary 了解当前页面状态后重新规划下一步"

        # 自动截图，让 AI 直接看到失败现场（仅截 viewport，排除全页以控制大小）
        try:
            import base64
            screenshot_bytes = await proxy._page.screenshot(full_page=False)
            hint["screenshot_base64"] = base64.b64encode(screenshot_bytes).decode()
        except Exception:
            pass
    except Exception:
        pass
    return hint


def _apply_token_budget(step_record: dict, max_chars: int) -> dict:
    """截断过大的响应数据，保护 AI 上下文窗口。截断时添加 truncation_notice 通知。"""
    import json as json_response
    try:
        data = step_record.get("data")
        if not isinstance(data, dict):
            return step_record
        serialized = json_response.dumps(data, ensure_ascii=False)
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
    「无可用页面」；本批不再重试。
    """

    # 本批里自己选定操作目标的命令：它们之后不再做空白页的自动导航（刚开的页留给孩子
    # 命令自己处置——load_profile 的 navigate:false 就是明确不要导航）
    _PICKS_PAGE = frozenset({"new_tab", "new_shared_session", "new_isolated_session",
                             "switch_tab", "adopt_tab", "load_profile"})

    def __init__(self, sess: Optional[app_state.Session], commands: list):
        self.sess = sess
        self.has_nav = any(c.get("action") == "navigate" for c in commands)
        self.opened = False
        self.page_picked = False
        self.adopt_failed = False

    def note(self, cmd: dict, ok: bool) -> None:
        """每条命令有了结果之后调用。收养没成功就记下：这个批是冲着「用那个已有标签页」
        来的，后面用到页面的命令一律不执行——落在别的页上（哪怕是上一批收养的那一页）
        都不是用户要的。"""
        action = cmd.get("action", "")
        self.adopt_failed = self.adopt_failed or (action == "adopt_tab" and not ok)
        self.page_picked = self.page_picked or (ok and action in self._PICKS_PAGE)

    def refusal(self, cmd: dict) -> Optional[dict]:
        """收养没成功之后，这个批里用到页面的命令拿到的那份失败结果（不执行）。"""
        if self.adopt_failed and command_needs_page(cmd):
            return no_page_result(adopt_failed=True)
        return None

    def enter_fallback(self) -> None:
        """进入 if_error_then 降级链：那是调用方为失败准备的另一条路，不再按「没指认到
        标签页」拦它。"""
        self.adopt_failed = False

    async def before(self, cmd: dict, navigate_blank: bool = True) -> Optional[dict]:
        """用到页面的命令执行前调用：没有页就开一页。返回需要先执行的一条命令（刚开出来
        的是空白页、本批又没有 navigate：先导航到 base_url），没有则 None。
        navigate_blank=False 只开页不导航（降级命令自带去向时用）。"""
        if self.sess is None or self.opened or not command_needs_page(cmd):
            return None
        if self.adopt_failed:
            return None               # 命令不会执行（见 refusal），更不为它开页
        self.opened = True
        tab = await app_state.STATE.ensure_page(self.sess)
        if tab is not None and navigate_blank and not self.has_nav and not self.page_picked \
                and cmd.get("action") != "load_profile" \
                and app_state.STATE.page_is_blank(tab):
            return {"action": "navigate", "url": app_state.STATE.effective_config()["base_url"],
                    "comment": "空白页：先导航到 base_url"}
        return None


def _failure_details(result) -> dict:
    """命令自己给出的失败细节（候选清单、可用项、ai_hint…），去掉成败标志与那句 error。"""
    if not isinstance(result, dict):
        return {}
    return {k: v for k, v in result.items() if k not in ("success", "ok", "error")}


# ── 批级宏指令 ─────────────────────────────────────────────────────
# 两个宏指令在分发器之外直接读当前页、直接调 _dispatch：分发器的「无可用页面」兜底
# 与成败判定都盖不到它们，要在这里各做一份。

def _result_ok(result) -> bool:
    """命令结果的成败（分发器的结果两种写法都认：success / ok）。"""
    if not isinstance(result, dict):
        return True
    return bool(result.get("success", result.get("ok", True)))


def _first_line(error: BaseException) -> str:
    return str(error).split(chr(10))[0]


async def _dispatch_or_raise(proxy, cmd: dict, timeout: float) -> dict:
    """分发一条命令；命令自己报失败（分发器把它包成结果返回，不抛）时抛出，让调用方
    按失败处理。"""
    result = await asyncio.wait_for(proxy._dispatch(cmd), timeout=timeout)
    if not _result_ok(result):
        raise RuntimeError(result.get("error") or f"{cmd.get('action')} 失败")
    return result


def _macro_without_page() -> tuple:
    """宏指令执行时会话没有可操作的页面：报的与分发器兜底是同一句话。"""
    failed = no_page_result()
    return False, {}, {"error": failed["error"], "ai_hint": failed["ai_hint"]}


def _render_loop_command(template: dict, index: int, count: int) -> dict:
    """把 loop 的命令模板里的 {{index}} / {{index_1based}} / {{count}} 换成本次迭代的值。"""
    return json.loads(json.dumps(template, ensure_ascii=False)
                      .replace("{{index}}", str(index))
                      .replace("{{index_1based}}", str(index + 1))
                      .replace("{{count}}", str(count)))


async def _run_loop_macro(proxy, cmd: dict) -> tuple:
    """loop 宏指令：对 selector 匹配到的每个元素循环执行一组命令。

    返回 (ok, data, failure)：data 进步骤记录；failure 只在宏指令本身失败（没有页面、
    读不到元素）时非空，带 error 与 ai_hint。子命令失败记在 data.results 里，不算宏失败。
    """
    selector, loop_cmds = cmd.get("selector", ""), cmd.get("commands", [])
    limit = min(cmd.get("limit", 20), 100)
    if proxy._page is None:
        return _macro_without_page()
    try:
        count = await proxy._page.locator(selector).count()
        actual = min(count, limit)
        _log(f"  🔁 loop: 对 {actual}/{count} 个 '{selector}' 执行 {len(loop_cmds)} 条指令")
        loop_results, loop_errors = [], 0
        for idx in range(actual):
            iter_steps = []
            for template in loop_cmds:
                iter_cmd = _render_loop_command(template, idx, actual)
                try:
                    iter_res = await asyncio.wait_for(proxy._dispatch(iter_cmd), timeout=30)
                    iter_ok = _result_ok(iter_res)
                    iter_steps.append({"action": iter_cmd.get("action"), "ok": iter_ok, "data": iter_res})
                    loop_errors += 0 if iter_ok else 1
                except Exception as e:
                    iter_steps.append({"action": iter_cmd.get("action"), "ok": False, "error": _first_line(e)})
                    loop_errors += 1
            loop_results.append({"index": idx, "steps": iter_steps})
        loop_ok = loop_errors == 0
        data = {
            "ok": loop_ok, "total_selectors": count, "iterations": actual,
            "error_count": loop_errors, "results": loop_results,
            "ai_hint": (
                None if loop_ok else
                f"loop 执行了 {actual} 次迭代，其中 {loop_errors} 次出现错误。"
                f"请查看 results 数组中 ok=false 的迭代详情，考虑增加容错或减少迭代次数。"
            )
        }
        return loop_ok, data, None
    except Exception as e:
        err = _first_line(e)
        _log(f"  ✗ loop 错误: {err}")
        return False, {}, {"error": err,
                           "ai_hint": f"loop 失败: {err}。请先确认 selector '{selector}' 是否能匹配到元素。"}


async def _run_multi_page_batch(proxy, cmd: dict) -> tuple:
    """multi_page_batch 宏指令：依次导航到一批 URL 并按 schema 提取。返回值同 _run_loop_macro；
    某个 URL 导航 / 提取失败记在 data.results 里（ok=false），不算宏指令本身失败。"""
    urls, extract_schema = cmd.get("urls", []), cmd.get("schema", {})
    limit, inter_delay = min(len(urls), cmd.get("limit", 10)), cmd.get("delay_ms", 800)
    if proxy._page is None:
        return _macro_without_page()
    _log(f"  🌐 multi_page_batch: 共 {len(urls)} 个 URL，处理前 {limit} 个")
    batch_results, success_count = [], 0
    for index, url in enumerate(urls[:limit]):
        try:
            await _dispatch_or_raise(proxy, {"action": "navigate", "url": url, "wait_until": "load"}, 30)
            await asyncio.sleep(inter_delay / 1000.0)
            extracted = {}
            if extract_schema:
                extracted = (await _dispatch_or_raise(proxy, {"action": "extract", "schema": extract_schema}, 15)).get("data", {})
            batch_results.append({"url": url, "ok": True, "index": index, "data": extracted})
            success_count += 1
        except Exception as e:
            err = _first_line(e)
            batch_results.append({"url": url, "ok": False, "index": index, "error": err})
            _log(f"    ✗ URL [{index+1}] {url[:50]} 失败: {err}")
    batch_ok = success_count == limit
    data = {
        "urls_total": len(urls), "processed": limit,
        "success": success_count, "failed": limit - success_count,
        "results": batch_results,
        "ai_hint": (
            None if batch_ok else
            f"批量处理 {limit} 个 URL，{limit - success_count} 个失败。"
            f"请查看 results 中 ok=false 的项目详情。"
            f"建议：单独对失败的 URL 执行 navigate+extract 重试"
        )
    }
    return batch_ok, data, None


_BATCH_MACROS = {"loop": _run_loop_macro, "multi_page_batch": _run_multi_page_batch}


async def _execute_commands_inner(commands, out_dir, compact, generate_report,
                                   session_id) -> dict:
    proxy = app_state.STATE.proxy
    sess = app_state.STATE.sessions.get(session_id)
    steps, screenshots, errors = [], [], []

    # 空白页的自动导航是插进队列的一步：按下标走这个可变队列，不遍历原始命令数组
    queue = list(commands)
    gate = _PageGate(sess, queue)
    i = -1
    while i + 1 < len(queue):
        i += 1
        cmd = queue[i]
        action = cmd.get("action", "")
        comment = cmd.get("comment", "")
        injected = await gate.before(cmd)
        if injected:
            queue.insert(i, injected)
            i -= 1                 # 下一轮先走这条插入的命令，再回到当前命令
            continue
        # 每步开始即刷新活跃时间：单步长命令（如 watch_for_change 数分钟）期间
        # 会话仍算活跃，不会被空闲回收腰斩正在执行的批
        if sess is not None:
            sess.touch()
        _log(f"步骤 {i+1}/{len(queue)}: {action}" + (f" ({comment})" if comment else ""))
        t0 = time.monotonic()

        # ── 批级宏指令（loop / multi_page_batch）：在分发器之外执行，见 _run_loop_macro ──
        if action in BATCH_MACROS:
            # 宏指令不走上面对 proxy._dispatch 的那条路：收养没成功之后的「不执行」要在这里单独拦
            refused = gate.refusal(cmd)
            ok, data, failure = ((False, {}, {"error": refused["error"], "ai_hint": refused["ai_hint"]})
                                 if refused else await _BATCH_MACROS[action](proxy, cmd))
            step_record = {"step": i+1, "action": action, "comment": comment, "ok": ok,
                           "data": data, "duration_ms": int((time.monotonic() - t0) * 1000),
                           **(failure or {})}
            steps.append(step_record)
            await _broadcast("step", step_record)
            if failure:
                errors.append({"step": i+1, "action": action, "error": failure["error"]})
            continue

        try:
            # 引入单步执行的指令超时熔断(P0，防止底层抛不出错误无限死锁)，默认 30000ms
            # watch_for_change / smart_wait 等内部有自己的等待逻辑，步骤超时须 > 命令 timeout + 缓冲
            WAIT_ACTIONS = {"watch_for_change", "smart_wait", "wait_for", "wait_for_stable"}
            cmd_timeout_ms = cmd.get("timeout", 0)
            if action in WAIT_ACTIONS and cmd_timeout_ms > 0:
                timeout_ms = cmd_timeout_ms + 8000  # 命令 timeout + 8s 安全缓冲
            else:
                timeout_ms = cmd.get("timeout", 60000 if action == "wait_for" else 30000)
            refused = gate.refusal(cmd)       # 收养没成功之后：不执行，也不碰任何页
            result = refused or await asyncio.wait_for(proxy._dispatch(cmd), timeout=timeout_ms / 1000.0)
            dur = int((time.monotonic() - t0) * 1000)
            # 命令可能切换了操作目标页（new_tab/switch_tab/adopt_tab/load_profile…）：
            # 同步回会话，让该会话的下一个批从离开的地方继续
            if sess is not None:
                current = proxy._tab()
                if current:
                    sess.active_tab = current
                sess.touch()

            # 支持业务层面的 False（如断言失败，或者常规 action 的 success: False）
            is_ok = True
            if isinstance(result, dict):
                is_ok = result.get("success", result.get("ok", True))
                if action == "screenshot" and result.get("path"):
                    screenshots.append(result["path"])
            gate.note(cmd, is_ok)

            if is_ok:
                step_record = {"step": i+1, "action": action, "comment": comment, "ok": True, "data": result, "duration_ms": dur, "session_id": session_id}
                # navigate 后自动附加页面摘要，让 AI 就地知道当前在哪里
                if action == "navigate" and proxy and proxy._page:
                    try:
                        summary_data = await proxy.get_page_summary()
                        step_record["data"]["page_summary"] = summary_data
                    except Exception:
                        pass
                    # 站点经验提示：目标域名已有积累的经验 → 指引先读取先验
                    try:
                        hit = site_patterns.match_site(result.get("url") or "")
                        if hit.get("matched"):
                            step_record["data"]["site_experience"] = {
                                "domain": hit["domain"],
                                "match_type": hit.get("match_type"),
                                "updated": hit.get("updated"),
                                "ai_hint": "该站点已有经验记录，建议先执行 read_site 获取先验（平台特征/有效模式/已知陷阱）",
                            }
                    except Exception:
                        pass
                # V6: Token 预算控制 — 截断超大响应以保护 AI 上下文窗口
                budget = cmd.get("max_response_chars", 0)
                if budget > 0:
                    step_record = _apply_token_budget(step_record, budget)
                steps.append(step_record)
                await _broadcast("step", step_record)
            else:
                err_msg = result.get("error", "操作返回了失败状态但未提供详细信息")
                hint = await _build_error_hint(proxy, action, err_msg, cmd.get("selector"))
                # 命令自己给出的细节（候选清单、可用项、ai_hint）留在步骤里：只留一句 error，
                # 「列了候选让调用方指认」就送不到调用方手上
                details = _failure_details(result)
                if details.get("ai_hint"):
                    hint["suggestion"] = details["ai_hint"]
                _log(f"  ✗ {err_msg}")
                errors.append({"step": i+1, "action": action, "error": err_msg})
                step_record = {"step": i+1, "action": action, "comment": comment, "ok": False,
                               "error": err_msg, "hint": hint, "duration_ms": dur, **({"data": details} if details else {})}
                steps.append(step_record)
                await _broadcast("step", step_record)
                if cmd.get("stop_on_error", False):
                    break
        except (asyncio.TimeoutError, Exception) as e:
            err_msg = str(e) if not isinstance(e, asyncio.TimeoutError) else f"操作超时 (>{cmd.get('timeout', 30000)}ms)"
            healed = False
            if action in ("click", "type", "fill", "hover") and "selector" in cmd and ("Timeout" in err_msg or "超时" in err_msg):
                import re
                old_sel = cmd["selector"]
                txt_match = re.search(r'text=([\'"]?)(.+?)\1', old_sel) or re.search(r'has-text=([\'"]?)(.+?)\1', old_sel)
                if txt_match:
                    fuzzy = txt_match.group(2)
                    _log(f"  ✗ {err_msg} - 尝试 AI 自愈: 降级搜索文本 '{fuzzy}'")
                    try:
                        loc = proxy._page.get_by_text(fuzzy)
                        if await loc.count() > 0:
                            cmd["selector"] = f"text={fuzzy}"
                            _log(f"  ✓ 【AI 自愈】已将其纠正为 text={fuzzy} 并重试")
                            result = await asyncio.wait_for(proxy._dispatch(cmd), timeout=timeout_ms / 1000.0)
                            dur = int((time.monotonic() - t0) * 1000)
                            is_ok = result.get("success", result.get("ok", True)) if isinstance(result, dict) else True
                            if is_ok:
                                step_record = {"step": i+1, "action": action, "comment": "[AI自愈] " + str(comment), "ok": True, "data": result, "duration_ms": dur, "healed_selector": cmd["selector"]}
                                steps.append(step_record)
                                await _broadcast("step", step_record)
                                healed = True
                    except Exception:
                        pass

            if not healed:
                dur = int((time.monotonic() - t0) * 1000)
                gate.note(cmd, False)
                _log(f"  ✗ {err_msg}")
                hint = await _build_error_hint(proxy, action, err_msg, cmd.get("selector"))
                errors.append({"step": i+1, "action": action, "error": err_msg})
                step_record = {"step": i+1, "action": action, "comment": comment, "ok": False, "error": err_msg, "hint": hint, "duration_ms": dur}
                steps.append(step_record)
                await _broadcast("step", step_record)

                # ── if_error_then 条件降级跳转 (V5) ──────────────────────────
                fallback_cmds = cmd.get("if_error_then")
                if fallback_cmds and isinstance(fallback_cmds, list):
                    _log(f"  ↩️ 触发 if_error_then，执行 {len(fallback_cmds)} 条备用指令")
                    errors.pop()  # 已走降级，从 errors 里移除原失败记录避免重复计
                    gate.enter_fallback()
                    fb_ok_all = True
                    for j, fb_cmd in enumerate(fallback_cmds):
                        fb_action = fb_cmd.get("action", "")
                        fb_comment = "[降级] " + fb_cmd.get("comment", fb_action)
                        try:
                            # 降级命令要用页而本批还没开过页：在这里开（它自带去向，不自动导航）
                            await gate.before(fb_cmd, navigate_blank=False)
                            fb_result = await asyncio.wait_for(proxy._dispatch(fb_cmd), timeout=30)
                            fb_ok = fb_result.get("ok", fb_result.get("success", True)) if isinstance(fb_result, dict) else True
                            fb_rec = {"step": f"{i+1}fb{j+1}", "action": fb_action, "comment": fb_comment, "ok": fb_ok, "data": fb_result, "duration_ms": 0}
                            steps.append(fb_rec)
                            await _broadcast("step", fb_rec)
                            if not fb_ok:
                                fb_ok_all = False
                        except Exception as fb_e:
                            fb_err = str(fb_e).split("\n")[0]
                            fb_rec = {"step": f"{i+1}fb{j+1}", "action": fb_action, "comment": fb_comment, "ok": False, "error": fb_err, "duration_ms": 0}
                            steps.append(fb_rec)
                            await _broadcast("step", fb_rec)
                            fb_ok_all = False
                    if not fb_ok_all:
                        errors.append({"step": i+1, "action": action, "error": f"原步骤失败且 if_error_then 降级未完全成功: {err_msg}"})

                elif cmd.get("stop_on_error", False):
                    break


    video_path = ""
    if proxy and proxy.record_video_dir and proxy._page and proxy._page.video:
        try:
            video_path = await asyncio.wait_for(proxy._page.video.path(), timeout=0.01)
        except Exception:
            pass

    ok_count = sum(1 for s in steps if s["ok"])
    summary = f"执行了 {len(steps)} 步，{ok_count} 步成功" + (f"，{len(errors)} 步失败。" if errors else "。")
    report_path = ""
    if generate_report:
        report_path = write_run_report(session_id, steps, screenshots, errors, summary, out_dir, video_path)
    result = {
        "ok": not errors,
        "session_id": session_id,
        "executed_at": datetime.now().isoformat(),
        "steps": steps,
        "screenshots": screenshots,
        "errors": errors,
        "summary": summary,
    }
    if generate_report:
        result["report_file"] = report_path
    if compact:
        result["steps"] = [
            {"step": s["step"], "action": s["action"], "ok": s["ok"], "duration_ms": s.get("duration_ms")}
            for s in steps
        ]
        result["screenshots"] = []
    return result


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
# 报告生成
# ─────────────────────────────────────────────────────────
MAX_REPORT_FILES = 200


def _cleanup_reports(out_dir: str, max_files: int = MAX_REPORT_FILES):
    """O4: 清理旧报告文件，保留最新的 max_files 个。"""
    try:
        files = sorted(
            [f for f in os.listdir(out_dir) if f.endswith('.md')],
            key=lambda f: os.path.getmtime(os.path.join(out_dir, f))
        )
        if len(files) > max_files:
            for f in files[:len(files) - max_files]:
                try:
                    os.remove(os.path.join(out_dir, f))
                except OSError:
                    pass
    except Exception:
        pass


def write_run_report(session_id, steps, screenshots, errors, summary, out_dir, video_path="") -> str:
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = os.path.join(out_dir, f"report_{session_id}_{ts}.md")
    lines = [
        "# 浏览器代理执行报告", "",
        f"- **会话**: `{session_id}`",
        f"- **时间**: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"- **摘要**: {summary}", "",
        "## 步骤", "",
        "| # | 操作 | 状态 | 耗时(ms) | 备注 |",
        "|---|---|---|---|---|",
    ]
    for s in steps:
        status = "✅" if s["ok"] else "❌"
        note = s.get("comment", "")
        if not s["ok"]:
            note += (" — " if note else "") + s.get("error", "")
        elif s.get("healed_selector"):
            note = f"🤖 [AI已愈] {s.get('healed_selector')} (原: {note})"
        lines.append(f"| {s['step']} | `{s['action']}` | {status} | {s.get('duration_ms','-')} | {note} |")

    if video_path and os.path.exists(video_path):
        lines += ["", "## 录屏记录", ""]
        lines.append(f'<video controls src="file://{os.path.abspath(video_path).replace(os.path.sep, "/")}" width="800"></video>')

    if screenshots:
        lines += ["", "## 截图", ""]
        import base64
        for p in screenshots:
            try:
                with open(p, "rb") as f:
                    b64 = base64.b64encode(f.read()).decode()
                lines.append(f"![截图]({p})")
                lines.append(f'<img src="data:image/png;base64,{b64}" width="800" />\n')
            except Exception:
                lines.append(f"- `{p}`")
    if errors:
        lines += ["", "## 错误", ""]
        lines += [f"- **步骤 {e['step']}** `{e['action']}`: {e['error']}" for e in errors]
    os.makedirs(out_dir, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    _log(f"报告: {path}")
    _cleanup_reports(out_dir)
    return path


def write_check_report(session_id, check_type, screenshots, data, out_dir) -> str:
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = os.path.join(out_dir, f"check_{check_type}_{session_id}_{ts}.md")
    lines = [f"# 检验报告 [{check_type}]", "", f"- **会话**: `{session_id}`",
             f"- **时间**: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}", ""]
    if screenshots:
        lines += ["## 截图", ""] + [f"- `{p}`" for p in screenshots] + [""]
    if "dom" in data:
        lines += ["## DOM", "", "| 元素 | 数量 |", "|---|---|"]
        lines += [f"| {i['label']} | {i['count']} |" for i in data["dom"].get("dom_report", [])]
        lines.append("")
    if "perf" in data:
        lines += ["## 性能", "", "| 指标 | 值 |", "|---|---|"]
        for k, v in data["perf"].get("perf_report", {}).items():
            unit = "ms" if "loaded" in k.lower() or "complete" in k.lower() else ""
            lines.append(f"| {k} | {v}{unit} |")
        lines.append("")
    if "a11y" in data:
        cnt = data["a11y"].get("a11y_report", {}).get("issueCount", 0)
        lines += ["## 可访问性", "", f"发现 **{cnt}** 个问题。", ""]
    if "interact" in data:
        ir = data["interact"]
        lines += ["## 交互", "", f"通过 **{ir.get('passed',0)}/{ir.get('total',0)}**。", ""]
    os.makedirs(out_dir, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    _log(f"检验报告: {path}")
    _cleanup_reports(out_dir)
    return path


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
