"""browser_agent 会话模型单测 — 单 Chromium 多会话隔离 / 批级排队 / 空闲回收。

用 FakeProxy 注入 AppState（不启动真浏览器/Playwright），覆盖 server 层会话管理逻辑。
零额外依赖：async 用例经 asyncio.run 自驱（无需 pytest-asyncio）。
运行：pytest tests/test_server_sessions.py -q
"""
import asyncio
import json
import os
import sys
import tempfile
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import app_state  # noqa: E402  运行态（AppState / STATE / 浏览器树登记）
from browser_agent import executor  # noqa: E402  命令批执行
from browser_agent import instance  # noqa: E402  实例身份
from browser_agent import logs  # noqa: E402
from browser_agent import routes  # noqa: E402  HTTP 处理函数
from browser_agent import shutdown  # noqa: E402  关停流程
from browser_agent.app_state import AppState, DEFAULT_SESSION  # noqa: E402
from browser_agent import proc_tree  # noqa: E402
from browser_agent import records  # noqa: E402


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


# ── 会话注册与切换 ───────────────────────────────────────


def test_new_session_is_registered_without_a_context_or_a_page():
    """登记会话只登记：不建 context、不建页——连接 / 启动浏览器不会顺手留下空白
    标签页。到第一条用到页面的命令（ensure_page）才在会话自己独占的 context 里开。"""
    state = _make_state()
    sess, created, applied = run(state.ensure_session("task-a", owner="pytest-a"))
    assert created and sess.sid == "task-a" and applied is False
    assert state.has_session("task-a") and not state.has_live_page("task-a")
    assert "task-a" not in state.proxy._contexts and "task-a" not in state.proxy._pages

    assert run(state.ensure_page(sess)) == "task-a"            # 第一次用到：开页
    assert "task-a" in state.proxy._contexts and state.has_live_page("task-a")
    # default 会话 page 与 task-a 的 page 分属不同 context
    assert state.proxy._pages["default"].context is not state.proxy._pages["task-a"].context
    assert run(state.ensure_page(sess)) == "task-a"            # 已有页：原样返回，不再开
    assert len([k for k in state.proxy._pages if k == "task-a" or k.startswith("task-a::")]) == 1


def test_user_and_default_sessions_open_their_page_in_the_shared_context():
    state = _make_state()
    sess, _, _ = run(state.ensure_session("shared-1", context_mode="user"))
    assert run(state.ensure_page(sess)) == "shared-1"
    assert state.proxy._pages["shared-1"].context is state.proxy._contexts["default"]
    assert "shared-1" not in state.proxy._contexts            # user 会话不建自己的 context
    # default 会话自己的那一页沿用历史键 "default"，同样落在 default context
    fresh = AppState()
    fresh.proxy = FakeProxy()
    fresh.proxy._contexts["default"] = FakeContext("default")
    fresh._register_session(DEFAULT_SESSION, context_mode="user")
    assert fresh.sessions[DEFAULT_SESSION].home_tab == "default"
    assert run(fresh.ensure_page(fresh.sessions[DEFAULT_SESSION])) == "default"
    assert fresh.proxy._pages["default"].context is fresh.proxy._contexts["default"]


def test_a_session_whose_pages_are_all_closed_gets_a_fresh_one_on_next_use():
    """页被用户关掉 / 批里 close_tab 之后，下一条用到页面的命令重新开一页——
    不再是「无可用页面」死在那里。"""
    state = _make_state()
    sess, _, _ = run(state.ensure_session("task-a"))
    run(state.ensure_page(sess))
    state.proxy._pages.pop("task-a")                            # 页没了
    assert not state.has_live_page("task-a")
    assert run(state.ensure_page(sess)) == "task-a"
    assert state.has_live_page("task-a") and sess.active_tab == "task-a"


def test_ensure_page_reports_none_when_the_browser_is_gone():
    state = _make_state()
    sess, _, _ = run(state.ensure_session("task-a"))
    state.proxy.stopped = True                                  # 浏览器已断开
    assert run(state.ensure_page(sess)) is None
    assert state.proxy._pages.keys() == {"default"}              # 什么都没建


def test_switch_routes_active_tab_per_session():
    state = _make_state()
    for sid in ("task-a", "task-b"):
        run(state.ensure_session(sid))
        run(state.ensure_page(state.sessions[sid]))
    assert state.switch_to_session("task-a")
    assert state.proxy._active_tab == "task-a"
    assert state.switch_to_session("task-b")
    assert state.proxy._active_tab == "task-b"
    assert state.switch_to_session(DEFAULT_SESSION)
    assert state.proxy._active_tab == "default"


def test_switch_to_a_session_without_a_page_installs_no_route():
    """会话还没有页：装不上路由（返回 False），也不去动别的会话的页。"""
    state = _make_state()
    run(state.ensure_session("task-b"))
    state.proxy._active_tab = "default"
    assert not state.switch_to_session("task-b")
    assert state.proxy._active_tab == "default"


def test_switch_falls_back_within_same_context():
    state = _make_state()
    sess, _, _ = run(state.ensure_session("task-a"))
    run(state.ensure_page(sess))
    # 模拟会话 active tab 被外部关闭：同 context 再开一个 tab，旧键移除
    state.proxy._pages["task-a::tab2"] = FakePage(state.proxy._contexts["task-a"])
    del state.proxy._pages["task-a"]
    assert state.switch_to_session("task-a")
    assert state.proxy._active_tab == "task-a::tab2"


def test_switch_unknown_session_fails():
    state = _make_state()
    assert not state.switch_to_session("no-such-session")


# ── 会话关闭：只关自己，不动他人 ──────────────────────────


def test_close_session_keeps_browser_for_others():
    state = _make_state()
    for sid in ("task-a", "task-b"):
        sess, _, _ = run(state.ensure_session(sid))
        run(state.ensure_page(sess))
    res = run(state.close_session("task-a"))
    assert res["ok"] and "browser_shutdown" not in res
    assert state.proxy is not None and state.proxy.is_browser_open()
    assert "task-a" not in state.proxy._contexts
    assert "task-a" not in state.proxy._pages
    # task-b 完好且仍可切换
    assert state.switch_to_session("task-b")


def _record_calls(sink: list, what: str):
    async def _record(self):
        sink.append(what)
    return _record


def test_closing_a_session_that_never_opened_a_page_closes_nothing(monkeypatch):
    state = _make_state()
    run(state.ensure_session("quiet"))                          # 只跑过不用页的命令
    closed = []
    monkeypatch.setattr(FakePage, "close", _record_calls(closed, "page"))
    monkeypatch.setattr(FakeContext, "close", _record_calls(closed, "context"))
    assert run(state.close_session("quiet"))["ok"]
    assert closed == [] and "quiet" not in state.sessions


def test_close_last_session_shuts_down_browser():
    state = _make_state()
    sess, _, _ = run(state.ensure_session("task-a"))
    run(state.ensure_page(sess))
    # 关 task-a 时 default 会话仍在 → 浏览器保持运行
    res = run(state.close_session("task-a"))
    assert res["ok"] and "browser_shutdown" not in res
    # 关掉最后的 default 会话 → 浏览器随之关闭
    res2 = run(state.close_session(DEFAULT_SESSION))
    assert res2.get("browser_shutdown") is True
    assert state.proxy is None


def test_close_default_session_only_clears_own_pages():
    state = _make_state()
    sess, _, _ = run(state.ensure_session("task-a"))
    run(state.ensure_page(sess))
    res = run(state.close_session(DEFAULT_SESSION))
    assert res["ok"] and "browser_shutdown" not in res
    # default 是 user 模式会话：只关自建页面，共享 context 保留（他人可能仍在用）
    assert "default" not in state.proxy._pages
    assert "default" in state.proxy._contexts
    # task-a 的 context/page 不受影响
    assert "task-a" in state.proxy._pages
    assert state.switch_to_session("task-a")


# ── 空闲回收 ───────────────────────────────────────────


def test_attach_idle_sweep_keeps_connection(monkeypatch):
    """attach 空闲回收：关超时会话的自建标签页，但 CDP 连接保持不断。

    断连需要用户在浏览器里重新授权（Chrome 新式开关），所以回收 ≠ 断连；
    孤儿标签页照样被清理。
    """
    state = _make_state()
    state.config["mode"] = "attach"
    state.proxy.mode = "attach"
    sess, _, _ = run(state.ensure_session("task-a"))
    run(state.ensure_page(sess))
    state.proxy._pages["task-a::tab1"] = FakePage(state.proxy._contexts["task-a"])
    old = time.time() - app_state.IDLE_SHUTDOWN_SEC - 1
    for s in state.sessions.values():
        s.last_active = old
    run(state.idle_recycle())
    # 连接保持：proxy 未 stop、未置空
    assert state.proxy is not None and state.proxy.is_browser_open()
    # 会话与自建标签页已清（孤儿标签页不残留）
    assert not state.sessions
    assert "task-a::tab1" not in state.proxy._pages
    assert "task-a" not in state.proxy._pages


def test_idle_recycle_disabled_by_env_zero(monkeypatch):
    monkeypatch.setenv("BROWSER_AGENT_IDLE_SHUTDOWN_SEC", "0")
    state = _make_state()
    state.config["mode"] = "attach"
    state.proxy.mode = "attach"
    run(state.ensure_session("task-a"))
    for s in state.sessions.values():
        s.last_active = time.time() - 10 ** 6
    run(state.idle_recycle())
    assert state.sessions and state.proxy.is_browser_open()


def test_idle_recycle_closes_browser_when_all_stale():
    state = _make_state()
    run(state.ensure_session("task-a"))
    old = time.time() - app_state.IDLE_SHUTDOWN_SEC - 1
    for s in state.sessions.values():
        s.last_active = old
    run(state.idle_recycle())
    assert state.proxy is None and not state.sessions


def test_idle_recycle_skipped_when_any_active():
    state = _make_state()
    run(state.ensure_session("task-a"))
    sess_b, _, _ = run(state.ensure_session("task-b"))
    old = time.time() - app_state.IDLE_SHUTDOWN_SEC - 1
    state.sessions["task-a"].last_active = old
    sess_b.touch()  # task-b 刚活动过
    run(state.idle_recycle())
    assert state.proxy is not None


# ── 会话锁：同会话串行 / 跨会话并行 ─────────────────────


def test_session_lock_times_out_when_held(monkeypatch):
    """锁被占 → 超时返回 None；释放 → 可获取（失败路径不持有锁）。"""
    monkeypatch.setattr(app_state, "QUEUE_TIMEOUT_SEC", 0.1)

    async def _scenario():
        state = app_state.STATE
        lock = state.session_lock("busy-sid")
        await lock.acquire()  # 模拟该会话的命令批正在执行
        try:
            assert await state._acquire_session_lock("busy-sid") is None
        finally:
            lock.release()
        acquired = await state._acquire_session_lock("busy-sid")
        assert acquired is not None
        acquired.release()

    run(_scenario())


def test_session_locks_are_per_session():
    """不同会话各持各的锁：A 持锁不阻塞 B（跨会话并行的前提）。"""

    async def _scenario():
        state = app_state.STATE
        a = await state._acquire_session_lock("sid-a")
        try:
            b = await state._acquire_session_lock("sid-b", timeout_sec=0.2)
            assert b is not None, "A 会话持锁不应阻塞 B 会话"
            b.release()
        finally:
            a.release()

    run(_scenario())


def test_session_lock_zero_timeout_means_direct(monkeypatch):
    """QUEUE_TIMEOUT_SEC=0 → 直取模式（不做超时控制），空闲锁立即获取。"""
    monkeypatch.setattr(app_state, "QUEUE_TIMEOUT_SEC", 0)

    async def _scenario():
        state = app_state.STATE
        acquired = await state._acquire_session_lock("direct-sid")
        assert acquired is not None
        acquired.release()

    run(_scenario())


# ── 兼容性：不带 session_id 的旧客户端 ──────────────────


def test_sid_from_body_defaults_to_default():
    assert routes._sid_from_body({}) == DEFAULT_SESSION
    assert routes._sid_from_body({"session_id": ""}) == DEFAULT_SESSION
    assert routes._sid_from_body({"session_id": "task-a"}) == "task-a"


# ── 路由 ContextVar：wait_for 子任务写必须回传（Python ≥3.10 一致）──


def test_router_survives_wait_for_child_task():
    """asyncio.wait_for 在 py<3.12 把协程包进子任务（复制上下文，ContextVar.set
    不回传）——router 是可变字典，子任务复制的是引用，写必须对外层可见。"""
    import asyncio
    from browser_agent.proxy import BrowserProxy

    proxy = BrowserProxy()

    async def _switch_inside_wait_for():
        async def _do():
            proxy._set_current_tab("new-tab")
        await asyncio.wait_for(_do(), timeout=1)

    async def _scenario():
        proxy._current_tab.set({"tab": "old-tab", "sid": "s1"})
        assert proxy._tab() == "old-tab"
        await _switch_inside_wait_for()
        assert proxy._tab() == "new-tab", "wait_for 子任务内的切页未回传外层批任务"
        assert proxy._router_sid() == "s1"

    run(_scenario())


def test_dispatch_namespaces_tab_commands():
    """标签页命名空间化在 dispatch 咽喉点：主循环/loop/降级链/login_commands 全覆盖。
    switch_tab 查不到时错误信息里的键必须是 sid::name——证明改写已生效。"""
    from browser_agent.proxy import BrowserProxy

    proxy = BrowserProxy()
    proxy._begin_batch("s1", "default")
    res = run(proxy._dispatch({"action": "switch_tab", "name": "x"}))
    assert res["ok"] is False and "s1::x" in res["error"], res
    # 无会话上下文（router 无 sid）时不改写——直连 API 行为不变
    proxy2 = BrowserProxy()
    res2 = run(proxy2._dispatch({"action": "switch_tab", "name": "x"}))
    assert res2["ok"] is False and "s1::" not in res2["error"]


def test_batch_isolated_context_reclaimed_on_session_close():
    """批内 new_isolated_session 建的 context（sid::name 键）随会话关闭回收。"""
    state = _make_state()
    run(state.ensure_session("iso-batch"))
    # 模拟批内建立的隔离 context + 页
    state.proxy._contexts["iso-batch::acct"] = FakeContext("iso-batch::acct")
    state.proxy._pages["iso-batch::acct"] = FakePage(state.proxy._contexts["iso-batch::acct"])
    run(state.close_session("iso-batch"))
    assert "iso-batch::acct" not in state.proxy._contexts
    assert "iso-batch::acct" not in state.proxy._pages


# ── 共享上下文守卫（storage 清除类操作）──────────────────


def test_shared_context_refusal_rules():
    state = _make_state()
    sess, _, _ = run(state.ensure_session("task-a"))  # isolated
    run(state.ensure_page(sess))
    state.proxy._begin_batch("task-a", "task-a")      # 它的批：操作目标在自己的 context 里
    # isolated 会话：独占 context，允许
    assert state.shared_context_refusal("task-a") is None
    # isolated 会话却操作着 default context 里的一页（收养 / 切过去的）：那不是它独占的，拒绝
    state.proxy._begin_batch("task-a", "default")
    refusal = state.shared_context_refusal("task-a")
    assert refusal is not None and "共享的 default context" in refusal
    state.proxy._begin_batch("task-a", None)          # 会话还没有页：只按声明的模式判
    assert state.shared_context_refusal("task-a") is None
    # default 会话（user 模式）单占 default context：legacy 行为，允许
    assert state.shared_context_refusal(DEFAULT_SESSION) is None
    # 出现第二个 user 模式会话 → 共享，双方都被拒
    run(state.ensure_session("shared-1", context_mode="user"))
    assert state.shared_context_refusal("shared-1") is not None
    assert state.shared_context_refusal(DEFAULT_SESSION) is not None
    # attach（共享 default context 标记）→ 即便只有一个 user 会话也拒绝
    state2 = _make_state()
    state2.proxy._shared_default_context = True
    assert state2.shared_context_refusal(DEFAULT_SESSION) is not None


# ── 标签页键归属（多会话不撞键）─────────────────────────


def test_tab_key_convention_single_owner():
    """键约定唯一属主：tab_key/tab_owner 互逆，server 与 proxy 共用这一对。"""
    from browser_agent.proxy import BrowserProxy

    assert BrowserProxy.tab_key("task-a", "x") == "task-a::x"
    assert BrowserProxy.tab_owner("task-a::x") == "task-a"
    assert BrowserProxy.tab_owner("default") is None


def test_session_pages_ownership():
    state = _make_state()
    sess, _, _ = run(state.ensure_session("task-a"))
    run(state.ensure_page(sess))
    pages = state.proxy._pages
    pages["task-a::tab1"] = FakePage(state.proxy._contexts["task-a"])
    pages["other::tab1"] = FakePage(state.proxy._contexts["default"])
    own = state._session_pages("task-a")
    assert "task-a" in own and "task-a::tab1" in own
    assert "other::tab1" not in own and "default" not in own


# ── user 模式会话：只关自建标签页，不 close 共享 context ──


def test_close_user_session_closes_own_pages_only():
    state = _make_state()
    state.proxy._shared_default_context = True  # 模拟 attach
    sess, _, _ = run(state.ensure_session("shared-1", context_mode="user"))
    assert "shared-1" not in state.proxy._pages            # 登记不建页
    run(state.ensure_page(sess))
    pages = state.proxy._pages
    assert "shared-1" in pages  # 自己的那一页（裸键）
    pages["shared-1::tab1"] = FakePage(state.proxy._contexts["default"])
    res = run(state.close_session("shared-1"))
    assert res["ok"]
    # 自建页已关
    assert "shared-1" not in state.proxy._pages
    assert "shared-1::tab1" not in state.proxy._pages
    # default context（用户浏览器 profile）绝不被 close
    assert "default" in state.proxy._contexts
    assert not state.proxy._contexts["default"].closed
    # default 会话与页面完好
    assert "default" in state.proxy._pages
    assert state.switch_to_session(DEFAULT_SESSION)


# ── 关停维护态（排水拒绝新批）──────────────────────────────

class _FakeReq:
    """aiohttp 请求替身：与真实请求同一接口——read() 返回请求体字节（无请求体 → b""）。"""

    path = "/run"
    method = "POST"

    def __init__(self, body=None):
        self._raw = b"" if body is None else json.dumps(body).encode("utf-8")

    async def read(self):
        return self._raw


def test_shutdown_requires_matching_instance_id(monkeypatch):
    """实例身份门：不带/带错 instance_id → 409 拒绝且不进维护态。"""
    s = AppState()
    monkeypatch.setattr(app_state, "STATE", s)
    resp = asyncio.run(shutdown.handle_shutdown(_FakeReq({})))
    body = json.loads(resp.text)
    assert body["ok"] is False and resp.status == 409
    assert body["instance_id"] == instance.INSTANCE_ID
    assert s.maintenance is False


def test_shutdown_sets_maintenance_flag(monkeypatch):
    s = AppState()
    monkeypatch.setattr(app_state, "STATE", s)
    resp = asyncio.run(shutdown.handle_shutdown(
        _FakeReq({"instance_id": instance.INSTANCE_ID})))
    body = json.loads(resp.text)
    assert body["ok"] is True
    assert s.maintenance is True


def test_run_refused_while_maintaining(monkeypatch):
    """维护拒绝由中间件统一实施——经中间件调用 handler 验证。"""
    s = AppState()
    s.maintenance = True
    monkeypatch.setattr(app_state, "STATE", s)
    resp = asyncio.run(routes.maintenance_middleware(
        _FakeReq(), routes.handle_run))
    body = json.loads(resp.text)
    assert body["ok"] is False and body["maintenance"] is True
    assert "关停" in body["error"]


def test_maintenance_open_routes_still_served(monkeypatch):
    """白名单路由（/status /sites 等）在维护期照常应答。"""
    s = AppState()
    s.maintenance = True
    monkeypatch.setattr(app_state, "STATE", s)
    for path in ("/status", "/sites", "/macro/list", "/attach/discover"):
        req = _FakeReq()
        req.path = path
        served = {}

        async def _handler(request):
            served["hit"] = True
            return routes.json_response({"ok": True})

        asyncio.run(routes.maintenance_middleware(req, _handler))
        assert served.get("hit") is True, path


# ── 意外崩溃：完整 traceback 落日志，调用方拿到一行可读原因 ──────

@pytest.mark.parametrize("path,handler,crash", [
    ("POST /run", "handle_run", "命令批崩溃"),
    ("POST /check", "handle_check", "检验崩溃"),
])
def test_crash_is_logged_in_full_and_reported_concisely(monkeypatch, path, handler, crash):
    """以前只把 traceback 的倒数第二行回给调用方、服务日志里什么都没有——
    出错了却查不到在哪错的。"""
    logged = []
    monkeypatch.setattr(logs, "log", lambda msg, level="info": logged.append((level, msg)))
    state = _make_state()
    state.proxy.current_url = "http://page.example/"     # 页面有内容：不在导航处提前出错

    async def _boom(*args, **kwargs):
        raise RuntimeError("something broke inside")

    monkeypatch.setattr(app_state, "STATE", state)
    monkeypatch.setattr(executor, "execute_commands", _boom)
    monkeypatch.setattr(executor, "execute_check", _boom)
    req = _FakeReq({"commands": [{"action": "get_title"}], "type": "dom"})
    resp = asyncio.run(getattr(routes, handler)(req))
    body = json.loads(resp.text)
    assert resp.status == 200 and body["ok"] is False            # 业务失败仍是 200
    assert body["error"] == f"{crash}: RuntimeError: something broke inside"
    assert logged and logged[-1][0] == "error"
    assert "Traceback (most recent call last)" in logged[-1][1] and "something broke inside" in logged[-1][1]


# ── 页级空闲回收 ───────────────────────────────────────────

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


def test_close_idle_tabs_closes_stale_self_created_only():
    now = time.monotonic()
    p = _proxy_with_pages(
        pages={"a": None, "b": None, "c": None},
        adopted={"c"},
        times={"a": now, "b": now - 999})
    p._page_registered_at = {"c": now - 999}
    closed = asyncio.run(p.close_idle_tabs(100, protected={"a"}))
    assert closed == ["b"]
    assert "b" not in p._pages and "a" in p._pages and "c" in p._pages
    assert "b" not in p._tab_last_used  # 运行态随页清理


def test_recycle_idle_tabs_uses_session_active_tabs_as_protected(monkeypatch):
    from browser_agent.app_state import Session
    monkeypatch.setattr(app_state, "TAB_IDLE_SEC", 60)
    now = time.monotonic()
    p = _proxy_with_pages(
        pages={"s1::extra": None, "s1::t1": None, "user-tab": None},
        adopted={"user-tab"},
        times={"s1::extra": now - 999, "s1::t1": now, "user-tab": now})
    s = AppState()
    s.proxy = p
    s.sessions = {"s1": Session("s1", tab="s1::t1")}
    closed = asyncio.run(s.recycle_idle_tabs())
    assert closed == ["s1::extra"]


def test_recycle_idle_tabs_disabled_by_zero(monkeypatch):
    monkeypatch.setattr(app_state, "TAB_IDLE_SEC", 0)
    now = time.monotonic()
    p = _proxy_with_pages(pages={"b": None}, adopted=set(), times={"b": now - 9999})
    s = AppState()
    s.proxy = p
    assert asyncio.run(s.recycle_idle_tabs()) == []


def test_recycle_idle_tabs_skips_inflight_session_pages(monkeypatch):
    """锁被持有（批在途）的会话名下页面整组跳过——批中途 switch_tab 的
    目标页要等批结束才回写 active_tab，期间不能被回收（并发竞态守卫）。"""
    from browser_agent.app_state import Session
    monkeypatch.setattr(app_state, "TAB_IDLE_SEC", 60)
    now = time.monotonic()
    p = _proxy_with_pages(pages={"s2::stale": None, "s2": None},
                          adopted=set(),
                          times={"s2::stale": now - 999, "s2": now - 999})
    s = AppState()
    s.proxy = p
    s.sessions = {"s2": Session("s2", tab="s2::other")}
    lock = s.session_lock("s2")
    asyncio.run(lock.acquire())  # 模拟在途批持锁
    try:
        # 由别的会话触发：在途会话的页（含裸 sid 初始页）全部受保护
        assert asyncio.run(s.recycle_idle_tabs(exclude_sid="s1")) == []
        # 在途会话自身触发（刚完成 active_tab 回写）：不受自持锁误跳过
        assert asyncio.run(s.recycle_idle_tabs(exclude_sid="s2")) == ["s2::stale", "s2"]
    finally:
        lock.release()


def test_maintenance_refuses_refresh_stop_and_auth_profiles(monkeypatch):
    """维护中间件覆盖会话变更类入口：refresh（防排水中清库+auto_save 落盘空态）、
    stop（防与关停并发 stop）、auth/profiles（防排水期拉起浏览器）。"""
    s = AppState()
    s.maintenance = True
    monkeypatch.setattr(app_state, "STATE", s)
    for handler in (routes.handle_session_refresh,
                    routes.handle_session_stop,
                    routes.handle_auth_profiles):
        resp = asyncio.run(routes.maintenance_middleware(
            _FakeReq(), handler))
        body = json.loads(resp.text)
        assert body["ok"] is False and body["maintenance"] is True, handler


# ── /session/start：实例级配置只在冷启动生效 ─────────────────

def _post_session_start(body):
    return asyncio.run(routes.handle_session_start(_FakeReq(body)))


def test_session_start_ignores_instance_config_while_browser_is_running(monkeypatch):
    """浏览器已在运行：请求体里的实例级配置不生效、不落盘，并如实列出被忽略的键。"""
    state = _make_state()
    monkeypatch.setattr(app_state, "STATE", state)
    before = dict(state.config)
    body = {"session_id": "late", "base_url": "http://changed.example", "slow_mo": 77}
    resp = _post_session_start(body)
    out = json.loads(resp.text)
    assert out["ok"] is True and out["ignored"] == ["base_url", "slow_mo"]
    assert "未生效" in out["warning"] and "shutdown" in out["warning"]
    assert state.config == before            # 全局配置分毫未动
    assert "late" in state.sessions          # 会话本身照常建立


def test_session_start_without_instance_config_raises_no_warning(monkeypatch):
    """什么都没传的普通新会话：不再收到「实例级配置未生效」的警告。"""
    state = _make_state()
    monkeypatch.setattr(app_state, "STATE", state)
    out = json.loads(_post_session_start({"session_id": "plain"}).text)
    assert out["ok"] is True and "warning" not in out and "ignored" not in out


def test_session_start_same_values_are_not_reported_as_ignored(monkeypatch):
    state = _make_state()
    monkeypatch.setattr(app_state, "STATE", state)
    body = {"session_id": "same", "base_url": state.config["base_url"], "headless": state.config["headless"]}
    out = json.loads(_post_session_start(body).text)
    assert out["ok"] is True and "ignored" not in out


def test_session_start_passes_instance_config_only_to_the_cold_start(monkeypatch):
    """浏览器未运行（冷启动）：请求带入的实例级配置交给这次拉起——且只交给它。
    服务级配置分毫不动（以前是写进全局配置：浏览器空闲回收后，下一个会话的冷启动
    就沿用了别人请求里的地址）。"""
    state = AppState()
    monkeypatch.setattr(app_state, "STATE", state)
    seen = {}
    real_ensure = state.ensure_proxy

    async def _ensure_proxy(launch=None):
        seen["launch"] = launch
        return await real_ensure(launch)
    monkeypatch.setattr(state, "ensure_proxy", _ensure_proxy)
    monkeypatch.setattr(app_state, "BrowserProxy", _LaunchedProxy)
    before = dict(state.config)
    out = json.loads(_post_session_start(
        {"session_id": "cold", "base_url": "http://cold.example", "headless": True, "slow_mo": 9}).text)
    assert out["ok"] is True and "ignored" not in out and "warning" not in out
    assert seen["launch"] == {"base_url": "http://cold.example", "headless": True, "slow_mo": 9}
    assert state.config == before                                # 服务级配置没被请求改写
    assert state.browser_config["base_url"] == "http://cold.example"   # 当前浏览器的实际配置
    assert out["base_url"] == "http://cold.example" and out["headless"] is True


def test_running_browser_config_is_what_later_requests_are_compared_against(monkeypatch):
    """浏览器已在运行：请求带的值与**正在运行的那个浏览器**比。值本来就一致就不算被忽略。"""
    state = _make_state()
    state.browser_config = {**state.config, "base_url": "http://launched.example", "headless": True}
    monkeypatch.setattr(app_state, "STATE", state)
    same = json.loads(_post_session_start({"session_id": "a", "base_url": "http://launched.example",
                                           "headless": True}).text)
    assert same["ok"] and "ignored" not in same
    other = json.loads(_post_session_start({"session_id": "b", "base_url": "http://other.example",
                                            "headless": False}).text)
    assert other["ignored"] == ["base_url", "headless"] and "未生效" in other["warning"]


# ── 配置 → 浏览器启动参数 ─────────────────────────────────

class _Abort(Exception):
    pass


def test_ensure_proxy_forwards_the_whole_config_to_the_browser(monkeypatch, isolated_home):
    """Config 里的每一项都真的传到 BrowserProxy：超时、代理认证、沙箱开关、凭证加载。"""
    import browser_agent.utils as bau

    state = AppState()
    state.config.update({"timeout_ms": 4321, "proxy_server": "http://proxy:8080",
                         "proxy_username": "u", "proxy_password": "p", "no_sandbox": True,
                         "auto_load_state": False, "ignore_https_errors": True,
                         "record_video_dir": "/tmp/v", "record_har_path": "/tmp/v/a.har",
                         "stealth_enabled": False, "base_url": "http://app.example/",
                         "viewport_w": 800, "viewport_h": 600, "slow_mo": 3, "headless": True})
    seen = {}

    class _Recorder:
        def __init__(self, **kwargs):
            seen.update(kwargs)
            raise _Abort()

    monkeypatch.setattr(app_state, "STATE", state)
    monkeypatch.setattr(app_state, "BrowserProxy", _Recorder)
    monkeypatch.setattr(bau, "check_system_resources", lambda: (True, ""))
    with pytest.raises(_Abort):
        asyncio.run(state.ensure_proxy())
    assert seen == {"base_url": "http://app.example/", "headless": True, "slow_mo": 3,
                    "viewport_w": 800, "viewport_h": 600, "timeout": 4321,
                    "proxy_server": "http://proxy:8080", "proxy_username": "u", "proxy_password": "p",
                    "record_video_dir": "/tmp/v", "record_har_path": "/tmp/v/a.har",
                    "no_storage": True, "no_sandbox": True, "ignore_https_errors": True,
                    "mode": "managed", "attach_dir": "", "cdp_endpoint": "",
                    "stealth_enabled": False, "storage_guard": state.shared_context_refusal,
                    "context_resolver": state.session_context}
    assert state.browser_error and "browser_error" not in seen   # 失败原因留在运行态
    assert state.browser_starting is False                        # 失败也要复位「启动中」


def test_browser_error_is_cleared_after_a_successful_launch(monkeypatch):
    """上一次启动失败的原因不能一直挂着：下一次成功后清掉，client 才不会误报。"""
    state = AppState()
    state.browser_error = "上次的失败"

    class _Working(FakeProxy):
        def __init__(self, **kwargs):
            super().__init__()
            self._contexts["default"] = FakeContext("default")   # 与真实 proxy 一致：启动后只有 context，没有页

        async def start(self):
            pass

    monkeypatch.setattr(app_state, "STATE", state)
    monkeypatch.setattr(app_state, "BrowserProxy", _Working)
    asyncio.run(state.ensure_proxy())
    assert state.proxy is not None and state.browser_error is None
    assert state.has_session("default") and not state.has_live_page("default")   # 启动本身不开页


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


def test_attach_launch_records_only_the_driver_and_survives_an_empty_snapshot(monkeypatch):
    """attach 模式连的是用户日常浏览器：只有 driver 是本服务拉起的，登记里不该出现浏览器。
    这一步以前在浏览器连上之后对空记录取键抛 KeyError：浏览器已连上，请求却报失败——
    认不出进程树时登记为空树即可，绝不能把一次成功的启动变成失败。"""
    state = _launch_with(monkeypatch, _AttachedProxy, {})      # 完全认不出：空 dict
    assert state.proxy is not None and state.browser_error is None
    assert records.current_tree() == records.empty_tree()

    state = _launch_with(monkeypatch, _AttachedProxy, {"driver_pid": 11, "browser_pid": 0, "profile_dir": ""})
    assert records.current_tree() == {**proc_tree.empty_tree(), "driver_pid": 11}
    with open(records.path_for(state.config["port"]), encoding="utf-8") as f:
        info = json.load(f)
    assert info["pid"] == os.getpid() and info["instance_id"] == instance.INSTANCE_ID
    assert info["tree"] == {**proc_tree.empty_tree(), "driver_pid": 11}


def test_managed_launch_records_the_tree_in_the_instance_record(monkeypatch):
    seen = {}
    monkeypatch.setattr(proc_tree, "reap_tree",
                        lambda tree: seen.update(reaped=dict(tree)) or [])
    monkeypatch.setattr(records, "_tree", {"driver_pid": 1, "browser_pid": 2, "profile_dir": "/old"})
    state = _launch_with(monkeypatch, _LaunchedProxy, {
        "driver_pid": 11, "browser_pid": 12,
        "profile_dir": os.path.join(tempfile.gettempdir(), "playwright_chromiumdev_profile-t")})
    assert seen["reaped"] == {"driver_pid": 1, "browser_pid": 2, "profile_dir": "/old"}  # 上一次的登记先被核一遍
    assert records.current_tree() == {**proc_tree.empty_tree(), "driver_pid": 11, "browser_pid": 12,
                                      "profile_dir": os.path.join(tempfile.gettempdir(),
                                                                  "playwright_chromiumdev_profile-t")}
    with open(records.path_for(state.config["port"]), encoding="utf-8") as f:
        assert json.load(f)["tree"] == records.current_tree()


def test_status_exposes_browser_error_and_config_sources(monkeypatch):
    state = _make_state()
    state.browser_error = "Executable doesn't exist"
    state.config.update({"config_file": "/x/browser_agent.yaml", "headless_auto": True})
    monkeypatch.setattr(app_state, "STATE", state)
    monkeypatch.setattr(state.proxy, "current_url", None, raising=False)
    monkeypatch.setattr(state.proxy, "sandbox_info", lambda: None, raising=False)
    out = json.loads(asyncio.run(routes.handle_status(_FakeReq())).text)
    assert out["browser_error"] == "Executable doesn't exist"
    assert out["config_file"] == "/x/browser_agent.yaml" and out["headless_auto"] is True
