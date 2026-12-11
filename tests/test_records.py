"""实例记录（records 模块）单测 — 按端口分文件的读写 / 归属删除 / 全量列举 /
旧版单例文件退场 / 本进程浏览器树的登记与刷新。

进程表与回收是替身（conftest）：这里只验证记录文件与登记状态的逻辑。
运行：pytest tests/test_records.py -q
"""
import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import proc_tree  # noqa: E402
from browser_agent import records  # noqa: E402

def _profile(name: str) -> str:
    """一次性的 Playwright profile 目录（绝对路径，三平台一致）。"""
    return os.path.join(tempfile.gettempdir(), f"playwright_chromiumdev_profile-{name}")


TREE = {**proc_tree.empty_tree(), "driver_pid": 900, "browser_pid": 901, "profile_dir": _profile("x")}


@pytest.fixture(autouse=True)
def _no_registered_tree(monkeypatch):
    monkeypatch.setattr(records, "_tree", records.empty_tree())


# ── 记录文件 ─────────────────────────────────────────────

def test_path_is_pure_and_follows_the_isolated_home(isolated_home):
    """算路径不建目录、不写文件（import 期 / 只读场景都安全）。"""
    assert records.path_for(7788) == str(isolated_home / "run" / "7788.json")
    assert not isolated_home.exists()


def test_write_read_round_trip(isolated_home):
    records.write(7788, 4321, "inst-A", TREE)
    assert records.read(7788) == {"service": "browser_agent", "pid": 4321, "port": 7788,
                                  "instance_id": "inst-A", "tree": TREE}
    assert [p.name for p in (isolated_home / "run").iterdir()] == ["7788.json"]   # 原子写不留临时文件


def test_two_instances_never_overwrite_each_other(isolated_home):
    """同机多实例：各写各的文件——共用一份记录的话，后启动的实例会盖掉先启动的记录。"""
    records.write(7788, 1, "A", TREE)
    records.write(7810, 2, "B", None)
    assert records.read(7788)["instance_id"] == "A" and records.read(7810)["instance_id"] == "B"
    assert [p for p, _ in records.entries()] == [7788, 7810]      # 按端口升序


@pytest.mark.parametrize("content", ["{not json", "[1, 2]", "null", ""])
def test_unreadable_record_reads_as_none(isolated_home, content):
    path = Path(records.path_for(7788))
    path.parent.mkdir(parents=True)
    path.write_text(content, encoding="utf-8")
    assert records.read(7788) is None


def test_read_missing_record_is_none(isolated_home):
    assert records.read(7788) is None


def test_remove_deletes_own_record_only(isolated_home):
    """给了 instance_id 就只删自己的：文件已被别的实例接手时不动它。"""
    records.write(7788, 1, "inst-old", TREE)
    records.remove(7788, "inst-old")
    assert records.read(7788) is None
    records.write(7788, 2, "inst-new", TREE)
    records.remove(7788, "inst-old")            # 旧实例退出时想删记录：文件已是新实例的
    assert records.read(7788)["instance_id"] == "inst-new"
    records.remove(7788)                        # 不校验归属：清理工具用
    assert records.read(7788) is None


def test_remove_missing_record_is_a_no_op(isolated_home):
    records.remove(7788, "whoever")


def test_entries_skip_foreign_files_and_report_corrupt_ones(isolated_home):
    """目录里只认 <端口>.json；别的文件（临时文件、别人的文件）不认也不动。"""
    run = isolated_home / "run"
    run.mkdir(parents=True)
    records.write(7810, 2, "B", None)
    (run / "7788.json").write_text("{not json", encoding="utf-8")
    (run / "7788.json.123.tmp").write_text("", encoding="utf-8")
    (run / "notes.txt").write_text("hi", encoding="utf-8")
    (run / "99999.json").write_text("{}", encoding="utf-8")        # 不是合法端口
    assert records.entries() == [(7788, None), (7810, records.read(7810))]
    assert (run / "notes.txt").exists() and (run / "7788.json.123.tmp").exists()


def test_entries_without_directory_mean_no_instances(isolated_home):
    assert records.entries() == []


def test_writes_are_atomic_under_the_same_port(isolated_home, monkeypatch):
    """同一端口连续覆盖写：读者任何时候看到的都是完整的一份（临时文件 + 替换）。"""
    seen = set()
    real_replace = os.replace

    def _spy_replace(src, dst):
        seen.add(Path(src).name)
        return real_replace(src, dst)
    monkeypatch.setattr(records.os, "replace", _spy_replace)
    for tree in (None, TREE, None):
        records.write(7788, 1, "A", tree)
    assert seen and all(name.startswith("7788.json.") and name.endswith(".tmp") for name in seen)


# ── 旧版单例记录文件退场 ──────────────────────────────────

def test_legacy_record_is_removed_once_its_process_is_gone(isolated_home, monkeypatch):
    """旧版写在用户数据根下的 browser_agent.pid：进程已不在 = 无人认领的残留，清掉。"""
    legacy = isolated_home / records.LEGACY_FILE_NAME
    isolated_home.mkdir(parents=True)
    legacy.write_text(json.dumps({"pid": 4321, "port": 7788, "service": "browser_agent"}), encoding="utf-8")
    monkeypatch.setattr(proc_tree, "is_alive", lambda pid: False)
    assert records.retire_legacy() == str(legacy) and not legacy.exists()
    assert records.retire_legacy() is None            # 已经没有了


def test_legacy_record_of_a_running_old_instance_is_left_alone(isolated_home, monkeypatch):
    """文件里记的进程还活着 = 一台仍在运行的旧版实例：文件归它管，不动。"""
    legacy = isolated_home / records.LEGACY_FILE_NAME
    isolated_home.mkdir(parents=True)
    legacy.write_text(json.dumps({"pid": 4321, "service": "browser_agent"}), encoding="utf-8")
    monkeypatch.setattr(proc_tree, "is_alive", lambda pid: True)
    assert records.retire_legacy() is None and legacy.exists()


def test_unparseable_legacy_record_is_removed(isolated_home, monkeypatch):
    legacy = isolated_home / records.LEGACY_FILE_NAME
    isolated_home.mkdir(parents=True)
    legacy.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(proc_tree, "is_alive", lambda pid: pytest.fail("pid 都读不出来，不该探测"))
    assert records.retire_legacy() == str(legacy) and not legacy.exists()


# ── 本进程的浏览器树登记 ──────────────────────────────────

def test_refresh_tree_reaps_the_previous_tree_and_records_the_new_one(monkeypatch):
    """先回收上一次登记的残留，再记下当前这一棵。"""
    monkeypatch.setattr(records, "_tree", TREE)
    seen = []
    monkeypatch.setattr(proc_tree, "reap_tree", lambda tree: seen.append(dict(tree)) or [(900, "node")])
    monkeypatch.setattr(proc_tree, "snapshot_tree", lambda server_pid: {
        "driver_pid": 11, "browser_pid": 12, "profile_dir": _profile("new")})
    reaped, tree = records.refresh_tree(4321)
    assert seen == [TREE] and [pid for pid, _ in reaped] == [900]
    assert tree == {**proc_tree.empty_tree(), "driver_pid": 11, "browser_pid": 12,
                    "profile_dir": _profile("new")}
    assert records.current_tree() == tree


def test_refresh_tree_normalises_a_partial_snapshot(monkeypatch):
    """快照缺字段 / 完全认不出：三个身份字段恒在（对空记录取键不该抛 KeyError）。"""
    monkeypatch.setattr(proc_tree, "snapshot_tree", lambda server_pid: {})
    assert records.refresh_tree(1)[1] == records.empty_tree()
    monkeypatch.setattr(proc_tree, "snapshot_tree", lambda server_pid: {"driver_pid": 7})
    assert records.refresh_tree(1)[1] == {**proc_tree.empty_tree(), "driver_pid": 7}


def test_registered_tree_drives_reaping_and_is_a_copy(monkeypatch):
    monkeypatch.setattr(proc_tree, "snapshot_tree", lambda server_pid: TREE)
    records.refresh_tree(1)
    seen = []
    monkeypatch.setattr(proc_tree, "reap_tree", lambda tree: seen.append(tree) or [])
    records.reap_recorded()
    assert seen == [TREE]
    copy = records.current_tree()
    copy["driver_pid"] = 0                  # 拿到的是副本：改它不会改登记
    assert records.current_tree() == TREE
