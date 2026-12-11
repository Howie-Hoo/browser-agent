#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
BrowserProxy 辅助工具 — log / emit / 系统资源预检。
独立模块，避免循环导入。
"""
from __future__ import annotations

import errno
import json
import os
import re
import socket
import subprocess
import sys
from typing import Any, Optional, Tuple

from . import logs
from . import proc_tree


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


def decode_text_with_bom(raw: bytes) -> str:
    """按 BOM 判断编码并解码：UTF-16（带 BOM）或 UTF-8（带不带 BOM 都行）。

    Windows 的记事本写出的 UTF-8 带 BOM，PowerShell 5.1 的重定向写出的是 UTF-16——
    只按 UTF-8 读，后者会被读成一串 NUL。解码不了抛 UnicodeDecodeError（ValueError），
    消息里只有出错的字节位置，不带内容。
    """
    encoding = "utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"
    return raw.decode(encoding)


# ── 命令批的形状（client 校验入参与服务端 400 报文共用一份口径）──────
# 命令对象 = 带非空字符串 action 的 JSON 对象。client（run 的入参）与服务端
# （/run、/macro/save、/auth/ensure 的请求体）判的是同一个形状，报文也说是同一句话。

WRAPPED_COMMANDS_HINT = 'commands 的值直接就是命令数组，不要再包一层 {"commands": [……]}'


def json_type_name(value: Any) -> str:
    """值的 JSON 类型名（报文里展示：对象 / 数组 / 字符串 / 布尔值 / 整数 / 数字 / null）。"""
    if value is None:
        return "null"
    return {dict: "对象", list: "数组", str: "字符串", bool: "布尔值",
            int: "整数", float: "数字"}.get(type(value), type(value).__name__)


def looks_wrapped(item: Any) -> bool:
    """命令批的一条长得像「把整个请求体当成了命令」：没有 action，却有 commands。"""
    return isinstance(item, dict) and "action" not in item and "commands" in item


def command_shape_problem(item: Any, index: int) -> str:
    """命令批第 index 条（从 1 数）不是命令对象时返回一句原因；合格返回空串。

    只说位置与形状，不回显内容——登录命令里可能有口令，这句话会原样进 HTTP 400 的报文。
    """
    if not isinstance(item, dict):
        return f"第 {index} 条不是命令对象（是一个{json_type_name(item)}，命令必须是对象）"
    if "action" not in item:
        if looks_wrapped(item):
            return f"第 {index} 条不是命令对象（缺 action，带着 commands 键）——{WRAPPED_COMMANDS_HINT}"
        return f"第 {index} 条不是命令对象（缺 action）"
    action = item["action"]
    if not isinstance(action, str) or not action:
        received = "空串" if action == "" else json_type_name(action)
        return f"第 {index} 条的 action 不是非空字符串（收到{received}）"
    return ""


def commands_problem(items: list) -> str:
    """命令数组里第一处不合格的原因（空串 = 全部合格）。空数组算不算合格由调用方定。"""
    for index, item in enumerate(items, 1):
        problem = command_shape_problem(item, index)
        if problem:
            return problem
    return ""


def failure_reason(error: BaseException) -> str:
    """异常的单行原因（限长）。空消息的异常以类名代之——它会进运行态 / 日志，
    供 client 的就绪等待与排障判断「已经失败、不必再等」，不能是空串。"""
    return " ".join(str(error).split())[:500] or type(error).__name__


# ── 哪些命令需要页面 ────────────────────────────────────────────────
# 分发器认识的每个命令都在两张名单之一：PAGE_ACTIONS 执行之前会话必须有一页可操作
# （命令批在第一条这样的命令之前为会话开页，见 SessionPages.ensure_page；开不出来就
# 回「无可用页面」，见 BrowserProxy._dispatch），PAGELESS_ACTIONS 不需要。守卫测试
# 对着分发器的命令表核对两张名单恰好分完它——新增命令不归类会直接红。
PAGE_ACTIONS = frozenset({
    # 导航与页面
    "navigate", "reload", "go_back", "get_title", "get_url", "eval_js",
    "screenshot", "clip_screenshot",
    # 点击 / 输入 / 表单 / 滚动 / 拖拽
    "click", "click_xy", "click_text", "click_nth", "click_by_id", "hover", "hover_submenu",
    "type", "fill", "clear", "press_key", "fill_form", "form_analyze",
    "select", "check", "uncheck", "upload_file", "drag_and_drop", "drag_drop",
    "scroll", "scroll_to_element", "scroll_until_found",
    # 等待与断言
    "wait_for", "wait_for_text", "wait_for_stable", "smart_wait", "watch_for_change",
    "assert_text", "assert_url", "assert_visible", "assert_value",
    # DOM 读取
    "get_text", "get_all_text", "get_attr", "get_count", "get_html", "get_style",
    "get_bounding_box", "get_value", "is_visible", "is_enabled", "is_checked",
    # 高级感知
    "get_a11y_tree", "get_annotated_dom", "get_interactive_elements", "get_page_summary",
    "get_page_health", "snapshot_dom", "get_dom_diff", "extract",
    "find_and_act", "detect_captcha", "switch_frame", "list_frames",
    # 作用在当前页所在 context 上的存储与网络
    "save_cookies", "load_cookies", "save_storage", "mock_route", "clear_routes",
    # 登录流程跑在会话自己的页上
    "ensure_auth",
})

PAGELESS_ACTIONS = frozenset({
    # 标签页 / 会话：只动注册表，或者自己建页
    "new_tab", "new_isolated_session", "new_shared_session", "switch_tab", "close_tab",
    "list_user_tabs", "adopt_tab",
    # 只读写文件
    "list_sites", "read_site", "write_site", "delete_site", "search_local",
    "has_profile", "list_profiles", "delete_profile", "analyze_network",
    "wait_for_download",
    # 没有页面时自己给出明确结果，不值得为它开一个标签页
    "check_auth", "save_profile", "clear_storage", "get_session_context",
    "switch_to_main_frame", "wait_ms",
    # 默认建自己的隔离 context；into="current" 例外，见 command_needs_page
    "load_profile",
})

# 执行层的两个宏指令不在分发器里，但同样直接读当前页
BATCH_MACROS = frozenset({"loop", "multi_page_batch"})


def command_needs_page(cmd: dict) -> bool:
    """这条命令执行之前，会话是否必须已有一页可操作。

    两张名单之外的命令名（拼错的、不认识的）一律算不需要：让分发器去报「未知命令」，
    不为一个不存在的命令开标签页。load_profile 默认建自己的隔离 context，into="current"
    注入的却是当前页——这种写法需要页面。ensure_auth 带 name 时判定与登录命令都在
    profile 自己的隔离 context 里（被否决的请求更是什么都不做），只有不带 name 的
    「在当前页上执行登录命令」需要页面。
    """
    action = cmd.get("action", "")
    if action == "load_profile":
        return cmd.get("into", "new") == "current"
    if action == "ensure_auth":
        return not cmd.get("name")
    return action in PAGE_ACTIONS or action in BATCH_MACROS


# 服务插入的「空白页先导航到 base_url」最多等多久（毫秒）。它只是给后面的命令垫个底，
# 不是调用方的命令：base_url 是个不通的主机（连接被丢包而不是被拒）时，不该让每个新
# 会话都白等一个完整的导航超时
AUTO_NAV_TIMEOUT_MS = 8000

_NO_PAGE_ERROR = "无可用页面：会话还没有可操作的页面（浏览器未连接、建页失败，或页面已被关闭）"
_NO_PAGE_HINT = ("页面由命令批在第一条用到它的命令之前自动创建；反复出现时查看 /status 的 "
                 "browser_active 与 browser_error")
_ADOPT_FAILED_ERROR = ("无可用页面：本批的 adopt_tab 没有指认到标签页，同一批里后面用到页面的"
                       "命令不执行，也不另开标签页")
_ADOPT_FAILED_HINT = ("先看 adopt_tab 那一步的报文：candidates / tabs 里是可以指认的标签页；"
                      "换 index 或更具体的关键词重新发一批")


def no_page_result(adopt_failed: bool = False) -> dict:
    """「无可用页面」的失败结果。分发器的兜底与执行层（宏指令、收养失败后的命令）共用
    同一句话，调用方在任一路径上看到的都是同一种报文。"""
    if adopt_failed:
        return {"success": False, "error": _ADOPT_FAILED_ERROR, "ai_hint": _ADOPT_FAILED_HINT}
    return {"success": False, "error": _NO_PAGE_ERROR, "ai_hint": _NO_PAGE_HINT}


# ── 关停时限（服务 / client / cleanup 三处同源，杜绝"魔法余量"各自漂移）──────
# 服务端关停排水上限：等在途命令批收尾的最长时间
SERVER_DRAIN_SEC = 10
# 关浏览器时等「登记锁 / 浏览器锁」的时间：拿不到说明有建会话 / 拉起浏览器卡在了一个
# 不再应答的 driver 上，不能再等——排水阶段已经等过它
SHUTDOWN_LOCK_WAIT_SEC = 2.0
# 浏览器关闭的等待上限（BrowserProxy.stop）：driver 挂死时 Playwright 的 close 永不返回
BROWSER_STOP_SEC = 8
# 一轮「按登记回收」最长的耗时：先 SIGTERM 等一轮，仍在的强杀再等一轮
REAP_WORST_SEC = 2 * proc_tree.GRACE_SEC
# 服务从收到关停请求到进程退出的最长时限 = 排水 + 等锁 + 关浏览器 + 一轮回收
SERVICE_EXIT_SEC = SERVER_DRAIN_SEC + SHUTDOWN_LOCK_WAIT_SEC + BROWSER_STOP_SEC + REAP_WORST_SEC
# 有建会话 / 拉起浏览器卡在不响应的 driver 上时，关停要多一轮「补登记再回收」
SERVICE_EXIT_STUCK_SEC = SERVICE_EXIT_SEC + REAP_WORST_SEC


# ── 监听套接字 ────────────────────────────────────────────
_WSAEADDRINUSE = 10048
_LISTEN_BACKLOG = 128          # 与 aiohttp 的 TCPSite 缺省值一致


def bind_listener(port: int) -> Tuple[Optional[socket.socket], str]:
    """绑定并监听 127.0.0.1:<端口> → (套接字, "")，套接字交给 aiohttp 当监听套接字；
    拿不到 → (None, 原因)（端口已被占用 / 无法绑定）。

    端口是实例的身份：先拿到它，再做其余一切（写实例记录、回收前任残留、拉浏览器）。
    以前是「探测一下端口空不空，再交给 aiohttp 去绑」——探测与真正绑定之间有个窗口，
    两个会话同时冷启动时，后到的实例正是在这个窗口里盖掉先到实例的记录、回收掉它
    刚拉起的浏览器。现在绑定本身就是检查：没拿到端口的实例在产生任何副作用之前就退出。
    POSIX 带 SO_REUSEADDR（TIME_WAIT 里的连接不算占用，与 aiohttp 一致）；Windows 上
    SO_REUSEADDR 允许与在听的套接字重复绑定，不能加。
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name != "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", int(port)))
        sock.listen(_LISTEN_BACKLOG)
    except OSError as e:
        sock.close()
        # Windows 上是 WSAEADDRINUSE（10048）；Python 通常把它映射到 errno，两个都认
        if e.errno == errno.EADDRINUSE or getattr(e, "winerror", None) == _WSAEADDRINUSE:
            return None, f"端口 {port} 已被占用"
        return None, f"127.0.0.1:{port} 无法绑定（{e}）"
    return sock, ""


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
