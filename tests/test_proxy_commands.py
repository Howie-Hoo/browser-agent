"""proxy 命令面单测（吸收能力）— click_xy / scroll direction / 调试端口防护 /
dispatch 接线。用假页面替身直调真实 BrowserProxy 方法，不起服务不开浏览器。
运行：pytest tests/test_proxy_commands.py -q
"""
import asyncio
import base64
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent.proxy import BrowserProxy  # noqa: E402
from browser_agent import proxy  # noqa: E402
from browser_agent import proxy_lifecycle  # noqa: E402  浏览器生命周期（沙箱判定在这里）
from fakes import make_fake_browser  # noqa: E402


class FakeMouse:
    def __init__(self):
        self.calls = []

    async def move(self, x, y, steps=None):
        self.calls.append(("move", x, y))

    async def down(self, button="left"):
        self.calls.append(("down", button))

    async def up(self, button="left"):
        self.calls.append(("up", button))


class FakeRoute:
    """route.abort() 替身：记录被拦截。"""

    def __init__(self):
        self.aborted = 0

    async def abort(self):
        self.aborted += 1


class FakePage:
    def __init__(self):
        self.mouse = FakeMouse()
        self.routes = {}
        self.eval_scripts = []

    async def route(self, pattern, handler):
        self.routes[pattern] = handler

    async def evaluate(self, script, *args, **kwargs):
        self.eval_scripts.append(script)
        return 0

    async def wait_for_timeout(self, ms):
        pass


def _proxy_with_page() -> tuple:
    p = BrowserProxy()
    page = FakePage()
    p._pages = {"default": page}
    return p, page


# ── click_xy ───────────────────────────────────────────────

def test_click_xy_sends_move_down_up_sequence():
    p, page = _proxy_with_page()
    res = asyncio.run(p.click_xy(120, 80))
    assert res["ok"] and res["clicked"] and res["click_count"] == 1
    assert page.mouse.calls == [("move", 120, 80), ("down", "left"), ("up", "left")]


def test_click_xy_multi_click_and_button():
    p, page = _proxy_with_page()
    res = asyncio.run(p.click_xy(10, 20, button="right", click_count=2))
    assert res["click_count"] == 2 and res["button"] == "right"
    kinds = [c[0] for c in page.mouse.calls]
    assert kinds == ["move", "down", "up", "down", "up"]


def test_click_xy_rejects_bad_coordinates():
    p, page = _proxy_with_page()
    for bad in (-1, 5), ("a", 5), (float("nan"), 5), (5, None):
        res = asyncio.run(p.click_xy(*bad))
        assert res["ok"] is False and "坐标" in res["error"]
    assert page.mouse.calls == []  # 校验失败不发事件


def test_dispatch_wires_click_xy():
    p, page = _proxy_with_page()
    p._begin_batch("s", "default")
    res = asyncio.run(p._dispatch({"action": "click_xy", "x": 33, "y": 44}))
    assert res["ok"]
    assert page.mouse.calls[0] == ("move", 33, 44)


# ── scroll direction ───────────────────────────────────────

def test_scroll_direction_bottom_and_top():
    p, page = _proxy_with_page()
    asyncio.run(p.scroll(direction="bottom"))
    bottom = next(s for s in page.eval_scripts if "scrollHeight" in s)
    assert "documentElement" in bottom, "standards 页面 body 可能不是滚动容器，须取两者较大值"
    page.eval_scripts.clear()
    asyncio.run(p.scroll(direction="top"))
    assert any("scrollTo(0, 0)" in s for s in page.eval_scripts)


def test_scroll_direction_invalid_rejected_without_eval():
    p, page = _proxy_with_page()
    res = asyncio.run(p.scroll(direction="middle"))
    assert res["ok"] is False and "direction" in res["error"]
    assert page.eval_scripts == []


def test_scroll_default_still_uses_scroll_by():
    p, page = _proxy_with_page()
    asyncio.run(p.scroll(y=300))
    assert any("scrollBy(0, 300)" in s for s in page.eval_scripts)


def test_dispatch_wires_scroll_direction():
    p, page = _proxy_with_page()
    p._begin_batch("s", "default")
    res = asyncio.run(p._dispatch({"action": "scroll", "direction": "bottom"}))
    assert res["ok"] and res["direction"] == "bottom"
    assert any("scrollHeight" in s for s in page.eval_scripts)


# ── 调试端口防护 ──────────────────────────────────────────

def test_guard_debug_port_registers_both_hosts_and_aborts():
    p, page = _proxy_with_page()
    p._attached_port = 39999
    asyncio.run(p._guard_debug_port(page))
    assert set(page.routes) == {"http://127.0.0.1:39999/**",
                                "http://localhost:39999/**"}
    route = FakeRoute()
    for handler in page.routes.values():
        asyncio.run(handler(route))
    assert route.aborted == 2  # 两条模式都真实拦截


def test_guard_debug_port_noop_without_port():
    p, page = _proxy_with_page()
    p._attached_port = None
    asyncio.run(p._guard_debug_port(page))
    assert page.routes == {}


def test_guard_mount_failure_does_not_raise():
    class BadPage(FakePage):
        async def route(self, pattern, handler):
            raise RuntimeError("route unavailable")

    p = BrowserProxy()
    bad = BadPage()
    p._attached_port = 12345
    asyncio.run(p._guard_debug_port(bad))  # 不抛 = 防护尽力而为


# ── search_local 经 dispatch 全链接线 ─────────────────────

@pytest.fixture
def fake_browser(tmp_path, monkeypatch):
    return make_fake_browser(
        tmp_path, monkeypatch, name="Fake",
        bookmarks=[{"type": "url", "name": "内部门户",
                    "url": "https://portal.internal/x"}],
        history={"Default": [("https://h.com/1", "门户日志", 3, time.time())]})


def test_dispatch_search_local_full_chain(fake_browser):
    p = BrowserProxy()
    p._begin_batch("s", "default")
    res = asyncio.run(p._dispatch({"action": "search_local",
                                   "keywords": "门户", "limit": 5}))
    assert res["ok"], res
    assert res["counts"]["bookmarks"] == 1 and res["counts"]["history"] == 1
    assert res["searched"] == [{"browser": "Fake", "profiles": ["Default"]}]


def test_dispatch_search_local_bad_params_reported(fake_browser):
    p = BrowserProxy()
    p._begin_batch("s", "default")
    res = asyncio.run(p._dispatch({"action": "search_local", "only": "web"}))
    assert res["ok"] is False and "only" in res["error"]


def test_dispatch_search_local_keyword_alias_param(fake_browser):
    p = BrowserProxy()
    p._begin_batch("s", "default")
    res = asyncio.run(p._dispatch({"action": "search_local", "keyword": "门户日志"}))
    assert res["ok"] and res["counts"]["history"] == 1


def test_click_xy_rejects_bad_delay_and_count():
    p, page = _proxy_with_page()
    for bad in [{"delay": -1}, {"delay": "x"}, {"click_count": True}]:
        res = asyncio.run(p.click_xy(5, 5, **bad))
        assert res["ok"] is False and "非负整数" in res["error"]
    assert page.mouse.calls == []


# ── go_back / upload_file 多文件 / screenshot 参数 / list_frames / 隔离求值 ──

class FakeNavPage(FakePage):
    def __init__(self, has_history=True):
        super().__init__()
        self.has_history = has_history
        self.back_calls = []
        self.url = "https://a.example/prev" if has_history else "https://a.example/cur"

    async def go_back(self, wait_until=None):
        self.back_calls.append(wait_until)
        return True if self.has_history else None


class FakeUploadPage(FakePage):
    def __init__(self):
        super().__init__()
        self.uploads = []

    async def set_input_files(self, selector, files):
        self.uploads.append((selector, files))


class FakeShotPage(FakePage):
    def __init__(self):
        super().__init__()
        self.shots = []

    async def screenshot(self, **kwargs):
        self.shots.append(kwargs)
        return b"img-bytes"


def test_go_back_with_and_without_history():
    p = BrowserProxy()
    page = FakeNavPage(has_history=True)
    p._pages = {"default": page}
    res = asyncio.run(p.go_back())
    assert res["ok"] and res["went_back"] and page.back_calls == ["load"]
    p2 = BrowserProxy()
    page2 = FakeNavPage(has_history=False)
    p2._pages = {"default": page2}
    res2 = asyncio.run(p2.go_back())
    assert res2["ok"] and res2["went_back"] is False and "没有可后退" in res2["note"]


def test_dispatch_wires_go_back():
    p = BrowserProxy()
    page = FakeNavPage()
    p._pages = {"default": page}
    p._begin_batch("s", "default")
    res = asyncio.run(p._dispatch({"action": "go_back"}))
    assert res["ok"] and page.back_calls == ["load"]


def test_upload_file_accepts_single_and_list():
    p = BrowserProxy()
    page = FakeUploadPage()
    p._pages = {"default": page}
    assert asyncio.run(p.upload_file("input[type=file]", "/a.png"))["files"] == 1
    res = asyncio.run(p.upload_file("input[type=file]", ["/a.png", "/b.png"]))
    assert res["ok"] and res["files"] == 2
    assert page.uploads[1] == ("input[type=file]", ["/a.png", "/b.png"])


def test_upload_file_rejects_bad_input():
    p = BrowserProxy()
    page = FakeUploadPage()
    p._pages = {"default": page}
    for bad in ([], True, ["/a.png", 5]):
        res = asyncio.run(p.upload_file("input", bad))
        assert res["ok"] is False and "files" in res["error"]
    assert page.uploads == []


def test_screenshot_passes_type_quality_scale():
    p = BrowserProxy()
    page = FakeShotPage()
    p._pages = {"default": page}
    asyncio.run(p.screenshot(image_type="jpeg", quality=60, scale="css"))
    kw = page.shots[-1]
    assert kw["type"] == "jpeg" and kw["quality"] == 60 and kw["scale"] == "css"
    assert kw["full_page"] is True  # 无 clip 时默认全页
    asyncio.run(p.screenshot(clip={"x": 0, "y": 0, "width": 10, "height": 10}))
    kw2 = page.shots[-1]
    assert "full_page" not in kw2 and kw2["clip"]["width"] == 10
    assert kw2["type"] == "png" and "quality" not in kw2


def test_screenshot_rejects_bad_image_type():
    p = BrowserProxy()
    p._pages = {"default": FakeShotPage()}
    res = asyncio.run(p.screenshot(image_type="webp"))
    assert res["ok"] is False


class _FakeFrameEl:
    def __init__(self, attrs):
        self._attrs = attrs

    async def get_attribute(self, name):
        return self._attrs.get(name)


class FakeFrame:
    def __init__(self, name, url, parent, attrs=None):
        self.name, self.url, self.parent_frame = name, url, parent
        self._attrs = attrs or {}

    async def frame_element(self):
        return _FakeFrameEl(self._attrs)


class FakeFramesPage(FakePage):
    def __init__(self, frames):
        super().__init__()
        self._main = FakeFrame("main", "https://top.example", None)
        self.frames = [self._main] + frames

    @property
    def main_frame(self):
        return self._main


def test_list_frames_lists_direct_children_only():
    inner = FakeFrame("inner", "https://nested.example", "not-main-marker")
    child = FakeFrame("pay", "https://pay.example", None,
                      {"id": "pay", "src": "https://pay.example/x"})
    child.parent_frame = "MAIN"  # 占位，构造后替换
    page = FakeFramesPage([])
    child.parent_frame = page.main_frame
    inner.parent_frame = child           # 嵌套：不是主文档直系，不应出现
    page.frames.append(child)
    page.frames.append(inner)
    p = BrowserProxy()
    p._pages = {"default": page}
    res = asyncio.run(p.list_frames())
    assert res["ok"] and res["count"] == 1
    f = res["frames"][0]
    assert f["index"] == 0 and f["name"] == "pay" and f["url"].startswith("https://pay")
    assert f["id"] == "pay" and f["src"] == "https://pay.example/x"
    assert res["in_frame"] is False


def test_list_frames_marks_active_frame_context():
    page = FakeFramesPage([])
    p = BrowserProxy()
    p._pages = {"default": page}
    frame = FakeFrame("f", "https://inframe.example", page.main_frame)
    p._frames["default"] = frame
    res = asyncio.run(p.list_frames())
    assert res["in_frame"] is True and res["current_frame_url"] == "https://inframe.example"


def test_dispatch_wires_list_frames():
    p = BrowserProxy()
    p._pages = {"default": FakeFramesPage([])}
    p._begin_batch("s", "default")
    res = asyncio.run(p._dispatch({"action": "list_frames"}))
    assert res["ok"] and "主文档没有直接 iframe" in res["ai_hint"]


class FakeCdpSession:
    def __init__(self, script_result=None, exception=None):
        self.sent = []
        self.detached = False
        self._script_result = script_result or {"result": {"type": "string", "value": "clean"}}
        self._exception = exception

    async def send(self, method, params=None):
        self.sent.append(method)
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "F1"}}}
        if method == "Page.createIsolatedWorld":
            return {"executionContextId": 77}
        if method == "Runtime.evaluate":
            assert params.get("contextId") == 77 and params.get("awaitPromise") is True
            if self._exception:
                return {"exceptionDetails": {"text": "boom",
                                             "exception": {"description": "boom\n at x"}}}
            return self._script_result
        raise AssertionError(f"unexpected {method}")

    async def detach(self):
        self.detached = True


class FakeCdpContext:
    def __init__(self, session):
        self._session = session

    async def new_cdp_session(self, page):
        return self._session


class FakeEvalPage(FakePage):
    def __init__(self, session):
        super().__init__()
        self.context = FakeCdpContext(session)


def test_eval_js_isolated_roundtrip_and_detach():
    session = FakeCdpSession()
    p = BrowserProxy()
    p._pages = {"default": FakeEvalPage(session)}
    res = asyncio.run(p.eval_js("document.title", isolated=True))
    assert res["value"] == "clean" and res["value_type"] == "string"
    assert session.detached is True
    assert session.sent == ["Page.getFrameTree", "Page.createIsolatedWorld",
                            "Runtime.evaluate"]


def test_eval_js_isolated_reports_js_exception():
    session = FakeCdpSession(exception=True)
    p = BrowserProxy()
    p._pages = {"default": FakeEvalPage(session)}
    res = asyncio.run(p.eval_js("throw 1", isolated=True))
    assert res["ok"] is False and res["error"] == "boom"
    assert session.detached is True


def test_dispatch_wires_eval_isolated_flag():
    session = FakeCdpSession()
    p = BrowserProxy()
    p._pages = {"default": FakeEvalPage(session)}
    p._begin_batch("s", "default")
    res = asyncio.run(p._dispatch({"action": "eval_js", "script": "1", "isolated": True}))
    assert res["value"] == "clean" and session.detached


def test_go_back_operates_main_page_and_exits_frame_context():
    """switch_frame 后 go_back：作用于主文档（Frame 无 go_back）并清除 frame 上下文。"""
    p = BrowserProxy()
    page = FakeNavPage()
    p._pages = {"default": page}
    p._begin_batch("s", "default")

    class _Frame:
        url = "https://frame.example"

    p._frames["default"] = _Frame()
    res = asyncio.run(p._dispatch({"action": "go_back"}))
    assert res["ok"] and res["went_back"]
    assert "default" not in p._frames, "导航后 iframe 上下文必须失效清除"


def test_eval_isolated_rejects_selector():
    p = BrowserProxy()
    p._pages = {"default": FakeEvalPage(FakeCdpSession())}
    res = asyncio.run(p.eval_js("this.value", selector="#x", isolated=True))
    assert res["ok"] is False and "selector" in res["error"]


def test_screenshot_infers_type_from_path(tmp_path):
    """image_type 缺省时按后缀推断：.jpeg → jpeg，无后缀 → png。"""
    p = BrowserProxy()
    page = FakeShotPage()
    p._pages = {"default": page}
    asyncio.run(p.screenshot(path=str(tmp_path / "shot.jpeg"), full_page=False))
    assert page.shots[-1]["type"] == "jpeg"
    asyncio.run(p.screenshot(path=str(tmp_path / "plain"), full_page=False))
    assert page.shots[-1]["type"] == "png"


# ── clip_screenshot 缺省路径：报告目录，而非服务进程 cwd 下的相对 temp/ ──

def _write_bytes(path: str, data: bytes) -> None:
    with open(path, "wb") as f:
        f.write(data)


class FakeClipLocator:
    def __init__(self, page: "FakeClipPage") -> None:
        self._page = page

    async def count(self) -> int:
        return self._page.match_count

    @property
    def first(self) -> "FakeClipLocator":
        return self

    async def screenshot(self, path: str = None, **kwargs) -> None:  # type: ignore[assignment]
        _write_bytes(path, b"clip-bytes")
        self._page.clip_paths.append(path)


class FakeClipPage(FakePage):
    def __init__(self, match_count: int = 1) -> None:
        super().__init__()
        self.match_count = match_count
        self.clip_paths: list = []

    def locator(self, selector: str) -> FakeClipLocator:
        return FakeClipLocator(self)


def _clip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **kwargs) -> tuple:
    """在 tmp_path 下跑一次 clip_screenshot，返回 (结果, page)。"""
    monkeypatch.chdir(tmp_path)
    p = BrowserProxy()
    page = FakeClipPage()
    p._pages = {"default": page}
    return asyncio.run(p.clip_screenshot("#signup", **kwargs)), page


def test_clip_screenshot_defaults_to_report_dir(tmp_path: Path,
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    """不传 path：落报告目录（认 BROWSER_AGENT_REPORT_DIR，返回绝对路径）——
    旧版写相对路径 temp/，落点随服务进程启动目录漂移，也不认环境变量覆盖。"""
    monkeypatch.setenv("BROWSER_AGENT_REPORT_DIR", "rel-reports")
    res, page = _clip(tmp_path, monkeypatch)
    assert res["ok"] is True and res["path"] == page.clip_paths[0]
    assert res["path"] == os.path.join(os.getcwd(), "rel-reports", os.path.basename(res["path"]))
    assert os.path.isfile(res["path"])
    assert os.path.basename(res["path"]).startswith("clip_")
    assert base64.b64decode(res["screenshot_base64"]) == b"clip-bytes"
    assert not (tmp_path / "temp").exists()  # 不再在 cwd 下凭空造 temp/


def test_clip_screenshot_explicit_path_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BROWSER_AGENT_REPORT_DIR", "rel-reports")
    target = str(tmp_path / "explicit.png")
    res, page = _clip(tmp_path, monkeypatch, path=target)
    assert res["ok"] is True and page.clip_paths == [target]
    assert not (tmp_path / "rel-reports").exists()  # 显式路径时不碰报告目录


def test_clip_screenshot_explicit_relative_path_returns_absolute(tmp_path: Path,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    """调用方给相对路径：仍按服务进程 cwd 写入，但返回绝对路径——落盘产物路径
    一律绝对路径，另一个目录里的 agent 不能按自己的 cwd 去找。"""
    monkeypatch.setenv("BROWSER_AGENT_REPORT_DIR", "rel-reports")
    res, page = _clip(tmp_path, monkeypatch, path="shots/btn.png")
    expected = os.path.join(os.getcwd(), "shots", "btn.png")
    assert os.path.isabs(expected)
    assert res["path"] == expected == page.clip_paths[0] and os.path.isfile(expected)


def test_screenshot_relative_path_returns_absolute(tmp_path: Path,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    p = BrowserProxy()
    page = FakeShotPage()
    p._pages = {"default": page}
    res = asyncio.run(p.screenshot(path="out/shot.png", full_page=False))
    expected = os.path.join(os.getcwd(), "out", "shot.png")
    assert os.path.isabs(expected)
    assert res == {"path": expected} and page.shots[-1]["path"] == expected


def test_clip_screenshot_missing_element_reports_hint(tmp_path: Path,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    p = BrowserProxy()
    page = FakeClipPage(match_count=0)
    p._pages = {"default": page}
    res = asyncio.run(p.clip_screenshot("#nope"))
    assert res["ok"] is False and "不存在" in res["error"] and "ai_hint" in res
    assert page.clip_paths == []


# ── Chromium 启动参数：沙箱默认开启、代理认证 ──────────────

class _FakeChromium:
    """playwright.chromium.launch 的替身：记录每次启动参数；可让第一次以指定错误失败。"""

    def __init__(self, fail_first_with: str = ""):
        self.launches = []
        self.fail_first_with = fail_first_with

    async def launch(self, **kwargs):
        self.launches.append(kwargs)
        if self.fail_first_with and len(self.launches) == 1:
            raise RuntimeError(self.fail_first_with)
        return SimpleNamespace(
            new_context=_async_value("CTX"), on=lambda *a, **k: None)


def _async_value(value):
    async def _get(**kwargs):
        return value
    return _get


def test_sandbox_is_on_by_default() -> None:
    """此前启动参数里恒带 --no-sandbox 且从未写进文档：访问任意网站的服务关掉沙箱，
    等于把用户权限交给一个被攻破的渲染进程。"""
    args = BrowserProxy()._managed_launch_args()
    assert "--no-sandbox" not in args["args"] and "--disable-dev-shm-usage" in args["args"]
    assert BrowserProxy().sandbox_info() == {"state": "on", "reason": ""}


def test_sandbox_can_be_disabled_explicitly_or_by_root(monkeypatch) -> None:
    p = BrowserProxy(no_sandbox=True)
    assert "--no-sandbox" in p._managed_launch_args()["args"]
    assert p.sandbox_info()["state"] == "off"
    monkeypatch.setattr(proxy_lifecycle, "_running_as_root", lambda: True)
    p = BrowserProxy()
    assert "--no-sandbox" in p._managed_launch_args()["args"]
    assert "root" in p.sandbox_info()["reason"]


def test_proxy_authentication_is_passed_to_the_browser() -> None:
    launch = BrowserProxy(proxy_server="http://proxy:8080", proxy_username="u", proxy_password="p")._managed_launch_args()
    assert launch["proxy"] == {"server": "http://proxy:8080", "username": "u", "password": "p"}
    launch = BrowserProxy(proxy_server="http://proxy:8080")._managed_launch_args()
    assert launch["proxy"] == {"server": "http://proxy:8080"}


@pytest.mark.parametrize("message", [
    "Failed to move to new namespace: PID namespaces supported, but failed: errno = Operation not permitted",
    "No usable sandbox!",
    "Running as root without --no-sandbox is not supported.",
    "socket failed: Operation not permitted  (sandbox)",
])
def test_sandbox_failures_are_recognised(message: str) -> None:
    assert proxy_lifecycle.is_sandbox_failure(RuntimeError(message)) is True


@pytest.mark.parametrize("message", [
    "Executable doesn't exist at /x/chrome-headless-shell",
    "Failed to connect: permission denied",                 # 没有 sandbox 字样：不是沙箱问题
    "net::ERR_CONNECTION_REFUSED at sandbox.example.com",   # 只是网址里带 sandbox
])
def test_other_launch_failures_are_not_mistaken_for_sandbox(message: str) -> None:
    assert proxy_lifecycle.is_sandbox_failure(RuntimeError(message)) is False


def test_sandbox_failure_degrades_with_a_record_and_other_errors_propagate(monkeypatch, isolated_home) -> None:
    sandbox_error = "Failed to move to new namespace: errno = Operation not permitted"
    p = BrowserProxy()
    p._playwright = SimpleNamespace(chromium=_FakeChromium(fail_first_with=sandbox_error))
    asyncio.run(p._start_managed())
    launches = p._playwright.chromium.launches
    assert ["--no-sandbox" in k["args"] for k in launches] == [False, True]   # 先带沙箱，失败后才降级
    assert p.sandbox_info() == {"state": "degraded", "reason": sandbox_error}

    p = BrowserProxy()
    p._playwright = SimpleNamespace(chromium=_FakeChromium(fail_first_with="Executable doesn't exist"))
    with pytest.raises(RuntimeError, match="Executable doesn't exist"):
        asyncio.run(p._start_managed())
    assert p.sandbox_info()["state"] == "on"                                   # 没有误降级


def test_attach_mode_reports_no_sandbox_state() -> None:
    assert BrowserProxy(mode="attach").sandbox_info() is None


# ── 下载落点：文件名来自网页，不可信 ─────────────────────────

class _FakeDownload:
    def __init__(self, suggested: str):
        self.suggested_filename = suggested
        self.saved_to = None

    async def save_as(self, path):
        self.saved_to = path
        with open(path, "wb") as f:
            f.write(b"payload")


@pytest.mark.parametrize("suggested,expected", [
    ("report.pdf", "report.pdf"),
    ("../../../../tmp/evil.sh", "evil.sh"),                  # ../ 路径穿越
    ("..\\..\\Windows\\system32\\evil.dll", "evil.dll"),     # 反斜杠路径
    ("/etc/passwd", "passwd"),
    ("../../.ssh/authorized_keys", "authorized_keys"),
    ("a/b/c.txt", "c.txt"),
    ('bad:name?', "bad_name_"),
    ("line1\nline2.txt", "line1_line2.txt"),               # 控制字符替换掉
    ("  spaced  name.zip  ", "spaced  name.zip"),
    (".hidden", "hidden"),
    ("", "download"),
    ("../../", "download"),
    ("CON.txt", "_CON.txt"),                                 # Windows 设备名
    ("x" * 300 + ".pdf", "x" * 116 + ".pdf"),                # 限长且保住扩展名
])
def test_download_names_are_sanitised(suggested: str, expected: str) -> None:
    from browser_agent.utils import safe_download_name
    assert safe_download_name(suggested) == expected


def test_download_always_lands_inside_the_downloads_dir(isolated_home, tmp_path) -> None:
    """此前直接拼接网页给的文件名：一个页面就能借下载往下载目录之外的任意位置写文件。"""
    outside = tmp_path / "outside.txt"
    outside.write_text("original", encoding="utf-8")
    p = BrowserProxy()
    dl = _FakeDownload("../../../" + str(tmp_path / "outside.txt"))
    asyncio.run(p._on_download(dl))
    downloads = isolated_home / "downloads"
    assert list(downloads.iterdir()) and dl.saved_to.startswith(str(downloads) + os.sep)
    assert outside.read_text(encoding="utf-8") == "original"       # 目录之外的文件分毫未动
    assert p._downloads == {dl.suggested_filename: dl.saved_to}   # 等待方按页面给的文件名查


def test_download_never_overwrites_an_existing_file(isolated_home) -> None:
    p = BrowserProxy()
    first, second = _FakeDownload("report.pdf"), _FakeDownload("report.pdf")
    asyncio.run(p._on_download(first))
    asyncio.run(p._on_download(second))
    assert os.path.basename(second.saved_to) == "report (2).pdf"
    assert p._downloads == {"report.pdf": second.saved_to}   # 同名以下载落点最新的为准
    assert os.path.isfile(first.saved_to) and os.path.isfile(second.saved_to)
    assert len(list((isolated_home / "downloads").iterdir())) == 2


def test_download_failure_is_logged_not_raised(isolated_home, capsys) -> None:
    """下载事件处理函数里的异常不能漏到事件循环；保存失败要留痕。"""
    class _Broken(_FakeDownload):
        async def save_as(self, path):
            raise OSError("disk full")

    p = BrowserProxy()
    asyncio.run(p._on_download(_Broken("x.bin")))      # 不抛
    assert "disk full" in capsys.readouterr().out and p._downloads == {}
