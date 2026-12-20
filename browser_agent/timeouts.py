#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""超时 — 每一步的时限怎么定，以及 Playwright 的超时报错怎么读。

纯函数与常量，不依赖项目内其他模块：分发器读报错（playwright_error）、执行器定步骤时限与
失败提示（step_timeout_ms / clue_in）、批级宏指令定子命令的时限（sub_step_timeout_s）、
navigate 与交互命令转交 timeout（playwright_timeout_kw / timeout_problem）。
"""
from __future__ import annotations

import math
import re
from typing import NamedTuple, Optional

# ── 哪些命令自己有超时 ─────────────────────────────────────────────
# 把命令的 timeout 原样转给 Playwright 调用的命令——navigate 与交互命令：到点由 Playwright
# 自己报超时，失败报文里带原因。navigate 带上它，慢页面的导航就能按命令放宽，不必改服务的
# 配置。守卫测试对着分发器核对：名单里的命令确实把 timeout 转给了 Playwright。
PLAYWRIGHT_TIMEOUT_ACTIONS = frozenset({
    "navigate", "click", "click_text", "click_nth", "type", "fill", "clear", "select", "check",
    "uncheck", "hover",
})
# timeout 用在命令内部等待上的等待类命令
WAIT_ACTIONS = frozenset({"watch_for_change", "smart_wait", "wait_for", "wait_for_stable",
                          "wait_for_text"})

# ── 每一步的时限 ───────────────────────────────────────────────────
# 步骤时限是兜住「底层抛不出错误」的熔断，必须比命令自己的超时长：两个计时器同时到期时
# 先到的是步骤超时，命令到点自己报的失败（带原因）就被取消了，调用方只剩一句「操作超时」
PLAYWRIGHT_DEFAULT_TIMEOUT_MS = 30000     # Playwright 的动作 / 导航超时缺省值
WAIT_FOR_STEP_TIMEOUT_MS = 60000          # wait_for 不带 timeout 时的基准
STEP_BUFFER_MS = 8000                     # 步骤时限 = 命令自己的超时 + 这段缓冲
BAD_TIMEOUT = "timeout 需为正数（毫秒）"


def timeout_problem(value) -> Optional[str]:
    """命令的 timeout 写得不对时的一句原因；合格或没给（null）返回 None。主循环、降级链、
    宏指令的子命令在算时限时问它，navigate 与交互命令转交 Playwright 之前也问它——写坏了的
    命令不执行。"""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return BAD_TIMEOUT
    positive = value > 0 and (isinstance(value, int) or math.isfinite(value))
    return None if positive else BAD_TIMEOUT


def playwright_timeout_kw(timeout) -> dict:
    """命令的 timeout 转成 Playwright 调用的关键字参数（navigate 与交互命令共用）：没给就不传
    ——沿用 Playwright 的缺省超时；给了就原样转过去，到点由它报超时。写坏了（见
    timeout_problem）抛 ValueError，由分发器包成一句失败原因。"""
    if timeout is None:
        return {}
    problem = timeout_problem(timeout)
    if problem:
        raise ValueError(problem)
    return {"timeout": timeout}


def own_timeout_ms(cmd: dict) -> Optional[float]:
    """命令自己给的 timeout（毫秒）；没给返回 None。写坏了的抛 ValueError，带一句原因。
    整值的浮点（5000.0）当成整数，报文里不出现「13000.0ms」。"""
    value = cmd.get("timeout")
    problem = timeout_problem(value)
    if problem:
        raise ValueError(problem)
    return int(value) if isinstance(value, float) and value.is_integer() else value


def of_proxy(proxy) -> float:
    """这台浏览器给 Playwright 设的缺省超时（配置项 timeout；0 = 不限时）。"""
    return getattr(proxy, "default_timeout", None) or 0


def default_limit_ms(action: str, playwright_default_ms: float) -> float:
    """命令没有自己的 timeout 时的步骤时限：比 Playwright 缺省的超时长一段缓冲。那个缺省值
    取配置项 timeout；收养的页没有设过它、配置成 0（不限时）时按 Playwright 内置的 30 秒算
    ——熔断总得有个上限。wait_for 的基准不低于 60 秒。"""
    base = max(PLAYWRIGHT_DEFAULT_TIMEOUT_MS, playwright_default_ms)
    if action == "wait_for":
        base = max(base, WAIT_FOR_STEP_TIMEOUT_MS)
    return base + STEP_BUFFER_MS


def step_timeout_ms(cmd: dict, action: str, playwright_default_ms: float = 0) -> float:
    """这一步的时限（毫秒）。命令自己有超时——把 timeout 转给 Playwright 的命令（navigate
    与交互命令）、内部有等待的等待类命令——时，步骤时限是那个超时加缓冲，不带 timeout 时
    是缺省时限；其余命令显式给的 timeout 就是步骤时限。失败原因带在命令自己报的失败里，
    见 playwright_error。timeout 写坏了抛 ValueError（见 timeout_problem）。"""
    own = own_timeout_ms(cmd)
    if action in WAIT_ACTIONS or action in PLAYWRIGHT_TIMEOUT_ACTIONS:
        return (own + STEP_BUFFER_MS) if own is not None else default_limit_ms(action, playwright_default_ms)
    return own if own is not None else default_limit_ms(action, playwright_default_ms)


def sub_step_timeout_s(cmd: dict, action: str, floor_s: float, playwright_default_ms: float = 0) -> float:
    """降级链与宏指令的子命令的时限（秒）：不低于 floor_s，这条命令在主循环里的时限更长时
    跟着放长——同一条规则，命令到点自己报的失败才轮得到。"""
    return max(floor_s, step_timeout_ms(cmd, action, playwright_default_ms) / 1000)


# ── Playwright 的报错怎么读 ────────────────────────────────────────


class PlaywrightClue(NamedTuple):
    """Playwright 报错的 Call log 里的一条线索：一行以 marker 开头（at_end 时：以它结尾）
    就是它——锚定行首 / 行尾，选择器与元素预览里的同形文字撞不上。cause / suggestion 是给
    调用方的原因与对策，线索本身说不清根因时留空。"""
    marker: str
    cause: str = ""
    suggestion: str = ""
    at_end: bool = False
    # True：这条只说明在等什么，超时类报错才值得附上——别的报错首行已经说清
    explains_wait_only: bool = False


# 点击已经发出、卡在等它触发的跳转：两种写法（还没开始 / 已经开始没完成）共用同一段原因与对策
_STUCK_IN_NAVIGATION = ("操作已经发出，卡在等它触发的页面跳转完成",
                        "跳转的目标迟迟加载不完：链接可以直接 navigate（用 wait_until 只等到 domcontentloaded）；"
                        "按钮触发的跳转改用 eval_js 点击，再自己等待")

# 越靠前越接近根因（同一类取最后一次）。marker 取自 Playwright 报错 Call log 的原文
PLAYWRIGHT_CLUES = (
    PlaywrightClue("intercepts pointer events",
                   "目标元素被另一个元素挡住（error 里是挡住它的元素）",
                   "先关掉遮罩 / 弹窗或等它消失再重试；确认要点的是被挡住的元素时，用 eval_js 直接触发它的 click",
                   at_end=True),
    PlaywrightClue("element is not visible", "元素在页面上，但不可见",
                   "确认它是否需要先展开、切换标签页或滚动；is_visible / get_page_summary 可确认状态"),
    PlaywrightClue("element is not enabled", "元素在页面上，但处于禁用状态",
                   "等它变为可用（依赖的表单项没填、数据还在加载）后再操作；is_enabled 可确认"),
    PlaywrightClue("element is outside of the viewport", "元素在视口之外，滚动不到可操作的位置",
                   "用 scroll / scroll_to_element 把它滚进来后再试；固定定位在屏幕外的元素滚不进来，用 eval_js 直接触发"),
    PlaywrightClue("element was detached from the DOM", "操作途中元素从页面上被移除（页面在重新渲染）",
                   "等页面稳定（wait_for_stable）后重新定位再操作"),
    PlaywrightClue("element is not stable", "元素的位置还在变（动画、反复渲染）",
                   "等动画结束、页面稳定（wait_for_stable）后再操作"),
    PlaywrightClue("did not find some options", "下拉框里没有要选的选项",
                   "用 eval_js 读出实际的选项（value 与文字）后再选"),
    PlaywrightClue("option being selected is not enabled", "下拉框里要选的选项是禁用的",
                   "用 eval_js 读出哪些选项可选（value 与文字）后再选"),
    PlaywrightClue("element is inert", "元素所在的区域被标成了 inert，不响应任何交互",
                   "它或它的上层容器带 inert 属性：多半是弹窗打开期间页面被锁住，先关掉弹窗再操作"),
    PlaywrightClue("element is inside a hidden frame", "元素在一个隐藏的 iframe 里",
                   "先让这个 iframe 显示出来（展开它所在的区域），或用 switch_frame 进去操作"),
    PlaywrightClue("waiting for scheduled navigations to finish", *_STUCK_IN_NAVIGATION,
                   explains_wait_only=True),
    PlaywrightClue("waiting for navigation ", *_STUCK_IN_NAVIGATION, explains_wait_only=True),
    PlaywrightClue("waiting for ", explains_wait_only=True),       # 还在等什么出现
    PlaywrightClue("locator resolved to "),      # 选择器选中了哪个（几个）元素：首行说是什么错，这里补选中了什么
    PlaywrightClue("navigating to ", "目标页面在时限内没等到 wait_until 指定的加载阶段",
                   "超时后页面里那次导航还在继续：先 wait_for 等页面上的内容——重新导航要么被中止"
                   "（文档还没回来时 3 秒内重试，net::ERR_ABORTED），要么从头加载。长轮询、请求一个"
                   "接一个的页面等不到 networkidle：wait_until 写 domcontentloaded；页面本身加载得慢"
                   "就给 navigate 带上更长的 timeout",
                   explains_wait_only=True),
)

_ERROR_LIMIT = 240                        # 失败原因的最大长度
# 终端转义序列与控制字符：报文会进终端、日志与报告，而线索里有取自页面的元素预览。带终止符
# （BEL 或 ESC \）的 OSC 整段去掉；没有终止符的只剩去掉起始符之后的普通文字，已经不起转义作用
_TERMINAL_ESCAPES = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"                 # CSI：颜色、移动光标、清屏
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"      # OSC：超链接、写剪贴板、改标题
    r"|\x1b[ -/]*[0-~]"                        # 其余 ESC 序列（选字符集之类）
    r"|[\x00-\x08\x0b-\x1f\x7f]")              # 其余控制字符（保留制表与换行）


def _clip(text: str, limit: int) -> str:
    """一句话放不下时省略中段：开头是哪条报错、哪个元素，结尾是原因，两头都要留。"""
    if len(text) <= limit:
        return text
    head = (limit - 1) * 2 // 3
    return f"{text[:head]}…{text[-(limit - 1 - head):]}"


def _is_clue(clue: PlaywrightClue, line: str) -> bool:
    return line.endswith(clue.marker) if clue.at_end else line.startswith(clue.marker)


def _pick_clue(log: list, timed_out: bool) -> str:
    """Call log 里最接近根因的一行；超时报错一条线索都对不上时取最后一行（在等什么）。
    动作已经做完（… action done）时只看它之后的行——之前的「被挡住」「不可见」是重试途中的
    旧状态，真正卡住的是后面那一步。"""
    done = [i for i, line in enumerate(log) if line.endswith(" action done")]
    log = log[done[-1] + 1:] if done else log
    for clue in PLAYWRIGHT_CLUES:
        if clue.explains_wait_only and not timed_out:
            continue
        hits = [line for line in log if _is_clue(clue, line)]
        if hits:
            return hits[-1]
    return log[-1] if log and timed_out else ""


def playwright_error(exc: BaseException, limit: int = _ERROR_LIMIT) -> str:
    """命令异常的一句话原因：取首行；Playwright 带 Call log 的报错再附最关键的一条线索
    （见 PLAYWRIGHT_CLUES，写在「 — 」之后）。先去掉终端转义序列与控制字符。"""
    lines = [line.strip() for line in _TERMINAL_ESCAPES.sub("", str(exc)).splitlines() if line.strip()]
    if not lines:
        return type(exc).__name__
    head = lines[0]
    if "Call log:" not in lines:
        return head[:limit]
    log = [line.lstrip("- ").strip() for line in lines[lines.index("Call log:") + 1:]]
    clue = _pick_clue(log, "Timeout" in head)
    if not clue or clue in head:
        return head[:limit]
    return _clip(f"{head} — {clue}", limit)


def clue_in(message: str) -> Optional[PlaywrightClue]:
    """报文里 playwright_error 挑进去的那条线索（「 — 」之后的那一行）；带原因的才返回。"""
    line = message.rpartition(" — ")[2]
    for clue in PLAYWRIGHT_CLUES:
        if clue.cause and _is_clue(clue, line):
            return clue
    return None
