"""服务生命周期相关单测共用的测试台架与夹具。

由 test_server_startup / test_server_shutdown / test_instance_records /
test_server_lifecycle 共用：BrowserProxy 与请求替身、进程树回收探针、
限时运行器及干净的 AppState 夹具。
"""
import asyncio
import json
import os
import socket
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import app_state  # noqa: E402
from browser_agent import logs  # noqa: E402
from browser_agent import proc_tree  # noqa: E402
from browser_agent import records  # noqa: E402
from browser_agent import shutdown  # noqa: E402
from browser_agent import utils  # noqa: E402

# 一次性的 Playwright profile 目录：绝对路径（Windows 上 "/tmp/…" 不是绝对路径，校验不认）
_PROFILE = os.path.join(tempfile.gettempdir(), "playwright_chromiumdev_profile-x")
TREE = {**proc_tree.empty_tree(), "driver_pid": 900, "browser_pid": 901, "profile_dir": _PROFILE}
HALF = {**proc_tree.empty_tree(), "driver_pid": 11}


class _Page:
    url = "about:blank"

    def __init__(self, context):
        self.context = context


class _FakeProxy:
    """BrowserProxy 最小替身：只实现生命周期用到的接口。"""

    mode = "managed"

    def __init__(self, stop_result=True, stop_raises=None):
        self._contexts = {"default": object()}
        self._pages = {"default": _Page(self._contexts["default"])}
        self._active_tab = "default"
        self._shared_default_context = False
        self._adopted_tabs = set()
        self._adopted_users = {}       # 收养页键 → 这一批里在用它的会话
        self.stop_result, self.stop_raises = stop_result, stop_raises
        self.closed_with = None   # stop() 被调用时，本进程登记的浏览器树

    def is_browser_open(self):
        return self.closed_with is None

    @property
    def _page(self):
        return self._pages["default"]

    def _tab(self):
        return "default"

    def _begin_batch(self, sid, tab):
        pass

    def _set_current_tab(self, key):
        pass

    def _purge_tab_state(self, key):
        pass

    def _in_user_context(self):
        return False

    @property
    def current_url(self):
        return "about:blank"

    async def _register_page(self, context, key, label=""):
        return self._pages.setdefault(key, _Page(context))

    async def start(self):
        pass

    async def stop(self):
        self.closed_with = records.current_tree()
        if self.stop_raises:
            raise self.stop_raises
        return self.stop_result


class _FakeReq:
    """aiohttp 请求替身：与真实请求同一接口——read() 返回请求体字节。"""

    path = "/run"
    method = "POST"

    def __init__(self, body=None):
        self._raw = b"" if body is None else json.dumps(body).encode("utf-8")

    async def read(self):
        return self._raw


def _spy_reap(monkeypatch, reaped=()) -> list:
    """把回收换成记录器（同步——reap_tree 是阻塞函数），返回它见到的每一棵非空登记。"""
    seen = []

    def _record(tree):
        if tree and (tree.get("driver_pid") or tree.get("profile_dir")):   # 空树不算「回收了谁」
            seen.append(tree)
        return list(reaped)
    monkeypatch.setattr(proc_tree, "reap_tree", _record)
    return seen


def _returns(value, events=None, name=""):
    async def _fn(*args, **kwargs):
        if events is not None:
            events.append(name)
        return value
    return _fn


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _run_bounded(coro, timeout: float = 5.0):
    """新事件循环里限时跑完一个协程：卡死（回归）会在这里超时失败，而不是挂死测试进程。"""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(asyncio.wait_for(coro, timeout=timeout))
    finally:
        loop.close()


@pytest.fixture
def fresh_state(monkeypatch, isolated_home):
    """每个用例一份干净的运行态：STATE 换新、浏览器树登记清空、退出收尾复位。"""
    state = app_state.AppState()
    monkeypatch.setattr(app_state, "STATE", state)
    monkeypatch.setattr(records, "_tree", records.empty_tree())
    monkeypatch.setattr(shutdown, "_EXIT_DONE", False)
    monkeypatch.setattr(logs, "_STDOUT_BROKEN", False)
    monkeypatch.setattr(logs, "activate", lambda port: str(isolated_home / "logs" / f"server-{port}.log"))
    return state


class _HalfStarted(_FakeProxy):
    """start() 半途失败——driver 已经起来了。"""

    async def start(self):
        raise RuntimeError("Executable doesn't exist")


def _launch_failing(monkeypatch, state, proxy):
    monkeypatch.setattr(app_state, "BrowserProxy", lambda **kwargs: proxy)
    monkeypatch.setattr(proc_tree, "snapshot_tree", lambda server_pid: dict(HALF))
    monkeypatch.setattr(utils, "check_system_resources", lambda: (True, ""))
    with pytest.raises(RuntimeError):
        asyncio.run(state.ensure_proxy())


def _raises(error):
    async def _fn(*args, **kwargs):
        raise error
    return _fn


def _sync_raises(error):
    def _fn(*args, **kwargs):
        raise error
    return _fn


def _capture(sink):
    async def _execute(commands, *args, **kwargs):
        sink.append((list(commands), args, kwargs))
        return {"ok": True, "steps": [], "screenshots": [], "errors": [], "summary": ""}
    return _execute


def _slow_ensure_proxy(monkeypatch, fresh_state, delay: float = 0.05) -> None:
    """把冷启动换成一个慢动作：真实的冷启动（Chromium 起来 / attach 等用户点授权）会让出
    事件循环几十毫秒到两分钟，别的任务正是在这段时间里插进来。"""
    async def _slow(launch=None):
        await asyncio.sleep(delay)
        return True
    monkeypatch.setattr(fresh_state, "ensure_proxy", _slow)


class _FakeBrowser:
    """playwright Browser 的最小替身：记下事件处理器，close() 时触发 disconnected。"""

    def __init__(self):
        self.handlers: dict = {}

    def on(self, event: str, handler) -> None:
        self.handlers[event] = handler

    async def close(self) -> None:
        self.handlers["disconnected"](self)
