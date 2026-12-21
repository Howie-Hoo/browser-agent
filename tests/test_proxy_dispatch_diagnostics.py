"""分发器诊断 — 失败结果说得出原因：Playwright 报错的线索、未知命令的相近命令、navigate 与
交互命令的 timeout 转给 Playwright；截图按 path 后缀定格式、元素截图的参数透传。

直接调 BrowserProxy._dispatch，底下是记录调用参数的替身页。规则的纯函数在 test_timeouts.py，
经执行器的用例在 test_step_failures.py，真实浏览器的链路在 test_e2e_diagnostics.py。
运行：pytest tests/test_proxy_dispatch_diagnostics.py -q
"""
from __future__ import annotations

import ast
import asyncio
from pathlib import Path

import pytest

from browser_agent.proxy import BrowserProxy
from browser_agent.timeouts import PLAYWRIGHT_TIMEOUT_ACTIONS
from browser_agent.utils import PAGE_ACTIONS, PAGELESS_ACTIONS

# 真实 Playwright 报错的原文（Call log 只留与断言有关的部分）
_OVERLAY_CLICK = (
    "Page.click: Timeout 1000ms exceeded.\n"
    "Call log:\n"
    "  - waiting for locator(\"#under\")\n"
    "  - <div id=\"mask\"></div> intercepts pointer events\n"
    "    - retrying click action\n"
)


class _LocatorStub:
    """locator(...).nth(i) 这一段：记到页的那份清单里。"""

    def __init__(self, page: "_PlaywrightStub") -> None:
        self._page = page

    def nth(self, index: int) -> "_LocatorStub":
        return self

    async def click(self, **kw) -> None:
        self._page.record("locator.nth.click", kw)


class _ElementStub:
    """替身元素句柄（按编号取到的那个）：动作记到页的那份清单上。"""
    def __init__(self, page: "_PlaywrightStub") -> None:
        self._page = page

    async def evaluate(self, script) -> dict:
        return {"tag": "button", "text": "确定", "id_attr": None, "classes": "", "type": None,
                "ariaLabel": None}

    async def click(self, **kw) -> None:
        self._page.record("element.click", kw)

    async def fill(self, value, **kw) -> None:
        self._page.record("element.fill", kw)

    async def check(self, **kw) -> None:
        self._page.record("element.check", kw)

    async def dispose(self) -> None:
        pass


class _PlaywrightStub:
    """替身页：记下命令最终调到的 Playwright 方法与关键字参数。"""
    url = "http://x/"

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def record(self, name: str, kw: dict) -> None:
        self.calls.append((name, kw))

    def locator(self, selector: str) -> _LocatorStub:
        return _LocatorStub(self)

    async def click(self, selector, **kw) -> None:
        self.record("click", kw)

    async def hover(self, selector, **kw) -> None:
        self.record("hover", kw)

    async def fill(self, selector, value, **kw) -> None:
        self.record("fill", kw)

    async def type(self, selector, text, **kw) -> None:
        self.record("type", kw)

    async def select_option(self, selector, **kw) -> list:
        self.record("select_option", kw)
        return []

    async def check(self, selector, **kw) -> None:
        self.record("check", kw)

    async def uncheck(self, selector, **kw) -> None:
        self.record("uncheck", kw)

    async def goto(self, url, **kw) -> None:
        self.record("goto", kw)

    async def evaluate(self, script, *args):
        return [{"id": 1, "type": "button", "text": "确定"}]      # 可交互元素清单：描述「确定」命中 1 号

    async def evaluate_handle(self, script, index):
        return _ElementStub(self)

    async def title(self) -> str:
        return "标题"


def _dispatch(page, command: dict) -> dict:
    proxy = BrowserProxy(stealth_enabled=False)
    proxy._pages = {"default": page}
    return asyncio.run(proxy._dispatch(command))


# ── Playwright 报错的线索 ────────────────────────────────────────

def test_the_clue_reaches_the_caller_through_dispatch():
    class _Covered(_PlaywrightStub):
        async def click(self, selector, **kw):
            raise RuntimeError(_OVERLAY_CLICK)

    res = _dispatch(_Covered(), {"action": "click", "selector": "#under", "timeout": 1000})
    assert res == {"success": False,
                   "error": "Page.click: Timeout 1000ms exceeded. — <div id=\"mask\"></div> intercepts pointer events"}


# ── 未知命令 ────────────────────────────────────────────────────

def _suggestions(hint: str) -> set:
    return set(ast.literal_eval(hint.split("：", 1)[1]))


def test_an_unknown_command_lists_close_matches_and_keeps_the_full_list():
    res = _dispatch(_PlaywrightStub(), {"action": "wait_for_visible"})
    assert res["success"] is False and res["error"].startswith("未知命令: 'wait_for_visible'。支持: [")
    # 完整名单仍能从 error 里原样读回来
    assert set(ast.literal_eval(res["error"].split("支持: ", 1)[1])) >= {"wait_for", "wait_for_stable", "click"}
    close = _suggestions(res["ai_hint"])
    assert "wait_for" in close and "wait_for_visible" not in close and len(close) <= 5


@pytest.mark.parametrize("action", ["zzzzzz", ""])
def test_an_unknown_command_with_nothing_close_has_no_hint(action):
    res = _dispatch(_PlaywrightStub(), {"action": action})
    assert res["success"] is False and "ai_hint" not in res


@pytest.mark.parametrize("action", [None, 123, True])
def test_a_command_name_that_is_not_a_string_is_still_an_unknown_command(action):
    """命令名写成了别的类型：照常报「未知命令」并带上完整名单，不抛异常。"""
    res = _dispatch(_PlaywrightStub(), {"action": action})
    assert res["success"] is False and f"未知命令: '{action}'。支持: [" in res["error"]


# ── navigate 与交互命令的 timeout（按编号 / 语义点击把它转给取到的那个元素）────────

_COMMANDS = {
    "navigate": {"url": "http://x/"},
    "click": {"selector": "#a"},
    "click_by_id": {"id": 1},
    "find_and_act": {"description": "确定"},
    "click_text": {"text": "确定"},
    "click_nth": {"selector": "#a", "index": 1},
    "type": {"selector": "#a", "text": "x"},
    "fill": {"selector": "#a", "value": "x"},
    "clear": {"selector": "#a"},
    "select": {"selector": "#a", "value": "1"},
    "check": {"selector": "#a"},
    "uncheck": {"selector": "#a"},
    "hover": {"selector": "#a"},
}


def test_the_timeout_list_names_commands_the_dispatcher_knows():
    assert set(_COMMANDS) == PLAYWRIGHT_TIMEOUT_ACTIONS
    assert PLAYWRIGHT_TIMEOUT_ACTIONS <= PAGE_ACTIONS | PAGELESS_ACTIONS


@pytest.mark.parametrize("action", sorted(_COMMANDS))
def test_commands_that_own_a_timeout_hand_it_to_playwright_only_when_given(action):
    """名单里的每条命令：带了 timeout 就转给 Playwright 的动作调用（一条命令调几次就转几次），
    不带就不传——沿用 Playwright 的缺省超时。"""
    page = _PlaywrightStub()
    assert _dispatch(page, {"action": action, **_COMMANDS[action]})["success"] is True
    assert page.calls and all("timeout" not in kw for _, kw in page.calls), page.calls

    page = _PlaywrightStub()
    assert _dispatch(page, {"action": action, "timeout": 5000, **_COMMANDS[action]})["success"] is True
    assert page.calls and all(kw.get("timeout") == 5000 for _, kw in page.calls), page.calls


@pytest.mark.parametrize("command", [{"action": "click", "selector": "#a"},
                                     {"action": "navigate", "url": "http://x/"},
                                     {"action": "click_by_id", "id": 1},
                                     {"action": "find_and_act", "description": "确定"}],
                         ids=["click", "navigate", "click_by_id", "find_and_act"])
@pytest.mark.parametrize("timeout", [0, -5, "5000", True, [5000]])
def test_a_malformed_timeout_is_reported_in_one_line(command, timeout):
    page = _PlaywrightStub()
    res = _dispatch(page, {**command, "timeout": timeout})
    assert res == {"success": False, "error": "timeout 需为正数（毫秒）"}
    assert page.calls == []                        # 没有落到 Playwright 上


def test_a_fractional_timeout_is_handed_to_playwright_as_is():
    page = _PlaywrightStub()
    assert _dispatch(page, {"action": "click", "selector": "#a", "timeout": 2500.5})["success"] is True
    assert page.calls == [("click", {"button": "left", "click_count": 1, "delay": 0, "timeout": 2500.5})]
    page = _PlaywrightStub()
    assert _dispatch(page, {"action": "navigate", "url": "http://x/", "timeout": 2500.5})["success"] is True
    assert page.calls == [("goto", {"wait_until": "networkidle", "timeout": 2500.5})]


# ── 截图 ────────────────────────────────────────────────────────

class _ShotStub:
    """替身页 / 替身元素：screenshot 记下参数，给了 path 就落一个假文件。"""

    def __init__(self) -> None:
        self.shots: list[dict] = []

    async def screenshot(self, **kwargs):
        self.shots.append(kwargs)
        if kwargs.get("path"):
            Path(kwargs["path"]).write_bytes(b"fake-img")
        return b"fake-img"


class _ElementPage(_ShotStub):
    def __init__(self) -> None:
        super().__init__()
        self.el = _ShotStub()

    async def wait_for_selector(self, selector, **kw):
        return self.el


@pytest.mark.parametrize("given, final, image_type", [
    ("shot.jpg", "shot.jpg", "jpeg"), ("shot.jpeg", "shot.jpeg", "jpeg"), ("shot.JPG", "shot.JPG", "jpeg"),
    ("shot.PNG", "shot.PNG", "png"), ("shot", "shot.png", "png"), ("shot.webp", "shot.png", "png"),
])
def test_screenshot_decides_the_format_from_the_path_suffix(tmp_path: Path, given, final, image_type):
    """经 _dispatch 调 screenshot 不传 image_type：.jpg / .jpeg 出 JPEG，其余出 PNG。后缀已经是
    这种格式的写法就沿用调用方给的路径，没有后缀或对不上才补 / 改。"""
    page = _ShotStub()
    res = _dispatch(page, {"action": "screenshot", "path": str(tmp_path / given), "full_page": False})
    assert res["success"] is True and res["path"] == str(tmp_path / final)
    assert page.shots[-1]["type"] == image_type


@pytest.mark.parametrize("given, image_type, final", [
    ("shot.jpg", "png", "shot.png"), ("shot.png", "jpeg", "shot.jpeg"), ("shot", "jpeg", "shot.jpeg"),
])
def test_an_explicit_image_type_rewrites_a_mismatching_suffix(tmp_path: Path, given, image_type, final):
    page = _ShotStub()
    res = _dispatch(page, {"action": "screenshot", "path": str(tmp_path / given), "image_type": image_type})
    assert res["path"] == str(tmp_path / final) and page.shots[-1]["type"] == image_type
    bad = _dispatch(page, {"action": "screenshot", "path": str(tmp_path / "x.png"), "image_type": "gif"})
    assert bad["success"] is False and bad["error"] == "image_type 仅支持 png | jpeg"


def test_an_element_screenshot_forwards_scale_and_return_base64(tmp_path: Path):
    """元素截图（screenshot + selector）与整页截图同一套参数：scale 生效，return_base64 同时带图。"""
    page = _ElementPage()
    out = str(tmp_path / "card.jpeg")
    res = _dispatch(page, {"action": "screenshot", "selector": "#card", "path": out,
                           "scale": "css", "return_base64": True})
    assert res["success"] is True and res["path"] == out
    assert res["base64"] == "ZmFrZS1pbWc="            # b"fake-img" 的 base64
    assert page.el.shots[-1]["type"] == "jpeg" and page.el.shots[-1]["scale"] == "css"

    res = _dispatch(page, {"action": "screenshot", "selector": "#card"})
    assert res == {"success": True, "base64": "ZmFrZS1pbWc="}
    assert "scale" not in page.el.shots[-1] and "path" not in page.el.shots[-1]
