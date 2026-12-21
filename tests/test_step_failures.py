"""步骤失败的收尾 — 步骤超时之后 / 命令自己报超时之后：自愈（文本选择器降级重试）、失败提示与记账。

真实执行器 + 真实 BrowserProxy，底下是假浏览器（tests/fake_browser.py）；命令打桩成
「一直挂着」（走到步骤超时）或 Playwright 式的「到点报超时」。时限规则的纯函数在
test_timeouts.py。运行：pytest tests/test_step_failures.py -q

自愈接在两条路上：步骤到点，以及命令自己报的超时（Playwright 到点抛出，被分发器包成带原因的
失败结果）。后一条要成立，步骤时限必须比转给 Playwright 的 timeout 长——这里也在测。
"""
import asyncio
import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import fake_browser  # noqa: E402
from browser_agent import batch_macros, executor, timeouts  # noqa: E402
from browser_agent.executor import _selector_text  # noqa: E402
from browser_harness import actions, run_batch, wired  # noqa: E402

STEP_TIMEOUT = 200                       # 用例里命令自己的超时（毫秒）
PLAYWRIGHT_DEFAULT = 200                 # 用例里 Playwright 的缺省超时（毫秒；真实缺省 30 秒）
BUFFER = 100                             # 步骤时限比命令自己的超时长的那一段（用例里缩短）
STEP_LIMIT = STEP_TIMEOUT + BUFFER       # 命令挂着不放时到点的是它
TIMEOUT_MSG = f"操作超时 (>{STEP_LIMIT}ms)"
PAGE_URL = "http://target.example/"
BLOCKED = ('Page.click: Timeout {ms}ms exceeded.\nCall log:\n'
           '  - waiting for locator("#under")\n'
           '  - <div id="mask"></div> intercepts pointer events')
WAITING = ('Page.wait_for_selector: Timeout {ms}ms exceeded.\nCall log:\n'
           '  - waiting for locator("text=Nope")')


@pytest.fixture(autouse=True)
def short_limits(monkeypatch):
    """步骤时限 = 命令自己的超时 + 缓冲，缺省时限 = Playwright 的缺省超时 + 缓冲：用例里都
    缩短，挂着不放的命令很快就到点。"""
    monkeypatch.setattr(timeouts, "STEP_BUFFER_MS", BUFFER)
    monkeypatch.setattr(timeouts, "PLAYWRIGHT_DEFAULT_TIMEOUT_MS", PLAYWRIGHT_DEFAULT)


def _opened(monkeypatch):
    """会话有自己的一页（已导航）。返回（运行态, proxy, 这一页）。这台浏览器的缺省超时也
    缩到用例里的值（它是配置项 timeout，真实缺省 30 秒）。"""
    state, proxy = wired(monkeypatch)
    proxy.default_timeout = PLAYWRIGHT_DEFAULT
    assert run_batch([{"action": "navigate", "url": PAGE_URL}])["ok"]
    return state, proxy, proxy._pages["s"]


def _stub_command(proxy, name: str, hang_if=None, error: str = "元素不可见"):
    """把 proxy 的某个命令换成替身：选择器满足 hang_if 就一直挂着（走到步骤超时），
    否则成功并回报收到的选择器。返回它收到的选择器列表。"""
    seen = []

    async def command(selector, *args, **kwargs):
        seen.append(selector)
        if hang_if is not None and hang_if(selector):
            await asyncio.sleep(3600)
        return {"ok": True, "got": selector}

    setattr(proxy, name, command)
    return seen


def _times_out(**command) -> dict:
    """一条挂着直到步骤超时的命令。"""
    return {"timeout": STEP_TIMEOUT, **command}


def _page_click_that_times_out(page, seen: list, message: str = BLOCKED, fails_for=lambda sel: True):
    """让这一页的 click 像 Playwright 那样在 timeout 过后才报超时（它的计时比步骤晚起步）。"""

    async def click(selector, **kw):
        seen.append((selector, kw))
        if fails_for(selector):
            await asyncio.sleep((STEP_TIMEOUT + 30) / 1000)
            raise RuntimeError(message.format(ms=kw.get("timeout", STEP_TIMEOUT)))

    page.click = click


# ── 自愈：文本选择器超时 → 页面上有这个文字就换成 text= 重试 ───────────

def test_a_timed_out_text_selector_is_healed_when_the_page_has_that_text(monkeypatch):
    state, proxy, page = _opened(monkeypatch)
    page.visible_text = "Please Log In now"
    seen = _stub_command(proxy, "click", hang_if=lambda s: s.startswith('text="Log In"'))
    report = run_batch([_times_out(action="click", selector='text="Log In"')])
    assert report["ok"] and actions(report) == ["click"], report
    step = report["steps"][0]
    assert step["comment"] == "[AI自愈] " and step["healed_selector"] == "text=Log In"
    assert step["data"] == {"ok": True, "got": "text=Log In", "success": True} and report["errors"] == []
    assert seen == ['text="Log In"', "text=Log In"]       # 原选择器一次，改写后一次


def test_a_has_text_selector_is_healed_the_same_way(monkeypatch):
    state, proxy, page = _opened(monkeypatch)
    page.visible_text = "Sign up"
    seen = _stub_command(proxy, "fill", hang_if=lambda s: s.startswith("input["))
    report = run_batch([_times_out(action="fill", selector="input[has-text='Sign up']", value="x")])
    assert report["ok"] and report["steps"][0]["healed_selector"] == "text=Sign up"
    assert seen == ["input[has-text='Sign up']", "text=Sign up"]


def test_an_unquoted_text_selector_is_healed_with_its_whole_text(monkeypatch):
    """不带引号的 text= 后面到链式组合符为止都是那段文字——不是头一个字。"""
    state, proxy, page = _opened(monkeypatch)
    page.visible_text = "提交订单"
    seen = _stub_command(proxy, "click", hang_if=lambda s: True)     # 改写后也挂着：只看它改成了什么
    report = run_batch([_times_out(action="click", selector="text=提交订单 >> nth=0")])
    assert seen == ["text=提交订单 >> nth=0", "text=提交订单"] and report["ok"] is False


def test_no_heal_when_the_rewrite_would_be_the_same_selector(monkeypatch):
    """选择器本来就是 text=文字：改写后一模一样，重试只是再超时一次。"""
    state, proxy, page = _opened(monkeypatch)
    page.visible_text = "Log In"
    seen = _stub_command(proxy, "click", hang_if=lambda s: True)
    report = run_batch([_times_out(action="click", selector="text=Log In")])
    assert report["ok"] is False and seen == ["text=Log In"]
    assert report["errors"] == [{"step": 1, "action": "click", "error": TIMEOUT_MSG}]


def test_a_text_selector_chained_after_another_one_is_healed(monkeypatch):
    """text= 也可以是链式选择器里的一段：css=li >> text="Log In"。"""
    state, proxy, page = _opened(monkeypatch)
    page.visible_text = "Log In"
    seen = _stub_command(proxy, "click", hang_if=lambda s: s.startswith("css="))
    report = run_batch([_times_out(action="click", selector='css=li >> text="Log In"')])
    assert report["ok"] and seen == ['css=li >> text="Log In"', "text=Log In"]


@pytest.mark.parametrize("selector, text", [
    ("text=Log In", "Log In"), ('text="Log In"', "Log In"), ("text='Log In now'", "Log In now"),
    ('text="a >> b"', "a >> b"),                                  # 引号里的 >> 是文字
    ('css=li >> text="Log In"', "Log In"), ("li >> text=提交订单 >> nth=0", "提交订单"),
    ("input[has-text='Sign up']", "Sign up"),
    ("div[has-text='Orders'] >> text=\"Export\"", "Export"),      # 操作目标是 text= 那一段
    ('input[value="a>b"] >> text=Go', "Go"),
    # 文字只是属性值、地址、id 的一部分：不是文字选择器——改成 text=… 会点到别的元素
    ('input[data-text="Delete"]', ""), ('a[href="x?text=Log In"]', ""), ("#text=Log In", ""),
    ("li[data-has-text=Log In]", ""), ("button:has-text(\"Go\")", ""), ("text=", ""),
])
def test_which_selectors_count_as_text_selectors_and_what_text_they_carry(selector, text):
    assert _selector_text(selector) == text


def test_a_selector_that_only_looks_like_a_text_selector_is_not_rewritten(monkeypatch):
    state, proxy, page = _opened(monkeypatch)
    page.visible_text = "Log In"
    seen = _stub_command(proxy, "click", hang_if=lambda s: True)
    report = run_batch([_times_out(action="click", selector='input[data-text="Log In"]')])
    assert report["ok"] is False and seen == ['input[data-text="Log In"]']


def test_no_heal_when_the_page_does_not_have_that_text(monkeypatch):
    state, proxy, page = _opened(monkeypatch)
    page.visible_text = "Welcome back"
    seen = _stub_command(proxy, "click", hang_if=lambda s: True)
    report = run_batch([_times_out(action="click", selector='text="Log In"')])
    assert report["ok"] is False and actions(report) == ["click"]
    assert seen == ['text="Log In"'] and "healed_selector" not in report["steps"][0]
    assert report["errors"] == [{"step": 1, "action": "click", "error": TIMEOUT_MSG}]


def test_no_heal_for_a_selector_that_is_not_text(monkeypatch):
    state, proxy, page = _opened(monkeypatch)
    page.visible_text = "Log In"
    seen = _stub_command(proxy, "click", hang_if=lambda s: True)
    report = run_batch([_times_out(action="click", selector="#login")])
    assert report["ok"] is False and seen == ["#login"]


def test_no_heal_when_the_failure_is_not_a_timeout(monkeypatch):
    state, proxy, page = _opened(monkeypatch)
    page.visible_text = "Log In"
    seen = _stub_command(proxy, "click", hang_if=None, error="Element is not visible")

    async def reports_failure(selector, *args, **kwargs):
        seen.append(selector)
        return {"ok": False, "error": "Element is not visible"}

    proxy.click = reports_failure
    report = run_batch([_times_out(action="click", selector='text="Log In"')])
    assert report["ok"] is False and seen == ['text="Log In"']
    assert report["steps"][0]["error"] == "Element is not visible"


def test_only_click_type_fill_and_hover_can_be_healed(monkeypatch):
    state, proxy, page = _opened(monkeypatch)
    page.visible_text = "Log In"
    seen = _stub_command(proxy, "check", hang_if=lambda s: True)
    report = run_batch([_times_out(action="check", selector='text="Log In"')])
    assert report["ok"] is False and seen == ['text="Log In"']


def test_a_healed_retry_that_fails_again_is_an_ordinary_failure(monkeypatch):
    state, proxy, page = _opened(monkeypatch)
    page.visible_text = "Log In"
    seen = _stub_command(proxy, "click", hang_if=lambda s: True)     # 改写后也挂着
    report = run_batch([_times_out(action="click", selector='text="Log In"')])
    assert report["ok"] is False and seen == ['text="Log In"', "text=Log In"]
    assert actions(report) == ["click"] and "healed_selector" not in report["steps"][0]
    assert report["steps"][0]["error"] == TIMEOUT_MSG


# ── 命令自己报的超时：原因送到调用方，同样走自愈 ─────────────────────

def test_a_playwright_timeout_reaches_the_caller_with_its_reason(monkeypatch):
    """Playwright 到点报的超时带原因（被谁挡住），要原样送到调用方。它的计时比步骤晚起步、
    报错总在 timeout 过后才到——步骤时限不留缓冲的话，先到的步骤超时会取消它，只剩一句空的
    「操作超时」。"""
    state, proxy, page = _opened(monkeypatch)
    seen = []
    _page_click_that_times_out(page, seen)
    report = run_batch([_times_out(action="click", selector="#under")])
    assert report["ok"] is False and actions(report) == ["click"]
    expected = f"Page.click: Timeout {STEP_TIMEOUT}ms exceeded. — <div id=\"mask\"></div> intercepts pointer events"
    assert report["errors"] == [{"step": 1, "action": "click", "error": expected}]
    # 等到了它自己报，没被步骤超时截断。Windows 上时钟分辨率约 15.6 毫秒，sleep 会早醒一个刻度：
    # 下限留出这个余量
    assert STEP_TIMEOUT + 30 - 20 <= report["steps"][0]["duration_ms"] < STEP_LIMIT


def test_a_playwright_timeout_from_a_wait_command_reaches_the_caller_too(monkeypatch):
    """等待类命令同理：内部等待的 timeout 到点由 Playwright 报，原因送到调用方。"""
    state, proxy, page = _opened(monkeypatch)

    async def wait_for_selector(selector, **kw):
        await asyncio.sleep((STEP_TIMEOUT + 30) / 1000)
        raise RuntimeError(WAITING.format(ms=STEP_TIMEOUT))

    page.wait_for_selector = wait_for_selector
    report = run_batch([{"action": "wait_for_text", "text": "Nope", "timeout": STEP_TIMEOUT}])
    assert report["errors"] == [{"step": 1, "action": "wait_for_text",
                                 "error": "Page.wait_for_selector: Timeout 200ms exceeded. — "
                                          'waiting for locator("text=Nope")'}]


def test_a_playwright_timeout_on_a_text_selector_is_healed_too(monkeypatch):
    """命令自己报的超时同样走自愈：页面上找得到这个文字就换成 text= 重试，timeout 照样转过去。"""
    state, proxy, page = _opened(monkeypatch)
    page.visible_text = "Log In"
    seen = []
    _page_click_that_times_out(page, seen, fails_for=lambda sel: sel == 'text="Log In"')
    report = run_batch([{"action": "click", "selector": 'text="Log In"', "timeout": 5000}])
    assert report["ok"] and actions(report) == ["click"], report
    assert report["steps"][0]["healed_selector"] == "text=Log In" and report["errors"] == []
    forwarded = {"button": "left", "click_count": 1, "delay": 0, "timeout": 5000}
    assert seen == [('text="Log In"', forwarded), ("text=Log In", forwarded)]


# ── navigate 的 timeout：转给 Playwright，到点它报的原因送到调用方 ──────

SLOW_URL = f"{PAGE_URL}slow"


def _page_goto_that_times_out(page, seen: list):
    """让这一页的 goto 像 Playwright 那样在 timeout 过后才报导航超时（带 Call log）。"""

    async def goto(url, wait_until=None, timeout=None):
        seen.append((url, wait_until, timeout))
        await asyncio.sleep((STEP_TIMEOUT + 30) / 1000)
        raise RuntimeError(f"Page.goto: Timeout {timeout}ms exceeded.\nCall log:\n"
                           f"  - navigating to \"{url}\", waiting until \"{wait_until}\"\n")

    page.goto = goto


def test_a_navigation_timeout_reaches_the_caller_with_its_reason(monkeypatch):
    """navigate 的 timeout 转给 Playwright：到点它报的超时带着在等哪个加载阶段，步骤时限
    （timeout + 缓冲）等得到它——不是一句空的「操作超时」。失败提示的原因与对策跟着这条线索走。"""
    state, proxy, page = _opened(monkeypatch)
    seen = []
    _page_goto_that_times_out(page, seen)
    report = run_batch([{"action": "navigate", "url": SLOW_URL, "timeout": STEP_TIMEOUT}])
    assert report["ok"] is False and actions(report) == ["navigate"]
    assert report["errors"] == [{"step": 1, "action": "navigate",
                                 "error": f"Page.goto: Timeout {STEP_TIMEOUT}ms exceeded. — "
                                          f'navigating to "{SLOW_URL}", waiting until "networkidle"'}]
    hint = report["steps"][0]["hint"]
    assert hint["possible_cause"] == "目标页面在时限内没等到 wait_until 指定的加载阶段"
    # 对策：先等页面上的内容（超时后那次导航还在继续，同一地址马上重试会被中止），页面确实
    # 慢再放宽 timeout
    for advice in ("先 wait_for", "ERR_ABORTED", "domcontentloaded", "timeout"):
        assert advice in hint["suggestion"], advice
    # 等到 timeout 过后才报（不是一进命令就失败），也没等到步骤时限。Windows 上 Python ≤ 3.12 的
    # 时钟分辨率约 15.6 毫秒，sleep 会早醒一个刻度：下限留出这个余量
    assert STEP_TIMEOUT - 20 <= report["steps"][0]["duration_ms"] < STEP_TIMEOUT + BUFFER
    assert seen == [(SLOW_URL, "networkidle", STEP_TIMEOUT)]


def test_a_hanging_navigation_is_cut_at_its_timeout_plus_the_buffer(monkeypatch):
    """navigate 挂着不放、连自己报超时都不会：到点的是步骤时限——它的 timeout 加缓冲，与交互
    命令同一条规则。"""
    state, proxy, page = _opened(monkeypatch)

    async def goto(url, wait_until=None, timeout=None):
        await asyncio.sleep(3600)

    page.goto = goto
    report = run_batch([{"action": "navigate", "url": SLOW_URL, "timeout": STEP_TIMEOUT}])
    assert report["errors"] == [{"step": 1, "action": "navigate", "error": TIMEOUT_MSG}]


def test_a_navigation_timeout_in_a_fallback_command_reaches_the_caller_too(monkeypatch):
    """降级链里的 navigate 同样：时限比转给 Playwright 的 timeout 长，到点报的原因送得到调用方。"""
    monkeypatch.setattr(executor, "_FALLBACK_FLOOR_S", 0.05)
    state, proxy, page = _opened(monkeypatch)
    _page_goto_that_times_out(page, [])
    report = run_batch([{"action": "switch_tab", "name": "no-such-tab",
                         "if_error_then": [{"action": "navigate", "url": SLOW_URL, "timeout": STEP_TIMEOUT}]}])
    fallback = report["steps"][1]
    assert fallback["comment"].startswith("[降级]") and fallback["ok"] is False
    assert fallback["data"]["error"].endswith(f'navigating to "{SLOW_URL}", waiting until "networkidle"')


def test_a_navigation_timeout_in_a_macro_sub_command_reaches_the_caller_too(monkeypatch):
    """宏指令的子命令同理。"""
    monkeypatch.setattr(batch_macros, "_SUB_STEP_FLOOR_S", 0.05)
    state, proxy, page = _opened(monkeypatch)
    page.match_count = 1
    _page_goto_that_times_out(page, [])
    report = run_batch([{"action": "loop", "selector": "li",
                         "commands": [{"action": "navigate", "url": SLOW_URL, "timeout": STEP_TIMEOUT}]}])
    sub = report["steps"][0]["data"]["results"][0]["steps"][0]
    assert sub["ok"] is False
    assert sub["data"]["error"].endswith(f'navigating to "{SLOW_URL}", waiting until "networkidle"')


def test_a_malformed_navigation_timeout_never_reaches_the_page(monkeypatch):
    """navigate 的 timeout 写坏了：与别的命令一样不执行，页面停在原处。"""
    state, proxy, page = _opened(monkeypatch)
    seen = []
    _page_goto_that_times_out(page, seen)
    report = run_batch([{"action": "navigate", "url": SLOW_URL, "timeout": "5000"},
                        {"action": "get_url"}])
    assert report["errors"] == [{"step": 1, "action": "navigate", "error": "timeout 需为正数（毫秒）"}]
    assert report["steps"][0]["hint"]["possible_cause"] == "timeout 参数写得不对"
    assert seen == [] and report["steps"][1]["data"]["url"] == PAGE_URL


@pytest.mark.parametrize("timeout", ["5000", 0, -5, True])
def test_a_malformed_timeout_stops_any_command_before_it_runs(monkeypatch, timeout):
    """哪条命令都一样：timeout 写坏了就不执行，报同一句话，提示里说清是参数的问题。"""
    state, proxy, page = _opened(monkeypatch)
    seen = []
    original = proxy.get_url

    async def get_url():
        seen.append(1)
        return await original()

    proxy.get_url = get_url
    report = run_batch([{"action": "get_url", "timeout": timeout}])
    assert report["errors"] == [{"step": 1, "action": "get_url", "error": "timeout 需为正数（毫秒）"}]
    assert seen == [] and report["steps"][0]["hint"]["possible_cause"] == "timeout 参数写得不对"


def test_a_fallback_command_with_a_malformed_timeout_does_not_wreck_the_batch(monkeypatch):
    """降级命令的 timeout 写坏了：那一条降级命令报一句原因，整批照常有步骤记录。"""
    state, proxy, page = _opened(monkeypatch)
    report = run_batch([{"action": "switch_tab", "name": "no-such-tab",
                         "if_error_then": [{"action": "wait_ms", "ms": 1, "timeout": "5000"},
                                           {"action": "get_url"}]},
                        {"action": "get_title"}])
    assert actions(report) == ["switch_tab", "wait_ms", "get_url", "get_title"], report
    assert report["steps"][1]["error"] == "timeout 需为正数（毫秒）" and report["ok"] is False


def test_a_macro_sub_command_with_a_malformed_timeout_is_one_failed_sub_step(monkeypatch):
    state, proxy, page = _opened(monkeypatch)
    page.match_count = 1
    report = run_batch([{"action": "loop", "selector": "li",
                         "commands": [{"action": "wait_ms", "ms": 1, "timeout": "5000"}]}])
    sub = report["steps"][0]["data"]["results"][0]["steps"][0]
    assert report["ok"] is False and sub["ok"] is False and sub["error"] == "timeout 需为正数（毫秒）"


def test_a_null_timeout_means_none_was_given(monkeypatch):
    """"timeout": null 与不写一样：不把它当时限（null 当不了数）。"""
    state, proxy, page = _opened(monkeypatch)
    report = run_batch([{"action": "wait_ms", "ms": 1, "timeout": None},
                        {"action": "get_url", "timeout": None}])
    assert report["ok"] and actions(report) == ["wait_ms", "get_url"], report


# ── 步骤时限 ──────────────────────────────────────────────────────

def test_a_command_without_a_timeout_hits_the_default_limit(monkeypatch):
    """不带 timeout：步骤时限是缺省时限（Playwright 的缺省超时 + 缓冲），只做兜底。"""
    state, proxy, page = _opened(monkeypatch)
    _stub_command(proxy, "hover", hang_if=lambda s: True)
    report = run_batch([{"action": "hover", "selector": "#nope"}])
    assert report["errors"] == [{"step": 1, "action": "hover", "error": TIMEOUT_MSG}]


def test_the_default_limit_follows_the_configured_playwright_timeout(monkeypatch):
    """配置项 timeout 就是 Playwright 的缺省超时（慢站点会调大）：不带 timeout 的命令，步骤
    时限跟着它放长——否则先到的又是步骤超时。"""
    state, proxy, page = _opened(monkeypatch)
    proxy.default_timeout = STEP_TIMEOUT * 2
    _stub_command(proxy, "hover", hang_if=lambda s: True)
    report = run_batch([{"action": "hover", "selector": "#nope"}])
    assert report["errors"] == [{"step": 1, "action": "hover", "error": f"操作超时 (>{STEP_TIMEOUT * 2 + BUFFER}ms)"}]


def test_the_clue_reaches_the_caller_from_a_fallback_command(monkeypatch):
    """降级链里的命令同样有时限上的缓冲：Playwright 到点报的原因送得到调用方。时限下限缩到
    用例里，才看得出下限之上还有缓冲（报错在下限过后、缓冲后的时限之前到）。"""
    monkeypatch.setattr(executor, "_FALLBACK_FLOOR_S", 0.05)
    state, proxy, page = _opened(monkeypatch)
    seen = []
    _page_click_that_times_out(page, seen)
    report = run_batch([{"action": "switch_tab", "name": "no-such-tab",
                         "if_error_then": [{"action": "click", "selector": "#under"}]}])
    assert report["ok"] is False
    fallback = report["steps"][1]
    assert fallback["comment"].startswith("[降级]") and fallback["ok"] is False
    assert fallback["data"]["error"].endswith("<div id=\"mask\"></div> intercepts pointer events")


def test_the_clue_reaches_the_caller_from_a_macro_sub_command(monkeypatch):
    """宏指令的子命令同理。"""
    monkeypatch.setattr(batch_macros, "_SUB_STEP_FLOOR_S", 0.05)
    state, proxy, page = _opened(monkeypatch)
    page.match_count = 1
    seen = []
    _page_click_that_times_out(page, seen)
    report = run_batch([{"action": "loop", "selector": "li", "commands": [{"action": "click", "selector": "#under"}]}])
    assert report["ok"] is False
    sub = report["steps"][0]["data"]["results"][0]["steps"][0]
    assert sub["ok"] is False and sub["data"]["error"].endswith("intercepts pointer events")


def test_a_sub_command_cut_by_its_limit_says_how_long_it_waited(monkeypatch):
    """宏指令的子命令到时限被截断：报一句带时长的超时——loop 的子命令与 multi_page_batch 的导航。"""
    monkeypatch.setattr(batch_macros, "_SUB_STEP_FLOOR_S", 0.05)
    state, proxy, page = _opened(monkeypatch)
    page.match_count = 1
    report = run_batch([{"action": "loop", "selector": "li", "commands": [{"action": "wait_ms", "ms": 5000}]}])
    sub = report["steps"][0]["data"]["results"][0]["steps"][0]
    assert sub["ok"] is False and sub["error"] == TIMEOUT_MSG

    async def goto(url, wait_until=None):
        await asyncio.sleep(3600)

    page.goto = goto
    report = run_batch([{"action": "multi_page_batch", "urls": ["http://x/"]}])
    assert report["steps"][0]["data"]["results"][0]["error"] == TIMEOUT_MSG


def test_the_clue_reaches_the_caller_from_a_multi_page_navigation(monkeypatch):
    """multi_page_batch 里逐个 URL 的导航同理：时限到了下限之上仍有缓冲，导航到点报的原因
    （在等哪个加载阶段）送得到调用方。"""
    monkeypatch.setattr(batch_macros, "_SUB_STEP_FLOOR_S", 0.05)
    state, proxy, page = _opened(monkeypatch)

    async def goto(url, wait_until=None):
        await asyncio.sleep((STEP_TIMEOUT + 30) / 1000)
        raise RuntimeError('Page.goto: Timeout 30000ms exceeded.\nCall log:\n'
                           '  - navigating to "http://x/", waiting until "load"\n')

    page.goto = goto
    report = run_batch([{"action": "multi_page_batch", "urls": ["http://x/"]}])
    result = report["steps"][0]["data"]["results"][0]
    assert result["ok"] is False
    assert result["error"].endswith('navigating to "http://x/", waiting until "load"'), result


# ── 失败提示 ──────────────────────────────────────────────────────

def test_the_failure_hint_explains_the_clue(monkeypatch):
    """hint 的原因与对策跟着报文里的线索走：被挡住就说被挡住，不说「选择器失效」。"""
    state, proxy, page = _opened(monkeypatch)
    seen = []
    _page_click_that_times_out(page, seen)
    hint = run_batch([_times_out(action="click", selector="#under")])["steps"][0]["hint"]
    assert hint["possible_cause"] == "目标元素被另一个元素挡住（error 里是挡住它的元素）"
    assert "遮罩" in hint["suggestion"] and "选择器失效" not in hint["possible_cause"]


def test_a_non_timeout_error_with_a_clue_gets_its_cause_too(monkeypatch):
    state, proxy, page = _opened(monkeypatch)

    async def hover(selector, *args, **kwargs):
        return {"ok": False, "error": "Page.hover: Error: Element is not enabled — element is not enabled"}

    proxy.hover = hover
    hint = run_batch([{"action": "hover", "selector": "#b"}])["steps"][0]["hint"]
    assert hint["possible_cause"] == "元素在页面上，但处于禁用状态"


def test_the_failure_hint_stays_generic_when_the_error_carries_no_clue(monkeypatch):
    """还在等元素出现（没选到）、或者只等到步骤超时：按「选择器失效或页面还没加载完」给。"""
    state, proxy, page = _opened(monkeypatch)
    seen = []
    _page_click_that_times_out(page, seen, message=WAITING.replace("text=Nope", "#nope"))
    generic = run_batch([_times_out(action="click", selector="#nope")])["steps"][0]["hint"]
    assert generic["possible_cause"] == "选择器失效或页面尚未完成加载"
    assert "get_page_summary" in generic["suggestion"] and "'#nope'" in generic["suggestion"]
    _stub_command(proxy, "click", hang_if=lambda s: True)
    step_timeout = run_batch([_times_out(action="click", selector="#nope")])["steps"][0]["hint"]
    assert step_timeout["possible_cause"] == "选择器失效或页面尚未完成加载"


def test_a_target_that_cannot_be_reached_names_the_target_and_why(monkeypatch):
    """navigate 打不开目标：原因按错误码说；让人去检查的是报文点名的目标地址——页面当前停着的
    地址是上一页（或浏览器的错误页），不是打不开的那个，不该出现在对策里。"""
    state, proxy, page = _opened(monkeypatch)
    page.unreachable = ("http://dead.example/",)
    step = run_batch([{"action": "navigate", "url": "http://dead.example/"}])["steps"][0]
    assert step["error"] == "net::ERR_CONNECTION_REFUSED at http://dead.example/"
    assert step["hint"]["possible_cause"] == "目标端口上没有服务在听：服务没启动，或端口 / 协议头写错了（https 的地址写成了 http）"
    assert step["hint"]["suggestion"] == "确认 http://dead.example/ 的服务已经启动、端口与协议头没写错"
    assert step["hint"]["current_url"] == PAGE_URL and PAGE_URL not in step["hint"]["suggestion"]


@pytest.mark.parametrize("error, cause, advice", [
    ("Page.goto: net::ERR_ABORTED at http://target.example/slow", "这次导航被中止", "get_url"),
    ("Page.goto: Download is starting", "目标地址返回的是文件", "wait_for_download"),
    ("Page.goto: net::ERR_NAME_NOT_RESOLVED at http://nope.invalid/", "域名解析不了", "http://nope.invalid/"),
])
def test_other_navigation_failures_get_their_own_cause(monkeypatch, error, cause, advice):
    state, proxy, page = _opened(monkeypatch)

    async def goto(self, url, **kwargs):
        raise RuntimeError(error)

    monkeypatch.setattr(fake_browser.Page, "goto", goto)
    hint = run_batch([{"action": "navigate", "url": "http://nope.invalid/"}])["steps"][0]["hint"]
    assert hint["possible_cause"].startswith(cause) and advice in hint["suggestion"]
    assert "网络连接失败" not in hint["possible_cause"] and "未知错误" not in hint["possible_cause"]


# ── fill_form：有字段没填上 ─────────────────────────────────────────

class _Field:
    """表单里的一个字段（替身定位器）：读得出标签与类型；error 给了就对它做的动作抛这个错。"""
    def __init__(self, tag="input", kind="text", error=None):
        self.tag, self.kind, self.error, self.done, self.kws = tag, kind, error, [], []
        self.first = self

    async def wait_for(self, state, **kw):
        await self._act(f"wait_for:{state}", kw)

    async def evaluate(self, script, *args):
        return [self.tag, self.kind]

    async def _act(self, name, kw, *args):
        self.kws.append(kw)
        if self.error is not None:
            raise self.error
        self.done.append((name, *args))

    async def fill(self, value, **kw):
        await self._act("fill", kw, value)

    async def select_option(self, value, **kw):
        await self._act("select_option", kw, value)

    async def check(self, **kw):
        await self._act("check", kw)

    async def uncheck(self, **kw):
        await self._act("uncheck", kw)


def _form(page, **fields):
    """页面上这些选择器（#名字）对应的字段。"""
    page.locator = lambda selector: fields[selector.lstrip("#")]


def test_a_field_that_cannot_be_filled_names_itself_and_why(monkeypatch):
    """fill_form 有字段填不上：步骤的 error 说是哪个字段、为什么（Playwright 的线索），提示跟着
    线索走；能填的照填，results 里逐个记成败。"""
    state, proxy, page = _opened(monkeypatch)
    invisible = RuntimeError('Locator.wait_for: Timeout 30000ms exceeded.\nCall log:\n  - waiting for locator("#gone")\n'
                             '    - waiting for element to be visible\n      - element is not visible\n')
    _form(page, ok=_Field(), gone=_Field(error=invisible))
    step = run_batch([{"action": "fill_form", "fields": {"#ok": "a", "#gone": "b"}}])["steps"][0]
    reason = "Locator.wait_for: Timeout 30000ms exceeded. — element is not visible"
    assert step["ok"] is False and step["error"] == f"#gone: {reason}"
    assert step["hint"]["possible_cause"] == "元素在页面上，但不可见"
    assert step["hint"]["suggestion"].startswith("有字段没填上") and "只重填这几个字段" in step["hint"]["suggestion"]
    assert step["data"]["results"] == [{"selector": "#ok", "ok": True},
                                       {"selector": "#gone", "ok": False, "error": reason}]


def test_fill_form_keeps_filling_and_picks_the_right_action_for_each_field(monkeypatch):
    state, proxy, page = _opened(monkeypatch)
    text, select, agree, other = _Field(), _Field(tag="select"), _Field(kind="checkbox"), _Field(kind="radio")
    _form(page, text=text, select=select, agree=agree, other=other)
    step = run_batch([{"action": "fill_form", "fields": {"#text": "a", "#select": "sh", "#agree": True,
                                                         "#other": False}}])["steps"][0]
    assert step["ok"] is True and step["data"]["ok"] is True and "error" not in step["data"]
    assert (text.done, select.done, agree.done, other.done) == (
        [("wait_for:attached",), ("fill", "a")], [("wait_for:attached",), ("select_option", "sh")],
        [("wait_for:attached",), ("check",)], [("wait_for:attached",), ("uncheck",)])
    assert all(field.kws == [{}, {}] for field in (text, select, agree, other))   # 不带 timeout：沿用 Playwright 的缺省


def test_the_fill_form_timeout_is_each_fields_own_wait(monkeypatch):
    """带了 timeout：每个字段各转一次给 Playwright，步骤时限按字段数累加——三个字段都要等，
    也轮得到 Playwright 自己报原因，不是整条命令到点变成一句「操作超时」。"""
    state, proxy, page = _opened(monkeypatch)
    text, gone, other = _Field(), _Field(error=RuntimeError("boom")), _Field()
    _form(page, text=text, gone=gone, other=other)
    report = run_batch([{"action": "fill_form", "timeout": 2500, "fields": {"#text": "a", "#gone": "b", "#other": "c"}}])
    step = report["steps"][0]
    assert step["ok"] is False and step["error"] == "#gone: boom"
    assert step["data"]["results"][0]["ok"] and text.done == [("wait_for:attached",), ("fill", "a")]
    assert other.done == [("wait_for:attached",), ("fill", "c")] and gone.done == []
    waited, acted = {"timeout": 2500}, {"timeout": 2500}
    assert text.kws == other.kws == [waited, acted] and gone.kws == [waited]   # 等出现与动作各一次；没等到就停


def test_a_malformed_fill_form_timeout_touches_no_field(monkeypatch):
    state, proxy, page = _opened(monkeypatch)
    text = _Field()
    _form(page, text=text)
    report = run_batch([{"action": "fill_form", "timeout": "1500", "fields": {"#text": "a"}}])
    assert report["steps"][0]["error"] == "timeout 需为正数（毫秒）" and text.done == []


@pytest.mark.parametrize("fields", [
    [{"selector": "#a", "value": "x"}], "#a", ["#a"], {"": "x"}],
    ids=["数组", "字符串", "选择器数组", "空选择器"])
def test_fields_written_as_something_else_is_refused_in_one_line(monkeypatch, fields):
    state, proxy, page = _opened(monkeypatch)
    step = run_batch([{"action": "fill_form", "fields": fields}])["steps"][0]
    assert step["ok"] is False and step["error"] == "fields 需为 {selector: value} 字典"
    assert step["hint"]["suggestion"] == '例如 {"#phone": "13800138000", "#pwd": "secret"}'


# ── 命令抛异常之后的记账 ────────────────────────────────────────────

def test_a_step_timeout_is_recorded_as_a_failed_step_with_a_page_hint(monkeypatch):
    state, proxy, page = _opened(monkeypatch)
    _stub_command(proxy, "click", hang_if=lambda s: True)
    report = run_batch([_times_out(action="click", selector="#nope")])
    assert report["ok"] is False and report["errors"] == [{"step": 1, "action": "click", "error": TIMEOUT_MSG}]
    hint = report["steps"][0]["hint"]
    assert hint["current_url"] == PAGE_URL and "possible_cause" in hint and hint["screenshot_base64"]


def test_the_failure_screenshot_gives_up_at_its_own_cap_on_a_stuck_page(monkeypatch):
    """失败提示里的截图最多等 FAILURE_SHOT_TIMEOUT_MS（这里缩到用例里）：截图要等页面稳定，
    页面卡在一次导航里时不设上限就一路等到 Playwright 的缺省超时，失败迟迟回不到调用方。
    等不到就不附图，其余的提示照给。"""
    monkeypatch.setattr(executor, "FAILURE_SHOT_TIMEOUT_MS", 100)
    state, proxy, page = _opened(monkeypatch)
    seen = []

    async def screenshot(**kw):                 # 像 Playwright：等不到页面稳定，到点报超时
        seen.append(kw)
        await asyncio.sleep(kw.get("timeout", 3600) / 1000)
        raise RuntimeError("Page.screenshot: Timeout 100ms exceeded.")

    page.screenshot = screenshot
    t0 = time.monotonic()
    hint = run_batch([{"action": "switch_tab", "name": "no-such-tab"}])["steps"][0]["hint"]
    assert time.monotonic() - t0 < 1.0
    assert seen == [{"full_page": False, "timeout": 100}]
    assert "screenshot_base64" not in hint and hint["possible_cause"] and hint["current_url"] == PAGE_URL


def test_stop_on_error_stops_right_after_a_step_timeout(monkeypatch):
    state, proxy, page = _opened(monkeypatch)
    _stub_command(proxy, "click", hang_if=lambda s: True)
    report = run_batch([_times_out(action="click", selector="#nope", stop_on_error=True),
                        {"action": "get_url"}])
    assert actions(report) == ["click"] and report["ok"] is False


def test_without_stop_on_error_the_batch_goes_on_after_a_step_timeout(monkeypatch):
    state, proxy, page = _opened(monkeypatch)
    _stub_command(proxy, "click", hang_if=lambda s: True)
    report = run_batch([_times_out(action="click", selector="#nope"), {"action": "get_url"}])
    assert actions(report) == ["click", "get_url"] and report["ok"] is False
    assert report["steps"][1]["data"]["url"] == PAGE_URL and len(report["errors"]) == 1


def test_if_error_then_runs_after_a_step_timeout_too(monkeypatch):
    state, proxy, page = _opened(monkeypatch)
    _stub_command(proxy, "click", hang_if=lambda s: True)
    report = run_batch([_times_out(action="click", selector="#nope",
                                   if_error_then=[{"action": "wait_ms", "ms": 1}])])
    assert report["ok"] and actions(report) == ["click", "wait_ms"] and report["errors"] == []


def test_if_error_then_runs_after_a_playwright_timeout_too(monkeypatch):
    """命令自己报的超时也是失败的一步：降级链照跑，全部成功时批仍可 ok。"""
    state, proxy, page = _opened(monkeypatch)
    seen = []
    _page_click_that_times_out(page, seen)
    report = run_batch([{"action": "click", "selector": "#under", "timeout": STEP_TIMEOUT,
                         "if_error_then": [{"action": "wait_ms", "ms": 1}]}])
    assert report["ok"] and actions(report) == ["click", "wait_ms"] and report["errors"] == []
