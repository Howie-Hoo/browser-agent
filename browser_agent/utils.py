#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
BrowserProxy 辅助工具 — log / emit / 系统资源预检。
独立模块，避免循环导入。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys

from . import logs


def use_utf8_stdio() -> None:
    """把 stdout / stderr 统一成 UTF-8（各入口模块 import 期调用；无 import 副作用）。

    只改 stdout 是不够的：Windows 上 stderr 默认用系统代码页（cp936 / cp1252）
    并把无法编码的字符转义成 \\uXXXX——同一条报错在两个流里是两种编码，agent
    捕获输出时拿到的是乱码或替换字符（按 UTF-8 严格解码的读端甚至整段丢失）。
    """
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")


def log(msg: str):
    print(f"[代理] {msg}", flush=True)
    # 生命周期日志（服务进程 activate 后落文件；client 进程为 no-op）
    logs.log(msg)


def emit(data: dict):
    print(f"[结果] {json.dumps(data, ensure_ascii=False)}", flush=True)


# ── 系统资源预检（启动浏览器前 fail-fast）──────────────────
# Chromium 单实例常驻数百 MB；低配机器上叠被测应用可能把内存打穿导致整机卡死。
# client（start_service）与 server（ensure_proxy）两侧都调用，防绕过。

DEFAULT_MIN_FREE_MB = 768
_MB = 1024 * 1024
_CGROUP_ROOT = "/sys/fs/cgroup"

_MEMINFO_AVAILABLE_RE = re.compile(r"^MemAvailable:\s+(\d+)", re.MULTILINE)
_VM_STAT_PAGE_SIZE_RE = re.compile(r"page size of (\d+) bytes")
_VM_STAT_PAGES_RE = re.compile(r"^Pages (free|inactive):\s+(\d+)\.", re.MULTILINE)


def _proc_meminfo_available_mb() -> float | None:
    """Linux：/proc/meminfo 的 MemAvailable（MB）。"""
    with open("/proc/meminfo", encoding="ascii") as f:
        return _parse_meminfo_available_mb(f.read())


def _parse_meminfo_available_mb(text: str) -> float | None:
    """/proc/meminfo 文本 → MemAvailable（MB）；无该行（极老内核）返回 None。"""
    m = _MEMINFO_AVAILABLE_RE.search(text)
    return int(m.group(1)) / 1024 if m else None


def _macos_mem_available_mb() -> float | None:
    """macOS：解析系统自带的 vm_stat（无 procfs；psutil 不是依赖，不能指望它）。"""
    out = subprocess.run(["/usr/bin/vm_stat"], capture_output=True, timeout=5, check=False)
    return _parse_vm_stat_mb(out.stdout.decode("ascii", "replace"))


def _parse_vm_stat_mb(text: str) -> float | None:
    """vm_stat 输出 → 可用内存（MB）=（Pages free + Pages inactive）× 页大小。

    口径与 psutil 在 macOS 上取的值一致。macOS 把可回收的页挂在 inactive
    队列，free 恒很小（几十 MB 属常态）——只看 free 会把正常机器误判成
    内存不足。关键字段缺失返回 None（预检跳过，可用性优先）。
    """
    page_size = _VM_STAT_PAGE_SIZE_RE.search(text)
    pages = {name: int(count) for name, count in _VM_STAT_PAGES_RE.findall(text)}
    if not page_size or "free" not in pages or "inactive" not in pages:
        return None
    return (pages["free"] + pages["inactive"]) * int(page_size.group(1)) / _MB


def _windows_mem_available_mb() -> float | None:
    """Windows：GlobalMemoryStatusEx 的 ullAvailPhys（MB）。"""
    import ctypes

    class _MemoryStatusEx(ctypes.Structure):
        # Win32 MEMORYSTATUSEX：2×DWORD + 7×DWORDLONG（32/64 位下都是 64 字节）
        _fields_ = [
            ("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    stat = _MemoryStatusEx()
    stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.pointer(stat)):
        return None
    return stat.ullAvailPhys / _MB


# 平台 → 原生可用内存读取器（不在表内的平台走 /proc/meminfo：Linux 与
# 提供 procfs 的类 Unix 环境都适用）
_NATIVE_MEM_READERS = {
    "darwin": _macos_mem_available_mb,
    "win32": _windows_mem_available_mb,
}


def _host_mem_available_mb() -> float | None:
    """宿主可用内存（MB）；读不到返回 None（预检跳过）。

    数据源按平台取系统一手信息，不依赖第三方包：Linux /proc/meminfo 的
    MemAvailable、macOS vm_stat、Windows GlobalMemoryStatusEx。原生读不到
    （其他平台 / 极老内核）才退回可选的 psutil——psutil 不是依赖，预检能否
    生效不能押在它身上（只靠它时 macOS / Windows 的预检等于不存在）。
    """
    reader = _NATIVE_MEM_READERS.get(sys.platform, _proc_meminfo_available_mb)
    try:
        available = reader()
    except Exception:
        available = None  # 原生读取器抛错（沙箱禁了 vm_stat 等）与读不到同样处理
    if available is not None:
        return available
    try:
        import psutil  # type: ignore

        return psutil.virtual_memory().available / _MB
    except Exception:
        return None


def _cgroup_mem_available_mb(root: str = _CGROUP_ROOT) -> float | None:
    """cgroup v2 限额内余量（MB）；不在容器或读不到返回 None。宿主与容器取较小者才是真实余量。"""
    try:
        with open(os.path.join(root, "memory.max"), encoding="ascii") as f:
            limit = f.read().strip()
        if limit == "max":
            return None
        with open(os.path.join(root, "memory.current"), encoding="ascii") as f:
            used = int(f.read().strip())
        return (int(limit) - used) / _MB
    except (OSError, ValueError):
        return None


def check_system_resources() -> tuple[bool, str]:
    """是否允许启动浏览器。返回 (ok, 说明)。

    - 内存：宿主与 cgroup v2 可用量的较小者 < BROWSER_AGENT_MIN_FREE_MB（默认 768）即拒绝
    - 负载：设置 BROWSER_AGENT_MAX_LOAD 时检查 1min loadavg（默认不检查）
    - 平台不支持且无 psutil 时跳过（保持可用性优先）
    """
    try:
        min_free_mb = float(os.getenv("BROWSER_AGENT_MIN_FREE_MB", str(DEFAULT_MIN_FREE_MB)))
    except ValueError:
        min_free_mb = float(DEFAULT_MIN_FREE_MB)
    candidates = [v for v in (_host_mem_available_mb(), _cgroup_mem_available_mb()) if v is not None]
    if not candidates:
        return True, "资源预检跳过（无法读取内存信息）"
    available = min(candidates)
    if available < min_free_mb:
        return False, (
            f"可用内存 {available:.0f}MB 低于阈值 {min_free_mb:.0f}MB，拒绝启动浏览器"
            "（可用 BROWSER_AGENT_MIN_FREE_MB 调整阈值，或先腾出内存 / 改跑已部署环境）"
        )
    max_load = os.getenv("BROWSER_AGENT_MAX_LOAD", "")
    if max_load:
        try:
            if os.getloadavg()[0] > float(max_load):
                return False, f"系统负载 {os.getloadavg()[0]:.2f} 超过 BROWSER_AGENT_MAX_LOAD={max_load}，拒绝启动浏览器"
        except (AttributeError, OSError, ValueError):
            # Windows 无 os.getloadavg（AttributeError）——跳过负载检查，保持可用性优先
            pass
    return True, f"资源预检通过（可用内存 {available:.0f}MB）"


def safe_join(root: str, name: str, ext: str, kind: str) -> str:
    """把 name.ext 安全拼进 root：正则已在上游校验，这里做纵深防御——
    归一化后必须仍落在 root 内（防路径穿越），否则抛 ValueError。
    profile_path 与 site_patterns.pattern_path 共用。"""
    full = os.path.normpath(os.path.join(root, name + ext))
    if os.path.commonpath([root, full]) != root:
        raise ValueError(f"非法 {kind}（路径穿越）: {name!r}")
    return full


def strictly_inside(child: str, parent: str) -> bool:
    """child 是否严格位于 parent 之内（不含 parent 本身）。

    全仓「文件操作入口做路径穿越校验」不变式的统一谓词
    （browser_attach 探测边界 / local_search profile 越界键共用）。
    跨盘等 relpath 异常按越界处理。
    """
    try:
        rel = os.path.relpath(child, parent)
    except ValueError:
        return False
    return (rel not in ("", ".", "..")
            and not rel.startswith(f"..{os.sep}") and not os.path.isabs(rel))


def read_json(path: str, default=None):
    """容错 JSON 读取：读不到/损坏/非对象时返回 default（策略只定一次）。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return default
    return data if isinstance(data, dict) else default


# 服务端关停排水上限（server._do_shutdown 消费；client 重启等待窗与 cleanup
# 优雅关停等待窗按它推导——改这里，三处同步，杜绝"魔法余量"各自漂移）
SERVER_DRAIN_SEC = 10


def is_pid_alive(pid: int) -> bool:
    """跨平台进程存活探测。

    Windows 下 `os.kill(pid, 0)` 并非无副作用探测——signal 0 即 CTRL_C_EVENT，
    走 GenerateConsoleCtrlEvent 路径：对无控制台的进程失败（误判已退出），
    对共享控制台组的不相关进程则真的送达一次 Ctrl+C。必须走
    OpenProcess / GetExitCodeProcess（client 与 cleanup 共用本实现）。
    """
    try:
        if os.name == "nt":
            import ctypes
            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            code = ctypes.c_ulong()
            ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            ctypes.windll.kernel32.CloseHandle(handle)
            return code.value == 259  # STILL_ACTIVE
        os.kill(pid, 0)
        return True
    except OSError:
        return False


# ── 下载落点 ──────────────────────────────────────────────
# 下载文件名来自网页（Content-Disposition / URL），是不可信输入
_DOWNLOAD_FORBIDDEN = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*]')
MAX_DOWNLOAD_NAME_LEN = 120
_WINDOWS_DEVICE_NAMES = {"con", "prn", "aux", "nul",
                         *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
_FALLBACK_DOWNLOAD_NAME = "download"


def safe_download_name(name: str) -> str:
    """网页给的下载文件名 → 可安全用作文件名的名字。纯函数，任意平台可测。

    只取 basename（`../` 与反斜杠路径一律砍掉），去掉控制字符与各平台保留字符，
    去首尾空白与点，限长且尽量保住扩展名；空名回 fallback。
    """
    base = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = _DOWNLOAD_FORBIDDEN.sub("_", base).strip(" .")
    if not cleaned:
        return _FALLBACK_DOWNLOAD_NAME
    stem, dot, ext = cleaned.rpartition(".")
    has_ext = bool(dot and stem and 0 < len(ext) <= 16)
    if has_ext:
        stem = stem[:max(1, MAX_DOWNLOAD_NAME_LEN - len(ext) - 1)]
        cleaned = f"{stem}.{ext}"
    else:
        cleaned = cleaned[:MAX_DOWNLOAD_NAME_LEN]
    if cleaned.split(".")[0].lower() in _WINDOWS_DEVICE_NAMES:
        cleaned = "_" + cleaned
    return cleaned


def unique_download_path(root: str, name: str) -> str:
    """下载目录内的不重复落点：同名文件已存在则加 (2)、(3)…，绝不覆盖已有文件。

    返回的路径必在 root 之内（名字已清洗，这里再核一次：纵深防御）。
    """
    stem, dot, ext = name.rpartition(".")
    base = stem if dot and stem else name
    suffix = f".{ext}" if dot and stem else ""
    n = 1
    while True:
        path = os.path.join(root, f"{base}{'' if n == 1 else f' ({n})'}{suffix}")
        if not os.path.exists(path):
            break
        n += 1
    if not strictly_inside(path, root):
        raise ValueError(f"下载落点越界: {name!r}")
    return path


# ── 报告产物目录 ──────────────────────────────────────────
# 所有落盘产物（执行报告 / 截图 / 元素截图）的唯一出口：路径一律返回绝对路径
# ——客户端、agent 与服务进程可能各在不同目录，相对路径对它们没有意义。
def report_dir() -> str:
    """报告/截图产物目录（绝对路径）。

    BROWSER_AGENT_REPORT_DIR 覆盖（相对路径按服务进程 cwd 解析）。默认：
    仓库内直跑落仓库根 temp/；包随 pip 装进 site-packages 时落当前工作目录
    temp/（不向 site-packages 写文件）。
    """
    override = os.getenv("BROWSER_AGENT_REPORT_DIR")
    if override:
        d = os.path.abspath(override)
    else:
        pkg_dir = os.path.dirname(os.path.abspath(__file__))
        if "site-packages" in pkg_dir:
            d = os.path.join(os.getcwd(), "temp")
        else:
            d = os.path.join(os.path.dirname(pkg_dir), "temp")
    os.makedirs(d, exist_ok=True)
    return d
