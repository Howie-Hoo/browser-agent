#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""超时 — 每一步的时限怎么定，以及 Playwright 的超时报错怎么读。

纯函数与常量，不依赖项目内其他模块：分发器读报错（playwright_error）、执行器定步骤时限与
失败提示（step_timeout_ms / clue_in）、批级宏指令定子命令的时限（sub_step_timeout_s）、
navigate 与交互命令转交 timeout（playwright_timeout_kw / timeout_problem）；目标没打开时读
Chromium 的错误码（net_failure：net::ERR_… / Download is starting → 原因、目标地址与对策）。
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
    "navigate", "click", "click_text", "click_nth", "click_by_id", "find_and_act", "type", "fill",
    "clear", "select", "check", "uncheck", "hover",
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
    是缺省时限；其余命令显式给的 timeout 就是步骤时限。fill_form 的 timeout 逐个转给 Playwright
    （等字段出现、做动作各一段），步骤时限按字段数累加。失败原因带在命令自己报的失败里，
    见 playwright_error。timeout 写坏了抛 ValueError（见 timeout_problem）。"""
    own = own_timeout_ms(cmd)
    if action in WAIT_ACTIONS or action in PLAYWRIGHT_TIMEOUT_ACTIONS:
        return (own + STEP_BUFFER_MS) if own is not None else default_limit_ms(action, playwright_default_ms)
    if action == "fill_form" and own is not None:
        return own * _form_fields(cmd) + STEP_BUFFER_MS
    return own if own is not None else default_limit_ms(action, playwright_default_ms)


def _form_fields(cmd: dict) -> int:
    """fill_form 要填的字段数；写得不合法时按 1 算（命令自己会报它）。"""
    fields = cmd.get("fields")
    return len(fields) if isinstance(fields, dict) and fields else 1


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
    PlaywrightClue("element is not editable", "元素不可编辑（只读，或不是输入框 / 文本域 / 可编辑区域）",
                   "确认它是不是要填的那个元素；只读的输入框要等页面把它切换成可编辑"),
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
    （见 PLAYWRIGHT_CLUES，写在「 — 」之后）。首行只是个开头、以冒号结尾时（Browser.new_context:
    Error setting storage state:）把下一行接上——原因在那里。先去掉终端转义序列与控制字符。"""
    lines = [line.strip() for line in _TERMINAL_ESCAPES.sub("", str(exc)).splitlines() if line.strip()]
    if not lines:
        return type(exc).__name__
    head = lines[0]
    if "Call log:" not in lines:
        if head.endswith(":") and len(lines) > 1:
            head = f"{head} {lines[1]}"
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


# ── 网络类报错怎么读 ────────────────────────────────────────────────

class NetFailure(NamedTuple):
    """目标没打开：浏览器给的原因（net::ERR_… 的错误码，或「Download is starting」）、报文里点名的
    目标地址（没点名就是空串）、给调用方的原因与对策。"""
    code: str
    url: str
    cause: str
    suggestion: str


_NET_ERROR = re.compile(r"net::(ERR_[A-Za-z0-9_]+)(?: at (\S+))?")
_DOWNLOAD = "Download is starting"
_INVALID_URL = "Cannot navigate to invalid URL"

# 错误码 → (原因, 对策)。对策里的 {url} 换成报文点名的目标地址。标记是 Chromium 的错误码原文
# （Page.goto: net::ERR_<码> at <地址>）：连接被拒、域名解析不了、证书不受信任、TLS 握手失败、
# 重定向循环、保留端口、被中止、文件下载、地址不合法这些报文首行采自真实 Chromium，
# tests/test_e2e_diagnostics.py 在真浏览器上守着其中几条
NET_ERRORS = (
    (("ERR_ABORTED",),
     "这次导航被中止：它被另一次导航顶替了——页面自己跳走了，或上一次超时的导航还在进行时又发了"
     "同一次（文档没回来前 3 秒内重试同一地址会被浏览器中止）",
     "先 get_url 看页面停在哪：页面自己跳到了别处，要从那里继续就接着操作；还停在原来那一页就"
     "等一下再 navigate，页面慢就带上更长的 timeout"),
    ((_DOWNLOAD,),
     "目标地址返回的是文件（PDF、附件），不是页面：浏览器把它当成下载，navigate 打不开它，"
     "页面还停在原来那一页",
     "文件落到用户数据目录的 downloads/ 下：wait_for_download（文件名）取落点；只要内容也可以"
     "直接对这个地址发 HTTP 请求"),
    (("ERR_CONNECTION_REFUSED",),
     "目标端口上没有服务在听：服务没启动，或端口 / 协议头写错了（https 的地址写成了 http）",
     "确认 {url} 的服务已经启动、端口与协议头没写错"),
    (("ERR_NAME_NOT_RESOLVED", "ERR_NAME_RESOLUTION_FAILED"),
     "域名解析不了：地址写错了，或当前网络下解析不到（内网域名要连 VPN）",
     "核对 {url} 的域名拼写；内网 / VPN 环境先确认连上了再试"),
    (("ERR_CONNECTION_TIMED_OUT", "ERR_TIMED_OUT", "ERR_ADDRESS_UNREACHABLE", "ERR_NETWORK_UNREACHABLE",
      "ERR_INTERNET_DISCONNECTED", "ERR_NETWORK_CHANGED"),
     "连不到目标：连接超时或网络不可达（防火墙丢包、断网、切换网络中，或内网地址没连 VPN）",
     "确认本机网络 / VPN 正常、{url} 在当前网络下可达，再重试"),
    (("ERR_CONNECTION_RESET", "ERR_CONNECTION_CLOSED", "ERR_EMPTY_RESPONSE", "ERR_CONNECTION_ABORTED",
      "ERR_SOCKET_NOT_CONNECTED", "ERR_HTTP2_PROTOCOL_ERROR", "ERR_QUIC_PROTOCOL_ERROR"),
     "连接被目标端重置或提前关闭（服务过载或崩溃、协议不兼容，也可能是对端在拦自动化）",
     "稍后重试 {url}；一直如此就确认服务是否正常"),
    (("ERR_CERT_DATE_INVALID",),
     "证书的有效期不对：已经过期，或者还没生效（也可能是本机的时间不对）",
     "确认本机的日期时间；{url} 的证书确实过期就联系站点方"),
    (("ERR_CERT_AUTHORITY_INVALID",),
     "证书不受信任：自签的，或私有 CA 签的",
     "内网 / 自签证书的站点要先把证书加进本机的信任，或改用它的 http 入口"),
    (("ERR_CERT_COMMON_NAME_INVALID",),
     "证书上的域名与地址对不上：访问的不是证书签给的那个域名",
     "确认 {url} 用的是证书签给的那个域名"),
    (("ERR_SSL_PROTOCOL_ERROR", "ERR_SSL_VERSION_OR_CIPHER_MISMATCH"),
     "TLS 握手失败：协议或加密套件不兼容，或对方那个端口不是 https 服务",
     "确认 {url} 的协议头与端口（http 的服务写成了 https 就会这样）"),
    (("ERR_TOO_MANY_REDIRECTS",),
     "重定向循环：页面在几个地址之间来回跳，多半是登录态 / cookie 的问题",
     "检查这个站点的登录态是否还有效；清掉它的 cookie（clear_storage）后重新进入"),
    (("ERR_UNSAFE_PORT",),
     "浏览器不允许访问这个端口（保留端口，如 22、6000、6667）",
     "改用服务在别的端口上的地址"),
    (("ERR_UNKNOWN_URL_SCHEME",),
     "地址的协议浏览器打不开（ftp:// 这类）",
     "navigate 的地址按 http:// 、https:// 、file: 或 data: 写；相对路径由服务按 base_url 补全"),
    (("ERR_INVALID_URL", _INVALID_URL, "ERR_INVALID_REDIRECT"),
     "地址格式不合法，浏览器拒绝导航",
     "核对 {url} 的写法"),
    (("ERR_BLOCKED_BY_CLIENT", "ERR_BLOCKED_BY_RESPONSE"),
     "请求被拦下了：浏览器侧的拦截，或目标站的响应策略（跨源嵌入策略、下载策略等）",
     "换个入口地址，或直接对 {url} 发 HTTP 请求"),
    (("ERR_FAILED",),
     "请求失败：浏览器取消或拦下了这次请求，没有给更具体的原因",
     "重试一次；仍然如此就看 get_page_summary 的页面状态，或直接对 {url} 发 HTTP 请求"),
)
# 同一族里没单独列出的错误码
NET_ERROR_FAMILIES = (
    ("ERR_PROXY_", "代理连不上：服务配置的 HTTP 代理不可用", "检查服务的 --http-proxy 配置与代理本身"),
    ("ERR_CERT_", "证书校验没通过", "确认本机时间与 {url} 的证书（过期 / 不受信任 / 域名不符）"),
    ("ERR_SSL_", "TLS 握手失败", "确认 {url} 的协议头与端口"),
)


def net_failure(message: str) -> Optional[NetFailure]:
    """报文是不是「目标没打开」，是的话读出原因码、目标地址与给调用方的原因与对策。

    导航类报错不带 Call log，线索表对不上：原因在错误码里（Chromium 的 net::ERR_…），目标地址在
    报文首行的「at <地址>」里——不是页面当前停着的地址。目标是个文件时 Playwright 报的是
    「Download is starting」。别的报错返回 None。
    """
    head = next((line.strip() for line in _TERMINAL_ESCAPES.sub("", message).splitlines() if line.strip()), "")
    found = _NET_ERROR.search(head)
    if found:
        code = found.group(1).upper()
        url = found.group(2) or ""
    elif _DOWNLOAD in head:
        code, url = _DOWNLOAD, ""
    elif _INVALID_URL in head:
        code, url = _INVALID_URL, ""
    else:
        return None
    for codes, cause, suggestion in NET_ERRORS:
        if code in codes:
            return NetFailure(code, url, cause, suggestion)
    for prefix, cause, suggestion in NET_ERROR_FAMILIES:
        if code.startswith(prefix):
            return NetFailure(code, url, cause, suggestion)
    return NetFailure(code, url, f"网络连接失败或目标服务未启动（浏览器报 net::{code}）",
                      "检查 {url} 是否可访问，或是否需要 VPN / 代理")


def net_suggestion(suggestion: str, url: str) -> str:
    """把对策里的 {url} 换成报文点名的目标地址；报文没点名（错误码后面没带地址）就说「目标地址」。"""
    if url:
        return suggestion.format(url=url)
    return suggestion.replace("{url}", "目标地址").replace(" 目标地址 ", "目标地址")


# 浏览器 / Playwright 报错的形状：「Page.hover: Timeout 3000ms exceeded.」「Element click: Timeout 1500ms
# exceeded. —— <线索>」。fill_form、ensure_auth 这类复合命令把它接在选择器或「第几条」后面，还会套
# 起来（「登录命令第 2 条（fill_form）失败: #user: Locator.fill: Timeout …」），几个字段之间用「; 」拼
# ——所以前面的部分可以带冒号，到分号为止；check_auth / ensure_auth 用全角冒号接它（「…判不了登录态：
# Page.goto: Timeout …」）。「Error:」那一支只有本服务自己合成的报文在用（不出帧那条路的
# 「Element check: Error: …」）；Playwright 的非超时报错首行没有线索，本来就不走这张表。
# api 名都是大写开头的（Page.hover、Locator.wait_for、Element click）：命令自己写的句子里引用的文字
# （「匹配「x: y: Error z」」）撞不上
_BROWSER_ERROR = re.compile(r"(?:^|; )(?:[^;\n]*[:：] ?)?[A-Z][A-Za-z0-9_. ]*?: (?:Timeout \d+ms exceeded|Error\b)")


def reported_cause(message: str) -> Optional[str]:
    """命令自己报的失败（带着 ok 回来的）该写什么原因。命令自己写的句子，原因就是它那句话——不按关键词
    猜：描述与页面文字会原样出现在 error 里，「未找到匹配 'Timeout settings' 的元素」不是超时。报文是
    浏览器 / Playwright 的报错（命令原样透传出来的，或带着网络错误码）时回 None：那种照线索表读。"""
    if _BROWSER_ERROR.search(message) or net_failure(message):
        return None
    if message.startswith("未知命令: "):          # 分发器自己写的这句：归类比照搬整份名单有用
        return "使用了不存在的命令名称"
    return message
