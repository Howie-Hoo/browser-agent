"""步骤失败的收尾 — 步骤超时之后：自愈（文本选择器降级重试）与记账。

真实执行器 + 真实 BrowserProxy，底下是假浏览器（tests/fake_browser.py）；命令打桩成
「一直挂着」（走到步骤超时）或「自己报失败」。运行：pytest tests/test_step_failures.py -q

自愈只接在步骤超时这条路上：命令内部抛出的超时被分发器包成失败结果，不经过它。
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_harness import actions, run_batch, wired  # noqa: E402

STEP_TIMEOUT = 200                       # 用例里的步骤超时（毫秒）：命令挂着不放就是它到点
TIMEOUT_MSG = f"操作超时 (>{STEP_TIMEOUT}ms)"
PAGE_URL = "http://target.example/"


def _opened(monkeypatch):
    """会话有自己的一页（已导航）。返回（运行态, proxy, 这一页）。"""
    state, proxy = wired(monkeypatch)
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


# ── 命令抛异常之后的记账 ────────────────────────────────────────────

def test_a_step_timeout_is_recorded_as_a_failed_step_with_a_page_hint(monkeypatch):
    state, proxy, page = _opened(monkeypatch)
    _stub_command(proxy, "click", hang_if=lambda s: True)
    report = run_batch([_times_out(action="click", selector="#nope")])
    assert report["ok"] is False and report["errors"] == [{"step": 1, "action": "click", "error": TIMEOUT_MSG}]
    hint = report["steps"][0]["hint"]
    assert hint["current_url"] == PAGE_URL and "possible_cause" in hint and hint["screenshot_base64"]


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


def test_a_command_that_reports_a_timeout_is_not_healed(monkeypatch):
    """命令自己报的超时（分发器把命令内部的异常包成失败结果）不走自愈：自愈只接在步骤
    超时那条路上。"""
    state, proxy, page = _opened(monkeypatch)
    page.visible_text = "Log In"

    async def reports_timeout(selector, *args, **kwargs):
        return {"ok": False, "error": "Timeout 30000ms exceeded waiting for locator"}

    proxy.click = reports_timeout
    report = run_batch([{"action": "click", "selector": 'text="Log In"'}])
    assert report["ok"] is False and "healed_selector" not in report["steps"][0]
