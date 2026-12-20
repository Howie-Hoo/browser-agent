"""E2E 公共助手里有分支的那几个 — 兜底清理只动登记在案、身份对得上的进程；等进程树登记。

这些助手在 E2E 的收尾路径上，三平台都走：Windows 上没有 SIGKILL，裸 pid 也认不出进程是不是
当初那一个——单测里替身掉进程表与信号，把「走哪条路」钉住。本地测试页的服务也在本文件
钉一条：监听队列要接得住一次导航同时开出来的那几个连接。

运行：pytest tests/test_harness_e2e.py -q
"""
from __future__ import annotations

import json
import os
import signal
import sys
import threading
import time
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import e2e_helpers as eh  # noqa: E402
from browser_agent import proc_tree  # noqa: E402

TREE = {"driver_pid": 4321, "browser_pid": 4322, "profile_dir": "/tmp/ba-profile", "driver_start": "x"}


def _service(home: str) -> SimpleNamespace:
    return SimpleNamespace(proc=None, home=home)        # 服务进程已由用例自己收掉


def test_last_resort_cleanup_hands_the_recorded_tree_to_the_identity_checked_reaper(monkeypatch, tmp_path) -> None:
    """登记过的 driver 还活着：交给被测代码的 reap_tree（按 pid + 启动时间 + profile 目录核对
    身份才动手）。不自己拿 pid 去杀，也不对它调 resume / 信号——登记过的 pid 可能已经被别的
    进程复用。"""
    reaped = []
    monkeypatch.setattr(proc_tree, "reap_tree", lambda tree: reaped.append(tree))

    def forbidden(*a, **k):
        raise AssertionError("不该绕过登记直接对 pid 发信号")
    monkeypatch.setattr(eh.os, "kill", forbidden)
    monkeypatch.setattr(eh.os, "killpg", forbidden, raising=False)      # Windows 上没有 killpg
    monkeypatch.setattr(eh, "resume_process", forbidden)
    monkeypatch.setattr(eh, "pid_alive", lambda pid: pid == 4321)
    eh.kill_tree_quietly(_service(str(tmp_path / "home")), TREE)
    assert reaped == [TREE]


def test_last_resort_cleanup_touches_nothing_once_the_tree_is_gone(monkeypatch, tmp_path) -> None:
    """用例通过时残留早已回收：不列进程表、不发信号，只收掉临时 HOME。用例在登记之前就失败
    （tree 还是空的）同样什么都不碰。"""
    def forbidden(*a, **k):
        raise AssertionError("不该走到回收")
    monkeypatch.setattr(proc_tree, "reap_tree", forbidden)
    monkeypatch.setattr(eh, "pid_alive", lambda pid: False)
    home = tmp_path / "home"
    home.mkdir()
    eh.kill_tree_quietly(_service(str(home)), TREE)
    assert not home.exists()
    eh.kill_tree_quietly(_service(str(tmp_path / "never-made")), {})
    assert not (tmp_path / "never-made").exists()


def test_last_resort_cleanup_ends_the_service_itself_only_while_it_is_still_running(monkeypatch, tmp_path) -> None:
    """服务进程是本用例 Popen 出来的孩子：还在跑才整组带走（Windows 单杀进程）；已经退出的
    不动——它的 pid 可能已经被复用。"""
    monkeypatch.setattr(proc_tree, "reap_tree", lambda tree: [])
    monkeypatch.setattr(eh, "pid_alive", lambda pid: False)       # 树里的成员都已经不在了
    ended = []
    running = SimpleNamespace(proc=SimpleNamespace(pid=4310, poll=lambda: None), home=str(tmp_path))
    exited = SimpleNamespace(proc=SimpleNamespace(pid=4311, poll=lambda: 0), home=str(tmp_path))
    if os.name != "nt":                                           # POSIX：整组带走，组号是服务进程自己的 pid
        monkeypatch.setattr(eh.os, "killpg", lambda pid, sig: ended.append((pid, sig)))
        eh.kill_tree_quietly(running, TREE)
        assert ended == [(4310, signal.SIGKILL)]
    else:                                                         # Windows：单杀进程
        running.proc.kill = lambda: ended.append(4310)
        exited.proc.kill = lambda: ended.append(4311)
        eh.kill_tree_quietly(running, TREE)
        assert ended == [4310]
    ended.clear()
    eh.kill_tree_quietly(exited, TREE)
    assert ended == []


def test_waiting_for_the_tree_record_reads_the_cases_own_record(tmp_path) -> None:
    """实例记录落盘、且里面有 driver 与 profile 目录之后才返回；读到写了一半的 JSON 当作还没有。"""
    path = eh.record_file(str(tmp_path), 18805)
    os.makedirs(os.path.dirname(path))
    with open(path, "w", encoding="utf-8") as f:
        f.write('{"tree": {"driver_pid": 7')            # 写了一半
    expected = {"driver_pid": 7, "browser_pid": 8, "profile_dir": "/tmp/p", "driver_start": "s"}

    def finish_writing():
        time.sleep(0.2)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"tree": expected}, f)
    threading.Thread(target=finish_writing, daemon=True).start()
    assert eh.wait_tree_recorded(str(tmp_path), 18805, timeout=10) == expected


def test_waiting_for_the_tree_record_needs_the_driver_too(tmp_path) -> None:
    """浏览器先记上、driver 还没记上的那一刻不算齐：调用方要拿 driver_pid 去冻结 / 回收。"""
    path = eh.record_file(str(tmp_path), 18805)
    os.makedirs(os.path.dirname(path))
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"tree": {"profile_dir": "/tmp/p", "browser_pid": 8}}, f)
    try:
        eh.wait_tree_recorded(str(tmp_path), 18805, timeout=0.3)
    except AssertionError:
        pass
    else:
        raise AssertionError("只有 profile 目录、driver 还没登记时不该返回")


def test_waiting_for_the_tree_record_gives_up_with_what_it_saw(tmp_path) -> None:
    """记录里一直没有浏览器树：到期限就带着读到的东西失败，不无限等。"""
    path = eh.record_file(str(tmp_path), 18805)
    os.makedirs(os.path.dirname(path))
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"pid": 1}, f)
    started = time.monotonic()
    try:
        eh.wait_tree_recorded(str(tmp_path), 18805, timeout=0.5)
    except AssertionError as e:
        assert "pid 文件里没有浏览器树记录" in str(e)
    else:
        raise AssertionError("应当失败")
    assert time.monotonic() - started < 5


def test_waiting_for_the_tree_to_vanish_polls_until_nothing_is_left(monkeypatch) -> None:
    """子进程比主进程晚退：一直等到一棵都不在；到期限还在的成员原样返回，读不到进程表返回 None。"""
    answers = iter([[object(), object()], [object()], []])
    monkeypatch.setattr(proc_tree, "tree_leftovers", lambda tree: next(answers))
    monkeypatch.setattr(eh.time, "sleep", lambda seconds: None)
    assert eh.wait_tree_gone(TREE, timeout=5) == []
    monkeypatch.setattr(proc_tree, "tree_leftovers", lambda tree: [object()])
    assert len(eh.wait_tree_gone(TREE, timeout=0)) == 1

    def unreadable(tree):                                # 进程表读不到 ≠ 没有残留：接着等到期限
        unreadable.calls += 1
        return None
    unreadable.calls = 0
    monkeypatch.setattr(proc_tree, "tree_leftovers", unreadable)
    assert eh.wait_tree_gone(TREE, timeout=0.4) is None and unreadable.calls >= 2


def test_page_server_queues_a_whole_burst_before_it_gets_to_accept_any() -> None:
    """一次导航 Chrome 同时开好几个连接；服务线程一时没被调度到（runner 忙）时它们都排在
    监听队列里。队列太小的话，排不队的连接被重置或连不上——首屏导航落在错误页上。"""
    import socket
    srv = eh._PageServer(("127.0.0.1", 0), eh._Handler)     # 不起服务线程：模拟一时没人 accept
    port = srv.server_address[1]
    conns = []
    try:
        for _ in range(32):                                  # 远多于默认的 5 个
            conns.append(socket.create_connection(("127.0.0.1", port), timeout=2))
    finally:
        for conn in conns:
            conn.close()
        srv.server_close()


class _TitleService:
    """list_user_tabs 与 /status 的替身：记下每次调用给的客户端超时；outcome 给了就抛它。"""

    def __init__(self, outcome: Exception | None = None, browser_active: bool = True):
        self.home, self.port, self.timeouts, self.outcome = "/nonexistent", 18001, [], outcome
        self.browser_active = browser_active

    def get(self, path, **kw):
        return {"browser_active": self.browser_active}

    def run(self, commands, sid="", **kw):
        self.timeouts.append(kw.get("timeout"))
        if self.outcome is not None:
            raise self.outcome
        return {"steps": [{"ok": True, "data": {"tabs": [{"title": "标题页"}]}}]}


def test_waiting_for_a_title_outlasts_the_servers_own_cold_connect(monkeypatch) -> None:
    """服务还没连上浏览器时，第一个请求先做冷连接——服务端最长等 BROWSER_AGENT_CONNECT_TIMEOUT_MS。
    客户端这一下的超时要盖过它：短了的话，慢 runner 上看到的只是测试自己的 ReadTimeout，
    而不是服务端的结论（连上了，或连不上、为什么）。两个数读的是同一个环境变量。"""
    import test_e2e_attach as attach
    monkeypatch.setenv("BROWSER_AGENT_CONNECT_TIMEOUT_MS", "60000")      # 与轮询窗口（30 秒）分得开
    cold = _TitleService(browser_active=False)
    attach._wait_for_title(cold, "标题页")
    assert cold.timeouts and all(90 - 1 <= t <= 90 + 1 for t in cold.timeouts)   # 冷连接上限 60 秒 + 窗口 30 秒


def test_waiting_for_a_title_on_a_connected_service_keeps_the_short_window(monkeypatch) -> None:
    """浏览器已经连上：没有冷连接那一段，真读不到标题时 30 秒就暴露，不白等两分钟。"""
    import test_e2e_attach as attach
    monkeypatch.setenv("BROWSER_AGENT_CONNECT_TIMEOUT_MS", "60000")
    warm = _TitleService(browser_active=True)
    attach._wait_for_title(warm, "标题页")
    assert warm.timeouts and all(30 - 1 <= t <= 30 + 1 for t in warm.timeouts)


def test_a_title_wait_that_cannot_ask_the_status_gets_the_cold_connect_budget(monkeypatch) -> None:
    """问不到 /status 按没连上算：预算只会多给，不会少给。"""
    import test_e2e_attach as attach
    svc = _TitleService()

    def _down(path, **kw):
        raise RuntimeError("连不上")
    svc.get = _down
    monkeypatch.setenv("BROWSER_AGENT_CONNECT_TIMEOUT_MS", "60000")
    attach._wait_for_title(svc, "标题页")
    assert svc.timeouts and svc.timeouts[0] >= 90 - 1


def test_waiting_for_a_title_reports_the_service_log_when_the_server_never_answers(tmp_path, monkeypatch) -> None:
    """整个预算等完还没有回应：报的是一句带预算的话和服务日志末尾，不是光秃秃的 ReadTimeout。"""
    import httpx
    import test_e2e_attach as attach
    svc = _TitleService(outcome=httpx.ReadTimeout("timed out"))
    svc.home = str(tmp_path)
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "server-18001.log").write_text("2026-12-20 23:00:00 INFO 浏览器启动中（attach）\n",
                                                        encoding="utf-8")
    monkeypatch.setattr(attach.time, "sleep", lambda s: None)
    with pytest.raises(AssertionError) as caught:
        attach._wait_for_title(svc, "标题页")
    assert "没有回应 list_user_tabs" in str(caught.value) and "浏览器启动中（attach）" in str(caught.value)


def test_e2e_subprocesses_read_only_the_config_in_their_own_home(tmp_path, monkeypatch) -> None:
    """E2E 起的子进程（服务、CLI）只读测试自己 HOME 里的配置文件（BROWSER_AGENT_CONFIG 钉过去）：
    开发机仓库根的 browser_agent.yaml、环境变量里的 BROWSER_AGENT_CONFIG 都不渗进来——否则
    套件写进 HOME 的配置在别的机器上被静默盖掉，用例随机器漂移。HOME 里没有配置文件就给
    一份空的；产物目录跟着 HOME 走，仓库在 PYTHONPATH 上。"""
    started = []

    class _Response:
        status_code = 200

        def json(self):
            return {"service": "browser_agent"}

    class _Http:
        def get(self, *args, **kwargs):
            return _Response()

    def _popen(cmd, **kwargs):
        started.append(kwargs["env"])
        return SimpleNamespace(pid=4321)

    monkeypatch.setattr(eh.subprocess, "Popen", _popen)
    monkeypatch.setattr(eh.subprocess, "run",
                        lambda cmd, **kwargs: started.append(kwargs["env"]) or SimpleNamespace(returncode=0, stdout="", stderr=""))
    monkeypatch.setenv("BROWSER_AGENT_CONFIG", "/elsewhere/browser_agent.yaml")
    home = str(tmp_path)
    cfg = tmp_path / "browser_agent.yaml"
    cfg.write_text("browser:\n  timeout: 90000\n", encoding="utf-8")     # 用例自己写进 HOME 的配置
    s = eh.Service(18001, home)
    s.http.close()
    s.http = _Http()
    s.start()
    eh.run_cli(home, "status", port=18001)
    assert [env["BROWSER_AGENT_CONFIG"] for env in started] == [str(cfg), str(cfg)]
    assert cfg.read_text(encoding="utf-8") == "browser:\n  timeout: 90000\n"      # 已有的配置原样保留
    assert started[0]["BROWSER_AGENT_HOME"] == home and started[0]["BROWSER_AGENT_REPORT_DIR"] == os.path.join(home, "reports")
    cfg.unlink()
    s.http = _Http()
    s.start()                                                    # HOME 里没有配置文件
    assert started[-1]["BROWSER_AGENT_CONFIG"] == str(cfg) and cfg.read_text(encoding="utf-8").strip() == "{}"


def test_a_request_without_an_explicit_timeout_keeps_the_clients_default(tmp_path) -> None:
    """不给 timeout 的请求沿用客户端默认的 90 秒：显式的 None 在 httpx 里是「不限时」，不能往下传
    ——否则服务一挂死，用例就跟着无限期等下去。给了的照传，并且不进请求体。"""
    import json as _json

    seen = []

    class _Http:
        def post(self, url, json=None, **kw):
            seen.append((_json.dumps(json, ensure_ascii=False), kw.get("timeout", "未传")))
            return SimpleNamespace(json=lambda: {"ok": True})

    s = eh.Service(18001, str(tmp_path))
    s.http.close()
    s.http = _Http()
    s.run([{"action": "get_title"}], sid="s1")
    s.run([{"action": "get_title"}], sid="s2", timeout=12.5, context="user")
    (body, timeout), (body2, timeout2) = seen
    assert timeout == "未传" and timeout2 == 12.5
    assert '"session_id": "s1"' in body and '"context": "user"' in body2 and "timeout" not in body2


def test_log_tail_is_the_end_of_the_instances_own_log(tmp_path) -> None:
    home = tmp_path / "home"
    os.makedirs(os.path.join(home, "logs"))
    with open(eh.log_file(str(home), 18805), "w", encoding="utf-8") as f:
        f.write("".join(f"line {i}\n" for i in range(100)))
    assert eh.log_tail(str(home), 18805, lines=3) == "line 97\nline 98\nline 99\n"
    assert eh.log_tail(str(tmp_path / "elsewhere"), 18805) == "(没有日志文件)"
