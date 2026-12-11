"""服务关停与浏览器关闭单测 — 拉起失败收尾、关闭浏览器、退出收尾、/shutdown 与建会话交错。"""
import asyncio
import json
import os
import signal
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import app_state  # noqa: E402
from browser_agent import executor  # noqa: E402
from browser_agent import instance  # noqa: E402
from browser_agent import proc_tree  # noqa: E402
from browser_agent import records  # noqa: E402
from browser_agent import routes  # noqa: E402
from browser_agent import shutdown  # noqa: E402
from browser_agent import utils  # noqa: E402
from browser_agent.proxy import BrowserProxy  # noqa: E402
from server_harness import (  # noqa: E402
    HALF,
    TREE,
    _FakeProxy,
    _FakeReq,
    _HalfStarted,
    _capture,
    _free_port,
    _launch_failing,
    _raises,
    _returns,
    _run_bounded,
    _slow_ensure_proxy,
    _spy_reap,
    _sync_raises,
    fresh_state,  # noqa: F401
)


# ── 拉起失败：先登记半启动的树，再关；关不掉就按登记回收 ──────────

def test_failed_launch_registers_the_half_started_tree_before_closing_it(monkeypatch, fresh_state):
    """关之前先把这一棵记下来：关不掉（driver 挂死）时残留才有据可查。"""
    proxy = _HalfStarted()
    _launch_failing(monkeypatch, fresh_state, proxy)
    assert proxy.closed_with == HALF                            # stop 的时候已经登记好了
    assert records.read(fresh_state.config["port"])["tree"] == HALF
    assert fresh_state.proxy is None and fresh_state.browser_config is None
    assert fresh_state.browser_error == "Executable doesn't exist"
    assert fresh_state.browser_starting is False


def test_failed_launch_reaps_what_stop_could_not_close(monkeypatch, fresh_state):
    seen = _spy_reap(monkeypatch)

    class _Stuck(_HalfStarted):
        async def stop(self):
            await super().stop()
            return False                                   # 限时放弃：没关干净

    _launch_failing(monkeypatch, fresh_state, _Stuck())
    assert seen == [HALF]                                  # 按登记回收半启动的那一棵


def test_constructor_failure_records_and_reaps_nothing(monkeypatch, fresh_state):
    """构造阶段就抛出：什么都还没启动，不必登记、不必回收。"""
    seen = _spy_reap(monkeypatch)

    class _Boom:
        def __init__(self, **kwargs):
            raise RuntimeError("bad config")

    monkeypatch.setattr(app_state, "BrowserProxy", _Boom)
    monkeypatch.setattr(utils, "check_system_resources", lambda: (True, ""))
    with pytest.raises(RuntimeError):
        asyncio.run(fresh_state.ensure_proxy())
    assert seen == [] and fresh_state.proxy is None


# ── 关闭浏览器：没关干净就按登记回收 ───────────────────────

def test_unclean_close_reaps_the_recorded_tree_and_resets_state(monkeypatch, fresh_state):
    monkeypatch.setattr(records, "_tree", TREE)
    seen = _spy_reap(monkeypatch)
    fresh_state.proxy = _FakeProxy(stop_result=False)
    fresh_state.browser_config = {**fresh_state.config, "headless": True}
    fresh_state._register_session("default", context_mode="user")
    assert asyncio.run(fresh_state.shutdown_browser()) is False
    assert seen == [TREE]
    assert fresh_state.proxy is None and fresh_state.browser_config is None
    assert fresh_state.sessions == {} and fresh_state.session_id is None
    assert fresh_state.effective_config() == fresh_state.config      # 浏览器没了：回落到服务级配置


def test_clean_close_does_not_reap_anything(monkeypatch, fresh_state):
    monkeypatch.setattr(records, "_tree", TREE)
    seen = _spy_reap(monkeypatch)
    fresh_state.proxy = _FakeProxy(stop_result=True)
    assert asyncio.run(fresh_state.shutdown_browser()) is True
    assert seen == []


def test_auto_save_failure_does_not_block_the_browser_close(monkeypatch, fresh_state, capsys):
    """落盘失败只记一笔：浏览器照常关、会话照常清。"""
    fresh_state.config["auto_save_state"] = True

    class _NoSave(_FakeProxy):
        async def save_storage(self, path):
            raise RuntimeError("storage_state: Target closed")
    fresh_state.proxy = _NoSave()
    assert asyncio.run(fresh_state.shutdown_browser()) is True
    assert "auto_save 失败" in capsys.readouterr().out and fresh_state.sessions == {}


def test_browser_stop_gives_up_on_a_frozen_driver(monkeypatch):
    """driver 冻结后 Playwright 的 close 永不返回——不限时的话，POST /shutdown 被受理，服务
    就卡在关浏览器这一步，永久停在维护态。stop() 限时放弃并如实返回 False。"""
    from browser_agent import proxy_lifecycle
    from browser_agent.proxy import BrowserProxy
    monkeypatch.setattr(proxy_lifecycle, "BROWSER_STOP_SEC", 0.01)
    frozen = BrowserProxy.__new__(BrowserProxy)
    frozen._shared_default_context = False

    async def _never_returns():
        await asyncio.sleep(30)
    frozen._close_all = _never_returns
    assert _run_bounded(frozen.stop()) is False


def test_browser_stop_reports_a_clean_close_and_a_crashing_one(monkeypatch, capsys) -> None:
    """stop() 不抛异常：干净关闭返回 True，关闭途中抛错返回 False（调用方据返回值处理残留）。"""
    proxy = BrowserProxy(mode="attach")      # 正常构造、不启动：stop() 读的是实例上的 mode
    proxy._shared_default_context = True
    monkeypatch.setattr(proxy, "_close_all", _returns(None))
    assert asyncio.run(proxy.stop()) is True
    assert "已断开浏览器连接" in capsys.readouterr().out
    monkeypatch.setattr(proxy, "_close_all", _raises(RuntimeError("Target closed")))
    assert asyncio.run(proxy.stop()) is False                 # 不抛：调用方据返回值处理残留
    assert "关闭浏览器时出错" in capsys.readouterr().out


# ── 服务退出收尾：关浏览器 → 核对登记的树 → 删自己的记录 ────────

def test_exit_cleanup_orders_close_verify_and_record_removal(monkeypatch, fresh_state, capsys):
    port = _free_port()
    fresh_state.config["port"] = port
    records.write(port, os.getpid(), instance.INSTANCE_ID, TREE)
    monkeypatch.setattr(records, "_tree", TREE)
    events = []
    fresh_state.proxy = _FakeProxy()
    monkeypatch.setattr(fresh_state.proxy, "stop", _returns(True, events, "close"))

    def _sync_reap(tree):
        events.append("reap")
        return []
    monkeypatch.setattr(proc_tree, "reap_tree", _sync_reap)
    real_remove = records.remove
    monkeypatch.setattr(records, "remove",
                        lambda p, instance_id="": events.append("remove") or real_remove(p, instance_id))
    asyncio.run(shutdown.exit_cleanup())
    assert events == ["close", "reap", "remove"]        # 记录最后才删：删早了残留就无人认领
    assert records.read(port) is None
    assert "服务退出清理开始" in capsys.readouterr().out


def test_exit_cleanup_finishes_with_the_closing_log_line_on_every_path(monkeypatch, fresh_state, capsys):
    """/shutdown 之后 SIGTERM 再触发 on_cleanup：收尾只做一次，收尾日志也只有一条。"""
    fresh_state.proxy = _FakeProxy()
    asyncio.run(shutdown.exit_cleanup())
    asyncio.run(shutdown.exit_cleanup())
    out = capsys.readouterr().out
    assert out.count("服务退出清理开始") == 1 and out.count("服务退出清理完成") == 1


def test_exit_cleanup_still_reaps_and_removes_the_record_when_close_crashes(monkeypatch, fresh_state):
    """任何一步失败也必须走完：否则残留无人认领。"""
    port = _free_port()
    fresh_state.config["port"] = port
    records.write(port, os.getpid(), instance.INSTANCE_ID, TREE)
    monkeypatch.setattr(records, "_tree", TREE)
    seen = _spy_reap(monkeypatch)
    fresh_state.proxy = _FakeProxy(stop_raises=RuntimeError("boom"))
    asyncio.run(shutdown.exit_cleanup())
    assert seen == [TREE] and records.read(port) is None


@pytest.mark.parametrize("reap_blows_up", [False, True])
def test_shutdown_always_reaches_sigterm(monkeypatch, fresh_state, reap_blows_up, capsys):
    """do_shutdown 的兜底：收尾再怎么失败也必须走到 SIGTERM——否则进程僵死且
    maintenance 永久为真，所有请求被拒。退出时核对不了残留，实例记录就留着（它还指得出
    该收谁，交给清理工具或下一个同端口实例收尾）。"""
    port = _free_port()
    fresh_state.config["port"] = port
    records.write(port, os.getpid(), instance.INSTANCE_ID, TREE)
    fresh_state.proxy = _FakeProxy()
    if reap_blows_up:
        monkeypatch.setattr(proc_tree, "reap_tree", _sync_raises(RuntimeError("ps blew up")))
    sent = []
    monkeypatch.setattr(shutdown, "os", SimpleNamespace(getpid=os.getpid,
                                                        kill=lambda pid, sig: sent.append(sig)))
    asyncio.run(shutdown.do_shutdown())
    assert sent == [signal.SIGTERM]
    assert (records.read(port) is not None) is reap_blows_up   # 核对失败 → 记录保留；正常 → 记录已删
    if reap_blows_up:
        assert "实例记录保留" in capsys.readouterr().out


def test_graceful_exit_with_an_unclosable_browser_reaps_the_tree(monkeypatch, fresh_state):
    """driver 挂死时的 /shutdown 全程：关浏览器超时放弃 → 按登记回收 → 删记录，自己走完，
    不必等外部清理工具来强杀。"""
    port = _free_port()
    fresh_state.config["port"] = port
    records.write(port, os.getpid(), instance.INSTANCE_ID, TREE)
    monkeypatch.setattr(records, "_tree", TREE)
    seen = _spy_reap(monkeypatch)

    async def _slow_unclean_stop():
        await asyncio.sleep(0.05)
        return False
    fresh_state.proxy = _FakeProxy()
    monkeypatch.setattr(fresh_state.proxy, "stop", _slow_unclean_stop)
    assert _run_bounded(shutdown.exit_cleanup()) is None
    assert seen == [TREE] and records.read(port) is None


# ── /shutdown 处理函数：排水重试幂等、排水超时不阻断 ─────────────

@pytest.mark.parametrize("inflight_at_shutdown", [0, 1])
def test_do_shutdown_drains_then_exits_even_if_a_batch_never_finishes(
        monkeypatch, fresh_state, capsys, inflight_at_shutdown):
    """排水最多等 SERVER_DRAIN_SEC：在途批到期没完也照常收尾退出（关停是显式意图）。"""
    fresh_state.inflight = inflight_at_shutdown
    monkeypatch.setattr(shutdown, "SERVER_DRAIN_SEC", 0)
    fresh_state.proxy = _FakeProxy()
    sent = []
    monkeypatch.setattr(shutdown, "os", SimpleNamespace(getpid=os.getpid,
                                                        kill=lambda pid, sig: sent.append(sig)))
    asyncio.run(shutdown.do_shutdown())
    out = capsys.readouterr().out
    assert sent == [signal.SIGTERM]
    assert ("关停排水超时" in out) is bool(inflight_at_shutdown)
    assert fresh_state.inflight == inflight_at_shutdown          # 排水不动别人的计数


def test_shutdown_retry_while_draining_does_not_schedule_a_second_shutdown(monkeypatch, fresh_state, capsys):
    """排水中带着同一个 instance_id 重试：如实回「正在关停」，不重复触发关停流程。"""
    scheduled = []

    async def _record_shutdown():
        scheduled.append(1)
    monkeypatch.setattr(shutdown, "do_shutdown", _record_shutdown)

    async def _scenario():
        first = await shutdown.handle_shutdown(_FakeReq({"instance_id": instance.INSTANCE_ID}))
        again = await shutdown.handle_shutdown(_FakeReq({"instance_id": instance.INSTANCE_ID}))
        await asyncio.sleep(0.4)                 # call_later(0.3) 的延迟触发
        return first, again

    first, again = asyncio.run(_scenario())
    assert json.loads(first.text)["ok"] is True and fresh_state.maintenance is True
    retry = json.loads(again.text)
    assert retry["ok"] is True and retry["maintenance"] is True and "正在关停" in retry["message"]
    assert scheduled == [1]


# ── 关浏览器与会话创建的交错：同一把登记锁，不留「实例被丢掉、还有人拿着它」的窗口 ──

def test_closing_the_last_session_while_another_one_is_being_created_keeps_the_browser(monkeypatch, fresh_state):
    """/session/stop 关掉最后一个会话的同一刻，另一个请求正在建新会话：不能把它脚下的
    浏览器关掉，也不能让它拿着一个已被丢弃的实例。"""
    proxy = _FakeProxy()
    fresh_state.proxy = proxy
    fresh_state._register_session("default", context_mode="user")
    _slow_ensure_proxy(monkeypatch, fresh_state)

    async def _scenario():
        creating = asyncio.ensure_future(fresh_state.ensure_session("newcomer", context_mode="isolated"))
        await asyncio.sleep(0.01)                      # 它已经进了登记锁、正在「冷启动」
        closing = await fresh_state.close_session("default")
        sess, created, applied = await creating
        return closing, sess, created

    closing, sess, created = asyncio.run(_scenario())
    assert created and sess.sid == "newcomer"          # 新会话建成了，而且是在同一个浏览器上
    assert closing["ok"] and "browser_shutdown" not in closing
    assert fresh_state.proxy is proxy and "newcomer" in fresh_state.sessions


def test_browser_shutdown_waits_for_a_session_creation_in_progress(monkeypatch, fresh_state):
    """空闲回收 / 关停要关浏览器时，另一个请求正在建会话：等它建完再关——否则那个
    请求拿着的实例会被从脚下抽走。"""
    proxy = _FakeProxy()
    fresh_state.proxy = proxy
    fresh_state._register_session("default", context_mode="user")
    _slow_ensure_proxy(monkeypatch, fresh_state)

    async def _scenario():
        creating = asyncio.ensure_future(fresh_state.ensure_session("newcomer", context_mode="isolated"))
        await asyncio.sleep(0.01)
        await fresh_state.shutdown_browser()
        return await creating

    sess, created, _ = asyncio.run(_scenario())
    assert created and sess.sid == "newcomer"          # 建完之后浏览器才被关掉
    assert fresh_state.proxy is None and fresh_state.sessions == {}


def test_reusing_a_stale_page_after_the_browser_was_recycled_reports_cleanly(monkeypatch, fresh_state, capsys):
    """浏览器刚被回收、请求带着旧会话进来：重新拉起又失败时，如实回「浏览器启动失败」
    带着原因，不是对着 None 取属性砸成 500。"""
    fresh_state.sessions["default"] = app_state.Session("default", context_mode="user")   # 浏览器已不在
    assert fresh_state.has_live_page("default") is False
    assert fresh_state.has_live_page("nobody") is False
    monkeypatch.setattr(routes, "report_dir", lambda: "/tmp")
    captured = []
    monkeypatch.setattr(executor, "execute_commands", _capture(captured))

    async def _no_browser(*args, **kwargs):        # 浏览器已被回收、也不为这个会话重拉
        raise RuntimeError("浏览器已被回收")
    monkeypatch.setattr(fresh_state, "ensure_proxy", _no_browser)
    resp = asyncio.run(routes.handle_run(_FakeReq({"commands": [{"action": "get_title"}]})))
    assert resp.status == 200 and json.loads(resp.text)["ok"] is False
    assert "浏览器已被回收" in json.loads(resp.text)["error"] and captured == []


def test_closing_the_browser_logs_one_line_and_attach_says_disconnected(monkeypatch, fresh_state, capsys) -> None:
    """关浏览器只记一行，由真正关浏览器的 BrowserProxy.stop() 来记（运行态那一层不
    重复记——两层都记的话日志里连着两行「浏览器已关闭」）：managed「浏览器已关闭」；attach「已断开
    浏览器连接（用户浏览器保持运行）」——按模式说，不看连接时有没有现成的 context
    （attach 永不关用户的浏览器）。"""
    async def _close_nothing():
        return None

    def _real_proxy(mode: str) -> BrowserProxy:      # 真的 stop()，只把「关什么」换成空操作
        proxy = BrowserProxy(mode=mode)
        monkeypatch.setattr(proxy, "_close_all", _close_nothing)
        return proxy

    fresh_state.proxy = _real_proxy("managed")
    assert asyncio.run(fresh_state.shutdown_browser()) is True
    assert capsys.readouterr().out.count("浏览器已关闭") == 1

    fresh_state.proxy = _real_proxy("attach")
    assert asyncio.run(fresh_state.shutdown_browser()) is True
    out = capsys.readouterr().out
    assert "已断开浏览器连接（用户浏览器保持运行）" in out and "浏览器已关闭" not in out


def test_shutdown_reaches_sigterm_even_if_the_cleanup_itself_blows_up(monkeypatch, fresh_state):
    """收尾途中抛出任何异常也必须走到 SIGTERM（finally）：否则进程僵死在维护态，而且
    收尾的幂等闩已经落下，信号路径再进来也不会重做。"""
    async def _boom():
        raise RuntimeError("stdout 已断，连日志都写不出去")
    monkeypatch.setattr(shutdown, "exit_cleanup", _boom)
    sent = []
    monkeypatch.setattr(shutdown, "os", SimpleNamespace(getpid=os.getpid,
                                                        kill=lambda pid, sig: sent.append(sig)))
    with pytest.raises(RuntimeError):
        asyncio.run(shutdown.do_shutdown())
    assert sent == [signal.SIGTERM]


# ── 关停不等卡死的建会话 / 拉起（锁只拿很短的一会儿）──────────────────

@pytest.mark.parametrize("lock_name", ["_registry_lock", "_broker_lock"])
def test_shutdown_does_not_wait_for_a_creator_stuck_on_a_dead_driver(
        monkeypatch, fresh_state, capsys, lock_name):
    """建会话 / 拉起浏览器卡在一个不再应答的 driver 上时，它会一直占着锁。关停不能
    无限等它（driver 可以在启动导航途中被冻结，不限时的话整个进程陪它一起卡死）——排水阶段
    已经等过；这里拿不到锁就照样往下关，并把卡住的那一半按进程表补登记再回收。"""
    monkeypatch.setattr(app_state, "SHUTDOWN_LOCK_WAIT_SEC", 0.05)
    monkeypatch.setattr(app_state, "BROWSER_STOP_SEC", 0.05)
    monkeypatch.setattr(records, "_tree", TREE)
    seen = _spy_reap(monkeypatch)
    registered = []
    monkeypatch.setattr(app_state, "register_stray_tree", lambda: registered.append(1))
    fresh_state.proxy = _FakeProxy(stop_result=False)
    fresh_state._register_session("default", context_mode="user")

    async def _scenario():
        stuck_on = asyncio.Event()
        lock = getattr(fresh_state, lock_name)

        async def _stuck_creator():          # 拿着锁、await 在一个永不超过的 driver 调用上
            async with lock:
                await stuck_on.wait()
        creator = asyncio.ensure_future(_stuck_creator())
        await asyncio.sleep(0)               # 它已经拿到锁
        try:
            return await asyncio.wait_for(fresh_state.shutdown_browser(), timeout=3)
        finally:
            creator.cancel()

    assert asyncio.run(_scenario()) is False       # 没有卡死：限时之内返回「没关干净」
    assert registered == [1] and seen == [TREE]    # 补登记 + 按登记回收
    assert fresh_state.proxy is None and fresh_state.sessions == {}


def test_shutdown_takes_the_locks_when_they_are_free(monkeypatch, fresh_state, capsys):
    """锁没人占着就正常拿到：走的是干净关闭，不需要补登记。"""
    monkeypatch.setattr(records, "_tree", TREE)
    monkeypatch.setattr(app_state, "register_stray_tree",
                        lambda: pytest.fail("没人卡住，不该走补登记的兜底路径"))
    fresh_state.proxy = _FakeProxy(stop_result=True)
    assert asyncio.run(fresh_state.shutdown_browser()) is True
    assert records.current_tree() == records.empty_tree()
    assert not fresh_state._registry_lock.locked() and not fresh_state._broker_lock.locked()
