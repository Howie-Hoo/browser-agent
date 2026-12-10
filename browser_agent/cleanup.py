#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""残留进程精确清理（跨平台）— 只清本服务自拉的进程树，绝不做进程名全局查杀。

为什么禁用 `pkill -f` 类全局查杀：
- `playwright/driver` 这样的模式会命中机器上**所有项目**的 Playwright 实例；
- 本服务的定位是多会话共享，按名查杀会杀掉其他 agent 会话正在用的服务与在途命令批；
- attach 模式断连后重连需用户在浏览器重新授权，误杀的代价远不止重启。

清理对象按**身份三重核对**锁定（防 PID 复用误杀无辜进程）：
1. pid 文件（~/.browser-agent/browser_agent.pid）记录的 pid + port；
2. HTTP /status 确认 service=browser_agent 且 pid 一致（服务还响应时）；
3. 进程命令行包含 browser_agent.server / browser-agent-server（服务无响应时的兜底）。
   命令行来源按平台取：Linux 读 procfs，macOS 走 ps，Windows 走 PowerShell
   CIM——三平台走同一条核对路径，拿不到命令行就放过（不退化成「pid 活着就杀」，
   PID 被复用时会错杀无辜进程）。

顺序：优雅关停（带 instance_id 的 POST /shutdown）→ 等待退出 → 仍在则对
进程组 SIGTERM（服务以独立进程组启动：server → playwright driver → Chromium
整棵树同组）→ 仍在则 SIGKILL。Windows 用 `taskkill /T` 树杀。
幂等：无残留即空操作；清理入口始终退出 0（它只是兜底，不该成为新的失败源）。

孤儿回收时机（判据见 _reap_playwright_orphans）：所有「机器上已无本服务」的
出口（无 pid 记录 / 记录已死 / 刚关停成功 / pid 文件损坏）统一扫——残留的
孤儿化 playwright 只能是历史遗留或本次关停漏网；「不动它」类出口（端口上是
别人的服务）不扫，别人的进程树归别人管。

--orphans-only：兜底模式（会话收尾 hook 用）——绝不关停活服务（服务是机器级
多会话共享单例，hook 无「谁拉起」事实），只回收孤儿 + 清已死的 pid 文件。

用法：browser-agent-cleanup（pip 安装后）或 python -m browser_agent.cleanup
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import urllib.request

from .utils import SERVER_DRAIN_SEC, is_pid_alive, read_json, use_utf8_stdio
from .user_data import PID_FILE_NAME, home_root
from . import SERVICE_NAME as _SERVICE_NAME

use_utf8_stdio()

_SERVER_MARKS = ("browser_agent.server", "browser-agent-server")
# 优雅关停等待 = 服务排水上限 + 落盘/退出余量（与 server._do_shutdown 同源推导）
_GRACEFUL_WAIT_SEC = SERVER_DRAIN_SEC + 2.0
_TERM_WAIT_SEC = 5.0

# 本机回环请求必须绕过任何代理环境变量（http_proxy 等）：走代理探测 127.0.0.1
# 会把身份核对降级成命令行核对、把优雅关停降级成强杀
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _pid_file() -> str:
    # 纯读路径（home_root 无副作用）：清理工具不得触发目录创建/迁移
    return os.path.join(home_root(), PID_FILE_NAME)


def _read_pid_info() -> dict | None:
    info = read_json(_pid_file(), None)
    return info if info and info.get("pid") else None


def _http_get_json(port: int, path: str, timeout: float = 2.0):
    try:
        with _OPENER.open(f"http://127.0.0.1:{port}{path}", timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


# Windows 无 procfs / ps：命令行与进程表经 PowerShell CIM 取（系统自带）。
# pid 恒由 int 格式化拼入，没有注入面。输出统一 UTF-8（命令行可能含非 ASCII 路径；
# 解码时剥掉 PowerShell 可能带上的 BOM，见 _powershell）
_PS_COMMON = "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
_PS_CMDLINE = _PS_COMMON + "(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine"
_PS_PROCS = (_PS_COMMON + "Get-CimInstance Win32_Process | Select-Object ProcessId,"
             "ParentProcessId,CommandLine | ConvertTo-Json -Compress")


def _powershell_exe() -> str:
    """powershell.exe 的确定位置（%SystemRoot%\\System32\\WindowsPowerShell\\v1.0）；
    按环境变量找不到再退回 PATH 上的 powershell。"""
    root = os.environ.get("SystemRoot") or os.environ.get("windir") or ""
    exe = os.path.join(root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    return exe if root and os.path.isfile(exe) else "powershell"


# agent 常在无控制台的进程里调本工具：Windows 上起系统命令须带 CREATE_NO_WINDOW，
# 否则每次探测都会闪一个控制台窗口（POSIX 无此概念，creationflags 只能为 0）
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _powershell(script: str, timeout: float) -> str:
    """跑一段 PowerShell 并取 stdout（UTF-8）；不可用/超时/失败一律返回空串。"""
    try:
        out = subprocess.run(
            [_powershell_exe(), "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, timeout=timeout, check=False, creationflags=_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):  # 不存在 / 无权限 / 超时
        return ""
    # utf-8-sig：Windows PowerShell 把控制台输出编码设成 UTF-8 后，重定向的输出
    # 带一个 BOM——不剥掉的话进程表的 JSON 解析会失败，孤儿回收静默失效
    return out.stdout.decode("utf-8-sig", "replace").strip().lstrip("\ufeff")


def _cmdline_windows(pid: int) -> str:
    return _powershell(_PS_CMDLINE.format(pid=int(pid)), timeout=15)


def _cmdline(pid: int) -> str:
    """进程完整命令行（拿不到返回空串）。Linux 读 /proc，Windows 走 PowerShell，其余走 ps。"""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().replace(b"\0", b" ").decode("utf-8", "replace")
    except OSError:
        pass
    if os.name == "nt":
        return _cmdline_windows(pid)
    try:
        out = subprocess.run(["ps", "-o", "command=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=5)
        return (out.stdout or "").strip()
    except Exception:
        return ""


def _status_verdict(status, pid: int) -> bool | None:
    """/status 对「pid 是否为本服务」的判定：True 确认；False 端口上不是这个实例
    （别的服务 / pid 不符 / 报文不是对象）；None 没有可用响应（无服务或非 JSON）。
    端口上可能是任何程序在应答——报文形状不可信，坏报文只许导致「放过」。"""
    if status is None:
        return None
    if not isinstance(status, dict) or status.get("service") != _SERVICE_NAME:
        return False
    try:
        return int(status.get("pid") or 0) == pid
    except (TypeError, ValueError):
        return False


def _is_our_server(pid: int, port: int) -> tuple[bool, str, dict | None]:
    """身份核对：返回 (是否本服务, 结论说明, /status 响应)。宁可放过不可错杀。"""
    status = _http_get_json(port, "/status")
    verdict = _status_verdict(status, pid)
    if verdict is True:
        return True, "HTTP /status 身份确认", status
    if verdict is False:
        return False, f"端口 {port} 上的服务与 pid 文件不符（已被替换？），不动它", None
    # 服务不响应（挂死/半死）——退回命令行核对（三平台同一条路径）
    cmdline = _cmdline(pid)
    if not cmdline:
        # 与「PID 被复用」是两回事：读不到多半是权限（提权启动的服务）或系统接口
        # 不可用，照实说——别让人据此以为 pid 文件是残留而手工删掉
        return False, (f"读不到 pid {pid} 的命令行（权限不足或系统接口不可用），"
                       "无法核对身份，不动它"), None
    if any(mark in cmdline for mark in _SERVER_MARKS):
        return True, "进程命令行确认", None
    return False, f"pid {pid} 的命令行不含本服务标记（PID 可能已被复用），不动它", None


def _graceful_shutdown(port: int, status: dict | None = None) -> bool:
    """带 instance_id 的优雅关停（与 client.shutdown 同一语义）。

    status：身份核对阶段已取到的 /status 响应（同一 pid 刚验证过，重取只会
    引入换实例的歧义）；缺省（无响应路径）时才自己取。
    """
    if status is None:
        status = _http_get_json(port, "/status")
    if status is None:
        return False
    body = json.dumps({"instance_id": status.get("instance_id", "")}).encode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/shutdown", data=body,
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with _OPENER.open(req, timeout=5):
            return True
    except Exception:
        return False


def _terminate_tree(pid: int, force: bool = False) -> None:
    """对整棵进程树发终止信号。POSIX 用进程组（服务以独立进程组启动）。"""
    if os.name == "nt":
        cmd = ["taskkill", "/PID", str(pid), "/T"] + (["/F"] if force else [])
        try:
            subprocess.run(cmd, capture_output=True, timeout=10, check=False,
                           creationflags=_NO_WINDOW)
        except Exception:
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


def _wait_gone(pid: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not is_pid_alive(pid):
            return True
        time.sleep(0.3)
    return not is_pid_alive(pid)


def _drop_stale_pid_file() -> None:
    try:
        os.remove(_pid_file())
    except OSError:
        pass


def _reap_and_report() -> None:
    """扫孤儿 playwright 进程并汇报（无孤儿静默；判据宁可放过不可错杀）。"""
    orphans = _reap_playwright_orphans()
    if orphans:
        _say(f"顺带回收 {len(orphans)} 个孤儿 playwright 进程（父链已断）：")
        for opid, cmd in orphans:
            _say(f"  - {opid}: {cmd}")


def _reap_and_drop() -> int:
    """「机器上已无本服务」出口的统一收尾：回收孤儿 + 清 pid 文件。"""
    _reap_and_report()
    _drop_stale_pid_file()
    return 0


def _is_playwright_residual(cmd: str) -> bool:
    """Playwright 残留特征：driver（node …/playwright/driver/…）或其拉起的 Chromium
    （命令行带 --user-data-dir= 临时 profile）。两平台的孤儿判定共用这一条。"""
    if "playwright" not in cmd:
        return False
    if "--user-data-dir=" in cmd:
        return True
    norm = cmd.replace("\\", "/")  # Windows 驱动路径是 …\playwright\driver\…，归一后同一判据
    return "/driver" in norm or "driver" in norm.split(" ")[0]


def _posix_orphans(ps_output: str) -> list:
    """`ps -axo pid=,ppid=,command=` 输出 → 孤儿 [(pid, cmd)]。

    POSIX 上父进程退出的进程会被 init 收养（ppid 变 1）——活着的 playwright
    一定有活的祖先链（driver → 其调用方），被 init 收养只可能是父链已断的残留。
    """
    found = []
    for line in ps_output.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1] == "1" \
                and _is_playwright_residual(parts[2]):
            found.append((int(parts[0]), parts[2][:80]))
    return found


def _windows_orphans(processes: list) -> list:
    """Windows 进程表 [(pid, ppid, cmd)] → 孤儿 [(pid, cmd)]。

    Windows 不把孤儿过继给 init，而是保留已死父进程的 pid——所以判据是
    「父 pid 不在存活进程表里」。父 pid 被新进程复用只会漏判（放过），不会错杀。
    """
    alive = {pid for pid, _ppid, _cmd in processes}
    return [(pid, cmd[:80]) for pid, ppid, cmd in processes
            if ppid not in alive and _is_playwright_residual(cmd)]


def _list_processes_windows() -> list:
    """Windows：全部进程 [(pid, ppid, cmd)]；拿不到返回空表（空表即不回收任何人）。"""
    raw = _powershell(_PS_PROCS, timeout=30)
    try:
        rows = json.loads(raw) if raw else []
    except ValueError:
        return []
    if isinstance(rows, dict):  # 单进程时 ConvertTo-Json 输出对象而非数组
        rows = [rows]
    return [(int(r["ProcessId"]), int(r["ParentProcessId"]), r.get("CommandLine") or "")
            for r in rows
            if isinstance(r, dict) and str(r.get("ProcessId", "")).isdigit()
            and str(r.get("ParentProcessId", "")).isdigit()]


def _reap_playwright_orphans() -> list:
    """回收孤儿化的 playwright 子进程（服务被强杀后残留的 Chromium/driver）。

    判定收窄到「**父链已断** + playwright 特征」：不会命中其他项目正在跑的
    实例（它们有活的父链）——这是与全局 pkill 的本质区别。父链是否断开各
    平台判法不同：POSIX 看是否已被 init 收养（ppid==1），Windows 看父 pid
    是否还在存活进程表里。识别不了的就留着（宁可放过）。
    """
    if os.name == "nt":
        # Windows 没有面向后台进程的优雅信号：taskkill /T /F 整树带走
        orphans = _windows_orphans(_list_processes_windows())
        for pid, _cmd in orphans:
            _terminate_tree(pid, force=True)
        # 只报真收走的（与 POSIX 路径只计 kill 成功者一致）：taskkill 失败或
        # 进程在快照与终止之间自行退出，都不算「已回收」
        return [(pid, cmd) for pid, cmd in orphans if _wait_gone(pid, 3.0)]
    try:
        out = subprocess.run(["ps", "-axo", "pid=,ppid=,command="],
                             capture_output=True, text=True, timeout=10)
        orphans = _posix_orphans(out.stdout)
    except Exception:
        return []
    reaped = []
    for pid, cmd in orphans:
        try:
            os.kill(pid, signal.SIGTERM)
            reaped.append((pid, cmd))
        except OSError:
            pass
    return reaped


def _say(msg: str) -> None:
    print(f"[清理] {msg}", flush=True)


def cleanup(orphans_only: bool = False) -> int:
    info = _read_pid_info()
    if orphans_only:
        # 兜底模式：绝不关停活服务；服务状态不明时同样只动确定的孤儿
        if info:
            try:
                pid = int(info["pid"])
            except (KeyError, TypeError, ValueError):
                pid = 0
            if not (pid > 0 and is_pid_alive(pid)):
                _say("无活服务记录，回收孤儿并清理 pid 文件")
                return _reap_and_drop()
        _say("服务在跑（或状态不明）：只回收孤儿，不动服务")
        _reap_and_report()
        return 0

    if not info:
        _say("无 pid 记录，无需清理")
        return _reap_and_drop()  # 机器无本服务：孤儿只可能是历史残留
    try:
        pid = int(info["pid"])
        port = int(info.get("port") or 0)
    except (KeyError, TypeError, ValueError):
        _say("pid 文件损坏（pid/port 不可解析）——删除后退出，不据此杀任何进程")
        return _reap_and_drop()

    if not is_pid_alive(pid):
        # 服务本体已死（SIGKILL/OOM 崩溃）：pid 文件之外，它的 playwright
        # 子进程可能成了孤儿（父链断、被 init 收养）——顺带回收，这正是
        # 清理工具存在的理由；识别不了的残留宁可留着
        _say(f"pid {pid} 已退出，清理 stale pid 文件")
        return _reap_and_drop()

    if not port:
        # 我们自己写的 pid 文件必有 port；缺 port = 手改/旧版/半写坏文件。
        # 没有端口就无法做 HTTP 身份核对——绝不凭裸 pid 杀整组（PID 复用
        # 会误杀无关进程），宁可放过
        _say("pid 文件缺 port，无法核对服务身份，跳过（宁可放过不可错杀）；"
             "确认无残留后可手动删除该 pid 文件")
        return 0

    ours, why, status = _is_our_server(pid, port)
    if not ours:
        _say(f"跳过：{why}")
        return 0

    _say(f"目标: pid {pid}（端口 {port}，{why}）")
    if _graceful_shutdown(port, status):
        _say("已请求优雅关停（排水 → 关浏览器 → 退出），等待退出…")
        if _wait_gone(pid, _GRACEFUL_WAIT_SEC):
            _say("已退出 ✓")
            # 优雅路径无进程组信号兜底：driver 先死于 server（OOM/-9）时，
            # 孤儿 Chromium 脱离 server 关闭管辖，收尾统一扫
            return _reap_and_drop()
        _say("优雅关停未在期限内完成，升级为进程树终止")
    else:
        _say("服务无响应，直接进程树终止")

    _terminate_tree(pid)
    if _wait_gone(pid, _TERM_WAIT_SEC):
        _say("已退出 ✓")
        return _reap_and_drop()
    _terminate_tree(pid, force=True)
    _say("已强制终止（SIGKILL / taskkill /F）")
    return _reap_and_drop()


def main(argv: list | None = None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    return cleanup(orphans_only="--orphans-only" in args)


if __name__ == "__main__":
    sys.exit(main())
