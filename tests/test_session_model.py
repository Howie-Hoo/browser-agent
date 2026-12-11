"""会话模型单测 — 注册 / 切换 / 关闭、会话锁、路由 ContextVar、标签页键归属与共享上下文守卫。"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import app_state  # noqa: E402
from browser_agent import routes  # noqa: E402
from browser_agent.app_state import AppState, DEFAULT_SESSION  # noqa: E402
from session_harness import (  # noqa: E402
    FakeContext,
    FakePage,
    FakeProxy,
    _make_state,
    _no_registered_tree,  # noqa: F401
    _record_calls,
    run,
)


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
