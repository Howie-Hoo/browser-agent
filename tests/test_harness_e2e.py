"""E2E 公共助手里有分支的那几个 — 兜底清理只动登记在案、身份对得上的进程；等进程树登记。

这些助手在 E2E 的收尾路径上，三平台都走：Windows 上没有 SIGKILL，裸 pid 也认不出进程是不是
当初那一个——单测里替身掉进程表与信号，把「走哪条路」钉住。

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


def test_log_tail_is_the_end_of_the_instances_own_log(tmp_path) -> None:
    home = tmp_path / "home"
    os.makedirs(os.path.join(home, "logs"))
    with open(eh.log_file(str(home), 18805), "w", encoding="utf-8") as f:
        f.write("".join(f"line {i}\n" for i in range(100)))
    assert eh.log_tail(str(home), 18805, lines=3) == "line 97\nline 98\nline 99\n"
    assert eh.log_tail(str(tmp_path / "elsewhere"), 18805) == "(没有日志文件)"
