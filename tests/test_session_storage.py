"""会话关闭竞态与无页存储清除 — 等锁期间会话被关、控制操作放行、clear_storage 无页口径。

运行：pytest tests/test_session_storage.py -q
"""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import routes  # noqa: E402  HTTP 处理函数
from browser_harness import (  # noqa: E402
    Req as _Req,
    attached_with_user_tabs as _attached_with_user_tabs,
    run,
    run_batch as _run,
    wired as _wired,
)


# ── 会话被关掉 / 存储清除 ───────────────────────────────────────

def test_refresh_for_a_session_closed_while_it_waited_for_the_lock_clears_nothing(monkeypatch):
    """排在 /session/stop 后面拿到锁的 /session/refresh：会话已经不在了，它的路由可能还钉在
    用户的一个标签页上——不清任何东西（守卫对不存在的会话本来是放行的）。"""
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")
    user = proxy._contexts["default"]
    user.cookies.append({"name": "sid", "value": "the user"})

    async def _scenario():
        await state.ensure_session("first")
        proxy._begin_batch("first", None)
        adopted = await proxy._dispatch({"action": "adopt_tab", "url": "mail.example"})
        state.sessions["first"].active_tab = adopted["name"]
        assert state.switch_to_session("first")             # refresh 拿锁之前的两步之一
        lock = state.session_lock("first")
        await lock.acquire()                                # first 的一个批占着锁
        try:
            waiting = asyncio.ensure_future(
                routes.handle_session_refresh(_Req({"session_id": "first"})))
            await asyncio.sleep(0.01)
            await state.close_session("first")              # 等锁期间被 /session/stop 关掉
        finally:
            lock.release()
        return json.loads((await waiting).text)

    out = run(_scenario())
    assert out["ok"] is False and "已关闭" in out["error"]
    assert user.cookies and user.clear_cookies_calls == 0


def test_a_batch_whose_session_was_closed_while_it_waited_for_the_lock_is_refused(monkeypatch):
    """排在 /session/stop 后面拿到锁的批：会话已经不在了，不放行——没有会话归属的命令
    会经全局回退值落到别的会话的页上。"""

    async def _scenario():
        state, proxy = _wired(monkeypatch)
        await state.ensure_session("victim")
        await state.ensure_session("other")
        await state.ensure_page(state.sessions["other"])        # 别的会话有自己的页
        before = [(k, p.url) for k, p in proxy._pages.items()]
        lock = state.session_lock("victim")
        await lock.acquire()                                   # victim 的前一个批占着锁
        try:
            waiting = asyncio.ensure_future(routes.handle_run(_Req({
                "commands": [{"action": "get_url"}, {"action": "new_tab", "name": "stray"}],
                "report": False, "session_id": "victim"})))
            await asyncio.sleep(0.01)
            state.sessions.pop("victim")                       # 等锁期间被 /session/stop 关掉
        finally:
            lock.release()
        resp = await waiting
        return json.loads(resp.text), proxy, before

    out, proxy, before = run(_scenario())
    assert out["ok"] is False and "已关闭" in out["error"] and "没有执行" in out["error"]
    assert [(k, p.url) for k, p in proxy._pages.items()] == before   # 没读别人的页，也没开出无人认领的页


def test_control_operations_are_still_allowed_for_a_closed_session(monkeypatch):
    """/session/stop 对已经关掉的会话照常受理（它自己回「会话不存在或已关闭」）。"""
    state, _ = _wired(monkeypatch)

    async def _go(control):
        async with state.session_batch("ghost", control=control) as permit:
            return bool(permit), permit.error

    assert run(_go(control=True))[0] is True
    refused = run(_go(control=False))
    assert refused[0] is False and "已关闭" in refused[1]


def test_clear_storage_without_a_page_clears_the_cookies_of_the_sessions_context(monkeypatch):
    """会话还没有页时，clear_storage 清的是它名下 context 的 cookie——只删磁盘文件、报
    一句成功，等于什么都没清。"""
    state, proxy = _wired(monkeypatch)
    report = _run([{"action": "new_tab", "name": "work"}, {"action": "close_tab", "name": "work"}])
    assert report["ok"], report
    ctx = proxy._contexts["s"]
    ctx.cookies.append({"name": "sid", "value": "x"})
    report = _run([{"action": "clear_storage"}])
    assert report["ok"] and report["steps"][0]["data"]["scope"] == "context"
    assert ctx.cookies == [] and ctx.clear_cookies_calls == 1


def test_clear_storage_on_the_default_session_without_a_page_clears_the_default_context(monkeypatch):
    """managed 下 default context 启动时载入了 state.json 的凭证：会话还没开过页也得清得掉。"""
    state, proxy = _wired(monkeypatch)
    default = proxy._contexts["default"]
    default.cookies.append({"name": "sid", "value": "from state.json"})
    report = _run([{"action": "clear_storage"}], sid="default")
    assert report["ok"] and report["steps"][0]["data"]["scope"] == "context"
    assert default.cookies == [] and default.clear_cookies_calls == 1


def test_clear_storage_on_a_brand_new_isolated_session_says_there_was_nothing_live(monkeypatch):
    state, proxy = _wired(monkeypatch)
    report = _run([{"action": "clear_storage"}])
    assert report["ok"] and report["steps"][0]["data"]["scope"] == "none"
    assert "只删了磁盘文件" in report["steps"][0]["data"]["note"]
    assert proxy._browser.contexts == [proxy._contexts["default"]]      # 没有为了清一下凭空建 context
