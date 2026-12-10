#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本服务进程树的 身份 — 记录、辨认、回收。

为什么需要它：孤儿回收以前靠「命令行里带 playwright 字样 + 父链已断」在全机进程
表里找目标。那是一种按名全局查杀，与「只清本服务自拉的进程树」的自述相矛盾——
别的项目残留的 Playwright 进程同样会被扫到。现在改为精确身份：

- 服务在拉起浏览器后把自己的进程树记进 pid 文件（driver pid、浏览器 pid、本次
  启动独有的 user-data-dir）；
- 浏览器及其全部子进程的命令行都带着那个 user-data-dir——每次启动都是新的随机
  目录，pid 被复用也认不错；
- driver 以 pid + 命令行特征双重核对；
- 没有记录就不回收：宁可放过。

实测依据：服务被硬杀后 driver 与浏览器通常会自行退出（driver 靠 stdin 关闭感知，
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
import time
from typing import NamedTuple, Optional

# 本服务进程的命令行特征（身份核对的第三重）
SERVICE_MARKS = ("browser_agent.server", "browser-agent-server")
# Playwright driver（node …/playwright/driver/…）的命令行特征
_DRIVER_MARK = re.compile(r"playwright[\\/]driver[\\/]")
_USER_DATA_DIR = re.compile(r"--user-data-dir=(?:\"([^\"]+)\"|(\S+))")

_PS_COLUMNS = "pid=,ppid=,command="
_GRACE_SEC = 3.0          # SIGTERM / taskkill 之后等进程退出的时间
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
    """进程表里的一行。"""
    pid: int
    ppid: int
    cmdline: str


# ── 存活探测 ──────────────────────────────────────────────

def is_alive(pid: int) -> bool:
    """进程是否还活着。存在但无权探测（EPERM / ACCESS_DENIED）算「活着」。

    它确实在运行，只是不归我们查——当成已退出会让调用方清掉仍在用的 pid 文件。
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
    return True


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


# ── 进程表 ────────────────────────────────────────────────

def _ps_binary() -> str:
    """ps 的绝对路径：macOS 恒为 /bin/ps；其他类 Unix 依次找常见位置，都没有再退回 PATH。"""
    for candidate in ("/bin/ps", "/usr/bin/ps"):
        if os.path.isfile(candidate):
            return candidate
    return "ps"


def parse_ps(output: str) -> list:
    """`ps -axo pid=,ppid=,command=` 的输出 → 进程表。"""
    procs = []
    for line in output.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            procs.append(Proc(int(parts[0]), int(parts[1]), parts[2]))
    return procs


def _linux_processes() -> Optional[list]:
    """读 /proc 得到进程表（没有 /proc 时返回 None）。"""
    if not os.path.isdir("/proc"):
        return None
    procs = []
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit():
            continue
        try:
            # comm 可能含空格与括号：状态字段从最后一个 ')' 之后开始
            with open(f"/proc/{entry.name}/stat", "rb") as f:
                stat = f.read().decode("ascii", "replace")
            ppid = int(stat[stat.rindex(")") + 2:].split()[1])
            cmdline = command_line(int(entry.name))
        except (OSError, ValueError):
            continue  # 进程刚退出，或无权读：跳过
        procs.append(Proc(int(entry.name), ppid, cmdline))
    return procs


def _windows_processes() -> list:
    # pid 恒为数字，没有注入面；ConvertTo-Json 把非 ASCII 转义成 \uXXXX，输出恒为 ASCII
    script = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
              "Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,CommandLine"
              " | ConvertTo-Json -Compress")
    raw = _powershell(script, _LIST_TIMEOUT_SEC)
    try:
        rows = json.loads(raw) if raw else []
    except ValueError:
        return []
    if isinstance(rows, dict):   # 单进程时 ConvertTo-Json 输出对象而非数组
        rows = [rows]
    procs = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        pid_s, ppid_s = str(r.get("ProcessId", "")), str(r.get("ParentProcessId", ""))
        if pid_s.isdigit() and ppid_s.isdigit():
            procs.append(Proc(int(pid_s), int(ppid_s), r.get("CommandLine") or ""))
    return procs


def list_processes() -> list:
    """全部进程 [(pid, ppid, 命令行)]。拿不到返回空表——空表意味着「认不出任何人」。"""
    if os.name == "nt":
        return _windows_processes()
    linux = _linux_processes()
    if linux is not None:
        return linux
    try:
        out = subprocess.run([_ps_binary(), "-axo", _PS_COLUMNS],
                             capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return []
    return parse_ps(out.stdout)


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


def select_tree(server_pid: int, procs: list) -> dict:
    """从进程表里认出本服务的浏览器树。

    driver 是服务的直接子进程且命令行带 playwright driver 特征；浏览器是后代里
    第一个（最浅一层）带 --user-data-dir 的进程——它的子进程（渲染 / GPU…）命令行
    里带着同一个目录，回收时一并命中。
    """
    tree = {"driver_pid": 0, "browser_pid": 0, "profile_dir": ""}
    for p in descendants(server_pid, procs):
        if not tree["driver_pid"] and p.ppid == server_pid and _DRIVER_MARK.search(p.cmdline):
            tree["driver_pid"] = p.pid
        if not tree["profile_dir"] and user_data_dir(p.cmdline):
            tree["browser_pid"] = p.pid
            tree["profile_dir"] = user_data_dir(p.cmdline)
        if tree["driver_pid"] and tree["profile_dir"]:
            break
    return tree


def snapshot_tree(server_pid: int) -> dict:
    """记下当前进程的浏览器树（拿不到进程表 = 空记录：之后清理时无从辨认，不回收）。"""
    return select_tree(server_pid, list_processes())


# ── 回收 ──────────────────────────────────────────────────

def tree_leftovers(tree: dict, procs: Optional[list] = None) -> list:
    """记录在案的进程树里仍活着的成员。只认记录：对不上记录的进程一律不看。"""
    if not tree:
        return []
    procs = list_processes() if procs is None else procs
    profile = tree.get("profile_dir") or ""
    driver_pid = tree.get("driver_pid") or 0
    own = os.getpid()
    out = []
    for p in procs:
        if p.pid == own:
            continue
        if profile and profile in p.cmdline:
            out.append(p)
        elif driver_pid and p.pid == driver_pid and _DRIVER_MARK.search(p.cmdline):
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


def reap_tree(tree: dict) -> list:
    """回收记录在案的进程树残留，返回确认已消失的 [(pid, 命令行摘要)]。

    先 SIGTERM（给浏览器正常退出的机会；Windows 直接 taskkill /F），仍在的强杀。
    只动「列出来的那一刻确实还活着」的进程，也只报真收走的：终止失败的不算，
    列表与终止之间自己退出的也不算——汇报必须与实际发生的事一致。
    """
    targets = [p for p in tree_leftovers(tree) if is_alive(p.pid)]
    if not targets:
        return []
    # Windows 没有面向后台进程的优雅信号：不带 /F 的 taskkill 对它们无效，直接强杀
    first_pass_force = os.name == "nt"
    for p in targets:
        terminate_tree(p.pid, force=first_pass_force)
    pending = [p for p in targets if not wait_gone(p.pid, _GRACE_SEC)]
    for p in pending:
        terminate_tree(p.pid, force=True)
    for p in pending:
        wait_gone(p.pid, _GRACE_SEC)
    return [(p.pid, p.cmdline[:80]) for p in targets if not is_alive(p.pid)]
