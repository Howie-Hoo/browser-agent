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
   命令行来源按平台取：Linux 读 procfs，macOS 走 ps，Windows 走 PowerShell CIM——
   三平台走同一条核对路径，拿不到命令行就放过（不退化成「pid 活着就杀」）。

浏览器树残留（driver / Chromium）只回收 **pid 文件里记录在案** 的那一棵：服务拉起
浏览器后会把 driver pid、浏览器 pid 与本次启动独有的 user-data-dir 记进 pid 文件
（proc_tree 模块）。以前靠「命令行带 playwright 字样 + 父链已断」全机扫描——那也
是一种按名全局查杀，别的项目残留的 Playwright 同样会被扫到。没有记录就不回收。

顺序：优雅关停（带 instance_id 的 POST /shutdown）→ 等待退出 → 仍在则对
进程组 SIGTERM → 仍在则 SIGKILL。Windows 用 `taskkill /T` 树杀。
幂等：无残留即空操作；清理入口始终退出 0（它只是兜底，不该成为新的失败源）。

孤儿回收时机：所有「机器上已无本服务」的出口（记录已死 / 刚关停成功 / pid 文件
损坏）统一回收记录在案的残留——它只可能是历史遗留或本次关停漏网；「不动它」类
出口（端口上是别人的服务）不回收，别人的进程归别人管。

--orphans-only：兜底模式（会话收尾 hook 用）——绝不关停活服务（服务是机器级
多会话共享单例，hook 无「谁拉起」事实）：服务已死就回收其进程树残留并清 pid 文件；
服务在跑则什么都不动（它的进程树归它自己管）。

用法：browser-agent-cleanup [--orphans-only]（pip 安装后）或 python -m browser_agent.cleanup
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request

from . import SERVICE_NAME as _SERVICE_NAME
from . import proc_tree
from .user_data import PID_FILE_NAME, home_root
from .proc_tree import is_alive
from .utils import SERVER_DRAIN_SEC, read_json, use_utf8_stdio

use_utf8_stdio()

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
    cmdline = proc_tree.command_line(pid)
    if not cmdline:
        # 与「PID 被复用」是两回事：读不到多半是权限（提权启动的服务）或系统接口
        # 不可用，照实说——别让人据此以为 pid 文件是残留而手工删掉
        return False, (f"读不到 pid {pid} 的命令行（权限不足或系统接口不可用），"
                       "无法核对身份，不动它"), None
    if proc_tree.is_our_server_cmdline(cmdline):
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


def _drop_stale_pid_file() -> None:
    try:
        os.remove(_pid_file())
    except OSError:
        pass


def _tree_of(info: dict | None) -> dict:
    """pid 文件里记录在案的浏览器树（没有记录 / 形状不对 = 空树，即不回收任何人）。"""
    tree = (info or {}).get("tree")
    return dict(tree) if isinstance(tree, dict) else {}


def _reap_recorded_tree(info: dict | None) -> list:
    """回收 pid 文件里记录在案的浏览器树残留，并汇报（无残留静默）。"""
    reaped = proc_tree.reap_tree(_tree_of(info))
    if reaped:
        _say(f"回收 {len(reaped)} 个本服务残留的浏览器进程（记录在案的进程树）：")
        for pid, cmd in reaped:
            _say(f"  - {pid}: {cmd}")
    return reaped


def _reap_and_drop(info: dict | None) -> int:
    """「机器上已无本服务」出口的统一收尾：回收记录在案的残留 + 清 pid 文件。"""
    _reap_recorded_tree(info)
    _drop_stale_pid_file()
    return 0


def _say(msg: str) -> None:
    print(f"[清理] {msg}", flush=True)


def cleanup(orphans_only: bool = False) -> int:
    info = _read_pid_info()
    if not info:
        # 没有记录就没有归属已知的进程树：不扫全机（别的项目的进程不归这里管）
        _say("无 pid 记录，无需清理")
        return 0

    try:
        pid = int(info["pid"])
    except (KeyError, TypeError, ValueError):
        _say("pid 文件损坏（pid 不可解析）——删除后退出，不据此杀任何进程")
        return _reap_and_drop(info)

    if orphans_only:
        # 兜底模式：绝不关停活服务；残留只认记录在案的
        if not is_alive(pid):
            _say("服务已不在：回收其进程树残留并清理 pid 文件")
            return _reap_and_drop(info)
        _say("服务在跑：它的进程树归它自己管，不动服务")
        return 0

    if not is_alive(pid):
        # 服务本体已死：它拉起的 driver / Chromium 可能成了孤儿——这正是清理工具
        # 存在的理由；只回收 pid 文件里记录在案的那一棵
        _say(f"pid {pid} 已退出：回收其进程树残留，清理 stale pid 文件")
        return _reap_and_drop(info)

    try:
        port = int(info.get("port") or 0)
    except (TypeError, ValueError):
        port = 0
    if not port:
        # 我们自己写的 pid 文件必有 port；缺 port = 手改 / 旧版 / 半写坏文件。
        # 没有端口就无法做 HTTP 身份核对——绝不凭裸 pid 杀整组（PID 复用
        # 会误杀无关进程），宁可放过。服务还活着，它的进程树也归它管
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
        if proc_tree.wait_gone(pid, _GRACEFUL_WAIT_SEC):
            _say("已退出 ✓")
            # 优雅路径无进程组信号兜底：driver 先死于 server 时，孤儿 Chromium
            # 脱离 server 的关闭管辖——收尾时回收记录在案的残留
            return _reap_and_drop(info)
        _say("优雅关停未在期限内完成，升级为进程树终止")
    else:
        _say("服务无响应，直接进程树终止")

    proc_tree.terminate_tree(pid)
    if proc_tree.wait_gone(pid, _TERM_WAIT_SEC):
        _say("已退出 ✓")
        return _reap_and_drop(info)
    proc_tree.terminate_tree(pid, force=True)
    _say("已强制终止（SIGKILL / taskkill /F）")
    return _reap_and_drop(info)


def main(argv: list | None = None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    return cleanup(orphans_only="--orphans-only" in args)


if __name__ == "__main__":
    sys.exit(main())
