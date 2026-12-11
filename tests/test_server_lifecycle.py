"""服务生命周期单测 — 拉起失败的收尾 / 浏览器关闭 / 服务退出收尾 / 启动预检与前任残留 /
实例记录 / 不该拉浏览器的端点。

跨 app_state（拉起 / 关闭 / 登记）、shutdown（退出收尾）、server（启动预检）与
routes 四个模块。这些是「谁拉起谁清理」在服务内部的落实点：浏览器树从拉起（含半途失败）起登记，
关闭没关干净、服务退出、下一个实例启动时，都按登记回收。进程表与回收是替身
（conftest），这里验证的是什么时候登记、什么时候回收、顺序对不对。
运行：pytest tests/test_server_lifecycle.py -q
"""
import asyncio
import json
import os
import signal
import socket
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import app_state  # noqa: E402  运行态：拉起 / 关闭 / 浏览器树登记
from browser_agent import executor  # noqa: E402  命令批执行
from browser_agent import instance  # noqa: E402  实例身份
from browser_agent import logs  # noqa: E402
from browser_agent import proc_tree  # noqa: E402
from browser_agent import records  # noqa: E402  实例记录
from browser_agent import routes  # noqa: E402  HTTP 处理函数
from browser_agent import server  # noqa: E402  进程入口
from browser_agent import shutdown  # noqa: E402  关停流程
from browser_agent import utils  # noqa: E402
from browser_agent.proxy import BrowserProxy  # noqa: E402  浏览器操作核心（只构造、不启动）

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
    monkeypatch.setattr(logs, "activate", lambda port: str(isolated_home / "logs" / f"server-{port}.log"))
    return state


# ── 拉起失败：先登记半启动的树，再关；关不掉就按登记回收 ──────────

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
    """实测回归：driver 冻结后 Playwright 的 close 永不返回——POST /shutdown 被受理，服务却
    卡在关浏览器这一步，永久停在维护态。stop() 限时放弃并如实返回 False。"""
    from browser_agent import proxy as proxy_mod
    from browser_agent.proxy import BrowserProxy
    monkeypatch.setattr(proxy_mod, "BROWSER_STOP_SEC", 0.01)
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


def _raises(error):
    async def _fn(*args, **kwargs):
        raise error
    return _fn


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
    属于拿到端口的实例；以前这个失败了的实例会盖掉在跑实例的记录、退出时又把它删掉。"""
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
    assert list(seen[0]) == ["sock", "print"] and seen[0]["sock"] is held[0][0]   # 不再另传 host / port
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


def _sync_raises(error):
    def _fn(*args, **kwargs):
        raise error
    return _fn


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


# ── 不该拉浏览器的端点 / 当前生效配置 ──────────────────────

def test_auth_profiles_lists_files_without_launching_a_browser(monkeypatch, fresh_state, isolated_home):
    """以前 GET /auth/profiles 先 ensure_proxy()：attach 模式下为了列个清单就凭空弹一次授权请求。"""
    profiles = isolated_home / "profiles"
    profiles.mkdir(parents=True)
    (profiles / "demo.json").write_text(
        json.dumps({"name": "demo", "auth": {"check": {"type": "url"}}}), encoding="utf-8")
    resp = asyncio.run(routes.handle_auth_profiles(_FakeReq()))
    assert json.loads(resp.text) == {"ok": True, "profiles": [
        {"name": "demo", "has_auth": True, "origin": None, "updated_at": None}], "count": 1}
    assert fresh_state.proxy is None


def test_status_reports_the_config_of_the_running_browser(monkeypatch, fresh_state):
    fresh_state.proxy = _FakeProxy()
    fresh_state.browser_config = {**fresh_state.config, "base_url": "http://launched.example", "headless": True}
    monkeypatch.setattr(fresh_state.proxy, "sandbox_info", lambda: {"state": "on", "reason": ""}, raising=False)
    out = json.loads(asyncio.run(routes.handle_status(_FakeReq())).text)
    assert out["browser_active"] is True
    assert out["base_url"] == "http://launched.example" and out["headless"] is True
    fresh_state.proxy = None                                   # 浏览器回收后：报服务级配置
    fresh_state.browser_config = None
    out = json.loads(asyncio.run(routes.handle_status(_FakeReq())).text)
    assert out["base_url"] == fresh_state.config["base_url"]


def test_auto_navigation_follows_the_running_browser(monkeypatch, fresh_state):
    """请求带入的地址只作用于那一次冷启动——之后的自动导航跟着当前这个浏览器走，
    服务级配置不被改写。"""
    fresh_state.proxy = _FakeProxy()
    fresh_state.browser_config = {**fresh_state.config, "base_url": "http://launched.example"}
    captured = []
    monkeypatch.setattr(routes, "report_dir", lambda: "/tmp")
    monkeypatch.setattr(executor, "execute_commands", _capture(captured))
    asyncio.run(routes.handle_run(_FakeReq({"commands": [{"action": "get_title"}]})))
    assert captured[0][0][0] == {"action": "navigate", "url": "http://launched.example"}
    assert captured[0][0][1] == {"action": "get_title"}       # 原命令跟在自动导航之后
    assert fresh_state.config["base_url"] != "http://launched.example"


def _capture(sink):
    async def _execute(commands, *args, **kwargs):
        sink.append((list(commands), args, kwargs))
        return {"ok": True, "steps": [], "screenshots": [], "errors": [], "summary": ""}
    return _execute


def test_macro_run_crash_is_logged_and_reported(monkeypatch, fresh_state):
    fresh_state.proxy = _FakeProxy()
    fresh_state._register_session("default", context_mode="user")
    app_state.STATE.macros["m"] = [{"action": "get_title"}]
    monkeypatch.setattr(executor, "execute_commands", _raises(KeyError("surprise")))
    resp = asyncio.run(routes.handle_macro_run(_FakeReq({"name": "m"})))
    out = json.loads(resp.text)
    assert out["ok"] is False and "宏执行崩溃" in out["error"] and "KeyError" in out["error"]
    assert resp.status == 200                                  # 业务端点恒 200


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

class _SlowContextProxy(_FakeProxy):
    """建隔离 context 很慢（真实场景几十到几百毫秒）：给别的任务留出插进来的时间。"""

    async def new_isolated_session(self, name):
        await asyncio.sleep(0.05)
        self._contexts[name] = object()
        return {"ok": True, "name": name}


def test_closing_the_last_session_while_another_one_is_being_created_keeps_the_browser(monkeypatch, fresh_state):
    """/session/stop 关掉最后一个会话的同一刻，另一个请求正在建新会话：不能把它脚下的
    浏览器关掉，也不能让它拿着一个已被丢弃的实例（以前是 NoneType 取属性，被当成
    「浏览器启动失败」报给调用方）。"""
    proxy = _SlowContextProxy()
    fresh_state.proxy = proxy
    fresh_state._register_session("default", context_mode="user")

    async def _scenario():
        creating = asyncio.ensure_future(fresh_state.ensure_session("newcomer", context_mode="isolated"))
        await asyncio.sleep(0.01)                      # 它已经进了登记锁、正等着建 context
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
    proxy = _SlowContextProxy()
    fresh_state.proxy = proxy
    fresh_state._register_session("default", context_mode="user")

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


# ── 登记的生命周期：关干净就清，确认不了就留 ─────────────────

def test_clean_close_clears_the_registration(monkeypatch, fresh_state):
    """关干净了就不留过期的 pid——那个 pid 迟早会被别的进程（可能是别的项目的
    Playwright driver）占用。"""
    monkeypatch.setattr(records, "_tree", TREE)
    fresh_state.proxy = _FakeProxy(stop_result=True)
    assert asyncio.run(fresh_state.shutdown_browser()) is True
    assert records.current_tree() == records.empty_tree()


def test_unclean_close_keeps_the_registration_while_leftovers_remain(monkeypatch, fresh_state):
    """没关干净、回收之后还有不肯走的：登记留着，退出时 / 下次拉起时 / 清理工具还能按它收。"""
    monkeypatch.setattr(records, "_tree", TREE)
    seen = _spy_reap(monkeypatch)
    still_there = [proc_tree.Proc(901, 1, f"chrome --user-data-dir={_PROFILE}")]
    monkeypatch.setattr(proc_tree, "tree_leftovers", lambda tree, procs=None: still_there)
    fresh_state.proxy = _FakeProxy(stop_result=False)
    assert asyncio.run(fresh_state.shutdown_browser()) is False
    assert seen == [TREE] and records.current_tree() == TREE


def test_unclean_close_clears_the_registration_once_nothing_is_left(monkeypatch, fresh_state):
    monkeypatch.setattr(records, "_tree", TREE)
    _spy_reap(monkeypatch)                             # 回收之后再核对：进程表拿不到（None）
    monkeypatch.setattr(proc_tree, "tree_leftovers", lambda tree, procs=None: None)
    fresh_state.proxy = _FakeProxy(stop_result=False)
    assert asyncio.run(fresh_state.shutdown_browser()) is False
    assert records.current_tree() == TREE              # 无从确认：留着


def test_exit_keeps_the_record_when_leftovers_cannot_be_ruled_out(monkeypatch, fresh_state, capsys):
    """退出时浏览器关干净了，但登记在案的树核对不了（进程表拿不到）：记录不能删。"""
    port = _free_port()
    fresh_state.config["port"] = port
    records.write(port, os.getpid(), instance.INSTANCE_ID, TREE)
    monkeypatch.setattr(records, "_tree", TREE)
    _spy_reap(monkeypatch)
    monkeypatch.setattr(proc_tree, "tree_leftovers", lambda tree, procs=None: None)
    fresh_state.proxy = _FakeProxy()
    asyncio.run(shutdown.exit_cleanup())
    assert records.read(port) is not None and "实例记录保留" in capsys.readouterr().out


def test_exit_keeps_the_record_while_a_leftover_is_still_alive(monkeypatch, fresh_state, capsys):
    port = _free_port()
    fresh_state.config["port"] = port
    records.write(port, os.getpid(), instance.INSTANCE_ID, TREE)
    monkeypatch.setattr(records, "_tree", TREE)
    _spy_reap(monkeypatch)
    alive = [proc_tree.Proc(901, 1, f"chrome --user-data-dir={_PROFILE}")]
    monkeypatch.setattr(proc_tree, "tree_leftovers", lambda tree, procs=None: alive)
    fresh_state.proxy = _FakeProxy()
    asyncio.run(shutdown.exit_cleanup())
    assert records.read(port) is not None and "仍有残留" in capsys.readouterr().out


# ── 首次拉起（后台任务）──

def test_initial_launch_counts_as_inflight_and_shares_the_registry_lock(monkeypatch, fresh_state):
    """启动后的自动拉起在后台跑，但计入在途、与建会话同一把登记锁：关停排水与空闲回收
    都看得见它，启动途中来的 /session/stop 会等它结束。"""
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
    fresh_state.proxy = proxy
    monkeypatch.setattr(fresh_state, "ensure_proxy", _slow_ensure_proxy)
    fresh_state._register_session("default", context_mode="user")

    async def _scenario():
        starting = asyncio.ensure_future(fresh_state.initial_launch("http://base.example"))
        await asyncio.sleep(0)                     # 它拿到了登记锁、正在拉起
        assert fresh_state.inflight == 1           # 关停排水、空闲回收都看得见它
        return await starting

    asyncio.run(_scenario())
    assert launched == ["launch"] and fresh_state.inflight == 0
    assert proxy.navigated == ["http://base.example"]          # 拉起后自动导航到 base_url


def test_initial_launch_failure_does_not_escape(monkeypatch, fresh_state, capsys):
    async def _boom(*args, **kwargs):
        raise RuntimeError("资源预检未通过：可用内存不足")
    monkeypatch.setattr(fresh_state, "ensure_proxy", _boom)
    asyncio.run(fresh_state.initial_launch("http://base.example"))     # 不抛：服务照常监听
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
    开始应答），随后导航到配置的 base_url。"""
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
    assert launched == ["launch"] and navigated == ["http://base.example"]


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


def test_closing_the_browser_logs_one_line_and_attach_says_disconnected(monkeypatch, fresh_state, capsys) -> None:
    """关浏览器只记一行，由真正关浏览器的 BrowserProxy.stop() 来记（运行态那一层不再
    重复——此前日志里连着两行「浏览器已关闭」）：managed「浏览器已关闭」；attach「已断开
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


class _FakeBrowser:
    """playwright Browser 的最小替身：记下事件处理器，close() 时触发 disconnected。"""

    def __init__(self):
        self.handlers: dict = {}

    def on(self, event: str, handler) -> None:
        self.handlers[event] = handler

    async def close(self) -> None:
        self.handlers["disconnected"](self)


def test_an_unexpected_disconnect_is_flagged_but_our_own_stop_is_not(monkeypatch, capsys) -> None:
    """浏览器意外断开（用户关了浏览器、崩溃）→ 告警；stop() 主动关闭时 disconnected 是
    预期内的 → 不告警，只留 stop() 自己记的那一行结果。"""
    proxy = BrowserProxy(mode="managed")
    proxy._browser = _FakeBrowser()
    proxy._watch_disconnect()
    proxy._browser.handlers["disconnected"](proxy._browser)        # 意外断开
    assert capsys.readouterr().out.count("浏览器连接断开") == 1

    async def _close_all():                   # 真实的 close() 同样会触发 disconnected
        await proxy._browser.close()

    monkeypatch.setattr(proxy, "_close_all", _close_all)
    assert asyncio.run(proxy.stop()) is True
    out = capsys.readouterr().out
    assert "浏览器连接断开" not in out and out.count("浏览器已关闭") == 1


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


def test_service_log_survives_a_broken_stdout(isolated_home, capsys):
    """stdout 只是给人看的副本：管道断了不该让日志函数抛异常砸穿调用方（关停收尾里到处在调）。"""
    logs._LOGGER = None
    path = logs.activate(7788)

    class _Broken:
        def write(self, *a):
            raise BrokenPipeError()

        def flush(self):
            raise BrokenPipeError()
    real_stdout, sys.stdout = sys.stdout, _Broken()
    try:
        logs.service("第一条：stdout 在这一条上坏掉")
        logs.service("第二条：只写文件")
    finally:
        sys.stdout = real_stdout
    for h in logs._LOGGER.handlers:
        h.flush()
    content = open(path, encoding="utf-8").read()
    assert "第一条" in content and "第二条" in content and "stdout 不可写" in content



# ── 关停不等卡死的建会话 / 拉起（锁只拿很短的一会儿）──────────────────

@pytest.mark.parametrize("lock_name", ["_registry_lock", "_broker_lock"])
def test_shutdown_does_not_wait_for_a_creator_stuck_on_a_dead_driver(
        monkeypatch, fresh_state, capsys, lock_name):
    """建会话 / 拉起浏览器卡在一个不再应答的 driver 上时，它会一直占着锁。关停不能
    无限等它（实测：driver 在启动导航途中被冻结，整个进程陪它一起卡死）——排水阶段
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
