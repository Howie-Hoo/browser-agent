"""超时规则 — 每一步的时限怎么定（step_timeout_ms / sub_step_timeout_s），以及 Playwright 的
报错怎么读（playwright_error / clue_in；目标没打开时读错误码 net_failure）。都是纯函数；经分发器
与执行器的用例在 test_proxy_dispatch_diagnostics.py 与 test_step_failures.py。
运行：pytest tests/test_timeouts.py -q
"""
from __future__ import annotations

import pytest

from browser_agent import timeouts
from browser_agent.timeouts import (BAD_TIMEOUT, PLAYWRIGHT_TIMEOUT_ACTIONS, WAIT_ACTIONS, clue_in,
                                    net_failure, net_suggestion, playwright_error, playwright_timeout_kw,
                                    step_timeout_ms, sub_step_timeout_s, timeout_problem)

BUFFER = timeouts.STEP_BUFFER_MS
DEFAULT = timeouts.PLAYWRIGHT_DEFAULT_TIMEOUT_MS
OWNS_A_TIMEOUT = sorted(PLAYWRIGHT_TIMEOUT_ACTIONS | WAIT_ACTIONS)
EVERY_COMMAND = OWNS_A_TIMEOUT + ["get_text", "eval_js", "screenshot", "list_sites", "zzz"]


# ── 每一步的时限 ────────────────────────────────────────────────────

def test_the_numbers_are_the_documented_ones():
    """文档写的是：步骤时限 = 命令自己的超时加 8 秒；Playwright 的缺省超时是 30 秒。"""
    assert BUFFER == 8000 and DEFAULT == 30000


def test_commands_with_their_own_timeout_get_it_plus_the_buffer():
    """步骤时限是兜住「底层抛不出错误」的熔断，必须比命令自己的超时长：把 timeout 转给
    Playwright 的命令（navigate 与交互命令）、内部有等待的等待类命令，步骤时限 = timeout +
    缓冲。"""
    for action in OWNS_A_TIMEOUT:
        assert step_timeout_ms({"action": action, "timeout": 5000}, action) == 5000 + BUFFER, action
        assert step_timeout_ms({"action": action, "timeout": 1}, action) == 1 + BUFFER, action


def test_without_a_timeout_the_limit_outlasts_playwrights_default():
    """不带 timeout 的任何命令：Playwright 缺省的 30 秒先到点、由它报失败（带原因），步骤时限
    只做兜底——比 30 秒长；wait_for 的基准是 60 秒。"""
    for action in EVERY_COMMAND:
        expected = 60000 + BUFFER if action == "wait_for" else DEFAULT + BUFFER
        assert step_timeout_ms({"action": action}, action) == expected, action
    assert step_timeout_ms({"action": "click", "timeout": None}, "click") == DEFAULT + BUFFER   # null 算没给


def test_a_configured_playwright_timeout_moves_the_default_limit():
    """配置项 timeout 就是 Playwright 的缺省超时（慢站点会调大）：缺省时限跟着它走，否则先到
    的又是步骤超时。收养的页没有设过它、配置成 0（不限时）时按 30 秒算——熔断总得有个上限。"""
    assert step_timeout_ms({"action": "click"}, "click", 60000) == 60000 + BUFFER
    assert step_timeout_ms({"action": "navigate"}, "navigate", 120000) == 120000 + BUFFER
    assert step_timeout_ms({"action": "click"}, "click", 5000) == DEFAULT + BUFFER
    assert step_timeout_ms({"action": "click"}, "click", 0) == DEFAULT + BUFFER
    assert step_timeout_ms({"action": "wait_for"}, "wait_for", 45000) == 60000 + BUFFER
    assert step_timeout_ms({"action": "wait_for"}, "wait_for", 90000) == 90000 + BUFFER


def test_on_other_commands_the_timeout_is_the_step_limit_itself():
    """不把 timeout 转出去的命令：显式给的 timeout 就是步骤时限。"""
    assert step_timeout_ms({"action": "get_text", "timeout": 5000}, "get_text") == 5000
    assert step_timeout_ms({"action": "eval_js", "timeout": 2500.5}, "eval_js") == 2500.5


def test_fill_form_times_each_field_separately():
    """fill_form 的 timeout 是每个字段的上限（逐个转给 Playwright）：步骤时限按字段数累加，
    每个字段才都轮得到 Playwright 自己报原因；降级链与宏指令的子命令同一条规则。"""
    form = {"action": "fill_form", "timeout": 10000, "fields": {"#a": "1", "#b": "2", "#c": "3"}}
    assert step_timeout_ms(form, "fill_form") == 3 * 10000 + BUFFER
    assert sub_step_timeout_s(form, "fill_form", 30.0) == (3 * 10000 + BUFFER) / 1000 and \
        sub_step_timeout_s({**form, "timeout": 5000}, "fill_form", 30.0) == 30.0      # 不低于下限
    assert step_timeout_ms({**form, "fields": {"#a": "1"}}, "fill_form") == 10000 + BUFFER
    assert step_timeout_ms({**form, "fields": "不是字典"}, "fill_form") == 10000 + BUFFER   # 命令自己会报它
    assert step_timeout_ms({"action": "fill_form", "fields": {"#a": "1"}}, "fill_form") == DEFAULT + BUFFER


@pytest.mark.parametrize("timeout", [0, -5, "5000", True, [5000], {"ms": 5}, float("nan")])
def test_a_malformed_timeout_is_refused_for_every_command(timeout):
    """timeout 写坏了（不是正数）：哪条命令都一样，抛出来给调用方报一句原因——不悄悄当成
    没给，也不拿它去算术。降级链与宏指令的子命令走同一处，不会再把整批拖成崩溃报告。"""
    for action in ["click", "smart_wait", "get_text", "navigate"]:
        with pytest.raises(ValueError, match="timeout 需为正数"):
            step_timeout_ms({"action": action, "timeout": timeout}, action)
        with pytest.raises(ValueError, match="timeout 需为正数"):
            sub_step_timeout_s({"action": action, "timeout": timeout}, action, 30.0)


def test_what_counts_as_a_timeout():
    assert timeout_problem(None) is None                    # 没给
    assert timeout_problem(5000) is None and timeout_problem(5000.0) is None
    assert timeout_problem(True) == BAD_TIMEOUT             # JSON 的 true 不是 1
    assert timeout_problem(float("inf")) == BAD_TIMEOUT     # 1e999：不能让步骤时限失去上限
    # 整值的浮点当成整数：报文里不出现「13000.0ms」；带小数的原样用
    limit = step_timeout_ms({"action": "click", "timeout": 5000.0}, "click")
    assert limit == 13000 and isinstance(limit, int)
    assert step_timeout_ms({"action": "get_text", "timeout": 2500.5}, "get_text") == 2500.5


def test_the_timeout_reaches_playwright_only_when_given():
    """navigate 与交互命令转给 Playwright 的那一下：没给就不传——沿用 Playwright 的缺省超时
    （配置项 timeout）；给了原样转过去，带小数的、大得离谱的整数也还是数。"""
    assert playwright_timeout_kw(None) == {}
    assert playwright_timeout_kw(5000) == {"timeout": 5000}
    assert playwright_timeout_kw(2500.5) == {"timeout": 2500.5}
    assert playwright_timeout_kw(10 ** 400) == {"timeout": 10 ** 400}


@pytest.mark.parametrize("timeout", [0, -5, "5000", True, [5000], {"ms": 5}, float("nan"), float("inf")])
def test_a_malformed_timeout_never_reaches_playwright(timeout):
    """写坏了的 timeout 不落到 Playwright 上：抛出来，由分发器包成一句原因。"""
    with pytest.raises(ValueError, match="timeout 需为正数"):
        playwright_timeout_kw(timeout)


def test_sub_step_limits_keep_their_floor_and_follow_longer_timeouts():
    """降级链与宏指令的子命令：时限不低于给的下限；这条命令在主循环里的时限更长时跟着放长。"""
    assert sub_step_timeout_s({"action": "get_text", "timeout": 5000}, "get_text", 30.0) == 30.0
    assert sub_step_timeout_s({"action": "wait_ms", "ms": 1}, "wait_ms", 30.0) == (DEFAULT + BUFFER) / 1000
    assert sub_step_timeout_s({"action": "click"}, "click", 30.0) == (DEFAULT + BUFFER) / 1000
    assert sub_step_timeout_s({"action": "click", "timeout": 5000}, "click", 30.0) == 30.0
    assert sub_step_timeout_s({"action": "click", "timeout": 60000}, "click", 30.0) == 68.0
    assert sub_step_timeout_s({"action": "wait_for"}, "wait_for", 30.0) == 68.0
    assert sub_step_timeout_s({"action": "extract"}, "extract", 15.0) == (DEFAULT + BUFFER) / 1000
    assert sub_step_timeout_s({"action": "extract", "timeout": 5000}, "extract", 15.0) == 15.0
    assert sub_step_timeout_s({"action": "click"}, "click", 30.0, 60000) == 68.0


# ── Playwright 的报错怎么读 ────────────────────────────────────────

# 真实 Playwright 报错的原文（Call log 只留与断言有关的部分）
_OVERLAY_CLICK = (
    "Page.click: Timeout 1000ms exceeded.\n"
    "Call log:\n"
    "  - waiting for locator(\"#under\")\n"
    "    - locator resolved to <button id=\"under\">under</button>\n"
    "  - attempting click action\n"
    "    2 × waiting for element to be visible, enabled and stable\n"
    "      - element is visible, enabled and stable\n"
    "      - <div id=\"mask\"></div> intercepts pointer events\n"
    "    - retrying click action\n"
)


@pytest.mark.parametrize("message, clue", [
    (_OVERLAY_CLICK, "<div id=\"mask\"></div> intercepts pointer events"),   # 被谁挡住
    ("Page.click: Timeout 800ms exceeded.\nCall log:\n  - waiting for locator(\"#hidden\")\n"
     "    - locator resolved to <button id=\"hidden\">hidden</button>\n"
     "  - attempting click action\n    - waiting for element to be visible, enabled and stable\n"
     "      - element is not visible\n",
     "element is not visible"),                                              # 比「选中了哪个元素」更接近根因
    ("Page.click: Timeout 800ms exceeded.\nCall log:\n  - waiting for locator(\"#b\")\n"
     "    - locator resolved to <button disabled id=\"b\">b</button>\n"
     "  - attempting click action\n    - waiting for element to be visible, enabled and stable\n"
     "      - element is not enabled\n",
     "element is not enabled"),
    ("Page.click: Timeout 700ms exceeded.\nCall log:\n  - waiting for locator(\"#b1\")\n"
     "  - attempting click action\n      - scrolling into view if needed\n      - done scrolling\n"
     "      - element is outside of the viewport\n    - retrying click action\n    - waiting 20ms\n",
     "element is outside of the viewport"),
    ("Page.click: Timeout 1500ms exceeded.\nCall log:\n  - waiting for locator(\"#gone\")\n"
     "  - attempting click action\n    - waiting for element to be visible, enabled and stable\n"
     "    - element was detached from the DOM, retrying\n",
     "element was detached from the DOM, retrying"),
    ("Page.fill: Timeout 800ms exceeded.\nCall log:\n  - waiting for locator(\"#nope\")\n",
     "waiting for locator(\"#nope\")"),                                        # 元素压根没出现
    ("Page.select_option: Timeout 800ms exceeded.\nCall log:\n"
     "  - waiting for locator(\"#sel\")\n    - locator resolved to <select id=\"sel\">…</select>\n"
     "  - attempting select option action\n    - waiting for element to be visible and enabled\n"
     "      - did not find some options\n",
     "did not find some options"),
    ("Page.check: Error: Not a checkbox or radio button\nCall log:\n"
     "  - waiting for locator(\"#x\")\n    - locator resolved to <button id=\"x\">x</button>\n",
     "locator resolved to <button id=\"x\">x</button>"),                      # 选择器选中了什么
    ("Page.click: Timeout 700ms exceeded.\nCall log:\n  - waiting for locator(\"#inert\")\n"
     "    - locator resolved to <button id=\"inert\">inert</button>\n"
     "  - attempting click action\n    - waiting for element to be visible, enabled and stable\n"
     "      - element is inert\n    - retrying click action\n",
     "element is inert"),                                                    # 区域被标成 inert
    ("Page.select_option: Timeout 700ms exceeded.\nCall log:\n  - waiting for locator(\"#sel\")\n"
     "  - attempting select option action\n    - waiting for element to be visible and enabled\n"
     "      - option being selected is not enabled\n",
     "option being selected is not enabled"),
    ("Locator.click: Timeout 700ms exceeded.\nCall log:\n"
     "  - waiting for locator(\"#frame\").content_frame.locator(\"#in-frame\")\n"
     "    8 × locator resolved to <button id=\"in-frame\">in frame</button>\n"
     "      - element is inside a hidden frame, retrying\n",
     "element is inside a hidden frame, retrying"),
    ("Page.click: Timeout 1200ms exceeded.\nCall log:\n  - waiting for locator(\"#nav\")\n"
     "    - locator resolved to <a id=\"nav\" href=\"http://x/hang\">go</a>\n  - attempting click action\n"
     "    - performing click action\n    - click action done\n"
     "    - waiting for scheduled navigations to finish\n",
     "waiting for scheduled navigations to finish"),                          # 点都点完了，卡在跳转
    ("Page.goto: Timeout 30000ms exceeded.\nCall log:\n"
     "  - navigating to \"http://x/\", waiting until \"networkidle\"\n",
     "navigating to \"http://x/\", waiting until \"networkidle\""),            # 导航在等哪个加载阶段
])
def test_a_playwright_error_keeps_the_line_that_explains_it(message, clue):
    error = playwright_error(RuntimeError(message))
    assert error.startswith(message.splitlines()[0] + " — ") and error.endswith(clue), error


_HANGING_NAVIGATION = (
    "Page.click: Timeout 1200ms exceeded.\nCall log:\n  - waiting for locator(\"#nav\")\n"
    "    - locator resolved to <a id=\"nav\" href=\"http://x/hang\">go</a>\n  - attempting click action\n"
    "    - performing click action\n    - click action done\n"
    "    - waiting for scheduled navigations to finish\n")


def test_a_click_stuck_in_the_navigation_it_triggered_says_so():
    """点都点完了、卡在等它触发的跳转：报文与提示都说这件事，而不是停在「选中了哪个元素」
    ——「在等什么」排在「选中了哪个」前面。"""
    stuck = "操作已经发出，卡在等它触发的页面跳转完成"
    error = playwright_error(RuntimeError(_HANGING_NAVIGATION))
    assert error.endswith("— waiting for scheduled navigations to finish") and clue_in(error).cause == stuck
    started = _HANGING_NAVIGATION.replace("waiting for scheduled navigations to finish",
                                          'waiting for navigation "http://x/hang" to finish...')
    error = playwright_error(RuntimeError(started))
    assert error.endswith('waiting for navigation "http://x/hang" to finish...') and clue_in(error).cause == stuck


def test_once_the_action_is_done_earlier_setbacks_are_history():
    """点击先被遮罩挡住、后来点成了却卡在跳转上：说现在卡在哪一步，不说重试途中的「被遮挡」。"""
    log = ('\n  - <div id="mask"></div> intercepts pointer events\n    - retrying click action\n'
           '    - attempting click action\n    - click action done\n'
           '    - waiting for scheduled navigations to finish\n')
    error = playwright_error(RuntimeError("Page.click: Timeout 3000ms exceeded.\nCall log:" + log))
    assert error.endswith("— waiting for scheduled navigations to finish"), error
    assert clue_in(error).cause == "操作已经发出，卡在等它触发的页面跳转完成"
    # 没做到 action done：遮罩还在，照旧说被挡住
    error = playwright_error(RuntimeError("Page.click: Timeout 3000ms exceeded.\nCall log:" + log.replace("    - click action done\n", "")))
    assert error.endswith("<div id=\"mask\"></div> intercepts pointer events"), error


def test_an_absurdly_large_integer_timeout_is_still_just_a_number():
    assert timeout_problem(10 ** 400) is None
    assert step_timeout_ms({"action": "get_text", "timeout": 10 ** 400}, "get_text") == 10 ** 400


def test_for_a_timeout_what_was_being_waited_for_beats_what_was_matched():
    """超时报文里既有「在等什么」又有「选中了哪个」时取前者：说的是卡在哪一步。"""
    error = playwright_error(RuntimeError(
        'Page.click: Timeout 1000ms exceeded.\nCall log:\n  - waiting for locator("#a")\n'
        '    - locator resolved to <div id="a">x</div>\n  - attempting click action\n'))
    assert error.endswith('waiting for locator("#a")'), error


def test_clue_markers_are_anchored_so_page_text_cannot_impersonate_them():
    """线索认的是一行的开头（遮挡认结尾）：选择器、元素预览里出现同形的字，不会被当成线索。"""
    error = playwright_error(RuntimeError(
        'Page.click: Timeout 800ms exceeded.\nCall log:\n  - waiting for locator("#element is not visible")\n'))
    assert error.endswith('waiting for locator("#element is not visible")'), error
    assert clue_in(error) is None                        # 元素没找到，不是「不可见」
    error = playwright_error(RuntimeError(
        'Page.check: Error: Not a checkbox or radio button\nCall log:\n'
        '  - locator resolved to <span class="waiting for input">x</span>\n'))
    assert error.endswith('locator resolved to <span class="waiting for input">x</span>'), error
    assert clue_in(error) is None                        # 「选中了什么」本身不是原因


def test_an_error_whose_first_line_already_says_it_gets_no_clue():
    """不是超时的报错：首行已经说清（比如哪个地址被拒），只说明「在等什么」的线索不再赘述。"""
    head = "Page.goto: net::ERR_CONNECTION_REFUSED at http://127.0.0.1:9/"
    error = playwright_error(RuntimeError(
        head + "\nCall log:\n  - navigating to \"http://127.0.0.1:9/\", waiting until \"load\"\n"))
    assert error == head


def test_a_first_line_that_is_only_a_heading_brings_the_next_line_along():
    """首行只是个开头、以冒号结尾（Browser.new_context: Error setting storage state:）：原因在下一行，
    要带上；带 Call log 的报错与真的只有一行的报错照旧。"""
    error = playwright_error(RuntimeError("Browser.new_context: Error setting storage state:\n"
                                          "Cookie should have a url or a domain/path pair"))
    assert error == ("Browser.new_context: Error setting storage state: "
                     "Cookie should have a url or a domain/path pair")
    with_log = playwright_error(RuntimeError('Page.check: Error:\nCall log:\n  - locator resolved to <b>x</b>\n'))
    assert with_log == "Page.check: Error: — locator resolved to <b>x</b>"
    assert playwright_error(RuntimeError("只有一行，以冒号结尾:")) == "只有一行，以冒号结尾:"


def test_an_error_without_a_call_log_is_its_first_line():
    assert playwright_error(RuntimeError("net::ERR_CONNECTION_REFUSED at http://x/")) \
        == "net::ERR_CONNECTION_REFUSED at http://x/"
    assert playwright_error(RuntimeError("\n\n第一行有用的话在空行之后\n第二行")) \
        == "第一行有用的话在空行之后"
    assert playwright_error(RuntimeError("")) == "RuntimeError"


def test_a_long_clue_is_clipped_in_the_middle_so_the_reason_survives():
    """遮罩元素的预览可以很长：截断时留着结尾的原因，也留着开头的那条报错。"""
    element = "<div class='" + "c" * 400 + "'></div>"
    error = playwright_error(RuntimeError(_OVERLAY_CLICK.replace("<div id=\"mask\"></div>", element)))
    assert len(error) <= 240 and "…" in error
    assert error.startswith("Page.click: Timeout 1000ms exceeded. — <div class='ccc") \
        and error.endswith("intercepts pointer events"), error


def test_terminal_escapes_in_page_text_do_not_reach_the_error():
    """线索里有取自页面的元素预览：页面文本带终端转义序列（改颜色、选字符集、写剪贴板的 OSC、
    超链接）或别的控制字符时，报文里不留——它会进终端、日志与报告。"""
    head = "Page.click: Timeout 1000ms exceeded.\nCall log:\n"
    error = playwright_error(RuntimeError(
        head + "\x1b[2m  - <div title=\"\x1b]52;c;aGk=\x07\x1b[31m\x1b(B\">x</div>"
        " intercepts pointer events\x1b[22m\n  - \x1b]8;;http://evil.example\x07link\x1b]8;;\x07\n"))
    assert error == 'Page.click: Timeout 1000ms exceeded. — <div title="">x</div> intercepts pointer events'
    assert "\x1b" not in error and "\x07" not in error and "evil.example" not in error


def test_an_unterminated_escape_leaves_only_plain_text_behind():
    """没有终止符的 OSC：去掉起始符之后剩下的只是普通文字，已经不起转义作用；同一行后面的
    线索照常留着。"""
    error = playwright_error(RuntimeError(
        "Page.click: Timeout 1000ms exceeded.\nCall log:\n  - <div title=\"\x1b]52;c;aGk=\">x</div>"
        " intercepts pointer events\n"))
    assert error == 'Page.click: Timeout 1000ms exceeded. — <div title="52;c;aGk=">x</div> intercepts pointer events'
    assert "\x1b" not in error


def test_the_hint_names_the_same_clue_the_error_carries():
    """失败提示（cause / suggestion）与报文挑的是同一条线索：报文「 — 」之后那一行能对上原因。"""
    for clue in timeouts.PLAYWRIGHT_CLUES:
        line = {"locator resolved to ": "locator resolved to <button>x</button>",
                "waiting for ": "waiting for locator(\"#a\")",
                "navigating to ": "navigating to \"http://x/\", waiting until \"load\""}.get(clue.marker, clue.marker)
        message = f"Page.click: Timeout 1000ms exceeded. — {line}"
        if clue.cause:
            assert clue_in(message) is clue, (clue.marker, clue_in(message))
        else:
            assert clue_in(message) is None, clue.marker
    assert clue_in("操作超时 (>30000ms)") is None
    # 首行里碰巧有同形的字（大写的报错首行、参数名）、选中元素的预览里带的字，都不算
    assert clue_in("Page.click: Error: Element is not enabled") is None
    assert clue_in("timeout 需为正数（毫秒）") is None
    assert clue_in('Page.check: Error: x — locator resolved to <div title="element is not enabled">y</div>') is None


# ── 目标没打开：错误码、目标地址、原因与对策 ────────────────────────

# 报文首行采自真实 Chromium（navigate 经服务下发）
_REFUSED = "Page.goto: net::ERR_CONNECTION_REFUSED at http://127.0.0.1:9/"
_ABORTED = "Page.goto: net::ERR_ABORTED at http://127.0.0.1:18751/slow?sec=6"
_DOWNLOAD = "Page.goto: Download is starting"
_INVALID = "Page.goto: Protocol error (Page.navigate): Cannot navigate to invalid URL"


def test_a_network_failure_names_the_target_from_the_error_and_explains_the_code():
    failure = net_failure(_REFUSED)
    assert failure == ("ERR_CONNECTION_REFUSED", "http://127.0.0.1:9/",
                       "目标端口上没有服务在听：服务没启动，或端口 / 协议头写错了（https 的地址写成了 http）",
                       "确认 {url} 的服务已经启动、端口与协议头没写错")
    assert net_suggestion(failure.suggestion, failure.url) == "确认 http://127.0.0.1:9/ 的服务已经启动、端口与协议头没写错"


def test_an_aborted_navigation_and_a_download_are_not_network_outages():
    aborted = net_failure(_ABORTED)
    assert aborted.code == "ERR_ABORTED" and aborted.cause.startswith("这次导航被中止")
    assert "get_url" in aborted.suggestion and "网络连接失败" not in aborted.cause
    download = net_failure(_DOWNLOAD)
    assert download.code == "Download is starting" and download.url == ""
    assert "文件" in download.cause and "wait_for_download" in download.suggestion


@pytest.mark.parametrize("code, cause, advice", [
    ("ERR_NAME_NOT_RESOLVED", "域名解析不了：地址写错了，或当前网络下解析不到（内网域名要连 VPN）", "域名拼写"),
    ("ERR_CONNECTION_TIMED_OUT", "连不到目标：连接超时或网络不可达", "在当前网络下可达"),
    ("ERR_CONNECTION_RESET", "连接被目标端重置或提前关闭", "稍后重试"),
    ("ERR_CERT_DATE_INVALID", "证书的有效期不对", "本机的日期时间"),
    ("ERR_CERT_AUTHORITY_INVALID", "证书不受信任", "本机的信任"),
    ("ERR_CERT_COMMON_NAME_INVALID", "证书上的域名与地址对不上", "证书签给的那个域名"),
    ("ERR_SSL_PROTOCOL_ERROR", "TLS 握手失败", "协议头与端口"),
    ("ERR_TOO_MANY_REDIRECTS", "重定向循环", "clear_storage"),
    ("ERR_UNSAFE_PORT", "浏览器不允许访问这个端口", "别的端口"),
    ("ERR_UNKNOWN_URL_SCHEME", "地址的协议浏览器打不开", "file: 或 data:"),
    ("ERR_INVALID_URL", "地址格式不合法", "写法"),
    ("ERR_BLOCKED_BY_RESPONSE", "请求被拦下了", "发 HTTP 请求"),
    ("ERR_FAILED", "请求失败", "重试一次"),
])
def test_each_network_error_code_explains_its_own_cause(code, cause, advice):
    """错误码不同，原因与对策不同：各说各的，不是一律「网络连接失败或目标服务未启动」。"""
    failure = net_failure(f"Page.goto: net::{code} at https://site.example/path")
    assert failure.code == code and failure.url == "https://site.example/path"
    assert failure.cause.startswith(cause) and advice in failure.suggestion, code
    assert "网络连接失败" not in failure.cause


def test_an_error_without_a_single_reason_still_says_which_error_it_was():
    """表里没单独列的错误码：先按族（证书 / TLS / 代理）说，再不行就带上错误码说通用那一句。"""
    family = net_failure("Page.goto: net::ERR_CERT_WEAK_SIGNATURE_ALGORITHM at https://x/")
    assert family.cause == "证书校验没通过" and "https://x/" in net_suggestion(family.suggestion, family.url)
    assert net_failure("Page.goto: net::ERR_SSL_RENEGOTIATION_REQUESTED at https://x/").cause == "TLS 握手失败"
    proxy = net_failure("Page.goto: net::ERR_PROXY_CONNECTION_FAILED at http://x/")
    assert proxy.cause == "代理连不上：服务配置的 HTTP 代理不可用" and "--http-proxy" in proxy.suggestion
    unknown = net_failure("Page.goto: net::ERR_SOMETHING_NEW at http://x/")
    assert unknown.cause == "网络连接失败或目标服务未启动（浏览器报 net::ERR_SOMETHING_NEW）"
    assert net_suggestion(unknown.suggestion, unknown.url) == "检查 http://x/ 是否可访问，或是否需要 VPN / 代理"


def test_only_the_first_line_is_read_for_an_error_code():
    """Call log 里引用了一次失败的请求（第二行带 net::ERR_…）：这是超时报错，不是目标没打开。"""
    message = ('Page.click: Timeout 800ms exceeded.\nCall log:\n  - waiting for locator("#a")\n'
               '  - net::ERR_FAILED at http://x/\n')
    assert net_failure(message) is None


def test_an_error_that_names_no_target_says_target_address_instead():
    """错误码后面没带地址（不是导航类报文）：对策里说「目标地址」，不留占位符、不多出空格。"""
    failure = net_failure("Page.click: net::ERR_ABORTED; maybe frame was detached?")
    assert failure.url == "" and net_suggestion("核对 {url} 的写法", "") == "核对目标地址的写法"
    invalid = net_failure(_INVALID)
    assert invalid.code == "Cannot navigate to invalid URL" and invalid.cause == "地址格式不合法，浏览器拒绝导航"


def test_timeouts_and_other_failures_are_not_network_failures():
    assert net_failure("Page.click: Timeout 800ms exceeded. — element is not visible") is None
    assert net_failure("操作超时 (>30000ms)") is None
    assert net_failure("net::ERR_CONNECTION_REFUSED") is not None            # 只有错误码也认
    assert net_failure("Page.goto: net::ERR_TIMED_OUT at http://x/").code == "ERR_TIMED_OUT"
    assert net_failure("\x1b[31mPage.goto: net::ERR_ABORTED at http://x/\x1b[0m").url == "http://x/"


def test_every_table_entry_is_reachable_by_its_own_code():
    """表里每一组错误码都至少有一个码能在表里查到它自己那一组（写错码名的那一组永远查不到）。"""
    for codes, cause, _ in timeouts.NET_ERRORS:
        for code in codes:
            if code.startswith("ERR_"):
                assert net_failure(f"Page.goto: net::{code} at http://x/").cause == cause, code
    assert all(cause not in {entry[1] for entry in timeouts.NET_ERRORS} for _, cause, _ in timeouts.NET_ERROR_FAMILIES)
