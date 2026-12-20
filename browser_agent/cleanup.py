#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""残留进程精确清理（跨平台）— 只清本服务登记在案的实例与进程树，绝不做进程名全局查杀。

为什么禁用 `pkill -f` 类全局查杀：
- `playwright/driver` 这样的模式会命中机器上**所有项目**的 Playwright 实例；
- 本服务的定位是多会话共享，按名查杀会杀掉其他 agent 会话正在用的服务与在途命令批；
- attach 模式断连后重连需用户在浏览器重新授权，误杀的代价远不止重启。

清理对象按**身份三重核对**锁定（防 PID 复用误杀无辜进程）：
1. 实例记录（~/.browser-agent/run/<端口>.json）记录的 pid + 端口 + 实例 id；
2. HTTP /status 确认 service=browser_agent 且 pid、实例 id 一致（服务还响应时）；
3. 进程命令行包含 browser_agent.server / browser-agent-server（服务无响应时的兜底）。
   命令行来源按平台取：Linux 读 procfs，macOS 走 ps，Windows 走 PowerShell CIM——
   三平台走同一条核对路径，拿不到命令行就放过（不退化成「pid 活着就杀」）。

浏览器树残留（driver / Chromium）只回收 **记录里登记在案** 的那一棵：服务拉起
浏览器后会把 driver pid、浏览器 pid 与本次启动独有的 user-data-dir 记进实例记录
（proc_tree / records 模块）。没有登记就不回收。

处理范围：
- 机器上**已死**实例的残留：一律回收，确认收干净了才清理记录（它们确定无人认领；
  还有没终止成功的成员、或进程表读不到时，记录留着，下一次清理接着收）；
- **在运行**的实例只处理明确指定的那一台：`--port` 给了就是它，没给就是配置里的
  端口（默认 7788）。其余在跑的实例不动——同机可能有别的会话正在用；
- `--orphans-only`：兜底模式（会话收尾 hook 用）——绝不关停活服务：服务已死就回收
  其进程树残留（收干净才清记录），服务在跑则什么都不动。

对目标实例：优雅关停（带 instance_id 的 POST /shutdown）→ 等待退出 → 仍在则对
进程树 SIGTERM → SIGKILL。Windows 用 `taskkill /T` 树杀。按登记回收时进程表列两遍：
等过一轮之后再列一遍，第一遍之后才被浏览器拉起的子进程也收走。
幂等：无残留即空操作；清理结果恒退出 0（它只是兜底，不该成为新的失败源），
只有命令行本身写错了才退出 2——且不执行任何清理（不认识的参数不许被悄悄忽略）。
唯一的例外是问用法：命令行里带 -h / --help（任意位置，先于一切校验）时只打印本说明
并退出 0，同样不执行任何清理。

用法：browser-agent-cleanup [--port 端口] [--orphans-only]
     （pip 安装后）或 python -m browser_agent.cleanup
     -h / --help   只打印本说明，不执行任何清理
"""
from __future__ import annotations

import json
import sys
import time
import urllib.request

from . import SERVICE_NAME as _SERVICE_NAME
from . import proc_tree
from . import records
from .config import Config, ConfigError, flag_int, flag_value, resolve_config, wants_help
from .proc_tree import is_alive
from .utils import SERVICE_EXIT_STUCK_SEC, use_utf8_stdio

use_utf8_stdio()

# 优雅关停等待 = 服务退出最长时限（含「有建会话卡在不响应的 driver 上」的兜底路径；
# 排水 + 等锁 + 关浏览器 + 回收，utils 里同源推导）。给短了会把「正在按自己的节奏
# 退出」的服务误判成挂死，白走一遍强杀
_GRACEFUL_WAIT_SEC = SERVICE_EXIT_STUCK_SEC
_TERM_WAIT_SEC = 5.0
# 回收之后还在的成员多半是跟着主进程退的「晚辈」：给它们这点时间自己消失，再决定记录的去留
_SETTLE_SEC = 3.0

# 本机回环请求必须绕过任何代理环境变量（http_proxy 等）：走代理探测 127.0.0.1
# 会把身份核对降级成命令行核对、把优雅关停降级成强杀
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _say(msg: str) -> None:
    print(f"[清理] {msg}", flush=True)


def _http_get_json(port: int, path: str, timeout: float = 2.0):
    try:
        with _OPENER.open(f"http://127.0.0.1:{port}{path}", timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def _claimed_by_other_port(port: int, pid: int) -> int:
    """别的端口的实例记录是否也写着这个 pid（= pid 现在属于那一台，本记录已过期）。"""
    for other_port, info in records.entries():
        if other_port != port and isinstance(info, dict) and str(info.get("pid")) == str(pid):
            return other_port
    return 0


def _status_verdict(status, pid: int, instance_id: str = "") -> bool | None:
    """/status 对「pid 是否为记录里的那个实例」的判定：True 确认；False 端口上不是它
    （别的服务 / pid 不符 / 实例已被替换 / 报文不是对象）；None 没有可用响应。
    端口上可能是任何程序在应答——报文形状不可信，坏报文只许导致「放过」。"""
    if status is None:
        return None
    if not isinstance(status, dict) or status.get("service") != _SERVICE_NAME:
        return False
    try:
        if int(status.get("pid") or 0) != pid:
            return False
    except (TypeError, ValueError):
        return False
    reported = str(status.get("instance_id") or "")
    if instance_id and reported and reported != instance_id:
        return False
    return True


def _is_our_server(pid: int, port: int, instance_id: str = "") -> tuple[bool, str, dict | None]:
    """身份核对：返回 (是否记录里的那个实例, 结论说明, /status 响应)。宁可放过不可错杀。"""
    status = _http_get_json(port, "/status")
    verdict = _status_verdict(status, pid, instance_id)
    if verdict is True:
        return True, "HTTP /status 身份确认", status
    if verdict is False:
        return False, f"端口 {port} 上的服务与记录不符（实例已被替换？），不动它", None
    # 服务不响应（挂死/半死）——退回命令行核对（三平台同一条路径）
    cmdline = proc_tree.command_line(pid)
    if not cmdline:
        # 与「PID 被复用」是两回事：读不到多半是权限（提权启动的服务）或系统接口
        # 不可用，照实说——别让人据此以为记录是残留而手工删掉
        return False, (f"读不到 pid {pid} 的命令行（权限不足或系统接口不可用），"
                       "无法核对身份，不动它"), None
    if proc_tree.is_our_server_cmdline(cmdline):
        declared = proc_tree.cmdline_port(cmdline)
        if declared and declared != port:
            # 它是别的端口上的实例（本记录的 pid 已被复用）：按配置文件取端口的实例
            # 命令行里没有 --port，这种认不出来——所以另有「别的记录也写着这个 pid」的核对
            return False, f"pid {pid} 是端口 {declared} 上的服务实例（PID 已被复用），不动它", None
        return True, "进程命令行确认", None
    return False, f"pid {pid} 的命令行不含本服务标记（PID 可能已被复用），不动它", None


def _graceful_shutdown(port: int, status: dict | None = None) -> bool:
    """带 instance_id 的优雅关停（与 client.shutdown 同一语义）。

    status：身份核对阶段已取到的 /status 响应（同一实例刚验证过，重取只会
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


def _tree_of(info: dict | None) -> dict:
    """记录里登记的浏览器树，先过形状校验：没有登记 / 被手改 / 形状不对 = 空树，
    不回收任何人（这份记录是要拿去发终止信号的名单，不能照单全收）。"""
    return proc_tree.sanitize_tree((info or {}).get("tree"))


def _reap_recorded_tree(info: dict | None) -> list:
    """回收记录里登记的浏览器树残留，并汇报（无残留静默）。"""
    reaped = proc_tree.reap_tree(_tree_of(info))
    if reaped:
        _say(f"回收 {len(reaped)} 个本服务残留的浏览器进程（记录在案的进程树）：")
        for pid, cmd in reaped:
            _say(f"  - {pid}: {cmd}")
    return reaped


def _reap_and_drop(port: int, info: dict | None) -> None:
    """「这台实例已不在」出口的统一收尾：回收登记的残留，确认收干净了才删记录。

    记录一删，残留就无人认领：回收之后还有没退的成员，或者进程表读不到、无从确认时，
    记录留着——它还指得出该收谁，下一次清理接着收（与服务退出时的收尾同一个口径）。
    还在的成员先等一小会儿：浏览器临死前才拉起的子进程通常跟着主进程自己退出。

    删记录带着它的实例 id 做比对：从判定「已死」到收尾的这段时间里，端口上可能已经
    起了新的实例（client.restart_service 就是这个节奏）——新实例的记录不能被这里顺手删掉。
    """
    _reap_recorded_tree(info)
    tree = _tree_of(info)
    left = proc_tree.tree_leftovers(tree)
    deadline = time.monotonic() + _SETTLE_SEC
    while left and time.monotonic() < deadline:
        time.sleep(0.2)
        left = proc_tree.tree_leftovers(tree)
    if left is None or left:
        state = f"仍有残留 {[p.pid for p in left]}" if left else "无法确认已回收（进程表读不到）"
        _say(f"端口 {port}：登记在案的进程树{state}，实例记录保留，留给下一次清理")
        return
    records.remove(port, str((info or {}).get("instance_id") or ""))


def _stop_server_process(port: int, pid: int, info: dict, status: dict | None) -> None:
    """优雅关停优先，超时或无响应依次升级为进程树终止与强制终止，最后回收、确认收干净才删记录。"""
    if _graceful_shutdown(port, status):
        _say("已请求优雅关停（排水 → 关浏览器 → 退出），等待退出…")
        if proc_tree.wait_gone(pid, _GRACEFUL_WAIT_SEC):
            _say("已退出 ✓")
            return _reap_and_drop(port, info)
        _say("优雅关停未在期限内完成，升级为进程树终止")
    else:
        _say("服务无响应，直接进程树终止")

    proc_tree.terminate_tree(pid)
    if proc_tree.wait_gone(pid, _TERM_WAIT_SEC):
        _say("已退出 ✓")
        return _reap_and_drop(port, info)
    proc_tree.terminate_tree(pid, force=True)
    _say("已强制终止（SIGKILL / taskkill /F）")
    _reap_and_drop(port, info)


def _clean_record(port: int, info: dict | None, target: int | None, orphans_only: bool) -> None:
    """处理一份实例记录。target = 允许关停的那台实例的端口（None = 不关停任何活服务）。"""
    if info is None:
        _say(f"端口 {port}：实例记录损坏——删除，不据此动任何进程")
        records.remove(port)
        return
    try:
        pid = int(info["pid"])
    except (KeyError, TypeError, ValueError):
        _say(f"端口 {port}：实例记录损坏（pid 不可解析）——不据此杀任何服务进程，只回收登记在案的树")
        _reap_and_drop(port, info)
        return

    if target is not None and port != target:
        # 另一台实例：在跑就不动（别的会话可能正在用），已死就回收它的残留
        if is_alive(pid):
            _say(f"端口 {port}：实例在运行（pid {pid}），不是清理目标，不动它"
                 f"（要处理它用 --port {port}）")
        else:
            _say(f"端口 {port}：实例（pid {pid}）已退出，回收其进程树残留")
            _reap_and_drop(port, info)
        return

    other = _claimed_by_other_port(port, pid)
    if other:
        # pid 还「活着」，但活着的已是别的端口上的实例：这份记录过期了，轮不到这里去动它
        _say(f"端口 {port}：记录里的 pid {pid} 现在属于端口 {other} 上的实例（PID 已被复用），不动它")
        return

    if not is_alive(pid):
        # 实例本体已死：它拉起的 driver / Chromium 可能成了孤儿——这正是清理工具
        # 存在的理由；只回收记录里登记在案的那一棵
        _say(f"端口 {port}：pid {pid} 已退出，回收其进程树残留")
        _reap_and_drop(port, info)
        return

    if orphans_only:
        # 兜底模式：绝不关停活服务；它的进程树归它自己管
        _say(f"端口 {port}：服务在跑（pid {pid}），它的进程树归它自己管，不动服务")
        return

    ours, why, status = _is_our_server(pid, port, str(info.get("instance_id") or ""))
    if not ours:
        _say(f"端口 {port}：跳过：{why}")
        return

    _say(f"端口 {port}：目标 pid {pid}（{why}）")
    _stop_server_process(port, pid, info, status)


def _default_target() -> int:
    """没给 --port 时的清理目标：配置里的端口（默认 7788）。配置有误时退回默认端口——
    清理结果恒退出 0，配置坏了也还得能清。"""
    try:
        return resolve_config().port
    except ConfigError:
        return Config().port


def cleanup(port: int | None = None, orphans_only: bool = False) -> int:
    """按实例记录清理。port：只看这个端口的记录；没给则看全部记录，并把配置端口上
    的实例当作可关停的目标。"""
    entries = records.entries()
    if port is not None:
        entries = [e for e in entries if e[0] == port]
        if not entries:
            _say(f"端口 {port} 没有实例记录，无需清理")
            return 0
    elif not entries:
        # 没有记录就没有归属已知的进程树：不扫全机（别的项目的进程不归这里管）
        _say("无实例记录，无需清理")
        return 0
    target = None if orphans_only else (port if port is not None else _default_target())
    for rec_port, info in entries:
        _clean_record(rec_port, info, target, orphans_only)
    return 0


def main(argv: list | None = None) -> int:
    """命令行入口。参数解析是严格的：不认识的参数直接退出码 2、**不执行任何清理**——
    会话收尾 hook 把 `--orphans-only` 拼错时，悄悄忽略它会变成一次完整的清理，
    把用户正在用的服务关掉。"""
    args = sys.argv[1:] if argv is None else list(argv)
    if wants_help(args):       # 与 client / server 同一约定：问用法就只给用法，先于一切校验
        print(__doc__)
        return 0
    port, orphans_only = None, False
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--orphans-only":
            orphans_only = True
        elif arg == "--port" or arg.startswith("--port="):
            value, i = flag_value(arg, args, i)
            if value is None:
                return _usage_error("--port 需要一个端口号（如 --port 7788）")
            try:
                port = flag_int(value, "--port")
            except ValueError as e:
                return _usage_error(str(e))
        else:
            return _usage_error(f"不认识的参数 {arg}")
        i += 1
    return cleanup(port=port, orphans_only=orphans_only)


def _usage_error(msg: str) -> int:
    print(f"[清理] {msg}\n用法: browser-agent-cleanup [--port 端口] [--orphans-only]",
          file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
