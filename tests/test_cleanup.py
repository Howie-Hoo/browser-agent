"""精确进程清理单测 — 身份核对 / 优雅优先 / 树杀兜底 / PID 复用防护 / 记录在案的树回收。

全部用 monkeypatch 替身（不起真进程）：覆盖 cleanup 决策链的每个分支。进程树的
记录 / 辨认 / 回收本身在 tests/test_proc_tree.py（含真进程链路）。
运行：pytest tests/test_cleanup.py -q
"""
import json
import os
import socket
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import cleanup  # noqa: E402
from browser_agent import proc_tree  # noqa: E402

pytestmark = pytest.mark.usefixtures("_reaper_guard")

TREE = {"driver_pid": 900, "browser_pid": 901, "profile_dir": "/tmp/playwright_chromiumdev_profile-x"}


@pytest.fixture(autouse=True)
def _reaper_guard(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """默认把进程树回收换成替身：回收会真的列进程表、发终止信号——单测绝不真做
    （AGENTS.md 测试纪律）。需要验证回收链本身的用例在 test_proc_tree.py 里，
    且只动测试自己起的进程。"""
    monkeypatch.setattr(proc_tree, "reap_tree", lambda tree: [])
    monkeypatch.setattr(proc_tree, "list_processes", lambda: pytest.fail("单测不该列进程表"))


@pytest.fixture
def pid_file(isolated_home: Path):
    isolated_home.mkdir(parents=True, exist_ok=True)
    path = isolated_home / "browser_agent.pid"

    def _write(pid: int = 4321, port: int = 7788, tree: dict = None) -> Path:
        info = {"pid": pid, "port": port, "service": "browser_agent"}
        if tree is not None:
            info["tree"] = tree
        path.write_text(json.dumps(info), encoding="utf-8")
        return path
    return _write


def _no_http(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cleanup, "_http_get_json", lambda *a, **k: None)


def _spy_reaper(monkeypatch: pytest.MonkeyPatch, result=None) -> list:
    """记录每次回收看到的树记录。"""
    seen = []
    monkeypatch.setattr(proc_tree, "reap_tree",
                        lambda tree: seen.append(dict(tree)) or (result if result is not None else []))
    return seen


# ── 无需清理 / 记录已死 ───────────────────────────────────

def test_no_pid_file_is_noop(isolated_home, capsys, monkeypatch):
    # isolated_home 必须：否则 cleanup 会打到真实 ~/.browser-agent，
    # 把开发者正在跑的服务连同浏览器杀掉（AGENTS.md 测试纪律）
    monkeypatch.setattr(proc_tree, "reap_tree", lambda tree: pytest.fail("没有记录就不该回收任何人"))
    assert cleanup.cleanup() == 0
    assert "无 pid 记录" in capsys.readouterr().out


def test_no_pid_file_orphans_only_is_also_noop(isolated_home, capsys, monkeypatch):
    """兜底模式没有 pid 记录：不扫全机——别的项目残留的 Playwright 不归这里管。"""
    monkeypatch.setattr(proc_tree, "reap_tree", lambda tree: pytest.fail("没有记录就不该回收任何人"))
    assert cleanup.cleanup(orphans_only=True) == 0


def test_dead_pid_reaps_its_recorded_tree_and_drops_the_file(pid_file, monkeypatch, capsys):
    path = pid_file(tree=TREE)
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: False)
    seen = _spy_reaper(monkeypatch, [(901, "chrome --user-data-dir=…")])
    assert cleanup.cleanup() == 0
    assert seen == [TREE] and not path.exists()
    out = capsys.readouterr().out
    assert "回收 1 个本服务残留的浏览器进程" in out and "901" in out


def test_dead_pid_without_tree_record_has_nothing_to_reap(pid_file, monkeypatch, capsys):
    """旧版 pid 文件 / attach 模式（不拉浏览器）没有树记录：只清 pid 文件。"""
    path = pid_file()
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: False)
    seen = _spy_reaper(monkeypatch)
    assert cleanup.cleanup() == 0
    assert seen == [{}] and not path.exists()
    assert "个本服务残留" not in capsys.readouterr().out      # 没有树记录：没有东西可回收


def test_corrupt_pid_file_never_kills_but_still_reaps_recorded_tree(pid_file, monkeypatch, capsys):
    """pid 不可解析的坏文件：绝不据此杀服务进程；文件里若还有树记录，照样回收。"""
    bad = Path(cleanup._pid_file())
    bad.write_text(json.dumps({"pid": "not-a-number", "tree": TREE}), encoding="utf-8")
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: pytest.fail("pid 都解析不了，不该去探测"))
    monkeypatch.setattr(proc_tree, "terminate_tree",
                        lambda pid, force=False: pytest.fail("不该杀任何服务进程"))
    seen = _spy_reaper(monkeypatch)
    assert cleanup.cleanup() == 0
    assert seen == [TREE] and "损坏" in capsys.readouterr().out and not bad.exists()


# ── 身份核对：宁可放过不可错杀 ────────────────────────────

def test_pid_reuse_guard_refuses_foreign_process(pid_file, monkeypatch, capsys):
    """服务无响应且命令行不含本服务标记（PID 被复用）→ 不动它，也不回收它的进程。"""
    pid_file(tree=TREE)
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: True)
    _no_http(monkeypatch)
    monkeypatch.setattr(proc_tree, "command_line", lambda pid: "/usr/sbin/some_daemon --pid 4321")
    seen = _spy_reaper(monkeypatch)
    assert cleanup.cleanup() == 0
    assert "不动它" in capsys.readouterr().out and seen == []        # 别人的进程树归别人管


def test_graceful_path_terminates_nothing(pid_file, monkeypatch, capsys):
    """HTTP 身份确认 + 优雅关停成功 → 不发任何信号；收尾回收记录在案的树。"""
    pid_file(tree=TREE)
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: True)
    monkeypatch.setattr(cleanup, "_http_get_json",
                        lambda port, path, timeout=2.0:
                        {"service": "browser_agent", "pid": 4321, "instance_id": "X"})
    monkeypatch.setattr(proc_tree, "terminate_tree",
                        lambda pid, force=False: pytest.fail("优雅路径不该发信号"))
    monkeypatch.setattr(cleanup, "_graceful_shutdown", lambda port, status=None: True)
    monkeypatch.setattr(proc_tree, "wait_gone", lambda pid, timeout: True)
    seen = _spy_reaper(monkeypatch)
    assert cleanup.cleanup() == 0
    assert seen == [TREE] and "已退出 ✓" in capsys.readouterr().out


def test_http_identity_mismatch_refuses_and_keeps_the_file(pid_file, monkeypatch, capsys):
    """端口上的服务 pid 与 pid 文件不符（实例已替换）→ 不动它，pid 文件也不删。"""
    path = pid_file(tree=TREE)
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: True)
    monkeypatch.setattr(cleanup, "_http_get_json",
                        lambda port, path, timeout=2.0:
                        {"service": "browser_agent", "pid": 9999})
    seen = _spy_reaper(monkeypatch)
    assert cleanup.cleanup() == 0
    assert "不动它" in capsys.readouterr().out and seen == [] and path.exists()


def test_unresponsive_server_gets_tree_termination_then_force(pid_file, monkeypatch):
    """挂死（优雅关停无响应）→ 命令行核对身份 → 进程树终止 → 仍活 → 强杀。"""
    pid_file()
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


def test_missing_port_refuses_to_kill(pid_file, monkeypatch, capsys):
    """pid 活着但文件缺 port：无法做 HTTP 身份核对 → 拒绝杀（宁可放过）。"""
    pid_file(pid=4321)
    path = Path(cleanup._pid_file())
    info = json.loads(path.read_text(encoding="utf-8"))
    del info["port"]
    path.write_text(json.dumps(info), encoding="utf-8")
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: True)
    monkeypatch.setattr(proc_tree, "terminate_tree",
                        lambda pid, force=False: pytest.fail("不该杀"))
    assert cleanup.cleanup() == 0
    assert "宁可放过" in capsys.readouterr().out


def test_local_http_bypasses_proxy_env(pid_file, monkeypatch):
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
])
def test_bad_status_payload_refuses_without_crashing(pid_file, monkeypatch, status):
    """非对象 / pid 不可解析的 /status 报文 → 「不动它」并清清爽爽退出 0，
    不能带着 traceback 死掉（清理入口恒退出 0 的契约）。"""
    pid_file()
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: True)
    monkeypatch.setattr(cleanup, "_http_get_json", lambda *a, **k: status)
    assert cleanup.cleanup() == 0
    assert cleanup._status_verdict(status, 4321) is False


def test_no_status_response_falls_back_to_cmdline():
    assert cleanup._status_verdict(None, 4321) is None
    assert cleanup._status_verdict({"service": "browser_agent", "pid": 4321}, 4321) is True
    assert cleanup._status_verdict({"service": "browser_agent", "pid": "4321"}, 4321) is True


@pytest.mark.parametrize("cmdline,ours", [
    ("C:\\Python313\\python.exe -m browser_agent.server --port=7788", True),   # Windows 的启动方式
    (r"C:\venv\Scripts\browser-agent-server.exe --port=1", True),
    ("C:\\Windows\\some_daemon.exe --pid 4321", False),                        # PID 被复用
])
def test_cmdline_check_is_the_same_path_on_every_platform(monkeypatch, cmdline, ours):
    """Windows 不再退化为「pid 活着就杀」：与 POSIX 同一条命令行核对路径。"""
    _no_http(monkeypatch)
    scripts = []
    monkeypatch.setattr(proc_tree, "command_line", lambda pid: scripts.append(pid) or cmdline)
    assert cleanup._is_our_server(4321, 7788)[0] is ours
    assert scripts == [4321]


def test_unreadable_cmdline_is_not_reported_as_pid_reuse(pid_file, monkeypatch, capsys):
    """命令行根本读不到（权限 / 系统接口不可用）≠ PID 被复用：照实说，
    别让人据此以为 pid 文件是残留而手工删掉。"""
    pid_file()
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: True)
    _no_http(monkeypatch)
    monkeypatch.setattr(proc_tree, "command_line", lambda pid: "")
    assert cleanup.cleanup() == 0
    out = capsys.readouterr().out
    assert "读不到" in out and "无法核对身份" in out
    assert "PID 可能已被复用" not in out


# ── --orphans-only 兜底模式：绝不关停活服务 ─────────────────

def test_orphans_only_leaves_live_service_alone(pid_file, monkeypatch, capsys):
    """服务在跑：不发关停 / 终止信号、不动 pid 文件、不回收任何进程。"""
    path = pid_file(tree=TREE)
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: True)
    acted = []
    monkeypatch.setattr(cleanup, "_graceful_shutdown", lambda *a, **k: acted.append("graceful") or True)
    monkeypatch.setattr(proc_tree, "terminate_tree",
                        lambda pid, force=False: acted.append(("term", force)))
    monkeypatch.setattr(proc_tree, "reap_tree", lambda tree: acted.append("reap") or [])
    assert cleanup.cleanup(orphans_only=True) == 0
    assert acted == []                      # 活服务分毫未动
    assert path.exists()                    # pid 文件保留
    assert "归它自己管" in capsys.readouterr().out


def test_orphans_only_dead_service_reaps_and_drops(pid_file, monkeypatch):
    """服务已死：回收记录在案的树 + 清 pid 文件（无主残留全收）。"""
    path = pid_file(tree=TREE)
    monkeypatch.setattr(cleanup, "is_alive", lambda pid: False)
    seen = _spy_reaper(monkeypatch, [(900, "node …/playwright/driver …")])
    assert cleanup.cleanup(orphans_only=True) == 0
    assert seen == [TREE] and not path.exists()


def test_cli_flag_selects_orphans_only(monkeypatch, capsys):
    called = []
    monkeypatch.setattr(cleanup, "cleanup", lambda orphans_only=False: called.append(orphans_only) or 0)
    assert cleanup.main([]) == 0 and cleanup.main(["--orphans-only"]) == 0
    assert called == [False, True]
