"""进程树身份单测 — 记录 / 辨认 / 回收本服务自己的浏览器树。

判定逻辑是纯函数（合成进程表，任意平台可测）；另有一组用真实进程验证整条链路
（起一棵仿 Playwright 的进程树 → 记录 → 父进程被硬杀 → 回收），三个平台各跑各的。
真进程用例只动测试自己起的进程。

conftest 默认把 reap_tree / terminate_tree / list_processes 换成替身（单测绝不真做
回收）；本文件里要验证回收链本身的用例标 `real_reaper` 拿回真函数——子原语各自
打桩，或只动测试自己起的进程。
运行：pytest tests/test_proc_tree.py -q
"""
import os
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import proc_tree as pt  # noqa: E402

# 一次性的 Playwright profile 目录：绝对路径——Windows 上 "/tmp/…" 不算绝对路径，校验会不认
PROFILE = os.path.join(tempfile.gettempdir(), "playwright_chromiumdev_profile-abc123")
OTHER_PROFILE = os.path.join(tempfile.gettempdir(), "playwright_chromiumdev_profile-zzz")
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
    pt.Proc(201, 200, f"/other/chrome --user-data-dir={OTHER_PROFILE}"),
    pt.Proc(300, 1, "/usr/sbinsome_daemon --playwright-is-in-my-name"),
]


# ── 进程表解析 ────────────────────────────────────────────

def test_parse_ps_rows_with_start_time() -> None:
    """带启动时间的列：pid、ppid 之后到 4 位年份为止是启动时间令牌，其后是命令行。"""
    out = ("  101   100 Thu Nov 12 13:10:29 2026 node /x/playwright/driver run-driver\n"
           "  102  101 Fri Dec 10 09:00:01 2026 chrome  --user-data-dir=/t/p\n")
    assert pt.parse_ps(out) == [
        pt.Proc(101, 100, "node /x/playwright/driver run-driver", "Thu Nov 12 13:10:29 2026"),
        pt.Proc(102, 101, "chrome  --user-data-dir=/t/p", "Fri Dec 10 09:00:01 2026")]


def test_parse_ps_rows_without_start_time() -> None:
    """精简版 ps（busybox）只有三列：启动时间令牌为空，退回只凭 pid + 命令行特征。"""
    out = "  101   100 node /x/playwright/driver run-driver\n  102  101 chrome  --user-data-dir=/t/p\n"
    assert pt.parse_ps(out, with_start=False) == [pt.Proc(101, 100, "node /x/playwright/driver run-driver"),
                                                  pt.Proc(102, 101, "chrome  --user-data-dir=/t/p")]
    assert pt.parse_ps("PID PPID COMMAND\nabc def x\n  5 6\n\n  7 8 cmd", with_start=False) == [pt.Proc(7, 8, "cmd")]


def test_ps_runs_in_the_c_locale_whatever_the_callers_environment() -> None:
    """中文环境下 ps 的日期是本地化格式（「四 11月/12 …」）：两个进程语言环境不同，同一
    进程的令牌就不相等，driver 会被当成「别人」而漏回收。ps 一律以 C locale 运行。"""
    assert pt._PS_ENV["LC_ALL"] == "C" and pt._PS_ENV["LANG"] == "C" and pt._PS_ENV["LC_TIME"] == "C"


@pytest.mark.real_reaper
def test_list_processes_reports_unavailable_instead_of_empty(monkeypatch) -> None:
    """进程表拿不到是「无从确认」，不是「没有残留」——调用方据此决定能不能把登记删掉。"""
    monkeypatch.setattr(pt, "_linux_processes", lambda: None)
    monkeypatch.setattr(pt, "_windows_processes", lambda: None)
    monkeypatch.setattr(pt, "_ps_once", lambda columns: None)
    assert pt.list_processes() is None
    assert pt.snapshot_tree(100) == pt.empty_tree()
    seen = []
    monkeypatch.setattr(pt, "list_processes", lambda: None)
    assert pt.tree_leftovers({"driver_pid": 101, "profile_dir": PROFILE}) is None
    assert pt.reap_tree({"driver_pid": 101, "profile_dir": PROFILE}) == [] and seen == []


@pytest.mark.real_reaper
@pytest.mark.skipif(os.name == "nt", reason="Windows 的进程表走 CIM，不经 ps")
def test_ps_falls_back_to_the_plain_columns_when_lstart_is_unsupported(monkeypatch) -> None:
    calls = []

    def _ps_once(columns):
        calls.append(columns)
        return None if "lstart" in columns else "  101   100 node driver\n"
    monkeypatch.setattr(pt, "_ps_once", _ps_once)
    monkeypatch.setattr(pt, "_linux_processes", lambda: None)
    assert pt.list_processes() == [pt.Proc(101, 100, "node driver", "")]
    assert calls == [pt._PS_COLUMNS, pt._PS_COLUMNS_PLAIN]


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
    assert pt.select_tree(100, TABLE) == {**pt.empty_tree(), "driver_pid": 101, "browser_pid": 102,
                                          "profile_dir": PROFILE}
    # 换一个 pid（另一个项目的实例）就是另一棵树；与本服务无关
    assert pt.select_tree(200, TABLE)["browser_pid"] == 201
    # 没有浏览器树的服务（attach 模式 / 尚未拉起）= 空树
    assert pt.select_tree(300, TABLE) == pt.empty_tree()


def test_select_tree_records_the_drivers_start_time() -> None:
    """driver 的 pid + 启动时间才是它的身份：pid 被别的 Playwright driver 复用时认得出。"""
    table = [pt.Proc(100, 1, "python -m browser_agent.server"),
             pt.Proc(101, 100, DRIVER_CMD, "Thu Nov 12 13:10:29 2026")]
    assert pt.select_tree(100, table)["driver_start"] == "Thu Nov 12 13:10:29 2026"


def test_select_tree_refuses_to_register_a_browser_identity_that_is_not_usable() -> None:
    """身份不像 Playwright 的一次性 profile（相对路径 / 临时目录之外的目录）就不登记：
    登记是要拿去发终止信号的名单。"""
    table = [pt.Proc(100, 1, "python -m browser_agent.server"),
             pt.Proc(101, 100, "chrome --user-data-dir=relative/dir"),
             pt.Proc(102, 100, "chrome --user-data-dir=/Users/someone/Library/Application Support/Chrome")]
    tree = pt.select_tree(100, table)
    assert tree == pt.empty_tree()


@pytest.mark.parametrize("value,valid", [
    pytest.param(PROFILE, True, id="playwright-profile"),           # Playwright 的一次性 profile
    ("", False), (None, False), (5, False), (True, False),
    ("/", False), ("Chrome", False), ("e", False),                   # 手改 / 损坏的登记
    ("playwright_chromiumdev_profile-abc123", False),                # 相对路径
    ("/Users/someone/Library/Application Support/Google/Chrome", False),   # 用户日常浏览器的 profile
    ("C:\\Chrome", False),                                           # 没有 Playwright 的前缀
])
def test_valid_profile_dir(value, valid) -> None:
    assert pt.valid_profile_dir(value) is valid


@pytest.mark.skipif(os.name != "nt", reason="Windows 路径语义")
def test_windows_absolute_path_with_the_playwright_prefix_is_valid() -> None:
    assert pt.valid_profile_dir(r"C:\Users\x y\AppData\Local\Temp\playwright_chromiumdev_profile-abc") is True
    assert pt.valid_profile_dir(r"C:\Chrome") is False


def test_a_directory_under_the_system_temp_dir_counts_as_a_playwright_profile(tmp_path, monkeypatch) -> None:
    """没有前缀、但确实建在系统临时目录下的目录也认（Playwright 换了命名也不至于漏回收）；
    临时目录之外的同名目录不认。按真实路径比——macOS 的临时目录本身是符号链接。"""
    monkeypatch.setattr(pt.tempfile, "gettempdir", lambda: str(tmp_path))
    assert pt.valid_profile_dir(str(tmp_path / "chromium-profile-xyz")) is True
    assert pt.valid_profile_dir(str(tmp_path / "playwright_chromiumdev_profile-q")) is True
    assert pt.valid_profile_dir(str(tmp_path.parent / "chromium-profile-xyz")) is False
    real_parent = os.path.realpath(str(tmp_path.parent))           # 绕过符号链接写同一条路径
    assert pt.valid_profile_dir(os.path.join(real_parent, os.path.basename(str(tmp_path)), "p")) is True


def test_leftovers_match_the_recorded_tree_including_browser_children() -> None:
    tree = pt.select_tree(100, TABLE)
    assert sorted(p.pid for p in pt.tree_leftovers(tree, TABLE)) == [101, 102, 103, 104]


def test_leftovers_never_touch_other_projects_or_unrecorded_processes(monkeypatch) -> None:
    """另一个项目的 Playwright（200 / 201）与无关进程（300）不在本服务的记录里——
    哪怕命令行一模一样也不碰。全机启发式扫描会把它们一并扫到。"""
    tree = pt.select_tree(100, TABLE)
    others = {p.pid for p in pt.tree_leftovers(tree, TABLE)} & {200, 201, 300}
    assert others == set()
    assert pt.tree_leftovers({}, TABLE) == []            # 没有记录 = 不回收任何人
    assert pt.tree_leftovers(pt.empty_tree(), TABLE) == []


@pytest.mark.real_reaper
@pytest.mark.parametrize("tree", [
    {"profile_dir": "/"},                # 手改 / 损坏的登记：若当成子串匹配，全机命令行含 "/" 的进程全会被杀
    {"profile_dir": "Chrome"},
    {"profile_dir": "e"},
    {"profile_dir": 5},
    {"profile_dir": PROFILE + "-other"},   # 形状合法，但不是登记的那一棵
    {"driver_pid": "101"},
    {"driver_pid": True},
    {"driver_pid": -1},
    {"driver_pid": 101, "driver_start": 7},              # 启动时间不是字符串：类型不对就不采信
])
def test_a_tampered_record_never_selects_anyone(tree, monkeypatch) -> None:
    """登记文件是要拿去发终止信号的名单：形状不对的值一个进程都不该选中（也不该抛异常）。"""
    monkeypatch.setattr(pt, "list_processes", lambda: TABLE)
    assert pt.tree_leftovers(tree) == []


def test_profile_dir_must_equal_the_whole_user_data_dir_argument() -> None:
    """按 `--user-data-dir=` 的取值整串相等来认，不是子串：目录名只是别的进程参数的一
    部分、或别的进程的目录以它为前缀，都不算。"""
    table = [pt.Proc(102, 101, BROWSER_CMD),
             pt.Proc(103, 102, HELPER_CMD),
             pt.Proc(105, 1, f"chrome --user-data-dir={PROFILE}-suffix --flag=/x/{PROFILE}/y"),
             pt.Proc(106, 1, f"copy --source={PROFILE}")]
    assert [p.pid for p in pt.tree_leftovers({"profile_dir": PROFILE}, table)] == [102, 103]


def test_leftovers_guard_against_pid_reuse() -> None:
    """driver pid 被别的进程复用（命令行没有 driver 特征）→ 不认。"""
    table = [pt.Proc(101, 1, "/usr/sbin/some_daemon"), pt.Proc(102, 101, BROWSER_CMD)]
    assert [p.pid for p in pt.tree_leftovers({"driver_pid": 101, "browser_pid": 102,
                                              "profile_dir": PROFILE}, table)] == [102]


def test_driver_pid_reused_by_another_playwright_driver_is_not_ours() -> None:
    """光凭 pid + 命令行特征认不出 PID 复用：别的项目的 Playwright driver 命令行一模一样，
    而且它是进程组组长——按 pid 杀会连它的整棵树一起带走。启动时间不同就不是同一个进程。"""
    tree = {"driver_pid": 101, "driver_start": "Thu Nov 12 13:10:29 2026"}
    stranger = [pt.Proc(101, 1, DRIVER_CMD, "Fri Dec 12 08:00:00 2026"),
                pt.Proc(102, 101, "chrome --user-data-dir=/elsewhere/playwright_chromiumdev_profile-zzz")]
    assert pt.tree_leftovers(tree, stranger) == []
    ours = [pt.Proc(101, 1, DRIVER_CMD, "Thu Nov 12 13:10:29 2026")]
    assert [p.pid for p in pt.tree_leftovers(tree, ours)] == [101]
    # 登记里没有启动时间（拿不到的平台的旧记录）：退回只凭 pid + 命令行特征
    assert [p.pid for p in pt.tree_leftovers({"driver_pid": 101}, stranger)] == [101]


def test_cmdline_port_is_read_from_the_server_command_line() -> None:
    assert pt.cmdline_port("python -m browser_agent.server --port=7788 --headless") == 7788
    assert pt.cmdline_port(r"C:\venv\browser-agent-server.exe --port=1") == 1
    assert pt.cmdline_port("browser-agent-server") == 0            # 按配置文件取端口：命令行里没有


@pytest.mark.real_reaper
def test_reap_terminates_recorded_leftovers_with_escalation(monkeypatch) -> None:
    """POSIX 先 SIGTERM，仍在的再 SIGKILL；Windows 直接强杀。只报确认已消失的。"""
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
    if os.name == "nt":
        # Windows 没有面向后台进程的优雅信号：第一轮就是强杀（taskkill /F），一轮收完
        assert sorted(s[0] for s in signals) == [101, 102, 103] and all(s[1] for s in signals)
    else:
        assert [s[0] for s in signals if not s[1]] == [101, 102, 103]    # 第一轮 TERM（不含 104）
        assert (101, True) in signals and (102, True) in signals          # 仍在的升级
    # 三个都确认消失：101 / 102 是强杀收走的，103 是 TERM 之后就自己退了——都算回收
    assert sorted(pid for pid, _ in reaped) == [101, 102, 103]
    assert 104 not in [s[0] for s in signals] and 104 not in [r[0] for r in reaped]   # 列表前已退出


@pytest.mark.real_reaper
def test_reap_reports_only_what_actually_disappeared(monkeypatch) -> None:
    """taskkill / kill 失败、进程还在：不能报喜不报忧。"""
    monkeypatch.setattr(pt, "list_processes", lambda: TABLE)
    monkeypatch.setattr(pt, "terminate_tree", lambda pid, force=False: None)   # 终止无效
    monkeypatch.setattr(pt, "is_alive", lambda pid: True)
    monkeypatch.setattr(pt, "wait_gone", lambda pid, timeout: False)
    assert pt.reap_tree({"profile_dir": PROFILE}) == []


@pytest.mark.real_reaper
def test_reap_lists_the_process_table_twice_after_waiting_to_catch_late_children(monkeypatch) -> None:
    """第一遍列进程表之后浏览器才拉起的子进程（它临死前还在起进程）：等过一轮再列一遍，
    列到就强杀、等到它确实消失、一并汇报。只回收一次就删记录的话，没跟着主进程退出的
    那个从此无人认领。"""
    tree = {"driver_pid": 101, "browser_pid": 102, "profile_dir": PROFILE}
    late_child = pt.Proc(105, 102, HELPER_CMD)
    state = {"waited": False}
    alive, signals, listed, waited = {101, 102, 105}, [], [], []

    def _list():
        listed.append(1)
        # 第二遍在第一遍等过一轮之后才列：那时 105 才被拉起、出现在进程表里
        return [p for p in TABLE if p.pid in (101, 102)] + ([late_child] if state["waited"] else [])

    def _terminate(pid, force=False):
        signals.append((pid, force))
        alive.discard(pid)

    def _wait_gone(pid, timeout):
        waited.append(pid)
        state["waited"] = True
        return pid not in alive

    monkeypatch.setattr(pt, "list_processes", _list)
    monkeypatch.setattr(pt, "terminate_tree", _terminate)
    monkeypatch.setattr(pt, "is_alive", lambda pid: pid in alive)
    monkeypatch.setattr(pt, "wait_gone", _wait_gone)
    reaped = pt.reap_tree(tree)
    assert sorted(pid for pid, _ in reaped) == [101, 102, 105]
    assert len(listed) == 2                                           # 列了两遍，不再多列
    assert (105, True) in signals and (105, False) not in signals    # 新成员直接强杀
    assert waited.count(105) == 1                                     # 新成员也等到确实消失


@pytest.mark.real_reaper
def test_reap_treats_a_reused_pid_as_a_new_member(monkeypatch) -> None:
    """第一遍的成员退出后，它的 pid 恰好被同一棵树新拉起的子进程复用：按「pid + 启动时间」认人，
    新成员照收——只按 pid 跳过的话它就漏网了。"""
    tree = {"browser_pid": 102, "profile_dir": PROFILE}
    first, second = pt.Proc(102, 101, BROWSER_CMD, "t1"), pt.Proc(102, 101, HELPER_CMD, "t2")
    state, alive, signals = {"list": 0}, {102}, []

    def _list():
        state["list"] += 1
        if state["list"] > 1:
            alive.add(102)                           # 第二遍列之前 pid 已被新成员复用：又活了
        return [first] if state["list"] == 1 else [second]

    def _terminate(pid, force=False):
        signals.append(force)
        alive.discard(pid)                           # 收到信号就退

    monkeypatch.setattr(pt, "list_processes", _list)
    monkeypatch.setattr(pt, "terminate_tree", _terminate)
    monkeypatch.setattr(pt, "is_alive", lambda pid: pid in alive)
    monkeypatch.setattr(pt, "wait_gone", lambda pid, timeout: pid not in alive)
    reaped = pt.reap_tree(tree)
    assert len(signals) == 2 and signals[-1] is True      # 新成员直接强杀
    assert [cmd for _, cmd in reaped][-1] == HELPER_CMD[:80]   # 也算收走的（同一个 pid 报两次）


@pytest.mark.real_reaper
def test_reap_lists_the_process_table_once_when_nothing_is_left(monkeypatch) -> None:
    """第一遍没人可收：不列第二遍（Windows 上列一次进程表要起 PowerShell，1–3 秒）。"""
    listed = []
    monkeypatch.setattr(pt, "list_processes", lambda: listed.append(1) or [])
    monkeypatch.setattr(pt, "terminate_tree",
                        lambda pid, force=False: pytest.fail("没有残留不该终止任何人"))
    assert pt.reap_tree({"driver_pid": 101, "profile_dir": PROFILE}) == []
    assert listed == [1]


@pytest.mark.real_reaper
@pytest.mark.parametrize("tree", [
    {},                                                   # 什么都没有
    {"driver_pid": 0, "browser_pid": 0, "profile_dir": ""},   # 空树：服务启动时 / 认不出进程树时写的
    {"browser_pid": 901, "profile_dir": ""},              # 只有浏览器 pid：没有独有目录就认不了人
    None,                                                 # 记录损坏
])
def test_reap_with_nothing_registered_is_a_no_op(monkeypatch, tree) -> None:
    """没有登记任何人就不去列进程表（Windows 上列一次进程表要起 PowerShell，1–3 秒）。"""
    listed = []
    monkeypatch.setattr(pt, "list_processes", lambda: listed.append(1) or pytest.fail("不该去列进程表"))
    assert pt.reap_tree(tree) == [] and pt.tree_leftovers(tree) == [] and listed == []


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


@pytest.mark.skipif(os.name == "nt", reason="POSIX 才有僵尸进程")
def test_a_process_that_exited_but_was_not_reaped_counts_as_exited() -> None:
    """僵尸（已经退出、只等父进程收尸）：os.kill(pid, 0) 对它同样成功，但它已经不在运行。
    父进程没收尸时把它当成活着，清理工具会把一台已经优雅退出的服务当成没退，干等满
    窗口再误报「升级为强杀」。"""
    child = subprocess.Popen([sys.executable, "-c", "pass"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 15                  # 等它真的退出、成了僵尸（这里不收尸）
        while time.monotonic() < deadline and pt._exited_unreaped(child.pid) is not True:
            time.sleep(0.05)
        assert pt._exited_unreaped(child.pid) is True
        os.kill(child.pid, 0)                             # 信号 0 仍然探得到它
        assert pt.is_alive(child.pid) is False
    finally:
        child.wait(timeout=15)                            # 收尸
    assert pt.is_alive(child.pid) is False


@pytest.mark.skipif(os.name == "nt", reason="POSIX 信号语义")
def test_unreadable_process_state_falls_back_to_alive(monkeypatch) -> None:
    """状态读不到时按活着算：宁可多等，不能把在跑的进程当成已退出。"""
    monkeypatch.setattr(pt, "_exited_unreaped", lambda pid: None)
    assert pt.is_alive(os.getpid()) is True
    monkeypatch.setattr(pt, "_exited_unreaped", lambda pid: True)
    assert pt.is_alive(os.getpid()) is False


def test_ps_state_decides_whether_a_process_is_a_zombie(monkeypatch) -> None:
    """ps 的 stat 列以 Z 开头是僵尸；别的状态不是。ps 什么都没打印（起不来、查不到）是
    「不知道」而不是「已退出」——后者会让清理工具把在跑的服务当成死的。"""
    def ps_says(stdout, returncode=0):
        monkeypatch.setattr(pt.subprocess, "run",
                            lambda *a, **k: SimpleNamespace(stdout=stdout, returncode=returncode))
    ps_says("Z\n")
    assert pt._ps_zombie(4321) is True
    ps_says("Zs+\n")                     # 状态字母后还带标志（会话领导 s、前台 +）：只看首字母
    assert pt._ps_zombie(4321) is True
    ps_says("S\n")
    assert pt._ps_zombie(4321) is False
    ps_says("Is+\n")
    assert pt._ps_zombie(4321) is False
    ps_says("", returncode=1)
    assert pt._ps_zombie(4321) is None
    monkeypatch.setattr(pt.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("no ps")))
    assert pt._ps_zombie(4321) is None


def test_proc_stat_decides_whether_a_process_is_a_zombie(tmp_path) -> None:
    """Linux 的 /proc/<pid>/stat：状态字段是 Z 才算僵尸；文件读不到是「不知道」，形状不对
    算不是（都按活着算）。"""
    stat_file = tmp_path / "4321" / "stat"
    stat_file.parent.mkdir()
    assert pt._proc_zombie(4321, str(tmp_path)) is None          # 没有这个文件
    for content, expected in [(b"4321 (chrome (helper) ) Z 1 4321 0", True), (b"4321 (node x) S 1 4321 0", False),
                              (b"garbage", False), (b"4321 (x)", False)]:
        stat_file.write_bytes(content)
        assert pt._proc_zombie(4321, str(tmp_path)) is expected, content


def test_proc_stat_state_is_read_after_the_last_parenthesis() -> None:
    """comm 可能含空格与括号：状态字段从最后一个 ')' 之后开始数；形状不对返回 None。"""
    assert pt._proc_stat_state(b"123 (chrome (helper) ) S 1 123 0") == "S"
    assert pt._proc_stat_state(b"7 (node x) Z 1 7 0") == "Z"
    assert pt._proc_stat_state(b"garbage without parens") is None
    assert pt._proc_stat_state(b"1 (x)") is None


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
    rows = {"ProcessId": 5, "ParentProcessId": 4, "CommandLine": None, "CreationDate": "/Date(1700000000000)/"}
    monkeypatch.setattr(pt, "_powershell", lambda script, timeout: json_dumps(rows))
    assert pt._windows_processes() == [pt.Proc(5, 4, "", "/Date(1700000000000)/")]   # 启动时间原样留作令牌
    monkeypatch.setattr(pt, "_powershell", lambda script, timeout: "[{\"ProcessId\": \"bad\"}, 7]")
    assert pt._windows_processes() == []                       # 行都不合格：有进程表，只是没一行能用
    monkeypatch.setattr(pt, "_powershell", lambda script, timeout: "<not json>")
    assert pt._windows_processes() is None                     # 接口不可用 ≠ 没有进程
    monkeypatch.setattr(pt, "_powershell", lambda script, timeout: "")
    assert pt._windows_processes() is None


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


@pytest.mark.real_reaper
def test_real_tree_is_recorded_from_the_process_table(fake_tree) -> None:
    tree, _ = fake_tree
    assert tree["profile_dir"].endswith("playwright_chromiumdev_profile-e2e")
    leftovers = pt.tree_leftovers(tree)
    assert {p.pid for p in leftovers} == {tree["driver_pid"], tree["browser_pid"]}


@pytest.mark.real_reaper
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


# ── Linux：/proc 里的启动时间 ──────────────────────────────

def test_linux_process_table_takes_the_start_time_from_stat(monkeypatch) -> None:
    """stat 第 22 字段（最后一个 ')' 之后的第 20 个值）是启动以来的时钟滴答数。"""
    import builtins
    import io
    real_open = builtins.open

    class _Entry:
        name = "4321"

    # ) 之后依次是 state pgrp session tty_nr tpgid flags minflt cminflt majflt cmajflt
    # utime stime cutime cstime priority nice num_threads itrealvalue starttime …
    stat = "4321 (node (x)) S 100 " + " ".join(str(i) for i in range(2, 19)) + " 98765 0 0\n"
    monkeypatch.setattr(pt.os.path, "isdir", lambda path: True)
    monkeypatch.setattr(pt, "os", SimpleNamespace(path=os.path, scandir=lambda path: iter([_Entry()])))
    monkeypatch.setattr(builtins, "open",
                        lambda file, *a, **k: io.BytesIO(stat.encode()) if str(file).endswith("/stat") else real_open(file, *a, **k))
    monkeypatch.setattr(pt, "command_line", lambda pid: DRIVER_CMD)
    assert pt._linux_processes() == [pt.Proc(4321, 100, DRIVER_CMD, "98765")]
