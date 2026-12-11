"""会话模型、空闲回收与维护态/启动配置单测共用的测试台架与夹具。

由 test_session_model / test_session_recycling / test_maintenance_and_launch_config
共用：FakePage / FakeContext / FakeProxy 替身、AppState 工厂、请求替身与进程树空登记夹具。
"""
import asyncio
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import app_state  # noqa: E402
from browser_agent import proc_tree  # noqa: E402
from browser_agent import records  # noqa: E402
from browser_agent import routes  # noqa: E402
from browser_agent.app_state import AppState, DEFAULT_SESSION  # noqa: E402


@pytest.fixture(autouse=True)
def _no_registered_tree(monkeypatch):
    """每个用例从「没有登记任何浏览器树」开始（进程表本身由 conftest 全局替身）。"""
    monkeypatch.setattr(records, "_tree", records.empty_tree())


class FakePage:
    def __init__(self, ctx):
        self.context = ctx

    async def close(self):
        pass


class FakeContext:
    def __init__(self, name):
        self.name = name
        self.closed = False

    async def new_page(self):
        return FakePage(self)

    async def close(self):
        self.closed = True


class FakeProxy:
    """BrowserProxy 最小替身：只实现会话管理用到的接口。

    与真实 BrowserProxy 同一套约定：登记会话不建页；new_isolated_context 只建
    context；ensure_page 经 _register_page 建页并把当前操作目标切过去。
    """

    def __init__(self):
        self._contexts = {}
        self._pages = {}
        self._active_tab = None
        self.stopped = False
        # 与真实 BrowserProxy 对齐的属性（server 直连访问，不再 getattr 兜底）
        self.mode = "managed"
        self._shared_default_context = False
        self._adopted_tabs = set()
        self._adopted_users = {}       # 收养页键 → 这一批里在用它的会话

    def _tab(self):
        return self._active_tab

    @property
    def _page(self):
        return self._pages.get(self._active_tab)   # 与真实 BrowserProxy 的回退一致：只认登记着的页

    def _set_current_tab(self, key):
        if key is not None:
            self._active_tab = key

    def _begin_batch(self, sid, tab):
        self._active_tab = tab

    def _purge_tab_state(self, key):
        pass

    def is_browser_open(self):
        return not self.stopped

    async def new_isolated_context(self, name, profile=None):
        if name in self._contexts or name in self._pages:
            return {"ok": False, "error": f"名称 '{name}' 已被占用"}
        ctx = FakeContext(name)
        self._contexts[name] = ctx
        return {"ok": True, "name": name, "context": ctx, "profile": profile}

    async def new_isolated_session(self, name):
        res = await self.new_isolated_context(name)
        if not res.get("ok", True):
            return res
        # 与真实 proxy 一致：隔离会话初始页用裸会话名做键（后续 tab 才带 :: 前缀）
        self._pages[name] = FakePage(res["context"])
        self._active_tab = name
        return {"ok": True, "name": name}

    async def new_shared_session(self, name):
        ctx = self._contexts.get("default")
        self._pages[name] = FakePage(ctx)
        self._active_tab = name
        return {"ok": True, "name": name}

    async def _register_page(self, context, key, label=""):
        page = FakePage(context)
        self._pages[key] = page
        self._active_tab = key
        return page

    async def _unregister_page(self, key, close):
        page = self._pages.pop(key, None)
        if page is not None and close:
            await page.close()
        self._adopted_tabs.discard(key)

    def _setup_health_listeners(self, page):
        pass

    async def stop(self):
        self.stopped = True
        return True               # 与真实 BrowserProxy.stop 同契约：True = 干净关闭


def _make_state(monkeypatch=None):
    """已启动浏览器（FakeProxy + default 会话）的 AppState。

    default 会话带一页：模拟「这个会话已经用过页面」的常见起点；其余会话照真实
    行为——只登记，到第一条用到页面的命令才建页。
    """
    s = AppState()
    proxy = FakeProxy()
    default_ctx = FakeContext("default")
    proxy._contexts["default"] = default_ctx
    proxy._pages["default"] = FakePage(default_ctx)
    proxy._active_tab = "default"
    s.proxy = proxy

    async def _noop_ensure(launch=None):
        return False              # 浏览器已在运行：带入的实例级配置未被采用

    if monkeypatch is not None:
        monkeypatch.setattr(s, "ensure_proxy", _noop_ensure)
    else:
        s.ensure_proxy = _noop_ensure
    # 与生产路径一致：DEFAULT 会话落在共享 default context（user 模式）
    s._register_session(DEFAULT_SESSION, context_mode="user")
    return s


def run(coro):
    return asyncio.run(coro)


def _record_calls(sink: list, what: str):
    async def _record(self):
        sink.append(what)
    return _record


class _FakeReq:
    """aiohttp 请求替身：与真实请求同一接口——read() 返回请求体字节（无请求体 → b""）。"""

    path = "/run"
    method = "POST"

    def __init__(self, body=None):
        self._raw = b"" if body is None else json.dumps(body).encode("utf-8")

    async def read(self):
        return self._raw


class _LiveBrowser:
    def is_connected(self):
        return True


def _proxy_with_pages(pages: dict, adopted: set, times: dict):
    """真实 BrowserProxy + 假页面（close_idle_tabs / _unregister_page 是真实现）。"""
    from browser_agent.proxy import BrowserProxy
    p = BrowserProxy()
    p._browser = _LiveBrowser()
    ctx = FakeContext("c")
    for key in pages:
        p._pages[key] = pages[key] or FakePage(ctx)
    p._adopted_tabs = set(adopted)
    p._tab_last_used = dict(times)
    return p


def _post_session_start(body):
    return asyncio.run(routes.handle_session_start(_FakeReq(body)))


class _Abort(Exception):
    pass


class _LaunchedProxy(FakeProxy):
    """ensure_proxy 成功路径需要的最小替身：带 start()，启动后只有 default context。"""

    def __init__(self, **kwargs):
        super().__init__()
        self._contexts["default"] = FakeContext("default")

    async def start(self):
        pass


class _AttachedProxy(_LaunchedProxy):
    mode = "attach"          # 连的是用户的浏览器：不归我们回收


def _launch_with(monkeypatch, proxy_cls, snapshot):
    """走一遍真实的 ensure_proxy（成功路径），进程表用给定的快照替代。"""
    state = AppState()
    monkeypatch.setattr(app_state, "STATE", state)
    monkeypatch.setattr(app_state, "BrowserProxy", proxy_cls)
    monkeypatch.setattr(proc_tree, "snapshot_tree", lambda server_pid: dict(snapshot))
    asyncio.run(state.ensure_proxy())
    return state
