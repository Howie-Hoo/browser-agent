"""精确进程清理单测 — 记录范围 / 身份核对 / 优雅优先 / 树杀兜底 / PID 复用防护 /
记录在案的树回收 / 多实例下只动目标实例。

全部用 monkeypatch 替身（不起真进程）：覆盖 cleanup 决策链的每个分支。进程树的
辨认 / 回收本身在 tests/test_proc_tree.py（含真进程链路）。
运行：pytest tests/test_cleanup.py -q
"""
import json
import os
import socket
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import cleanup  # noqa: E402
from browser_agent import proc_tree  # noqa: E402
from browser_agent import records  # noqa: E402

# 一次性的 Playwright profile 目录：绝对路径（Windows 上 "/tmp/…" 不是绝对路径，校验不认）
_PROFILE = os.path.join(tempfile.gettempdir(), "playwright_chromiumdev_profile-x")
TREE = {**proc_tree.empty_tree(), "driver_pid": 900, "browser_pid": 901, "profile_dir": _PROFILE}
NO_TREE = records.empty_tree()      # 没有树登记的记录里写的就是这棵空树
OUR_STATUS = {"service": "browser_agent", "pid": 4321, "instance_id": "inst-A"}


@pytest.fixture
def record():
    """写一份实例记录（默认：端口 7788、pid 4321、实例 inst-A、没有树登记）。"""
    def _write(pid: int = 4321, port: int = 7788, instance_id: str = "inst-A",
               tree: dict = None) -> Path:
        records.write(port, pid, instance_id, tree)
        return Path(records.path_for(port))
    return _write


def _no_http(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cleanup, "_http_get_json", lambda *a, **k: None)


def _spy_reaper(monkeypatch: pytest.MonkeyPatch, result=None) -> list:
    """记录每次回收看到的树登记。"""
    seen = []
    monkeypatch.setattr(proc_tree, "reap_tree",
                        lambda tree: seen.append(dict(tree)) or (result if result is not None else []))
    return seen


def _out(capsys) -> str:
    return capsys.readouterr().out


# ── 没有记录：不扫全机 ───────────────────────────────────

def test_no_record_is_noop(isolated_home, capsys, monkeypatch):
    # isolated_home 必须：否则 cleanup 会读到真实 ~/.browser-agent 的实例记录，
    # 把开发者正在跑的服务连同浏览器杀掉（AGENTS.md 测试纪律）
    monkeypatch.setattr(proc_tree, "reap_tree", lambda tree: pytest.fail("没有记录就不该回收任何人"))
    assert cleanup.cleanup() == 0
    assert "无实例记录" in _out(capsys)


def test_no_record_orphans_only_is_also_noop(isolated_home, capsys, monkeypatch):
    """兜底模式没有记录：不扫全机——别的项目残留的 Playwright 不归这里管。"""
    monkeypatch.setattr(proc_tree, "reap_tree", lambda tree: pytest.fail("没有记录就不该回收任何人"))
    assert cleanup.cleanup(orphans_only=True) == 0
    assert "无实例记录" in _out(capsys)


def test_explicit_port_without_record_is_noop(isolated_home, capsys, monkeypatch):
    monkeypatch.setattr(proc_tree, "reap_tree", lambda tree: pytest.fail("没有记录就不该回收任何人"))
    assert cleanup.cleanup(port=7900) == 0
    assert "端口 7900 没有实例记录" in _out(capsys)


# ── 记录已死：回收登记在案的树 ───────────────────────────

def test_dead_instance_reaps_its_recorded_tree_and_drops_the_record(record, monkeypatch, capsys):
    path = record(tree=TREE)
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: False)
    seen = _spy_reaper(monkeypatch, [(901, "chrome --user-data-dir=…")])
    assert cleanup.cleanup() == 0
    assert seen == [TREE] and not path.exists()
    out = _out(capsys)
    assert "回收 1 个本服务残留的浏览器进程" in out and "901" in out


def test_record_is_dropped_only_after_the_tree_is_confirmed_gone(record, monkeypatch, capsys):
    """回收之后再核对一遍登记在案的树：确实没有人了才删记录。"""
    path = record(tree=TREE)
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: False)
    _spy_reaper(monkeypatch, [(900, "node …playwright/driver/… run-driver")])
    checked, real = [], proc_tree.tree_leftovers
    monkeypatch.setattr(proc_tree, "tree_leftovers",
                        lambda tree, procs=None: checked.append(dict(tree)) or real(tree, procs))
    assert cleanup.cleanup() == 0
    assert not path.exists() and checked == [TREE]
    assert "实例记录保留" not in _out(capsys)


def test_record_is_kept_while_a_recorded_member_survives(record, monkeypatch, capsys):
    """终止没成功的成员还在：记录不能删——删了它就无人认领；下一次清理接着收。"""
    path = record(tree=TREE)
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: False)
    _spy_reaper(monkeypatch, [(900, "node …playwright/driver/… run-driver")])
    monkeypatch.setattr(proc_tree, "tree_leftovers",
                        lambda tree, procs=None: [proc_tree.Proc(901, 900, "chrome --user-data-dir=…")])
    monkeypatch.setattr(cleanup, "_SETTLE_SEC", 0)                  # 等待窗口另有一支用例
    assert cleanup.cleanup() == 0
    assert path.exists()
    out = _out(capsys)
    assert "回收 1 个本服务残留的浏览器进程" in out            # 收走的照实报
    assert "仍有残留 [901]" in out and "实例记录保留" in out   # 没收走的点名，记录留着


def test_record_is_dropped_once_stragglers_disappear_on_their_own(record, monkeypatch, capsys):
    """回收之后还有几个没退的——浏览器临死前才拉起的子进程通常跟着主进程自己退。等一小会儿，
    它们自己消失了就删记录：不至于为了晚退几十毫秒的进程把记录留给下一次清理。"""
    path = record(tree=TREE)
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: False)
    _spy_reaper(monkeypatch, [(900, "node …playwright/driver/… run-driver")])
    straggler = proc_tree.Proc(901, 900, "chrome --user-data-dir=…")
    checks = iter([[straggler], [straggler], []])                   # 头两次核对还在，第三次没了
    monkeypatch.setattr(proc_tree, "tree_leftovers", lambda tree, procs=None: next(checks, []))
    monkeypatch.setattr(cleanup.time, "sleep", lambda s: None)
    assert cleanup.cleanup() == 0
    assert not path.exists() and "实例记录保留" not in _out(capsys)


def test_record_is_kept_when_the_process_table_cannot_be_read(record, monkeypatch, capsys):
    """进程表读不到 ≠ 没有残留：无从确认时同样留着记录。"""
    path = record(tree=TREE)
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: False)
    _spy_reaper(monkeypatch)
    checks = []
    monkeypatch.setattr(proc_tree, "tree_leftovers", lambda tree, procs=None: checks.append(1) or None)
    monkeypatch.setattr(cleanup.time, "sleep", lambda s: None)
    assert cleanup.cleanup() == 0
    assert path.exists()
    out = _out(capsys)
    assert "无法确认已回收" in out and "实例记录保留" in out
    assert len(checks) == 1        # 无从确认不是「等一等就能确认」：不进等待窗口


def test_dead_instance_without_tree_record_has_nothing_to_reap(record, monkeypatch, capsys):
    """没有树登记（浏览器从没拉起来过）：只清记录。"""
    path = record()
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: False)
    seen = _spy_reaper(monkeypatch)
    assert cleanup.cleanup() == 0
    assert seen == [NO_TREE] and not path.exists()
    assert "个本服务残留" not in _out(capsys)      # 没有树登记：没有东西可回收


def test_corrupt_record_is_dropped_without_touching_any_process(isolated_home, monkeypatch, capsys):
    """文件在但不是 JSON 对象：不据此动任何进程，删掉即可。"""
    bad = Path(records.path_for(7788))
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: pytest.fail("记录都读不懂，不该去探测"))
    monkeypatch.setattr(proc_tree, "reap_tree", lambda tree: pytest.fail("读不懂的记录里没有可回收的东西"))
    assert cleanup.cleanup() == 0
    assert "记录损坏" in _out(capsys) and not bad.exists()


def test_unparseable_pid_never_kills_the_service_but_still_reaps_the_tree(record, monkeypatch, capsys):
    """pid 不可解析：绝不据此杀服务进程；记录里若还有树登记，照样回收。"""
    path = record()
    path.write_text(json.dumps({"pid": "not-a-number", "tree": TREE}), encoding="utf-8")
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: pytest.fail("pid 都解析不了，不该去探测"))
    monkeypatch.setattr(proc_tree, "terminate_tree",
                        lambda pid, force=False: pytest.fail("不该杀任何服务进程"))
    seen = _spy_reaper(monkeypatch)
    assert cleanup.cleanup() == 0
    assert seen == [TREE] and "记录损坏" in _out(capsys) and not path.exists()


# ── 身份核对：宁可放过不可错杀 ────────────────────────────

def test_pid_reuse_guard_refuses_foreign_process(record, monkeypatch, capsys):
    """服务无响应且命令行不含本服务标记（PID 被复用）→ 不动它，也不回收它的进程。"""
    record(tree=TREE)
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: True)
    _no_http(monkeypatch)
    monkeypatch.setattr(proc_tree, "command_line", lambda pid: "/usr/sbin/some_daemon --pid 4321")
    seen = _spy_reaper(monkeypatch)
    assert cleanup.cleanup() == 0
    assert "不动它" in _out(capsys) and seen == []        # 别人的进程树归别人管


def test_graceful_path_terminates_nothing(record, monkeypatch, capsys):
    """HTTP 身份确认 + 优雅关停成功 → 不发任何信号；收尾回收登记在案的树。"""
    path = record(tree=TREE)
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: True)
    monkeypatch.setattr(cleanup, "_http_get_json", lambda port, path, timeout=2.0: OUR_STATUS)
    monkeypatch.setattr(proc_tree, "terminate_tree",
                        lambda pid, force=False: pytest.fail("优雅路径不该发信号"))
    monkeypatch.setattr(cleanup, "_graceful_shutdown", lambda port, status=None: True)
    monkeypatch.setattr(proc_tree, "wait_gone", lambda pid, timeout: True)
    seen = _spy_reaper(monkeypatch)
    assert cleanup.cleanup() == 0
    assert seen == [TREE] and not path.exists() and "已退出 ✓" in _out(capsys)


def test_graceful_wait_covers_the_whole_server_exit_window(monkeypatch):
    """等待窗 = 服务退出最长时限（含建会话卡在不响应的 driver 上的兜底路径）：driver
    挂死时服务要走完「排水 → 限时关浏览器 → 按登记回收」才退出，窗口给短了会被误判成
    挂死、白挨一次强杀。"""
    from browser_agent import utils
    assert cleanup._GRACEFUL_WAIT_SEC == utils.SERVICE_EXIT_STUCK_SEC
    assert utils.SERVICE_EXIT_SEC == (utils.SERVER_DRAIN_SEC + utils.SHUTDOWN_LOCK_WAIT_SEC
                                      + utils.BROWSER_STOP_SEC + utils.REAP_WORST_SEC)
    assert utils.SERVICE_EXIT_STUCK_SEC > utils.SERVICE_EXIT_SEC


def test_http_pid_mismatch_refuses_and_keeps_the_record(record, monkeypatch, capsys):
    """端口上的服务 pid 与记录不符（实例已替换）→ 不动它，记录也不删。"""
    path = record(tree=TREE)
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: True)
    monkeypatch.setattr(cleanup, "_http_get_json",
                        lambda port, path, timeout=2.0: {"service": "browser_agent", "pid": 9999})
    seen = _spy_reaper(monkeypatch)
    assert cleanup.cleanup() == 0
    assert "不动它" in _out(capsys) and seen == [] and path.exists()


def test_replaced_instance_on_the_same_port_is_left_alone(record, monkeypatch, capsys):
    """pid 恰好一致（PID 被复用）但实例 id 不同 = 端口上已是另一台实例：不动它。"""
    path = record(tree=TREE)
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: True)
    monkeypatch.setattr(cleanup, "_http_get_json",
                        lambda port, path, timeout=2.0: {**OUR_STATUS, "instance_id": "inst-B"})
    monkeypatch.setattr(cleanup, "_graceful_shutdown",
                        lambda *a, **k: pytest.fail("别的实例不归这份记录管"))
    seen = _spy_reaper(monkeypatch)
    assert cleanup.cleanup() == 0
    assert seen == [] and path.exists() and "已被替换" in _out(capsys)


def test_record_without_port_field_still_verifies_by_the_file_name(record, monkeypatch, capsys):
    """端口以文件名为准（run/<端口>.json）：记录内容里没有 port 字段也照常做身份核对。"""
    record()
    path = Path(records.path_for(7788))
    info = json.loads(path.read_text(encoding="utf-8"))
    del info["port"]
    path.write_text(json.dumps(info), encoding="utf-8")
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: True)
    monkeypatch.setattr(cleanup, "_http_get_json", lambda port, path, timeout=2.0: OUR_STATUS)
    monkeypatch.setattr(cleanup, "_graceful_shutdown", lambda port, status=None: True)
    monkeypatch.setattr(proc_tree, "wait_gone", lambda pid, timeout: True)
    assert cleanup.cleanup() == 0
    assert "已退出 ✓" in _out(capsys) and not path.exists()


def test_unresponsive_server_gets_tree_termination_then_force(record, monkeypatch):
    """挂死（优雅关停无响应）→ 命令行核对身份 → 进程树终止 → 仍活 → 强杀。"""
    record()
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: True)
    _no_http(monkeypatch)
    monkeypatch.setattr(proc_tree, "command_line",
                        lambda pid: "python -m browser_agent.server --port=7788")
    monkeypatch.setattr(cleanup, "_graceful_shutdown", lambda port, status=None: False)
    calls = []
    monkeypatch.setattr(proc_tree, "terminate_tree", lambda pid, force=False: calls.append(force))
    monkeypatch.setattr(proc_tree, "wait_gone", lambda pid, timeout: False)
    assert cleanup.cleanup() == 0
    assert calls == [False, True]   # 先 TERM 后 KILL


def test_local_http_bypasses_proxy_env(record, monkeypatch):
    """http_proxy 环境下 127.0.0.1 探测必须绕过代理（否则身份核对被代理劫持）。"""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        port = s.getsockname()[1]
        monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        assert cleanup._http_get_json(port, "/nope") is None  # 连上但立刻断开，不超时


# ── 身份核对对坏报文健壮：端口上可能是任何程序在应答 ────────

@pytest.mark.parametrize("status", [
    [],                                    # 数组
    "ok",                                  # 字符串
    {"service": "browser_agent"},          # 缺 pid
    {"service": "browser_agent", "pid": "abc"},
    {"service": "other", "pid": 4321},     # 不是本服务
    {**OUR_STATUS, "instance_id": "inst-Z"},   # 同 pid、别的实例
])
def test_bad_status_payload_refuses_without_crashing(record, monkeypatch, status):
    """非对象 / pid 不可解析 / 不是记录里那个实例的 /status 报文 → 「不动它」并清清爽爽
    退出 0，不能带着 traceback 死掉（清理入口恒退出 0 的契约）。"""
    record()
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: True)
    monkeypatch.setattr(cleanup, "_http_get_json", lambda *a, **k: status)
    assert cleanup.cleanup() == 0
    assert cleanup._status_verdict(status, 4321, "inst-A") is False


def test_no_status_response_falls_back_to_cmdline():
    assert cleanup._status_verdict(None, 4321, "inst-A") is None
    assert cleanup._status_verdict(OUR_STATUS, 4321, "inst-A") is True
    assert cleanup._status_verdict({**OUR_STATUS, "pid": "4321"}, 4321, "inst-A") is True
    # 记录里没有实例 id（手写的记录）：只按 pid 核对
    assert cleanup._status_verdict(OUR_STATUS, 4321, "") is True


@pytest.mark.parametrize("cmdline,ours", [
    ("C:\\Python313\\python.exe -m browser_agent.server --port=7788", True),   # Windows 的启动方式
    (r"C:\\venv\\Scripts\\browser-agent-server.exe --port=7788", True),
    (r"C:\\venv\\Scripts\\browser-agent-server.exe", True),      # 按配置文件取端口：命令行里没有 --port
    ("C:\\Windows\\some_daemon.exe --pid 4321", False),                        # PID 被复用
    ("python -m browser_agent.server --port=7810", False),        # 是别的端口上的实例：PID 已被复用
])
def test_cmdline_check_is_the_same_path_on_every_platform(monkeypatch, cmdline, ours):
    """Windows 不退化为「pid 活着就杀」：与 POSIX 同一条命令行核对路径。"""
    _no_http(monkeypatch)
    scripts = []
    monkeypatch.setattr(proc_tree, "command_line", lambda pid: scripts.append(pid) or cmdline)
    assert cleanup._is_our_server(4321, 7788, "inst-A")[0] is ours
    assert scripts == [4321]


def test_unreadable_cmdline_is_not_reported_as_pid_reuse(record, monkeypatch, capsys):
    """命令行根本读不到（权限 / 系统接口不可用）≠ PID 被复用：照实说，
    别让人据此以为记录是残留而手工删掉。"""
    path = record()
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: True)
    _no_http(monkeypatch)
    monkeypatch.setattr(proc_tree, "command_line", lambda pid: "")
    assert cleanup.cleanup() == 0
    out = _out(capsys)
    assert "读不到" in out and "无法核对身份" in out
    assert "PID 可能已被复用" not in out and path.exists()


# ── --orphans-only 兜底模式：绝不关停活服务 ─────────────────

def test_orphans_only_leaves_live_service_alone(record, monkeypatch, capsys):
    """服务在跑：不发关停 / 终止信号、不动记录、不回收任何进程。"""
    path = record(tree=TREE)
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: True)
    acted = []
    monkeypatch.setattr(cleanup, "_graceful_shutdown", lambda *a, **k: acted.append("graceful") or True)
    monkeypatch.setattr(proc_tree, "terminate_tree",
                        lambda pid, force=False: acted.append(("term", force)))
    monkeypatch.setattr(proc_tree, "reap_tree", lambda tree: acted.append("reap") or [])
    assert cleanup.cleanup(orphans_only=True) == 0
    assert acted == []                      # 活服务分毫未动
    assert path.exists()                    # 记录保留
    assert "归它自己管" in _out(capsys)


def test_orphans_only_dead_service_reaps_and_drops(record, monkeypatch):
    """服务已死：回收登记在案的树 + 清记录（无主残留全收）。"""
    path = record(tree=TREE)
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: False)
    seen = _spy_reaper(monkeypatch, [(900, "node …/playwright/driver …")])
    assert cleanup.cleanup(orphans_only=True) == 0
    assert seen == [TREE] and not path.exists()


# ── 多实例：在跑的只动目标那台，已死的残留一律回收 ──────────

def test_other_live_instance_is_not_touched_without_port(record, monkeypatch, capsys):
    """没给 --port：目标 = 配置端口（7788）。另一台在跑的实例不动——别的会话可能正在用。"""
    record(pid=4321, port=7788)
    other = record(pid=5432, port=7810, instance_id="inst-B", tree=TREE)
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: True)
    monkeypatch.setattr(cleanup, "_http_get_json", lambda port, path, timeout=2.0: OUR_STATUS)
    monkeypatch.setattr(cleanup, "_graceful_shutdown", lambda port, status=None: True)
    monkeypatch.setattr(proc_tree, "wait_gone", lambda pid, timeout: True)
    seen = _spy_reaper(monkeypatch)
    assert cleanup.cleanup() == 0
    assert seen == [NO_TREE] and other.exists()   # 只有目标实例走了收尾（它没有树登记）；另一台的树没被碰
    out = _out(capsys)
    assert "端口 7810：实例在运行" in out and "--port 7810" in out
    assert "端口 7788：目标 pid 4321" in out


def test_port_flag_scopes_the_target_instance(record, monkeypatch, capsys):
    """--port 7810：只处理这台，默认端口上的实例不在范围内。"""
    default = record(pid=4321, port=7788)
    record(pid=5432, port=7810, instance_id="inst-B")
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: True)
    monkeypatch.setattr(cleanup, "_http_get_json", lambda port, path, timeout=2.0: {
        "service": "browser_agent", "pid": 5432, "instance_id": "inst-B"})
    monkeypatch.setattr(cleanup, "_graceful_shutdown", lambda port, status=None: True)
    monkeypatch.setattr(proc_tree, "wait_gone", lambda pid, timeout: True)
    assert cleanup.cleanup(port=7810) == 0
    assert default.exists() and not Path(records.path_for(7810)).exists()
    assert "端口 7810：目标 pid 5432" in _out(capsys)


def test_dead_instances_are_reaped_whatever_the_target_is(record, monkeypatch, capsys):
    """已死实例的残留确定无人认领：不管是不是清理目标，一律回收。"""
    record(pid=4321, port=7788, tree=TREE)
    other = record(pid=5432, port=7810, instance_id="inst-B", tree={**TREE, "driver_pid": 950})
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: False)
    seen = _spy_reaper(monkeypatch)
    assert cleanup.cleanup(port=7788) == 0   # 只点名 7788：只处理这一台
    assert seen == [TREE] and other.exists()
    record(pid=4321, port=7788, tree=TREE)   # 把它放回来
    seen.clear()
    assert cleanup.cleanup() == 0            # 不点名：两台的残留都收（7810 不是目标，照样）
    assert seen == [TREE, {**TREE, "driver_pid": 950}] and not other.exists()


def test_default_target_comes_from_the_config_file(record, isolated_home, monkeypatch):
    """没给 --port：清理目标 = 配置里的 server.port（与 client 不给端口时同一套解析）。"""
    isolated_home.mkdir(parents=True, exist_ok=True)
    (isolated_home / "browser_agent.yaml").write_text("server: {port: 7810}", encoding="utf-8")
    default = record(pid=4321, port=7788)
    record(pid=5432, port=7810, instance_id="inst-B")
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: True)
    monkeypatch.setattr(cleanup, "_http_get_json", lambda port, path, timeout=2.0: {
        "service": "browser_agent", "pid": 5432, "instance_id": "inst-B"})
    monkeypatch.setattr(cleanup, "_graceful_shutdown", lambda port, status=None: True)
    monkeypatch.setattr(proc_tree, "wait_gone", lambda pid, timeout: True)
    assert cleanup.cleanup() == 0
    assert default.exists() and not Path(records.path_for(7810)).exists()


def test_broken_config_still_cleans_the_default_port(record, isolated_home, monkeypatch):
    """配置文件坏了：清理目标退回默认端口——清理结果恒退出 0，配置坏了也还得能清。"""
    isolated_home.mkdir(parents=True, exist_ok=True)
    (isolated_home / "browser_agent.yaml").write_text("server: {prot: 1}", encoding="utf-8")
    record(pid=4321, port=7788)
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: True)
    monkeypatch.setattr(cleanup, "_http_get_json", lambda port, path, timeout=2.0: OUR_STATUS)
    monkeypatch.setattr(cleanup, "_graceful_shutdown", lambda port, status=None: True)
    monkeypatch.setattr(proc_tree, "wait_gone", lambda pid, timeout: True)
    assert cleanup.cleanup() == 0
    assert not Path(records.path_for(7788)).exists()


# ── 命令行 ───────────────────────────────────────────────

def test_cli_flags(monkeypatch, capsys):
    called = []
    monkeypatch.setattr(cleanup, "cleanup",
                        lambda port=None, orphans_only=False: called.append((port, orphans_only)) or 0)
    assert cleanup.main([]) == 0 and cleanup.main(["--orphans-only"]) == 0
    assert cleanup.main(["--port", "7810", "--orphans-only"]) == 0
    assert cleanup.main(["--port=7810"]) == 0
    assert called == [(None, False), (None, True), (7810, True), (7810, False)]


@pytest.mark.parametrize("argv", [
    ["--port"], ["--port", "abc"], ["--port=", "--orphans-only"],   # 端口写错
    ["--orphan-only"], ["--orphans"], ["-x"],                      # 拼错的开关 / 不认识的参数
])
def test_cli_usage_error_exits_2_and_runs_nothing(monkeypatch, capsys, argv):
    """清理结果恒退出 0；只有命令行本身写错了才退出 2，且不执行任何清理——会话收尾 hook
    把 --orphans-only 拼错时，悄悄忽略它会变成一次完整的清理，把正在用的服务关掉。"""
    monkeypatch.setattr(cleanup, "cleanup", lambda **kw: pytest.fail("用法有误不该执行清理"))
    assert cleanup.main(argv) == 2
    assert "用法: browser-agent-cleanup" in capsys.readouterr().err


# -h / --help 的「任意位置、只打印用法、不执行清理」是三个入口的同一约定，
# 统一在 test_help_flag.py 里验


# ── 优雅关停请求本身 / 受理后迟迟不退出的升级路径 ─────────────

class _RecordingServer:
    """只在本机临时端口上应答的 HTTP 替身：记录收到的请求。"""

    def __init__(self):
        import http.server
        import threading
        seen = []

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                seen.append({"method": "POST", "path": self.path, "body": self.rfile.read(length),
                             "content_type": self.headers.get("Content-Type")})
                payload = b'{"ok": true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass
        self._srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._srv.server_address[1]
        self.seen = seen
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()

    def close(self):
        self._srv.shutdown()
        self._srv.server_close()


def test_graceful_shutdown_posts_the_instance_id_and_bypasses_proxy_env(record, monkeypatch):
    """/shutdown 请求带的是 /status 里取到的 instance_id（不是记录里的——以端口上实际
    在应答的那台为准），JSON 体；http_proxy 环境下也不走代理。"""
    record()
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    srv = _RecordingServer()
    try:
        assert cleanup._graceful_shutdown(srv.port, {"instance_id": "inst-live"}) is True
        assert srv.seen == [{"method": "POST", "path": "/shutdown",
                             "body": b'{"instance_id": "inst-live"}',
                             "content_type": "application/json"}]
    finally:
        srv.close()
    assert cleanup._graceful_shutdown(srv.port, {"instance_id": "x"}) is False   # 端口已没人听


def test_graceful_accepted_but_slow_exit_escalates_to_tree_termination(record, monkeypatch, capsys):
    """优雅关停被受理、但服务没在期限内退出 → 进程树终止 → 退出 → 收尾。"""
    path = record(tree=TREE)
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: True)
    monkeypatch.setattr(cleanup, "_http_get_json", lambda port, path, timeout=2.0: OUR_STATUS)
    monkeypatch.setattr(cleanup, "_graceful_shutdown", lambda port, status=None: True)
    signals = []
    monkeypatch.setattr(proc_tree, "terminate_tree", lambda pid, force=False: signals.append(force))
    monkeypatch.setattr(proc_tree, "wait_gone", lambda pid, timeout: bool(signals))   # 终止之后才退出
    seen = _spy_reaper(monkeypatch)
    assert cleanup.cleanup() == 0
    out = _out(capsys)
    assert "优雅关停未在期限内完成，升级为进程树终止" in out and "已退出 ✓" in out
    assert signals == [False]                  # 只发了一次 SIGTERM 就退了，没到强杀
    assert seen == [TREE] and not path.exists()


# ── PID 被复用：记录过期了，但 pid 上「活着」的是别的实例 ──────────

def test_pid_now_belongs_to_another_ports_instance_is_left_alone(record, monkeypatch, capsys):
    """7788 的记录过期了，它的 pid 恰好被 7810 上的新实例占用。端口 7810 上没有人在听、
    命令行也认不出端口——只凭「活着 + 是本服务」就会把那台好端端的实例杀掉。"""
    record(pid=4321, port=7788, instance_id="inst-old", tree=TREE)
    record(pid=4321, port=7810, instance_id="inst-new")
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: True)
    monkeypatch.setattr(cleanup, "_http_get_json", lambda *a, **k: None)      # 7788 上没人应答
    monkeypatch.setattr(proc_tree, "command_line",
                        lambda pid: "python -m browser_agent.server")        # 认不出端口的启动方式
    monkeypatch.setattr(cleanup, "_graceful_shutdown", lambda *a, **k: pytest.fail("别人的实例不归这份记录管"))
    acted = _spy_reaper(monkeypatch)
    assert cleanup.cleanup() == 0
    assert acted == [] and "现在属于端口 7810 上的实例" in _out(capsys)
    assert records.read(7788) is not None and records.read(7810)["instance_id"] == "inst-new"


def test_record_replaced_by_a_successor_during_cleanup_is_not_deleted(record, monkeypatch):
    """从判定「已死」到收尾之间，端口上可能已经起了新实例（client.restart_service 就是
    这个节奏）：删记录要带实例 id 比对，新实例的记录不能被顺手删掉。"""
    old = {"pid": 4321, "instance_id": "inst-old", "tree": TREE}
    record(pid=5432, port=7788, instance_id="inst-new")         # 磁盘上已经是新实例的记录
    cleanup._reap_and_drop(7788, old)
    assert records.read(7788)["instance_id"] == "inst-new"
    record(pid=5432, port=7788, instance_id="inst-new")
    cleanup._reap_and_drop(7788, {"pid": 5432, "instance_id": "inst-new"})   # 还是同一台：才删
    assert records.read(7788) is None
    record(pid=1, port=7788, instance_id="inst-x")
    cleanup._reap_and_drop(7788, None)                           # 记录损坏：没有 id 可比，照删
    assert records.read(7788) is None


@pytest.mark.parametrize("tree", [
    {"driver_pid": 900, "profile_dir": "/"},                    # 手改 / 损坏的登记
    {"driver_pid": 900, "profile_dir": "Chrome"},
    {"driver_pid": 900, "profile_dir": 5},
    [900, 901],
])
def test_a_tampered_tree_in_the_record_reaps_no_one(record, monkeypatch, capsys, tree):
    """记录里的树是要拿去发终止信号的名单：不合格的成员被丢弃，一个多余的进程都
    不回收，也不抛异常（清理入口恒退出 0）。"""
    path = record(pid=4321, port=7788)
    path.write_text(json.dumps({"pid": 4321, "instance_id": "inst-A", "tree": tree}), encoding="utf-8")
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: False)
    real_reap = proc_tree.reap_tree
    seen = []
    monkeypatch.setattr(proc_tree, "reap_tree", lambda t: seen.append(t) or real_reap(t))
    assert cleanup.cleanup() == 0
    assert seen == [proc_tree.sanitize_tree(tree)] and not path.exists()
    assert "个本服务残留" not in _out(capsys)
