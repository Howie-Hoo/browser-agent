"""实例记录与浏览器树登记生命周期单测 — 关干净就清，确认不了就留。"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import instance  # noqa: E402
from browser_agent import proc_tree  # noqa: E402
from browser_agent import records  # noqa: E402
from browser_agent import shutdown  # noqa: E402
from server_harness import (  # noqa: E402
    TREE,
    _PROFILE,
    _FakeProxy,
    _free_port,
    _spy_reap,
    fresh_state,  # noqa: F401
)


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
