"""空闲回收单测 — 会话级整体回收与页级空闲回收。"""
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import app_state  # noqa: E402
from browser_agent.app_state import AppState  # noqa: E402
from session_harness import (  # noqa: E402
    FakePage,
    _make_state,
    _no_registered_tree,  # noqa: F401
    _proxy_with_pages,
    run,
)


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


# ── 页级空闲回收 ───────────────────────────────────────────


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
