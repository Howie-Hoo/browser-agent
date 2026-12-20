#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本服务进程树的 身份 — 记录、辨认、回收。

为什么需要它：按「命令行里带 playwright 字样 + 父链已断」在全机进程表里找孤儿，
是一种按名全局查杀，与「只清本服务自拉的进程树」相矛盾——别的项目残留的
Playwright 进程同样会被扫到。所以按精确身份来认：

- 服务在拉起浏览器后把自己的进程树登记进实例记录（driver pid、浏览器 pid、本次
  启动独有的 user-data-dir）；
- 浏览器及其全部子进程的命令行里，`--user-data-dir=` 这个参数的**取值**就是那个
  独有目录——每次启动都是新的随机目录，pid 被复用也认不错；
- driver 以 pid + 进程启动时间 + 命令行特征核对：光凭 pid + 命令行特征，PID 被别的
  项目的 Playwright driver 复用时就会认错人；
- 登记文件是要拿去发终止信号的名单，先按形状校验再采信：目录必须是绝对路径且像是
  Playwright 的一次性 profile，driver pid 必须是正整数；对不上的一律当作没登记；
- 没有登记就不回收：宁可放过。

依据：服务被硬杀后 driver 与浏览器通常会自行退出（driver 靠 stdin 关闭感知，
浏览器靠调试管道关闭感知）；真正会留下孤儿的是 driver 被冻结 / 挂死的情况。

进程表与命令行都取自系统一手接口：Linux 读 /proc，macOS 走 /bin/ps，Windows 走
PowerShell CIM。本模块不依赖项目内其他模块，也不打日志——结果交给调用方汇报。
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import signal
import subprocess
import tempfile
import time
from typing import NamedTuple, Optional

# 本服务进程的命令行特征（身份核对的第三重）
SERVICE_MARKS = ("browser_agent.server", "browser-agent-server")
# Playwright driver（node …/playwright/driver/…）的命令行特征
_DRIVER_MARK = re.compile(r"playwright[\\/]driver[\\/]")
_USER_DATA_DIR = re.compile(r"--user-data-dir=(?:\"([^\"]+)\"|(\S+))")

# 进程表：pid / 父 pid / 启动时间 / 命令行。启动时间是平台相关的令牌（Linux 是启动以来的
# 时钟滴答数，macOS 是 ps 的 lstart，Windows 是 CIM 的 CreationDate）——同一进程两次读取
# 必须相同，不同进程不会相同；拿不到时为空串（退回只凭 pid + 命令行特征）。
_PS_COLUMNS = "pid=,ppid=,lstart=,command="
_PS_COLUMNS_PLAIN = "pid=,ppid=,command="          # 精简版 ps（busybox）不认 lstart
# pid ppid <启动时间：以 4 位年份结尾的几个字段> 命令行
_PS_STARTED_ROW = re.compile(r"^\s*(\d+)\s+(\d+)\s+(.+?\s\d{4})\s+(\S.*)$")
# ps 按本地化格式输出日期（中文环境下是「四 11月/12 …」）：固定 C locale，令牌才与进程的语言环境无关
_PS_ENV = {**os.environ, "LC_ALL": "C", "LANG": "C", "LC_TIME": "C"}
# Playwright 给自拉 Chromium 建的一次性 profile 目录名前缀（建在系统临时目录下）
_PLAYWRIGHT_PROFILE_PREFIX = "playwright_chromiumdev_profile-"
# 服务进程命令行里的 --port=N（经 client 或显式参数启动时才有）
_SERVER_PORT_ARG = re.compile(r"--port=(\d+)")
GRACE_SEC = 3.0           # SIGTERM / taskkill 之后等进程退出的时间（utils.SERVICE_EXIT_SEC 据此推导）
_TERMINATE_TIMEOUT_SEC = 10.0
_LIST_TIMEOUT_SEC = 30.0
_CMDLINE_TIMEOUT_SEC = 15.0

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5
_KERNEL32 = None

# Windows 上起系统命令不闪控制台窗口；POSIX 没有这个概念（creationflags 只能为 0）
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class Proc(NamedTuple):
    """进程表里的一行。started：进程启动时间令牌（拿不到为空串）。"""
    pid: int
    ppid: int
    cmdline: str
    started: str = ""


# ── 存活探测 ──────────────────────────────────────────────

def _proc_stat_state(stat: bytes) -> Optional[str]:
    """/proc/<pid>/stat 的状态字段（第 3 个字段）。comm 可能含空格与括号：从最后一个 ')'
    之后开始数；形状不对返回 None。"""
    try:
        return stat[stat.rindex(b")") + 2:].split()[0].decode("ascii", "replace")
    except (ValueError, IndexError):
        return None


def _exited_unreaped(pid: int) -> Optional[bool]:
    """进程是否已经退出、只在等父进程收尸（POSIX 的僵尸）。读不到状态返回 None。

    `os.kill(pid, 0)` 对僵尸同样成功，但它已经不在运行了。父进程还没收尸的时候（拉起
    服务的进程活着，却没有去 wait 它），只凭 kill(0) 会把一台已经优雅退出的服务当成没退：
    清理工具干等满优雅窗口，再误报「未在期限内完成，升级为强杀」。
    Linux 读 /proc/<pid>/stat 的状态字段，其余类 Unix 看 ps 的 stat 列。
    """
    if os.path.isdir("/proc"):
        return _proc_zombie(pid)
    return _ps_zombie(pid)


def _proc_zombie(pid: int, proc_root: str = "/proc") -> Optional[bool]:
    """读 /proc/<pid>/stat 的状态字段：Z 是僵尸。读不到返回 None；形状不对算不是（按活着算）。"""
    try:
        with open(os.path.join(proc_root, str(int(pid)), "stat"), "rb") as f:
            stat = f.read()
    except OSError:
        return None
    return _proc_stat_state(stat) == "Z"


def _ps_zombie(pid: int) -> Optional[bool]:
    """看 ps 的 stat 列：以 Z 开头是僵尸。ps 起不来、超时，或什么都没打印返回 None。"""
    try:
        out = subprocess.run([_ps_binary(), "-o", "stat=", "-p", str(int(pid))], capture_output=True,
                             text=True, timeout=5, check=False, env=_PS_ENV)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    state = (out.stdout or "").split()
    return state[0].startswith("Z") if state else None


def is_alive(pid: int) -> bool:
    """进程是否还活着。存在但无权探测（EPERM / ACCESS_DENIED）算「活着」。

    它确实在运行，只是不归我们查——当成已退出会让调用方清掉仍在用的 pid 文件。
    已经退出、只等父进程收尸的僵尸算「已退出」（见 _exited_unreaped）；它的状态读不到时
    仍按活着算。
    """
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        # Windows 的 os.kill(pid, 0) 实为 CTRL_C_EVENT，必须走系统接口
        kernel32 = _kernel32()
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            # ERROR_ACCESS_DENIED = 进程存在但无权查询；其余（如「没有这个 pid」）= 已退出
            return ctypes.get_last_error() == _ERROR_ACCESS_DENIED
        try:
            code = ctypes.c_ulong()
            kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return code.value == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return _exited_unreaped(pid) is not True


def _kernel32():
    """kernel32 的唯一入口：句柄按指针类型声明（64 位下 HANDLE 是 8 字节），
    use_last_error 让「打不开」的原因可查。"""
    global _KERNEL32
    if _KERNEL32 is None:
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.restype = ctypes.c_void_p
        k.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        k.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        k.CloseHandle.argtypes = [ctypes.c_void_p]
        _KERNEL32 = k
    return _KERNEL32


def _windows_system32(name: str) -> str:
    """%SystemRoot%\\System32 下的系统程序（按绝对路径调用，不从 PATH 找）。"""
    root = os.environ.get("SystemRoot") or os.environ.get("windir") or ""
    exe = os.path.join(root, "System32", name)
    return exe if root and os.path.isfile(exe) else name


def _powershell(script: str, timeout: float) -> str:
    """跑一段 PowerShell 取 stdout（UTF-8，剥掉可能带的 BOM）；失败返回空串。"""
    try:
        out = subprocess.run(
            [_windows_system32("WindowsPowerShell\\v1.0\\powershell.exe"),
             "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, timeout=timeout, check=False, creationflags=_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):  # 不存在 / 无权限 / 超时
        return ""
    return out.stdout.decode("utf-8-sig", "replace").strip().lstrip("\ufeff")


def command_line(pid: int) -> str:
    """进程完整命令行（拿不到返回空串）。"""
    try:
        with open(f"/proc/{int(pid)}/cmdline", "rb") as f:   # Linux
            return f.read().replace(b"\0", b" ").decode("utf-8", "replace").strip()
    except OSError:
        pass
    try:
        if os.name == "nt":
            script = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
                      f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine")
            return _powershell(script, _CMDLINE_TIMEOUT_SEC)
        out = subprocess.run([_ps_binary(), "-o", "command=", "-p", str(int(pid))],
                             capture_output=True, text=True, timeout=5, check=False)
        return (out.stdout or "").strip()
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""


def is_our_server_cmdline(cmdline: str) -> bool:
    """命令行是否是本服务进程（browser-agent-server 或 -m browser_agent.server）。"""
    return bool(cmdline) and any(mark in cmdline for mark in SERVICE_MARKS)


def cmdline_port(cmdline: str) -> int:
    """服务进程命令行里声明的端口（--port=N）；没写就是 0（按配置文件取端口的实例命令行里没有）。"""
    m = _SERVER_PORT_ARG.search(cmdline or "")
    return int(m.group(1)) if m else 0


# ── 进程表 ────────────────────────────────────────────────

def _ps_binary() -> str:
    """ps 的绝对路径：macOS 恒为 /bin/ps；其他类 Unix 依次找常见位置，都没有再退回 PATH。"""
    for candidate in ("/bin/ps", "/usr/bin/ps"):
        if os.path.isfile(candidate):
            return candidate
    return "ps"


def _ps_once(columns: str):
    """跑一次 ps；起不来 / 超时 / 报错（不认识某个列）返回 None。"""
    try:
        out = subprocess.run([_ps_binary(), "-axo", columns], capture_output=True, text=True,
                             timeout=10, check=False, env=_PS_ENV)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout if out.returncode == 0 and out.stdout.strip() else None


def parse_ps(output: str, with_start: bool = True) -> list:
    """ps 输出 → 进程表。with_start：列里带启动时间（lstart）。"""
    procs = []
    for line in output.splitlines():
        if not with_start:
            parts = line.strip().split(None, 2)
            if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
                procs.append(Proc(int(parts[0]), int(parts[1]), parts[2]))
            continue
        m = _PS_STARTED_ROW.match(line)
        if m:
            procs.append(Proc(int(m.group(1)), int(m.group(2)), m.group(4), m.group(3)))
    return procs


def _linux_processes() -> Optional[list]:
    """读 /proc 得到进程表（没有 /proc 或读不了返回 None）。

    启动时间取 stat 第 22 字段（系统启动以来的时钟滴答数）：同一进程恒定，PID 被复用
    后新进程的值一定更大。"""
    if not os.path.isdir("/proc"):
        return None
    try:
        entries = list(os.scandir("/proc"))
    except OSError:
        return None
    procs = []
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            # comm 可能含空格与括号：状态字段从最后一个 ')' 之后开始
            with open(f"/proc/{entry.name}/stat", "rb") as f:
                stat = f.read().decode("ascii", "replace")
            fields = stat[stat.rindex(")") + 2:].split()
            started = fields[19] if len(fields) > 19 else ""
            cmdline = command_line(int(entry.name))
        except (OSError, ValueError, IndexError):
            continue  # 进程刚退出，或无权读：跳过
        procs.append(Proc(int(entry.name), int(fields[1]), cmdline, started))
    return procs


def _windows_processes() -> Optional[list]:
    # pid 恒为数字，没有注入面；ConvertTo-Json 把非 ASCII 转义成 \uXXXX，输出恒为 ASCII
    script = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
              "Get-CimInstance Win32_Process | "
              "Select-Object ProcessId,ParentProcessId,CreationDate,CommandLine"
              " | ConvertTo-Json -Compress")
    raw = _powershell(script, _LIST_TIMEOUT_SEC)
    try:
        rows = json.loads(raw) if raw else []
    except ValueError:
        return None
    if not rows:
        return None if not raw else []          # 没拿到输出 = 接口不可用；机器上不会一个进程都没有
    if isinstance(rows, dict):   # 单进程时 ConvertTo-Json 输出对象而非数组
        rows = [rows]
    procs = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        pid_s, ppid_s = str(r.get("ProcessId", "")), str(r.get("ParentProcessId", ""))
        if pid_s.isdigit() and ppid_s.isdigit():
            procs.append(Proc(int(pid_s), int(ppid_s), r.get("CommandLine") or "",
                              str(r.get("CreationDate") or "")))
    return procs


def list_processes() -> Optional[list]:
    """全部进程。拿不到（没有 /proc、ps 起不来、系统接口不可用）返回 None——
    None 的意思是「无从确认」，不等于「没有残留」。"""
    if os.name == "nt":
        return _windows_processes()
    linux = _linux_processes()
    if linux is not None:
        return linux
    out = _ps_once(_PS_COLUMNS)
    if out is None:
        out = _ps_once(_PS_COLUMNS_PLAIN)      # 精简版 ps 不认 lstart：退回不带启动时间的列
        return parse_ps(out, with_start=False) if out is not None else None
    return parse_ps(out)


def descendants(server_pid: int, procs: list) -> list:
    """server_pid 的全部后代，按「先父后子」的广度优先顺序。"""
    children: dict = {}
    for p in procs:
        children.setdefault(p.ppid, []).append(p)
    out, queue = [], [server_pid]
    while queue:
        for child in children.get(queue.pop(0), []):
            out.append(child)
            queue.append(child.pid)
    return out


def user_data_dir(cmdline: str) -> str:
    """Chromium 命令行里的 --user-data-dir 取值（没有返回空串）。"""
    m = _USER_DATA_DIR.search(cmdline or "")
    return (m.group(1) or m.group(2)) if m else ""


def empty_tree() -> dict:
    """「没有登记任何人」的空树（三个身份字段加 driver 的启动时间令牌恒在）。"""
    return {"driver_pid": 0, "driver_start": "", "browser_pid": 0, "profile_dir": ""}


def select_tree(server_pid: int, procs: list) -> dict:
    """从进程表里认出本服务的浏览器树。

    driver 是服务的直接子进程且命令行带 playwright driver 特征（连同它的启动时间一起记）；
    浏览器是后代里第一个（最浅一层）带 --user-data-dir 的进程——它的子进程（渲染 / GPU…）
    命令行里带着同一个目录，回收时一并命中。认出的身份先过形状校验，不合格的不登记。
    """
    tree = empty_tree()
    for p in descendants(server_pid, procs):
        if not tree["driver_pid"] and p.ppid == server_pid and _DRIVER_MARK.search(p.cmdline):
            tree["driver_pid"] = p.pid
            tree["driver_start"] = p.started or ""
        if not tree["profile_dir"] and user_data_dir(p.cmdline):
            tree["browser_pid"] = p.pid
            tree["profile_dir"] = user_data_dir(p.cmdline)
        if tree["driver_pid"] and tree["profile_dir"]:
            break
    if not valid_profile_dir(tree["profile_dir"]):
        tree["browser_pid"], tree["profile_dir"] = 0, ""
    return tree


def snapshot_tree(server_pid: int) -> dict:
    """记下当前进程的浏览器树（拿不到进程表 = 空树：之后清理时无从辨认，不回收）。"""
    procs = list_processes()
    return select_tree(server_pid, procs if procs is not None else [])


def valid_profile_dir(value) -> bool:
    """登记里的浏览器身份能不能用。

    这个值是要拿去和全机进程的命令行比对、再对比中的进程发终止信号的，所以必须像
    一个 Playwright 一次性 profile：绝对路径，且位于系统临时目录下、或目录名带
    Playwright 的前缀。登记文件可能被手改或损坏——一个 `"/"` 或 `"Chrome"` 这样的值
    若被当成有效，下一次启动就会把命令行里含着它的进程全部杀掉。
    """
    if not isinstance(value, str) or not os.path.isabs(value):
        return False
    if os.path.basename(value).startswith(_PLAYWRIGHT_PROFILE_PREFIX):
        return True
    # 按真实路径比：临时目录本身常是符号链接（macOS 的 /var → /private/var）
    temp = os.path.normcase(os.path.realpath(tempfile.gettempdir())).rstrip(os.sep) + os.sep
    return os.path.normcase(os.path.realpath(value)).startswith(temp)


def driver_pid_of(tree) -> int:
    """登记里的 driver pid：正整数才算，其余（缺失 / 字符串 / 布尔 / 0 / 负数）视为没登记。"""
    if not isinstance(tree, dict):
        return 0
    pid = tree.get("driver_pid")
    return pid if type(pid) is int and pid > 0 else 0


def profile_dir_of(tree) -> str:
    """登记里可采信的浏览器 profile 目录（不合格返回空串）。"""
    value = tree.get("profile_dir") if isinstance(tree, dict) else None
    return value if valid_profile_dir(value) else ""


def has_members(tree) -> bool:
    """登记里有没有可辨认的成员。什么都没登记就没有归属已知的进程——不必去列进程表。"""
    return bool(driver_pid_of(tree) or profile_dir_of(tree))


def sanitize_tree(tree) -> dict:
    """把一份登记收成可用的形状：来源可能是手改 / 损坏的记录文件，不合格的成员一律丢弃。

    这是任何一处「拿登记去和进程比对」之前的第一道关：出来的树要么是空树，要么
    每个成员都过了形状校验。
    """
    tree = tree if isinstance(tree, dict) else {}
    out = empty_tree()
    driver_pid, browser_pid = driver_pid_of(tree), tree.get("browser_pid")
    start = tree.get("driver_start")
    # 没有启动时间令牌（拿不到的平台上的旧登记）→ 只凭 pid + 命令行特征；
    # 令牌在但类型不对 → 这份登记已经不可信，driver 不采信（宁可放过）
    out["driver_pid"] = 0 if start is not None and not isinstance(start, str) else driver_pid
    out["driver_start"] = start if out["driver_pid"] and isinstance(start, str) else ""
    out["browser_pid"] = browser_pid if type(browser_pid) is int and browser_pid > 0 else 0
    out["profile_dir"] = profile_dir_of(tree)
    return out


def tree_leftovers(tree, procs: Optional[list] = None) -> Optional[list]:
    """登记在案的进程树里仍活着的成员 → [Proc]；进程表拿不到返回 None（无从确认）。

    只认登记，按身份核对：浏览器及其子进程的 `--user-data-dir=` 取值必须**等于**登记的
    目录（不是子串）；driver 必须是登记的 pid、启动时间相同、且命令行带 driver 特征。
    对不上的一律不看——登记过期的 pid 可能已经被别的进程占用。
    """
    if not has_members(tree):
        return []
    procs = list_processes() if procs is None else procs
    if procs is None:
        return None
    tree = sanitize_tree(tree)
    profile, driver_pid, driver_start = tree["profile_dir"], tree["driver_pid"], tree["driver_start"]
    own = os.getpid()
    out = []
    for p in procs:
        if p.pid == own:
            continue
        if profile and user_data_dir(p.cmdline) == profile:
            out.append(p)
        elif (driver_pid and p.pid == driver_pid and _DRIVER_MARK.search(p.cmdline)
              and (not driver_start or p.started == driver_start)):
            out.append(p)
    return out


def terminate_tree(pid: int, force: bool = False) -> None:
    """终止进程（及其整棵子树）。Windows 用 taskkill /T；POSIX 优先对进程组发信号。"""
    if os.name == "nt":
        cmd = [_windows_system32("taskkill.exe"), "/PID", str(int(pid)), "/T"] + (["/F"] if force else [])
        try:
            subprocess.run(cmd, capture_output=True, timeout=_TERMINATE_TIMEOUT_SEC, check=False,
                           creationflags=_NO_WINDOW)
        except (OSError, subprocess.SubprocessError):
            pass
        return
    sig = signal.SIGKILL if force else signal.SIGTERM
    try:
        pgid = os.getpgid(pid)
        if pgid == pid:
            os.killpg(pgid, sig)   # 独立进程组：整树一次带走
            return
    except OSError:
        pass
    try:
        os.kill(pid, sig)
    except OSError:
        pass


def wait_gone(pid: int, timeout: float) -> bool:
    """等进程退出（超时仍在返回 False）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not is_alive(pid):
            return True
        time.sleep(0.2)
    return not is_alive(pid)


def _alive_members(tree: dict, skip: set) -> list:
    """登记在案的树里此刻还活着、且 (pid, 启动时间) 不在 skip 里的成员（进程表读不到 = 没有）。"""
    return [p for p in (tree_leftovers(tree) or [])
            if (p.pid, p.started) not in skip and is_alive(p.pid)]


def reap_tree(tree: dict) -> list:
    """回收记录在案的进程树残留，返回确认已消失的 [(pid, 命令行摘要)]。

    先 SIGTERM（给浏览器正常退出的机会；Windows 直接 taskkill /F），仍在的强杀。
    进程表列两遍：第一遍列到谁就终止谁；等过一轮之后再列一遍——第一遍列进程表之后
    才被浏览器拉起的子进程（它临死前还在起进程）不在第一份名单里，Windows 上也不一定
    赶得上 taskkill /T 的子树名单，回收一次就删记录的话，它们里头万一有一个没跟着
    主进程退出，就从此无人认领。第二遍列到的新成员直接强杀（主进程已经被终止过，
    不再给它优雅退出的机会），与第一遍没退的一起等到确实消失。第一遍成员的等待不变；
    列到新成员时各多等一轮（强杀生效就一次轮询）、进程表多列一次。第一遍没人可收就
    不列第二遍。
    只动「列出来的那一刻确实还活着」的进程，也只报真收走的：终止失败的不算，
    列表与终止之间自己退出的也不算——汇报必须与实际发生的事一致。
    """
    targets = _alive_members(tree, set())
    if not targets:
        return []
    # Windows 没有面向后台进程的优雅信号：不带 /F 的 taskkill 对它们无效，直接强杀
    first_pass_force = os.name == "nt"
    for p in targets:
        terminate_tree(p.pid, force=first_pass_force)
    pending = [p for p in targets if not wait_gone(p.pid, GRACE_SEC)]
    late = _alive_members(tree, {(p.pid, p.started) for p in targets})
    for p in pending + late:
        terminate_tree(p.pid, force=True)
    for p in pending + late:
        wait_gone(p.pid, GRACE_SEC)
    return [(p.pid, p.cmdline[:80]) for p in targets + late if not is_alive(p.pid)]
