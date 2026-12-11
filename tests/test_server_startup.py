"""服务启动单测 — 端口占用检查、前任残留、实例记录写入、首次后台拉起、启动钩子与心跳。"""
import asyncio
import json
import os
import socket
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import app_state  # noqa: E402
from browser_agent import executor  # noqa: E402
from browser_agent import instance  # noqa: E402
from browser_agent import proc_tree  # noqa: E402
from browser_agent import records  # noqa: E402
from browser_agent import server  # noqa: E402
from browser_agent import utils  # noqa: E402
from server_harness import (  # noqa: E402
    HALF,
    TREE,
    _PROFILE,
    _FakeProxy,
    _free_port,
    _spy_reap,
    _sync_raises,
    fresh_state,  # noqa: F401
)


# ── 启动：端口占用检查 / 前任残留 / 旧版记录退场 ────────────────

def test_bind_listener_takes_the_port_or_says_why():
    """端口是实例的身份：拿到的是一个真的在听的套接字（直接交给 aiohttp），拿不到就
    给出原因——绑定本身就是检查，没有「探测完再绑」的窗口。"""
    sock, why = utils.bind_listener(0)           # 0 = 让系统挑一个空闲端口
    try:
        port = sock.getsockname()[1]
        assert why == "" and sock.getsockname()[0] == "127.0.0.1"
        with socket.create_connection(sock.getsockname(), timeout=2):   # 已经在听
            pass
        other, why = utils.bind_listener(port)
        assert other is None and why == f"端口 {port} 已被占用"
    finally:
        sock.close()
    fresh, why = utils.bind_listener(port)       # 上一个监听者关了就释放（TIME_WAIT 不算占用）
    assert fresh is not None and why == ""
    fresh.close()


def test_bind_listener_reports_ports_it_cannot_bind():
    sock, why = utils.bind_listener(1)           # 特权端口：未提权时绑定被拒——原因里不写「被占用」
    if sock is not None:                         # CI 的 root / 特权环境里能绑上
        sock.close()
        pytest.skip("当前环境可以绑定特权端口")
    assert "无法绑定" in why and "已被占用" not in why


def test_busy_port_is_refused_before_anything_starts(monkeypatch, fresh_state, capsys):
    """端口被占就不启动。在写实例记录、回收前任残留、清旧版记录之前就退出——那些都只
    属于拿到端口的实例；没拿到端口的实例若也写记录，会盖掉在跑实例的记录、退出时又把它删掉。"""
    port = _free_port()
    squatter, _ = utils.bind_listener(port)
    try:
        live = {"service": "browser_agent", "pid": 4321, "port": port,
                "instance_id": "inst-live", "tree": TREE}
        records.write(port, 4321, "inst-live", TREE)
        touched = []
        monkeypatch.setattr(app_state, "write_instance_record", lambda: touched.append("record"))
        monkeypatch.setattr(app_state, "reap_predecessor", lambda p: touched.append("reap"))
        monkeypatch.setattr(records, "retire_legacy", lambda: touched.append("legacy"))
        monkeypatch.setattr(server.web, "run_app", lambda *a, **k: pytest.fail("端口被占时不该启动"))
        assert server.main([f"--port={port}"]) == 2
        assert touched == [] and records.read(port) == live
        err = capsys.readouterr().err
        assert "已被占用" in err and "不启动" in err
    finally:
        squatter.close()


def test_listen_failure_after_the_bind_is_reported_cleanly(monkeypatch, fresh_state, capsys):
    """端口拿到了、交给 aiohttp 时却监听失败：一句原因 + 退出码 2，不是 traceback，
    监听套接字也要放掉。"""
    real_bind = utils.bind_listener
    held = []

    def _bind(port):
        sock, why = real_bind(port)
        held.append(sock)
        return sock, why
    monkeypatch.setattr(server, "bind_listener", _bind)
    monkeypatch.setattr(server.web, "run_app", _sync_raises(OSError(48, "address already in use")))
    assert server.main([f"--port={_free_port()}"]) == 2
    assert "无法监听" in capsys.readouterr().err
    assert held[0].fileno() == -1                 # 已经关掉


def test_startup_passes_its_bound_socket_to_aiohttp(monkeypatch, fresh_state):
    """绑定与监听用的是同一个套接字：中间没有「探测完再让别人绑」的窗口。"""
    real_bind = utils.bind_listener
    held = []
    monkeypatch.setattr(server, "bind_listener", lambda port: held.append(real_bind(port)) or held[-1])
    seen = []
    monkeypatch.setattr(server.web, "run_app", lambda app, **kw: seen.append(kw))
    monkeypatch.setattr(server, "build_app", lambda: SimpleNamespace(on_startup=[], on_cleanup=[]))
    assert server.main([f"--port={_free_port()}"]) == 0
    assert list(seen[0]) == ["sock", "print"] and seen[0]["sock"] is held[0][0]   # 不另传 host / port
    assert held[0][0].fileno() == -1


def test_main_exit_code_for_a_bad_argument(monkeypatch, fresh_state, capsys):
    monkeypatch.setattr(server.web, "run_app", lambda *a, **k: pytest.fail("配置有误不该启动"))
    assert server.main(["--port=abc"]) == 2
    assert "--port" in capsys.readouterr().err


def test_startup_reaps_the_predecessors_leftovers_and_retires_the_legacy_record(
        monkeypatch, fresh_state, isolated_home, capsys):
    """同端口前任实例被硬杀、driver 挂死留下的孤儿：新实例启动时顺手回收，不必等谁来跑
    清理工具；旧版的单例记录文件（进程已不在）一并退场。"""
    port = _free_port()
    records.write(port, 999, "inst-old", TREE)
    legacy = isolated_home / records.LEGACY_FILE_NAME
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(json.dumps({"pid": 999}), encoding="utf-8")
    monkeypatch.setattr(proc_tree, "is_alive", lambda pid: False)
    seen = _spy_reap(monkeypatch, reaped=[(901, "chrome --user-data-dir=…")])
    started = []
    monkeypatch.setattr(server.web, "run_app", lambda app, **k: started.append(app))
    assert server.main([f"--port={port}"]) == 0 and len(started) == 1
    assert seen == [TREE]
    assert not legacy.exists()
    assert "回收了同端口前任实例" in capsys.readouterr().out


def test_reap_predecessor_tolerates_a_corrupt_or_unreadable_record(monkeypatch, fresh_state, capsys):
    assert app_state.reap_predecessor(7788) is None             # 没有记录：什么都不做
    path = Path(records.path_for(7788))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pid": 1, "tree": ["not", "a", "tree"]}), encoding="utf-8")
    seen = _spy_reap(monkeypatch)
    app_state.reap_predecessor(7788)
    assert seen == [] and records.current_tree() == records.empty_tree()   # 登记的树形状不对：按「没有登记」处理

    path.write_text(json.dumps({"pid": 1, "tree": TREE}), encoding="utf-8")
    monkeypatch.setattr(proc_tree, "reap_tree", _sync_raises(RuntimeError("ps blew up")))
    app_state.reap_predecessor(7788)                             # 回收失败不阻断启动
    out = capsys.readouterr().out
    assert "核对前任实例" in out and "ps blew up" in out
    assert records.current_tree() == TREE                        # 核对不了：登记接管过来，不丢


def test_predecessor_leftovers_that_cannot_be_confirmed_are_adopted(monkeypatch, fresh_state, capsys):
    """进程表拿不到：无从确认前任的残留是否还在。把它的登记接管过来——随后写本实例的
    记录时不会把它覆盖掉，残留不会从此无人认领。"""
    path = Path(records.path_for(7788))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pid": 1, "tree": TREE}), encoding="utf-8")
    _spy_reap(monkeypatch)
    monkeypatch.setattr(proc_tree, "tree_leftovers", lambda tree, procs=None: None)   # 进程表拿不到
    app_state.reap_predecessor(7788)
    assert records.current_tree() == TREE
    app_state.write_instance_record()
    assert records.read(7788)["tree"] == TREE                   # 前任的登记没有被覆盖
    assert "无法确认已全部回收" in capsys.readouterr().out


def test_predecessor_leftovers_that_survive_the_reap_are_adopted(monkeypatch, fresh_state, capsys):
    """回收之后还有不肯走的：同样接管登记（下次拉起浏览器 / 退出时再收），并如实说。"""
    path = Path(records.path_for(7788))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pid": 1, "tree": TREE}), encoding="utf-8")
    _spy_reap(monkeypatch)
    still_there = [proc_tree.Proc(901, 1, f"chrome --user-data-dir={_PROFILE}")]
    monkeypatch.setattr(proc_tree, "tree_leftovers", lambda tree, procs=None: still_there)
    app_state.reap_predecessor(7788)
    assert records.current_tree() == TREE and "仍有残留" in capsys.readouterr().out


def test_predecessor_tree_is_dropped_once_confirmed_gone(monkeypatch, fresh_state, capsys):
    path = Path(records.path_for(7788))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pid": 1, "tree": TREE}), encoding="utf-8")
    seen = _spy_reap(monkeypatch, reaped=[(901, "chrome")])
    app_state.reap_predecessor(7788)
    assert seen == [TREE] and records.current_tree() == records.empty_tree()
    assert "回收了同端口前任实例" in capsys.readouterr().out


def test_write_record_captures_this_instance(monkeypatch, fresh_state):
    port = _free_port()
    fresh_state.config["port"] = port
    monkeypatch.setattr(records, "_tree", TREE)
    monkeypatch.setattr(app_state, "os", SimpleNamespace(getpid=lambda: 424242))
    app_state.write_instance_record()
    assert records.read(port) == {"service": "browser_agent", "pid": 424242, "port": port,
                                  "instance_id": instance.INSTANCE_ID, "tree": TREE}


def test_record_write_failure_is_logged_not_fatal(monkeypatch, fresh_state, capsys):
    monkeypatch.setattr(records, "write", _sync_raises(OSError(28, "No space left on device")))
    app_state.write_instance_record()                                       # 不抛：服务照常运行，但要留痕
    assert "实例记录写入失败" in capsys.readouterr().out


def test_unrecognised_tree_is_logged_and_recorded_as_empty(monkeypatch, fresh_state, capsys):
    monkeypatch.setattr(proc_tree, "snapshot_tree", lambda server_pid: {})
    app_state.record_browser_tree()
    assert records.current_tree() == records.empty_tree()
    assert records.read(fresh_state.config["port"])["tree"] == records.empty_tree()
    assert "未能在进程表里认出浏览器树" in capsys.readouterr().out


def test_record_browser_tree_reaps_the_previous_registration_first(monkeypatch, fresh_state, capsys):
    monkeypatch.setattr(records, "_tree", TREE)
    seen = _spy_reap(monkeypatch)
    monkeypatch.setattr(proc_tree, "snapshot_tree", lambda server_pid: dict(HALF))
    app_state.record_browser_tree()
    assert seen == [TREE] and records.current_tree() == HALF
    assert records.read(fresh_state.config["port"])["tree"] == HALF
    assert "浏览器进程树已登记: driver=11 browser=0" in capsys.readouterr().out


# ── 首次拉起（后台任务）──

def test_initial_launch_counts_as_inflight_and_shares_the_registry_lock(monkeypatch, fresh_state):
    """启动后的自动拉起在后台跑，但计入在途、与建会话同一把登记锁：关停排水与空闲回收
    都看得见它，启动途中来的 /session/stop 会等它结束。只拉起、不开页。"""
    launched = []

    class _Navigable(_FakeProxy):
        navigated = []

        async def navigate(self, url):
            self.navigated.append(url)

    async def _slow_ensure_proxy(launch=None):      # 真实的冷启动会让出事件循环
        launched.append("launch")
        await asyncio.sleep(0.01)
        return True
    proxy = _Navigable()
    proxy._pages.clear()                            # 与真实 proxy 一致：刚启动的浏览器里没有页
    fresh_state.proxy = proxy
    monkeypatch.setattr(fresh_state, "ensure_proxy", _slow_ensure_proxy)
    fresh_state._register_session("default", context_mode="user")

    async def _scenario():
        starting = asyncio.ensure_future(fresh_state.initial_launch())
        await asyncio.sleep(0)                     # 它拿到了登记锁、正在拉起
        assert fresh_state.inflight == 1           # 关停排水、空闲回收都看得见它
        return await starting

    asyncio.run(_scenario())
    assert launched == ["launch"] and fresh_state.inflight == 0
    assert proxy.navigated == [] and proxy._pages == {}        # 启动不开标签页，也不导航


def test_initial_launch_failure_does_not_escape(monkeypatch, fresh_state, capsys):
    async def _boom(*args, **kwargs):
        raise RuntimeError("资源预检未通过：可用内存不足")
    monkeypatch.setattr(fresh_state, "ensure_proxy", _boom)
    asyncio.run(fresh_state.initial_launch())     # 不抛：服务照常监听
    assert "浏览器暂不启动" in capsys.readouterr().out and fresh_state.inflight == 0


# ── 启动钩子与心跳（模块级函数，main 只管顺序）────────────────────

_HOOK_PORT = 18899        # 测试端口：实例记录按它落文件（隔离 HOME 下，不绑不连）


def _startup_cfg(mode: str) -> server.Config:
    return server.Config(mode=mode, port=_HOOK_PORT, base_url="http://base.example")


def test_startup_hook_in_attach_mode_records_the_instance_and_waits_for_a_request(monkeypatch, fresh_state) -> None:
    """attach 惰性连接：启动钩子写实例记录，但不在启动时连接用户浏览器——没有后台
    拉起任务，运行态里也没有浏览器。"""
    fresh_state.config["port"] = _HOOK_PORT
    monkeypatch.setattr(fresh_state, "ensure_proxy",
                        lambda *a, **kw: pytest.fail("attach 不该在启动时连接浏览器"))
    app: dict = {}

    asyncio.run(server._on_startup(app, _startup_cfg("attach"), _HOOK_PORT, "log"))

    assert "initial_launch" not in app and fresh_state.proxy is None
    record = json.loads(Path(records.path_for(_HOOK_PORT)).read_text(encoding="utf-8"))
    assert record["port"] == _HOOK_PORT and record["instance_id"] == instance.INSTANCE_ID


def test_startup_hook_in_managed_mode_launches_the_browser_in_the_background(monkeypatch, fresh_state) -> None:
    """managed：浏览器在挂在 app 上的后台任务里拉起——钩子返回时它还没开始（HTTP 先
    开始应答）。只拉起：不开标签页、不导航，那些留给第一条用到页面的命令。"""
    fresh_state.config["port"] = _HOOK_PORT
    launched, navigated = [], []

    class _Navigable(_FakeProxy):
        async def navigate(self, url):
            navigated.append(url)

    async def _ensure_proxy(*args, **kwargs):
        launched.append("launch")
        fresh_state.proxy = _Navigable()

    monkeypatch.setattr(fresh_state, "ensure_proxy", _ensure_proxy)

    async def _scenario():
        app: dict = {}
        await server._on_startup(app, _startup_cfg("managed"), _HOOK_PORT, "log")
        assert launched == [] and "initial_launch" in app    # 钩子返回时拉起还在后台
        await app["initial_launch"]

    asyncio.run(_scenario())
    assert launched == ["launch"] and navigated == []         # 启动只拉起，不导航


def test_heartbeat_sweeps_recycles_then_probes_the_page(monkeypatch, fresh_state, capsys) -> None:
    """心跳一轮的顺序：页级空闲回收 → 整体空闲回收 → 页面活性探测。中间哪一步抛错都
    只记一行日志，后面的照做——它是兜底，不能被一次异常带停。"""
    steps = []

    class _Done(Exception):
        pass

    async def _sleep(sec):                  # 不等真的 60 秒；第二轮开始前停下，只验一轮
        if steps:
            raise _Done
        steps.append("sleep 60")

    async def _sweep(sid):
        steps.append(f"sweep {sid}")

    async def _recycle():
        steps.append("recycle")
        raise RuntimeError("回收出了点问题")

    async def _evaluate(expr):
        steps.append(f"evaluate {expr}")
        raise RuntimeError("页面已失效")

    monkeypatch.setattr(server, "asyncio", SimpleNamespace(sleep=_sleep))
    monkeypatch.setattr(executor, "sweep_idle_tabs", _sweep)
    monkeypatch.setattr(fresh_state, "idle_recycle", _recycle)
    fresh_state.proxy = _FakeProxy()
    fresh_state.proxy._page.evaluate = _evaluate

    with pytest.raises(_Done):
        asyncio.run(server._heartbeat())

    assert steps == ["sleep 60", "sweep None", "recycle", "evaluate 1+1"]
    out = capsys.readouterr().out
    assert "空闲回收异常" in out and "心跳检测失败" in out
