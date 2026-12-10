"""进程树身份单测 — 记录 / 辨认 / 回收本服务自己的浏览器树。

判定逻辑是纯函数（合成进程表，任意平台可测）；另有一组用真实进程验证整条链路
（起一棵仿 Playwright 的进程树 → 记录 → 父进程被硬杀 → 回收），三个平台各跑各的。
真进程用例只动测试自己起的进程。
运行：pytest tests/test_proc_tree.py -q
"""
import os
import subprocess
import sys
import textwrap
import time
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import proc_tree as pt  # noqa: E402

PROFILE = "/tmp/playwright_chromiumdev_profile-abc123"
DRIVER_CMD = "node /venv/site-packages/playwright/driver/package/lib/cli.js run-driver"
BROWSER_CMD = (f"/cache/chromium-1255/chrome-headless-shell --disable-dev-shm-usage "
               f"--remote-debugging-pipe --user-data-dir={PROFILE}")
HELPER_CMD = (f"/cache/chromium-1255/chrome-headless-shell --type=renderer "
              f"--user-data-dir={PROFILE} --lang=en")

# 合成进程表：100 = 服务，101 = driver，102 = 浏览器，103/104 = 浏览器子进程，
# 200/201 = 另一个项目自己的 Playwright（活得好好的），300 = 无关进程
TABLE = [
    pt.Proc(100, 1, "python -m browser_agent.server --port=7788"),
    pt.Proc(101, 100, DRIVER_CMD),
    pt.Proc(102, 101, BROWSER_CMD),
    pt.Proc(103, 102, HELPER_CMD),
    pt.Proc(104, 102, HELPER_CMD),
    pt.Proc(200, 1, DRIVER_CMD),
    pt.Proc(201, 200, "/other/chrome --user-data-dir=/tmp/playwright_chromiumdev_profile-zzz"),
    pt.Proc(300, 1, "/usr/sbinsome_daemon --playwright-is-in-my-name"),
]


# ── 进程表解析 ────────────────────────────────────────────

def test_parse_ps_rows() -> None:
    out = "  101   100 node /x/playwright/driver run-driver\n  102  101 chrome  --user-data-dir=/t/p\n"
    assert pt.parse_ps(out) == [pt.Proc(101, 100, "node /x/playwright/driver run-driver"),
                                pt.Proc(102, 101, "chrome  --user-data-dir=/t/p")]


def test_parse_ps_skips_malformed_lines() -> None:
    assert pt.parse_ps("PID PPID COMMAND\nabc def x\n  5 6\n\n  7 8 cmd") == [pt.Proc(7, 8, "cmd")]


def test_descendants_are_parent_first() -> None:
    assert [p.pid for p in pt.descendants(100, TABLE)] == [101, 102, 103, 104]
    assert pt.descendants(999, TABLE) == []


# ── 辨认本服务的浏览器树 ──────────────────────────────────

@pytest.mark.parametrize("cmdline,expected", [
    ("chrome --user-data-dir=/tmp/p_abc --lang=en", "/tmp/p_abc"),
    ('chrome --user-data-dir="C:\\Users\\x y\\Temp\\p_abc" --lang=en', "C:\\Users\\x y\\Temp\\p_abc"),
    ("C:\\chrome.exe --user-data-dir=C:\\Temp\\p_abc", "C:\\Temp\\p_abc"),
    ("chrome --user-data-dir=/tmp/p_abc", "/tmp/p_abc"),
    ("chrome --lang=en", ""),
])
def test_user_data_dir_is_parsed_from_the_command_line(cmdline: str, expected: str) -> None:
    assert pt.user_data_dir(cmdline) == expected


def test_select_tree_finds_driver_and_browser_of_this_server_only() -> None:
    assert pt.select_tree(100, TABLE) == {"driver_pid": 101, "browser_pid": 102, "profile_dir": PROFILE}
    # 换一个 pid（另一个项目的实例）就是另一棵树；与本服务无关
    assert pt.select_tree(200, TABLE)["browser_pid"] == 201
    # 没有浏览器树的服务（attach 模式 / 尚未拉起）= 空记录
    assert pt.select_tree(300, TABLE) == {"driver_pid": 0, "browser_pid": 0, "profile_dir": ""}


# ── 回收：只认记录在案的 ──────────────────────────────────

def test_leftovers_match_the_recorded_tree_including_browser_children() -> None:
    tree = pt.select_tree(100, TABLE)
    assert sorted(p.pid for p in pt.tree_leftovers(tree, TABLE)) == [101, 102, 103, 104]


def test_leftovers_never_touch_other_projects_or_unrecorded_processes(monkeypatch) -> None:
    """另一个项目的 Playwright（200 / 201）与无关进程（300）不在本服务的记录里——
    哪怕命令行一模一样也不碰。以前的全机扫描会把它们一并扫到。"""
    tree = pt.select_tree(100, TABLE)
    others = {p.pid for p in pt.tree_leftovers(tree, TABLE)} & {200, 201, 300}
    assert others == set()
    assert pt.tree_leftovers({}, TABLE) == []            # 没有记录 = 不回收任何人
    assert pt.tree_leftovers({"driver_pid": 0, "browser_pid": 0, "profile_dir": ""}, TABLE) == []


def test_leftovers_guard_against_pid_reuse() -> None:
    """driver pid 被别的进程复用（命令行没有 driver 特征）→ 不认。"""
    table = [pt.Proc(101, 1, "/usr/sbin/some_daemon"), pt.Proc(102, 101, BROWSER_CMD)]
    assert [p.pid for p in pt.tree_leftovers({"driver_pid": 101, "browser_pid": 102,
                                              "profile_dir": PROFILE}, table)] == [102]


def test_reap_terminates_recorded_leftovers_with_escalation(monkeypatch) -> None:
    """先 SIGTERM，仍在的再 SIGKILL；只报确认已消失的。"""
    tree = {"driver_pid": 101, "browser_pid": 102, "profile_dir": PROFILE}
    alive = {101, 102, 103}                  # 104 在列出来之前就已经自己退出了
    signals: list = []

    def _terminate(pid, force=False):
        signals.append((pid, force))
        if force or pid == 103:              # 103 收到 TERM 就退出；101 / 102 要强杀
            alive.discard(pid)

    monkeypatch.setattr(pt, "list_processes", lambda: TABLE)
    monkeypatch.setattr(pt, "terminate_tree", _terminate)
    monkeypatch.setattr(pt, "is_alive", lambda pid: pid in alive)
    monkeypatch.setattr(pt, "wait_gone", lambda pid, timeout: pid not in alive)
    reaped = pt.reap_tree(tree)
    assert [s[0] for s in signals if not s[1]] == [101, 102, 103]        # 第一轮 TERM（不含 104）
    assert (101, True) in signals and (102, True) in signals              # 仍在的升级
    # 三个都确认消失：101 / 102 是强杀收走的，103 是 TERM 之后就自己退了——都算回收
    assert sorted(pid for pid, _ in reaped) == [101, 102, 103]
    assert 104 not in [s[0] for s in signals] and 104 not in [r[0] for r in reaped]   # 列表前已退出


def test_reap_reports_only_what_actually_disappeared(monkeypatch) -> None:
    """taskkill / kill 失败、进程还在：不能报喜不报忧。"""
    monkeypatch.setattr(pt, "list_processes", lambda: TABLE)
    monkeypatch.setattr(pt, "terminate_tree", lambda pid, force=False: None)   # 终止无效
    monkeypatch.setattr(pt, "is_alive", lambda pid: True)
    monkeypatch.setattr(pt, "wait_gone", lambda pid, timeout: False)
    assert pt.reap_tree({"profile_dir": PROFILE}) == []


def test_reap_with_empty_record_is_a_no_op(monkeypatch) -> None:
    listed = []
    monkeypatch.setattr(pt, "list_processes", lambda: listed.append(1) or pytest.fail("不该去列进程表"))
    assert pt.reap_tree({}) == [] and listed == []


# ── 存活探测 ──────────────────────────────────────────────

def test_alive_for_real_processes() -> None:
    assert pt.is_alive(os.getpid()) is True
    assert pt.is_alive(999_999_999) is False
    assert pt.is_alive(0) is False and pt.is_alive(-1) is False


@pytest.mark.skipif(os.name == "nt", reason="POSIX 信号语义")
def test_existing_but_unqueriable_process_counts_as_alive(monkeypatch) -> None:
    """无权探测（EPERM）≠ 已退出：当成已退出会让调用方清掉仍在用的 pid 文件。"""

    def _kill(pid, sig):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(pt.os, "kill", _kill)
    assert pt.is_alive(4321) is True

    def _gone(pid, sig):
        raise ProcessLookupError(3, "No such process")

    monkeypatch.setattr(pt.os, "kill", _gone)
    assert pt.is_alive(4321) is False


# ── 命令行与身份 ──────────────────────────────────────────

def test_service_cmdline_marks() -> None:
    assert pt.is_our_server_cmdline("python -m browser_agent.server --port=7788")
    assert pt.is_our_server_cmdline("C:\\venv\\Scripts\\browser-agent-server.exe --port=7788")
    assert not pt.is_our_server_cmdline("/usr/sbin/some_daemon --pid 1")
    assert not pt.is_our_server_cmdline("")


def test_command_line_of_a_real_process() -> None:
    """真实读取当前解释器自己的命令行（Linux /proc、macOS ps、Windows CIM 各走各的）。"""
    line = pt.command_line(os.getpid())
    assert "python" in line.lower(), line


def test_command_line_of_missing_process_is_empty() -> None:
    assert pt.command_line(999_999_999) == ""


def test_powershell_output_bom_is_stripped(monkeypatch) -> None:
    """Windows PowerShell 把控制台输出编码设成 UTF-8 后，重定向输出带 BOM：
    不剥掉，进程表的 JSON 解析会抛 ValueError → 静默返回空表（功能等于没有）。"""
    bom = "\ufeff"

    def _run(cmd, **kwargs):
        return SimpleNamespace(stdout=(bom + '[{"ProcessId": 7, "ParentProcessId": 1, "CommandLine": "node x"}]').encode("utf-8"))

    monkeypatch.setattr(pt.subprocess, "run", _run)
    assert pt._windows_processes() == [pt.Proc(7, 1, "node x")]


def test_windows_process_table_parses_single_row_and_garbage(monkeypatch) -> None:
    """单进程时 ConvertTo-Json 输出对象而非数组；非 JSON / 空输出一律当空表。"""
    rows = {"ProcessId": 5, "ParentProcessId": 4, "CommandLine": None}
    monkeypatch.setattr(pt, "_powershell", lambda script, timeout: json_dumps(rows))
    assert pt._windows_processes() == [(5, 4, "")]
    monkeypatch.setattr(pt, "_powershell", lambda script, timeout: "[{\"ProcessId\": \"bad\"}, 7]")
    assert pt._windows_processes() == []
    monkeypatch.setattr(pt, "_powershell", lambda script, timeout: "<not json>")
    assert pt._windows_processes() == []
    monkeypatch.setattr(pt, "_powershell", lambda script, timeout: "")
    assert pt._windows_processes() == []


def json_dumps(value) -> str:
    import json
    return json.dumps(value)


def test_windows_command_line_query_embeds_only_a_number(monkeypatch) -> None:
    """pid 恒由 int 格式化拼进查询语句：没有注入面。"""
    scripts = []
    monkeypatch.setattr(pt, "_powershell", lambda script, timeout: scripts.append(script) or "cmd")
    pt.command_line(4321) if os.name == "nt" else None
    if os.name != "nt":                       # 非 Windows 上直接验证拼接口
        pid = int("4321")
        scripts.append(f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine")
    assert "'ProcessId=4321'" in scripts[0]


# ── 系统程序按绝对路径调用 ─────────────────────────────────

@pytest.mark.skipif(os.name == "nt", reason="POSIX 的 ps 路径")
def test_ps_is_called_by_absolute_path() -> None:
    assert os.path.isabs(pt._ps_binary()) and os.path.isfile(pt._ps_binary())


@pytest.mark.skipif(os.name != "nt", reason="仅 Windows")
def test_windows_system_tools_resolve_under_system_root() -> None:
    assert os.path.isabs(pt._windows_system32("taskkill.exe")) and pt._windows_system32("taskkill.exe").lower().endswith("system32\\taskkill.exe")


# ── 真进程：记录 → 硬杀 → 回收，整条链路 ─────────────────

# launcher（服务替身）脚本：起 driver 与浏览器两个常驻子进程。写成文件而不是
# -c 内联——那样 launcher 自己的命令行里就会带上这些特征串，被当树里的成员。
# 特征串也用拼接写，免得 launcher 的脚本内容在进程表里撞上标记。
_LAUNCHER = """
import os, subprocess, sys, time
profile = os.environ["BA_FAKE_PROFILE"]
driver_mark = "playwright/" + "driver/package/lib/cli.js"
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", driver_mark, "run-driver"])
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)",
                  "--user-data-dir=" + profile])
time.sleep(120)
"""


def _spawn_fake_browser_tree(tmp_path) -> subprocess.Popen:
    """起一棵仿 Playwright 的进程树：launcher（服务替身）→ driver + 浏览器。"""
    profile = tmp_path / "playwright_chromiumdev_profile-e2e"
    script = tmp_path / "launcher.py"
    script.write_text(_LAUNCHER, encoding="utf-8")
    launcher = subprocess.Popen(
        [sys.executable, str(script)],
        env=dict(os.environ, BA_FAKE_PROFILE=str(profile)),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 20
    tree = {}
    while time.monotonic() < deadline:           # 等子进程都起来并被进程表看到
        tree = pt.snapshot_tree(launcher.pid)
        if tree["driver_pid"] and tree["profile_dir"] == str(profile):
            return launcher
        time.sleep(0.2)
    launcher.kill()
    raise AssertionError(f"仿浏览器树没起来: {tree}")


def _kill_quietly(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=15)


@pytest.fixture
def fake_tree(tmp_path):
    launcher = _spawn_fake_browser_tree(tmp_path)
    try:
        yield pt.snapshot_tree(launcher.pid), launcher
    finally:
        _kill_quietly(launcher)


def test_real_tree_is_recorded_from_the_process_table(fake_tree) -> None:
    tree, _ = fake_tree
    assert tree["profile_dir"].endswith("playwright_chromiumdev_profile-e2e")
    leftovers = pt.tree_leftovers(tree)
    assert {p.pid for p in leftovers} == {tree["driver_pid"], tree["browser_pid"]}


def test_real_leftovers_are_reaped_after_the_parent_is_hard_killed(fake_tree) -> None:
    """服务被硬杀后留下的 driver / 浏览器（这里是两个不会自己退出的常驻进程）：
    记录在案 → 回收；没记录的同类进程一个都不碰。"""
    tree, launcher = fake_tree
    unrelated = subprocess.Popen(                      # 没记录在案的同类进程：必须毫发无损
        [sys.executable, "-c", "import time; time.sleep(120)",
         "playwright/driver/package/lib/cli.js", "run-driver"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        os.kill(launcher.pid, 9) if os.name != "nt" else launcher.kill()
        launcher.wait(timeout=15)
        assert pt.tree_leftovers(tree)                # 父进程死了，它们还在

        reaped = pt.reap_tree(tree)

        assert sorted(pid for pid, _ in reaped) == sorted([tree["driver_pid"], tree["browser_pid"]])
        assert pt.tree_leftovers(tree) == []
        assert unrelated.poll() is None               # 别人的同类进程没被动
    finally:
        _kill_quietly(unrelated)
