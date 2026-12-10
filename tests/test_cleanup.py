"""精确进程清理单测 — 身份核对 / 优雅优先 / 树杀兜底 / PID 复用防护 / 孤儿回收。

全部用 monkeypatch 替身（不起真进程），覆盖 cleanup 决策链的每个分支；
孤儿回收另有两条真起进程的终止链用例（各平台各验自己那一支）；回收时机
（「机器上已无本服务」的出口统一扫）与 --orphans-only 兜底模式见文件末尾。
运行：pytest tests/test_cleanup.py -q
"""
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import cleanup  # noqa: E402

@pytest.fixture(autouse=True)
def _reaper_guard(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """默认把孤儿回收换成替身：回收判据是全局的，单测绝不真扫本机进程表。

    否则跑一次单测就可能收走本机其他项目残留的 Playwright（AGENTS.md 测试纪律）。
    专门测回收链的用例用 ``real_reaper`` 标记拿回真函数——它们都已把进程表
    收窄到测试自己造的进程。
    """
    if request.node.get_closest_marker("real_reaper") is None:
        monkeypatch.setattr(cleanup, "_reap_playwright_orphans", lambda: [])
    yield


@pytest.fixture
def pid_file(isolated_home: Path) -> object:
    isolated_home.mkdir(parents=True, exist_ok=True)
    path = isolated_home / "browser_agent.pid"

    def _write(pid: int = 4321, port: int = 7788) -> Path:
        path.write_text(json.dumps({"pid": pid, "port": port,
                                    "service": "browser_agent"}), encoding="utf-8")
        return path
    return _write


def _no_http(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cleanup, "_http_get_json", lambda *a, **k: None)


def test_no_pid_file_is_noop(isolated_home, capsys):
    # isolated_home 必须：否则 cleanup 会打到真实 ~/.browser-agent，
    # 把开发者正在跑的服务连同浏览器杀掉（AGENTS.md 测试纪律）
    assert cleanup.cleanup() == 0
    assert "无 pid 记录" in capsys.readouterr().out


def test_dead_pid_just_removes_stale_file(pid_file, monkeypatch):
    path = pid_file(pid=4321)
    monkeypatch.setattr(cleanup, "is_pid_alive", lambda pid: False)
    assert cleanup.cleanup() == 0
    assert not path.exists()


def test_pid_reuse_guard_refuses_foreign_process(pid_file, monkeypatch, capsys):
    """服务无响应且命令行不含本服务标记（PID 被复用）→ 宁可放过不可错杀。"""
    pid_file(pid=4321)
    monkeypatch.setattr(cleanup, "is_pid_alive", lambda pid: True)
    _no_http(monkeypatch)
    monkeypatch.setattr(cleanup, "_cmdline",
                        lambda pid: "/usr/sbin/some_daemon --pid 4321")
    assert cleanup.cleanup() == 0
    out = capsys.readouterr().out
    assert "不动它" in out


def test_graceful_path_terminates_nothing(pid_file, monkeypatch):
    """HTTP 身份确认 + 优雅关停成功 → 不发任何信号。"""
    pid_file(pid=4321)
    monkeypatch.setattr(cleanup, "is_pid_alive", lambda pid: True)
    monkeypatch.setattr(cleanup, "_http_get_json",
                        lambda port, path, timeout=2.0:
                        {"service": "browser_agent", "pid": 4321,
                         "instance_id": "X"})
    terminated = []
    monkeypatch.setattr(cleanup, "_terminate_tree",
                        lambda pid, force=False: terminated.append((pid, force)))
    monkeypatch.setattr(cleanup, "_graceful_shutdown", lambda port, status=None: True)
    monkeypatch.setattr(cleanup, "_wait_gone",
                        lambda pid, timeout: True)
    assert cleanup.cleanup() == 0
    assert terminated == []


def test_http_identity_mismatch_refuses(pid_file, monkeypatch, capsys):
    """端口上的服务 pid 与 pid 文件不符（实例已替换）→ 不动它。"""
    pid_file(pid=4321)
    monkeypatch.setattr(cleanup, "is_pid_alive", lambda pid: True)
    monkeypatch.setattr(cleanup, "_http_get_json",
                        lambda port, path, timeout=2.0:
                        {"service": "browser_agent", "pid": 9999})
    assert cleanup.cleanup() == 0
    assert "不动它" in capsys.readouterr().out


def test_unresponsive_server_gets_tree_termination_then_force(pid_file, monkeypatch):
    """挂死（优雅关停无响应）→ 进程组 SIGTERM → 仍活 → SIGKILL。"""
    pid_file(pid=4321)
    monkeypatch.setattr(cleanup, "is_pid_alive", lambda pid: True)
    _no_http(monkeypatch)
    monkeypatch.setattr(cleanup, "_cmdline",
                        lambda pid: "python -m browser_agent.server --port=7788")
    monkeypatch.setattr(cleanup, "_graceful_shutdown", lambda port, status=None: False)
    calls = []
    monkeypatch.setattr(cleanup, "_terminate_tree",
                        lambda pid, force=False: calls.append(force))
    monkeypatch.setattr(cleanup, "_wait_gone", lambda pid, timeout: False)
    assert cleanup.cleanup() == 0
    assert calls == [False, True]   # 先 TERM 后 KILL


def test_cmdline_marks_match():
    assert "browser_agent.server" in "python -m browser_agent.server --port=7788"
    assert any(m in "x/browser-agent-server --port=1" for m in cleanup._SERVER_MARKS)


# ── code-review 修复回归 ─────────────────────────────────

def test_corrupt_pid_file_never_kills(isolated_home, monkeypatch, capsys):
    """pid/port 不可解析的坏文件：删除文件退出，绝不据此杀进程。"""
    import os as _os
    bad = cleanup._pid_file()
    _os.makedirs(_os.path.dirname(bad), exist_ok=True)
    open(bad, "w").write('{"pid": "not-a-number"}')
    killed = []
    monkeypatch.setattr(cleanup, "_terminate_tree",
                        lambda pid, force=False: killed.append(pid))
    monkeypatch.setattr(cleanup, "_reap_playwright_orphans", lambda: [])
    assert cleanup.cleanup() == 0
    assert killed == [] and "损坏" in capsys.readouterr().out
    assert not _os.path.exists(bad)


def test_missing_port_refuses_to_kill(pid_file, monkeypatch, capsys):
    """pid 活着但文件缺 port：无法做 HTTP 身份核对 → 拒绝杀（宁可放过）。"""
    pid_file(pid=4321)
    # 去掉 port 字段
    import json as _json
    path = cleanup._pid_file()
    info = _json.loads(open(path).read())
    del info["port"]
    open(path, "w").write(_json.dumps(info))
    monkeypatch.setattr(cleanup, "is_pid_alive", lambda pid: True)
    killed = []
    monkeypatch.setattr(cleanup, "_terminate_tree",
                        lambda pid, force=False: killed.append(pid))
    monkeypatch.setattr(cleanup, "_reap_playwright_orphans", lambda: [])
    assert cleanup.cleanup() == 0
    assert killed == []
    assert "宁可放过" in capsys.readouterr().out


def test_local_http_bypasses_proxy_env(pid_file, monkeypatch):
    """http_proxy 环境下 127.0.0.1 探测必须绕过代理（否则身份核对被代理劫持）。"""
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        port = s.getsockname()[1]
        monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        assert cleanup._http_get_json(port, "/nope") is None  # 连上但立刻断开，不超时


# ── 身份核对对坏报文健壮：端口上可能是任何程序在应答 ──────────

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
    pid_file(pid=4321)
    monkeypatch.setattr(cleanup, "is_pid_alive", lambda pid: True)
    monkeypatch.setattr(cleanup, "_http_get_json", lambda *a, **k: status)
    assert cleanup.cleanup() == 0
    assert cleanup._status_verdict(status, 4321) is False


def test_no_status_response_falls_back_to_cmdline():
    assert cleanup._status_verdict(None, 4321) is None
    assert cleanup._status_verdict({"service": "browser_agent", "pid": 4321}, 4321) is True
    assert cleanup._status_verdict({"service": "browser_agent", "pid": "4321"}, 4321) is True


def test_unreadable_cmdline_is_not_reported_as_pid_reuse(pid_file, monkeypatch, capsys):
    """命令行根本读不到（权限 / 系统接口不可用）≠ PID 被复用：照实说，
    别让人据此以为 pid 文件是残留而手工删掉。"""
    pid_file(pid=4321)
    monkeypatch.setattr(cleanup, "is_pid_alive", lambda pid: True)
    _no_http(monkeypatch)
    monkeypatch.setattr(cleanup, "_cmdline", lambda pid: "")
    assert cleanup.cleanup() == 0
    out = capsys.readouterr().out
    assert "读不到" in out and "无法核对身份" in out
    assert "PID 可能已被复用" not in out


# ── 孤儿回收：判定是纯函数（任意平台可测），编排两平台各测一条 ─────────
# 判据只有一条——「父链已断 + playwright 特征」；活项目的实例有活的父链，绝不误伤

FAKE_PS = "\n".join([
    "  100     1 /var/folders/xx/playwright_chromiumdev_profile-1/Chrome --user-data-dir=/var/folders/xx/playwright_chromiumdev_profile-1 --type=  # 孤儿 Chromium → 回收",
    "  101    99 node /x/playwright/driver/package/lib/cli.js run-driver      # 有父 driver（活项目）→ 不碰",
    "  102     1 node /y/playwright/driver/package/lib/server.js run-driver   # 孤儿 driver → 回收",
    "  103     1 /usr/sbin/some_daemon --pid 1                                 # init 之子但无特征 → 不碰",
])


def test_posix_orphans_only_ppid1_with_playwright_marks() -> None:
    assert sorted(pid for pid, _ in cleanup._posix_orphans(FAKE_PS)) == [100, 102]


def test_windows_orphans_only_dead_parent_with_playwright_marks() -> None:
    """Windows 保留已死父进程的 pid：父 pid 不在存活进程表里才算孤儿。"""
    procs = [
        (200, 199, (r"C:\t\playwright_chromiumdev_profile-1\chrome.exe"
                    r" --user-data-dir=C:\t\playwright_chromiumdev_profile-1")),  # 父 199 已死 → 回收
        (201, 202, r"node C:\x\playwright\driver\package\lib\cli.js run-driver"),  # 父活着（活项目）→ 不碰
        (202, 1, r"C:\Python\python.exe app.py"),
        (203, 199, r"C:\Windows\System32\some_daemon.exe"),                       # 父已死但无特征 → 不碰
    ]
    assert [pid for pid, _ in cleanup._windows_orphans(procs)] == [200]


@pytest.mark.real_reaper
def test_reap_orphans_posix_sends_sigterm_to_selected(monkeypatch: pytest.MonkeyPatch) -> None:
    killed = []
    monkeypatch.setattr(cleanup, "os", SimpleNamespace(
        name="posix", kill=lambda pid, sig: killed.append(pid)))
    monkeypatch.setattr(cleanup.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(stdout=FAKE_PS))
    reaped = cleanup._reap_playwright_orphans()
    assert sorted(pid for pid, _ in reaped) == [100, 102]
    assert killed == [100, 102]


@pytest.mark.real_reaper
def test_reap_orphans_windows_force_terminates_whole_trees(monkeypatch: pytest.MonkeyPatch) -> None:
    """孤儿 driver 的 Chromium 子进程父链还连着它：只对孤儿根 taskkill /T，整树带走。"""
    table = [
        (200, 199, r"node C:\x\playwright\driver\package\lib\cli.js run-driver"),
        (201, 200, r"C:\t\chrome.exe --user-data-dir=C:\t\profile"),
    ]
    monkeypatch.setattr(cleanup, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(cleanup, "_list_processes_windows", lambda: table)
    terminated = []
    monkeypatch.setattr(cleanup, "_terminate_tree",
                        lambda pid, force=False: terminated.append((pid, force)))
    monkeypatch.setattr(cleanup, "_wait_gone", lambda pid, timeout: True)
    reaped = cleanup._reap_playwright_orphans()
    assert [pid for pid, _ in reaped] == [200]
    assert terminated == [(200, True)]


@pytest.mark.real_reaper
def test_reap_orphans_windows_only_reports_confirmed(monkeypatch: pytest.MonkeyPatch) -> None:
    """taskkill 之后还在的（终止失败 / 无权限）不算已回收——日志不许报喜不报忧。"""
    monkeypatch.setattr(cleanup, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(cleanup, "_list_processes_windows", lambda: [
        (200, 199, r"node C:\x\playwright\driver\package\cli.js run-driver"),
        (201, 199, (r"C:\t\playwright_chromiumdev_profile\chrome.exe"
                    r" --user-data-dir=C:\t\playwright_chromiumdev_profile")),
    ])
    monkeypatch.setattr(cleanup, "_terminate_tree", lambda pid, force=False: None)
    monkeypatch.setattr(cleanup, "_wait_gone", lambda pid, timeout: pid == 201)
    assert [pid for pid, _ in cleanup._reap_playwright_orphans()] == [201]


def test_list_processes_windows_parses_json_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cleanup, "_powershell", lambda script, timeout: json.dumps([
        {"ProcessId": 10, "ParentProcessId": 1, "CommandLine": "C:\\win\\node.exe x"},
        {"ProcessId": 11, "ParentProcessId": 10, "CommandLine": None},  # 受保护进程取不到命令行
        {"ProcessId": "bad", "ParentProcessId": 1},
    ]))
    assert cleanup._list_processes_windows() == [(10, 1, "C:\\win\\node.exe x"), (11, 10, "")]


def test_list_processes_windows_single_row_and_garbage(monkeypatch: pytest.MonkeyPatch) -> None:
    """单进程时 ConvertTo-Json 输出对象而非数组；非 JSON / 空输出一律当空表（不回收任何人）。"""
    monkeypatch.setattr(cleanup, "_powershell", lambda script, timeout: json.dumps(
        {"ProcessId": 5, "ParentProcessId": 4, "CommandLine": None}))
    assert cleanup._list_processes_windows() == [(5, 4, "")]
    monkeypatch.setattr(cleanup, "_powershell", lambda script, timeout: "<not json>")
    assert cleanup._list_processes_windows() == []
    monkeypatch.setattr(cleanup, "_powershell", lambda script, timeout: "")
    assert cleanup._list_processes_windows() == []


# ── 命令行核对三平台同路（Windows 不再退化为「pid 活着就杀」）──────────

def test_windows_identity_checks_command_line_not_bare_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    """服务无响应时按命令行判定：是本服务才动手，PID 被复用则放过。"""
    monkeypatch.setattr(cleanup, "os", SimpleNamespace(name="nt"))
    _no_http(monkeypatch)
    monkeypatch.setattr(cleanup, "is_pid_alive", lambda pid: True)
    scripts = []
    monkeypatch.setattr(cleanup, "_powershell",
                        lambda script, timeout: scripts.append(script) or
                        r"C:\Python313\python.exe -m browser_agent.server --port=7788")
    assert cleanup._is_our_server(4321, 7788)[:2] == (True, "进程命令行确认")
    assert any("ProcessId=4321" in s for s in scripts)  # pid 恒为数字，无注入面
    monkeypatch.setattr(cleanup, "_powershell",
                        lambda script, timeout: r"C:\Windows\some_daemon.exe --pid 4321")
    assert cleanup._is_our_server(4321, 7788)[0] is False


def test_powershell_output_bom_is_stripped(monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows PowerShell 把控制台输出编码设成 UTF-8 后，重定向输出带 BOM：
    不剥掉，进程表的 JSON 解析会失败 → 孤儿回收静默失效；命令行首部也多一个不可见字符。"""
    def _ps_stdout(text: str) -> None:
        monkeypatch.setattr(cleanup.subprocess, "run", lambda *a, **k: SimpleNamespace(
            stdout=text.encode("utf-8")))  # 真实字节流：由 _powershell 自己解码

    _ps_stdout("\ufeff" + '[{"ProcessId": 7, "ParentProcessId": 1, "CommandLine": "node x"}]')
    assert cleanup._list_processes_windows() == [(7, 1, "node x")]
    _ps_stdout("\ufeff" + r"C:\Python313\python.exe -m browser_agent.server")
    assert cleanup._cmdline_windows(4321) == r"C:\Python313\python.exe -m browser_agent.server"


@pytest.mark.skipif(os.name != "nt", reason="仅 Windows（真调 PowerShell CIM）")
def test_cmdline_windows_real_process() -> None:
    line = cleanup._cmdline_windows(os.getpid())
    assert sys.executable.lower() in line.lower(), f"取不到当前解释器的命令行: {line!r}"
    assert not line.startswith("\ufeff")


@pytest.mark.skipif(os.name != "nt", reason="仅 Windows（真调 PowerShell CIM）")
def test_process_table_windows_real() -> None:
    """真实进程表必须解析得出：孤儿回收在 Windows 上靠它——解析静默失败时功能等于没有。"""
    table = cleanup._list_processes_windows()
    assert table, "PowerShell 进程表为空：命令不可用或输出没解析出来"
    assert os.getpid() in {pid for pid, _ppid, _cmd in table}


@pytest.mark.skipif(os.name == "nt", reason="仅 POSIX（procfs / ps）")
def test_cmdline_posix_real_process() -> None:
    line = cleanup._cmdline(os.getpid())
    assert "python" in line.lower(), f"取不到当前解释器的命令行: {line!r}"


# ── 孤儿回收真机：真起一个「playwright driver」长相的进程，验证各平台的终止链 ──
# 进程表只喂测试自己造的孤儿——回收判据是全局的，真扫本机进程表会动到其他
# 项目可能残留的 Playwright（测试不碰真实环境）。

def _spawn_fake_orphan() -> subprocess.Popen:
    """命令行带 playwright/driver 特征的常驻进程（pytest 的子进程，方便收尸）。"""
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)",
         "playwright/driver/package/lib/cli.js", "run-driver"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


@pytest.mark.real_reaper
@pytest.mark.skipif(os.name == "nt", reason="仅 POSIX（ps 进程表 + SIGTERM）")
def test_reap_orphans_real_process_posix(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = _spawn_fake_orphan()
    try:
        line = f"  {proc.pid}     1 node /x/playwright/driver/package/lib/cli.js run-driver"
        monkeypatch.setattr(cleanup.subprocess, "run",
                            lambda *a, **k: SimpleNamespace(stdout=line + "\n"))
        assert cleanup._reap_playwright_orphans() == [(proc.pid, line.strip().split(None, 2)[2])]
        assert proc.wait(timeout=15) == -signal.SIGTERM  # 优雅信号，不是 SIGKILL
    finally:
        proc.kill()
        proc.wait(timeout=15)


@pytest.mark.real_reaper
@pytest.mark.skipif(os.name != "nt", reason="仅 Windows（CIM 进程表 + taskkill /T /F）")
def test_reap_orphans_real_process_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = _spawn_fake_orphan()
    try:
        cmd = r"node C:\x\playwright\driver\package\lib\cli.js run-driver"
        monkeypatch.setattr(cleanup, "_list_processes_windows",
                            lambda: [(proc.pid, 999999, cmd)])  # 父 pid 已不存在
        assert cleanup._reap_playwright_orphans() == [(proc.pid, cmd)]
        assert proc.wait(timeout=30) != 0  # taskkill /F 的退出码
    finally:
        proc.kill()
        proc.wait(timeout=30)


# ── 孤儿回收时机（覆盖 driver 先死于 server 的漏网窗口）─────────

def test_no_pid_file_still_reaps_orphans(isolated_home: Path,
                                       monkeypatch: pytest.MonkeyPatch,
                                       capsys: pytest.CaptureFixture[str]) -> None:
    """无 pid 记录（服务本就没跑）：孤儿只可能是历史残留，同样回收。
    isolated_home 必须：否则读到真实 pid 文件会去关停开发者正在跑的服务。"""
    monkeypatch.setattr(cleanup, "_reap_playwright_orphans",
                        lambda: [(555, "chromium --user-data-dir=/x/playwright_y")])
    assert cleanup.cleanup() == 0
    out = capsys.readouterr().out
    assert "顺带回收 1 个孤儿" in out


def test_graceful_path_reaps_orphans(pid_file, monkeypatch,
                                     capsys: pytest.CaptureFixture[str]) -> None:
    """优雅关停成功出口回收孤儿：driver 先死于 server（OOM/-9）时，孤儿
    Chromium 脱离 server 关闭管辖——此前该路径从不回收，孤儿永久堆积。"""
    pid_file(pid=4321)
    monkeypatch.setattr(cleanup, "is_pid_alive", lambda pid: True)
    monkeypatch.setattr(cleanup, "_http_get_json",
                        lambda port, path, timeout=2.0:
                        {"service": "browser_agent", "pid": 4321, "instance_id": "X"})
    monkeypatch.setattr(cleanup, "_graceful_shutdown", lambda port, status=None: True)
    monkeypatch.setattr(cleanup, "_wait_gone", lambda pid, timeout: True)
    monkeypatch.setattr(cleanup, "_reap_playwright_orphans",
                        lambda: [(777, "node /p/driver/cli.js run-driver")])
    assert cleanup.cleanup() == 0
    assert "顺带回收 1 个孤儿" in capsys.readouterr().out


def test_identity_mismatch_skips_orphan_reap(pid_file,
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    """端口上是别人的服务（身份不符不动它）：别人的进程树连孤儿归别人管，不扫。"""
    pid_file(pid=4321)
    monkeypatch.setattr(cleanup, "is_pid_alive", lambda pid: True)
    monkeypatch.setattr(cleanup, "_http_get_json",
                        lambda port, path, timeout=2.0:
                        {"service": "browser_agent", "pid": 9999})
    reaps = []
    monkeypatch.setattr(cleanup, "_reap_playwright_orphans",
                        lambda: reaps.append(1) or [])
    assert cleanup.cleanup() == 0
    assert reaps == []


# ── --orphans-only 兜底模式（会话收尾 hook 用：绝不关停活服务）────

def test_orphans_only_leaves_live_service_alone(pid_file, monkeypatch,
                                               capsys: pytest.CaptureFixture[str]) -> None:
    """服务在跑：只回收孤儿，绝不发关停/终止信号、不动 pid 文件。"""
    path = pid_file(pid=4321)
    monkeypatch.setattr(cleanup, "is_pid_alive", lambda pid: True)
    monkeypatch.setattr(cleanup, "_http_get_json",
                        lambda port, path, timeout=2.0:
                        {"service": "browser_agent", "pid": 4321, "instance_id": "X"})
    acted = []
    monkeypatch.setattr(cleanup, "_graceful_shutdown",
                        lambda *a, **k: acted.append("graceful") or True)
    monkeypatch.setattr(cleanup, "_terminate_tree",
                        lambda pid, force=False: acted.append(("term", force)))
    monkeypatch.setattr(cleanup, "_reap_playwright_orphans",
                        lambda: [(900, "chromium --user-data-dir=/x/playwright_z")])
    assert cleanup.cleanup(orphans_only=True) == 0
    assert acted == []                      # 活服务分毫未动
    assert path.exists()                    # pid 文件保留
    out = capsys.readouterr().out
    assert "只回收孤儿" in out and "顺带回收 1 个孤儿" in out


def test_orphans_only_dead_pid_reaps_and_drops(pid_file,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    """服务已死：回收孤儿 + 清 pid 文件（无主残留全收）。"""
    path = pid_file(pid=4321)
    monkeypatch.setattr(cleanup, "is_pid_alive", lambda pid: False)
    reaped = []
    monkeypatch.setattr(cleanup, "_reap_playwright_orphans",
                        lambda: reaped.append(1) or [(900, "chromium")])
    assert cleanup.cleanup(orphans_only=True) == 0
    assert not path.exists() and reaped == [1]


def test_orphans_only_no_pid_file_reaps(isolated_home: Path,
                                       monkeypatch: pytest.MonkeyPatch,
                                       capsys: pytest.CaptureFixture[str]) -> None:
    """无 pid 记录：只回收孤儿（历史残留）。"""
    reaped = []
    monkeypatch.setattr(cleanup, "_reap_playwright_orphans",
                        lambda: reaped.append(1) or [])
    assert cleanup.cleanup(orphans_only=True) == 0
    assert reaped == [1]
    assert "只回收孤儿" in capsys.readouterr().out
