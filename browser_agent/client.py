#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""浏览器代理客户端 (Browser Agent Client) — 与服务通信的 Python API，AI 代理的标准入口。

    from browser_agent.client import BrowserAgentClient
    client = BrowserAgentClient(port=7788, base_url="http://localhost:3000")
    client.ensure_service_running()
    report = client.run([{"action": "get_title"}])    # 入参直接是命令数组（或单条命令对象）
    client.shutdown()

命令行界面在 cli.py（pip 安装后的 browser-agent-client）；`python -m browser_agent.client`
同样进入命令行界面。
"""
import base64
import json
import os
import subprocess
import sys
import time
import uuid
from typing import Any, Optional, Union

from . import SERVICE_NAME as _SERVICE_NAME
from . import utils
from .config import ATTACH, MANAGED, resolve_config
from .utils import SERVICE_EXIT_STUCK_SEC, check_system_resources, use_utf8_stdio

use_utf8_stdio()

_PKG_DIR = os.path.dirname(os.path.abspath(__file__))

# 等服务进程应答的窗口（每 0.5s 探一次）
SERVICE_READY_SEC = 30.0
_POLL_SEC = 0.5
# 重启时等旧实例退出的余量（加在服务退出最长时限 SERVICE_EXIT_STUCK_SEC 之上）
RESTART_MARGIN_SEC = 5
# 我们拉起的服务进程因「端口被占」退出后，等端口上那台（同时冷启动的另一个会话拉起的）
# 服务开始应答的窗口；探测用短超时——只认已经在应答的，不为慢启动干等
CONCURRENT_START_GRACE_SEC = 6.0
_ANSWER_PROBE_SEC = 0.5
# managed 就绪窗口：Chromium 冷启动一般 1–3 秒，给足余量
MANAGED_READY_SEC = 60.0

# 端口上是谁（/status 的结论，四个调用方共用一套判断）
DOWN, OURS, CLOSING, FOREIGN = "down", "ours", "closing", "foreign"

try:
    import httpx
except ImportError:
    print("[错误] 缺少 httpx，请执行: pip install httpx", file=sys.stderr)
    sys.exit(1)


def _log(msg: str) -> None:
    print(f"[客户端] {msg}", flush=True)


def _err(msg: str) -> None:
    print(f"[错误] {msg}", file=sys.stderr, flush=True)

def report_for_output(result: dict, log=None) -> dict:
    """命令行打印用的报告：与 HTTP 应答是同一份，只把失败步骤的截图从 base64 换成落盘后的路径
    （终端里放不下一张图的 base64）。截图落在报告文件旁边；没有报告文件、或写不进去时原样保留。
    就地改 result 并返回它。"""
    report_file = result.get("report_file") or ""
    for step in result.get("steps") or []:
        hint = step.get("hint") if isinstance(step, dict) else None
        shot = hint.get("screenshot_base64") if isinstance(hint, dict) else None
        if not shot or not report_file:
            continue
        stem = os.path.splitext(os.path.basename(report_file))[0]
        path = os.path.join(os.path.dirname(report_file), f"{stem}_step{step.get('step')}.png")
        try:
            with open(path, "wb") as f:
                f.write(base64.b64decode(shot))
        except (OSError, ValueError):       # 报告目录写不进去、截图不是合法的 base64：留着原样
            continue
        del hint["screenshot_base64"]
        hint["screenshot_path"] = path
        if log:
            log(f"失败截图（步骤 {step.get('step')}）: {path}")
    return result


class CommandInputError(ValueError):
    """`run` 的入参不是合法的命令批（类型 / JSON / 命令对象的形状）。消息自包含，可直接
    展示；在连接或启动服务之前就抛——入参错了不该先拉起一台服务和浏览器。"""


# `run` 入参的正确形状：报错时带上它，调用方不必翻文档
_RUN_INPUT_SHAPE = ('run 的入参是命令数组（[{"action": …}, …]）或单条命令对象（{"action": …}），'
                    '每条命令都要有非空字符串的 action')


# 像文件路径（或一个裸单词）的文本才在报错里回显：写坏的命令数组必然带着引号、花括号或
# 逗号，它的内容里可能有口令。方括号不算——`file[1].json` 这类重名下载的文件名里很常见
_PATH_LIKE_FORBIDDEN = set('{}",')
_MAX_ECHOED_PATH = 260


def _looks_like_path(text: str) -> bool:
    return len(text) <= _MAX_ECHOED_PATH and not any(ch in _PATH_LIKE_FORBIDDEN for ch in text)


def _read_batch_file(path: str) -> Any:
    """读命令批文件：带 BOM 的也认（记事本写出的 UTF-8、PowerShell 5.1 的重定向写出的
    UTF-16），编码判断见 utils.decode_text_with_bom。"""
    with open(path, "rb") as f:
        return json.loads(utils.decode_text_with_bom(f.read()))


def _load_commands(text: str) -> Any:
    """`run` 的文本入参 → 解析出的 JSON：以 { 或 [ 开头的按内联 JSON，其余按文件路径。

    分两种写法是为了把话说清楚：打错的路径当成 JSON 去解析，报出来是一句
    「Expecting value: line 1 column 1」，看不出其实是文件不存在。反过来，顶层是标量的
    JSON（true / 5 / null）原样返回，由调用方按类型报——说成「文件不存在」是误导。
    报错只回显像路径的文本：像是写坏的命令数组（丢了开头的括号…）的那种，内容里
    可能有口令，只说 JSON 错在哪一行哪一列。
    """
    text = text.strip("\ufeff").strip()          # 复制粘贴来的内联 JSON 前面可能带 BOM
    if not text:
        raise CommandInputError(f"run 的入参为空。{_RUN_INPUT_SHAPE}")
    if not text.startswith(("{", "[")) or os.path.isfile(text):
        if not os.path.isfile(text):
            try:
                return json.loads(text)
            except ValueError as e:
                if _looks_like_path(text):
                    raise CommandInputError(f"命令批文件不存在：{text}。{_RUN_INPUT_SHAPE}") from None
                raise CommandInputError(f"命令批不是合法 JSON（{e}）。{_RUN_INPUT_SHAPE}") from None
        try:
            return _read_batch_file(text)
        except OSError as e:
            raise CommandInputError(f"命令批文件读不了：{text}（{e}）") from None
        except ValueError as e:
            raise CommandInputError(f"命令批文件不是合法 JSON：{text}（{e}）") from None
    try:
        return json.loads(text)
    except ValueError as e:
        raise CommandInputError(f"命令批不是合法 JSON（{e}）。{_RUN_INPUT_SHAPE}") from None


def _input_error_message(commands: list, problem: str) -> str:
    """`run` 入参里有不合格的命令时的整句原因。整份入参就是这一个包了的字典时（最常见的
    一种：把 HTTP 请求体的形状照搬了过来）直接点破；其余保留「第几条、哪里不对」。"""
    if len(commands) == 1 and utils.looks_wrapped(commands[0]):
        return ('run 的入参多包了一层：直接给命令数组（[{"action": …}, …]）或单条命令对象'
                '（{"action": …}），不要写成 {"commands": […]}')
    return f"{problem}。{_RUN_INPUT_SHAPE}"


def classify(status: Optional[dict]) -> str:
    """端口上是谁：ours 本服务在跑 / closing 本服务正在关停 / foreign 别的服务 / down 没有应答。"""
    if status is None:
        return DOWN
    if status.get("service") != _SERVICE_NAME:
        return FOREIGN
    return CLOSING if status.get("maintenance") else OURS


def attach_pending(status: Optional[dict]) -> bool:
    """「attach 且浏览器未连上」谓词——/status 字段知识的单点（就绪等待与退出码判定共用）。"""
    return bool(status and status.get("service") == _SERVICE_NAME
                and status.get("browser_mode") == "attach" and not status.get("browser_active"))


def _ready_message(status: dict) -> str:
    """浏览器就绪的提示语。attach 的「浏览器已附着 ✓」是文档与手工验证清单里的
    标准措辞（agent 与用户都认它），不要改掉。"""
    if status.get("browser_mode") == "attach":
        return "浏览器已附着 ✓（登录态可用）"
    return "浏览器已就绪 ✓"


def _env_seconds(name: str, default: float) -> float:
    """环境变量形式的秒数窗口（坏值回默认值——窗口坏了不该让启动直接失败）。"""
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def attach_ready_sec() -> float:
    """attach 就绪窗口：新式开关下每条新调试连接都要用户在浏览器点「允许」。"""
    return _env_seconds("BROWSER_AGENT_ATTACH_READY_SEC", 20.0)


def _server_env() -> dict:
    # 子进程经 -m 拉起服务，不继承本进程 sys.path——把包父目录注入 PYTHONPATH，
    # 仓库克隆直跑（未 pip install）时 server 模块才能被解析
    env = dict(os.environ)
    parts = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
    pkg_parent = os.path.dirname(_PKG_DIR)
    if pkg_parent not in parts:
        parts.insert(0, pkg_parent)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    return env


class BrowserAgentClient:
    """浏览器代理客户端（AI 代理与服务通信的标准入口）。

    参数：
        port:       服务端口。缺省 None = 按配置解析（显式给出 > 环境变量 > 配置文件
                    > 默认 7788），与服务端同一套规则
        base_url:   目标网页地址。缺省 None = 不指定，服务端按配置或默认值决定
        headless:   无头模式（默认 False，不改变服务端配置）
        slow_mo:    操作间延迟 ms。缺省 None = 不指定，同 base_url
        auto_start: 未运行时自动启动（默认 True）
        timeout:    HTTP 请求超时秒（默认 120）
        session_id: 会话标识（多任务共享服务时各占一个隔离 context；默认自动生成，
                    同一 client 实例的命令/会话操作都路由到同一 session）

    与服务端的配置契约：client 只把**显式给出**的实例级配置（端口 / 地址 / 无头 /
    延迟）下发给服务端——client 的默认值不是用户的意图，默认下发会把服务端配置
    整个盖掉；其余（模式、附着目标…）由服务端用同一个 config 模块解析。
    `start` 在两种模式下都以「浏览器真正可用」为成功标准。
    """

    def __init__(self, port: Optional[int] = None, base_url: Optional[str] = None,
                 headless: bool = False, slow_mo: Optional[int] = None, auto_start: bool = True,
                 timeout: int = 120, session_id: str = "", owner: str = ""):
        self._port = port
        self.base_url = base_url
        self.headless = headless
        self.slow_mo = slow_mo
        self.auto_start = auto_start
        self.session_id = session_id or f"cli-{uuid.uuid4().hex[:8]}"
        self.owner = owner
        # 「谁拉起谁清理」事实源：start_service 真正 Popen 出服务进程才置 True
        # （「服务已在运行」分支不置——那是别人拉起的）。调用方据此决定退出时
        # 是否负责清理，替代在调用侧自行探测的近似判断
        self.started_by_me = False
        # 大超时防止无尽挂起；禁用代理以防本地网络被劫持
        self._http = httpx.Client(timeout=timeout, proxy=None)

    @property
    def port(self) -> int:
        """服务端口：显式给了用显式的，否则按配置解析（结果缓存）。"""
        if self._port is None:
            self._port = resolve_config(self.overrides).port
        return self._port

    @port.setter
    def port(self, value: Optional[int]) -> None:
        self._port = value

    @property
    def overrides(self) -> dict:
        """显式给出的实例级配置（未给的不出现）。下发给服务端、参与配置解析的只有它。"""
        return {"port": self._port, "base_url": self.base_url, "slow_mo": self.slow_mo,
                "headless": True if self.headless else None}

    @property
    def _base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self._http.close()

    # ── 状态 ──────────────────────────────────────────────

    def get_status(self) -> Optional[dict]:
        try:
            r = self._http.get(f"{self._base}/status", timeout=4)
            return r.json()
        except Exception:
            return None

    def is_running(self) -> bool:
        s = self.get_status()
        return s is not None and s.get("service") == _SERVICE_NAME

    # ── 启动 ──────────────────────────────────────────────

    def start_service(self, launch: Optional[dict] = None) -> bool:
        """确保服务在跑，且浏览器真正可用（没在跑就拉起）。

        :param launch: 本次启动额外显式下发的配置（`attach <目录 / 端点>` 用）。
        :returns: True = 浏览器可用；False = 起不来或没等到（原因已打到输出里）。
        """
        status = self.get_status()
        verdict = classify(status)
        if verdict == OURS:
            _log("服务已在运行")
            # 维持「返回 True = 浏览器真可用」的契约：浏览器没连上（attach 等授权）
            # 或已被空闲回收时，在这里补一次就绪等待 / 重新拉起，不假成功
            return self._await_browser_ready(status)
        if verdict == CLOSING:
            # 排水中的旧实例不能当成「已在运行」复用：它马上就要退出，带过去的新配置也不会生效
            _err(f"端口 {self.port} 上的服务正在关停（排水排除在途命令批），等它退出后再启动")
            return False
        if verdict == FOREIGN:
            _err(f"端口 {self.port} 已被其他服务占用，不启动")
            return False

        cfg = resolve_config({**self.overrides, **(launch or {})})
        if cfg.mode == MANAGED:
            # 资源预检 fail-fast：低配机器余量不足时拒绝拉起 Chromium，防整机被压垮。
            # attach 模式不拉浏览器、几乎零内存开销，跳过预检
            ok, detail = check_system_resources()
            if not ok:
                _log(f"资源预检未通过：{detail}")
                return False
        # 启动日志报的是**解析后**的地址与模式（配置文件里的也是它们）：报 client
        # 自己的参数的话，配置成 attach 时日志写着「有头」，服务却按 attach 起了
        _log(f"启动服务 → :{cfg.port} | {cfg.base_url} | "
             f"{'attach' if cfg.mode == ATTACH else ('无头' if cfg.headless else '有头')}")

        proc = self._spawn_server(self._launch_command(cfg.port, launch))
        self.started_by_me = True
        return self._await_service(proc)

    def _launch_command(self, port: int, launch: Optional[dict]) -> list:
        """拉起服务的命令行：只下发显式给出的实例级配置，没给的不传（服务端按配置
        文件 / 偏好 / 默认值决定）。端口必给——client 要靠它通信。"""
        cmd = [sys.executable, "-m", "browser_agent.server", f"--port={port}"]
        if self.base_url:
            cmd.append(f"--url={self.base_url}")
        if self.slow_mo is not None:
            cmd.append(f"--slow-mo={self.slow_mo}")
        if self.headless:
            cmd.append("--headless")
        if launch:
            if launch.get("attach_dir"):
                cmd.append(f"--attach-dir={launch['attach_dir']}")
            if launch.get("cdp_endpoint"):
                cmd.append(f"--cdp-endpoint={launch['cdp_endpoint']}")
            elif launch.get("mode") == ATTACH and not launch.get("attach_dir"):
                cmd.append("--attach")
        return cmd

    @staticmethod
    def _spawn_server(cmd: list):
        # 独立进程组/会话：服务与启动它的终端解耦（关终端/退出 agent 会话不带走
        # 共享服务），也让「精确清理整棵进程树」（server → playwright driver →
        # Chromium）成为可能——服务日志由自身写入 ~/.browser-agent/logs/，不依赖 stdout
        kwargs = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = (subprocess.CREATE_NEW_PROCESS_GROUP
                                       | subprocess.DETACHED_PROCESS)
        else:
            kwargs["start_new_session"] = True
        kwargs["stdout"] = subprocess.DEVNULL
        kwargs["stderr"] = subprocess.DEVNULL
        return subprocess.Popen(cmd, env=_server_env(), **kwargs)

    def _await_service(self, proc) -> bool:
        """等服务应答，再等浏览器就绪。服务进程先退出了（端口被占、配置有误、缺依赖…）
        就立即带原因失败——不必空等满窗口，再报一句笼统的「启动超时」。"""
        for i in range(int(SERVICE_READY_SEC / _POLL_SEC)):
            time.sleep(_POLL_SEC)
            exited = proc.poll() is not None
            if self.is_running():
                if exited:
                    # 我们拉起的进程已经退出，端口上应答的是同时启动的另一个会话拉起的那台：
                    # 复用它，但「谁拉起谁清理」的事实要说准——它不是本进程拉起的
                    _log("端口上已是同时启动的另一个服务实例：直接复用")
                    self.started_by_me = False
                else:
                    _log(f"服务就绪 ✓ ({(i + 1) * _POLL_SEC:.1f}s)")
                return self._await_browser_ready()
            if exited:
                return self._server_exited(proc)
        _err(f"服务启动超时（{SERVICE_READY_SEC:.0f}s 内未应答）")
        self._show_log_tail()
        return False

    def service_answers(self) -> bool:
        """端口上是否有本服务在应答（短超时探测）。"""
        try:
            r = self._http.get(f"{self._base}/status", timeout=_ANSWER_PROBE_SEC)
            return r.json().get("service") == _SERVICE_NAME
        except Exception:
            return False

    def _server_exited(self, proc) -> bool:
        """我们拉起的服务进程退出了。

        退出码 2 是服务端判定「配置有误或端口被占」。配置这边已用同一套规则校验过，
        所以多半是端口：两个会话同时冷启动时端口归先拿到的那台，我们这台只是绑定
        失败——等一等，那台一开始应答就直接复用，不必让调用方吃一次假失败。
        没等到就带退出码与日志末尾如实失败。
        """
        if proc.returncode == 2:
            deadline = time.monotonic() + CONCURRENT_START_GRACE_SEC
            while time.monotonic() < deadline:
                if self.service_answers():
                    _log("端口已被同时启动的另一个服务实例占用：那台已在应答，直接复用")
                    self.started_by_me = False       # 在跑的那台不是本进程拉起的
                    return self._await_browser_ready()
                time.sleep(_POLL_SEC)
        _err(f"服务进程启动失败（退出码 {proc.returncode}）")
        self._show_log_tail()
        return False

    def _show_log_tail(self) -> None:
        """服务起不来时把日志末尾带出来：client 拉起的服务 stderr 是丢弃的，这个端口的
        实例日志是原因唯一的去处，agent 不必再去翻。"""
        from . import logs
        _err(f"服务日志: {logs.log_path(self.port)}")
        for line in logs.tail(self.port):
            _err(f"  {line}")

    def _report_ready_timeout(self, attach: bool, status: Optional[dict],
                              ready_sec: float) -> None:
        """浏览器就绪等待超时后的分模式提示输出。"""
        if attach:
            if status and status.get("browser_error"):
                _err(f"附着日常浏览器失败：{status['browser_error']}")
            else:
                _err(f"浏览器在 {ready_sec:.0f}s 内未连上（等待授权 / 目标浏览器不可用）。"
                     "服务保持运行：完成授权或打开目标浏览器后，下一个请求会自动重试")
            from . import logs
            _err(f"排障: browser-agent-client attach --discover 查看状态；"
                 f"服务日志 {logs.log_path(self.port)}")
        else:
            _err(f"浏览器在 {ready_sec:.0f}s 内未就绪；服务保持运行，稍后重试或查看服务日志")

    def _await_browser_ready(self, status: Optional[dict] = None) -> bool:
        """等浏览器真正可用——两种模式一个口径，返回 True 才算 `start` 成功。

        只等 attach 是不够的：managed 下 Chromium 起不来（没装浏览器 / 资源不足 /
        沙箱问题）时，不等浏览器就返回成功，问题要等到下一条命令才暴露。

        - attach：新式开关下每条新调试连接都要用户在浏览器点「允许」。等待窗口
          BROWSER_AGENT_ATTACH_READY_SEC（默认 20s），超时**不杀服务**（用户点完
          允许后下一个请求即连上），由 CLI 以退出码 2 告知「需要用户动作」。
        - managed：窗口 MANAGED_READY_SEC；服务报告了启动失败原因就立即带原因返回。
        """
        s = status if status is not None else self.get_status()
        if s and s.get("browser_active"):
            _log(_ready_message(s))
            return True
        attach = bool(s and s.get("browser_mode") == "attach")
        ready_sec = attach_ready_sec() if attach else MANAGED_READY_SEC
        # 触发连接 / 拉起：default 会话的建立即发起 CDP 附着或 Chromium 冷启动
        # （attach 的授权窗口最长 120s 在服务侧）；浏览器已被空闲回收时也走这里
        try:
            self._http.post(f"{self._base}/session/start",
                            json={"session_id": "default", "context": "user"},
                            timeout=5)
        except Exception:
            pass
        hint_shown = False
        deadline = time.monotonic() + max(1.0, ready_sec)
        while time.monotonic() < deadline:
            s = self.get_status()
            if s and s.get("browser_active"):
                _log(_ready_message(s))
                return True
            if not attach and s and s.get("browser_error") and not s.get("browser_starting"):
                _err(f"浏览器启动失败：{s['browser_error']}")
                return False
            if not hint_shown:
                # 消费 /status 的 browser_starting：连接尝试中 ≈ 授权弹窗待点；
                # 否则大概率是目标浏览器没开 / 开关没开——两种提示动作不同
                if attach:
                    if s and s.get("browser_starting"):
                        _log("⚠️ 正在连接浏览器——若出现远程调试授权弹窗，请点击「允许」，"
                             "连接会随后自动完成")
                    else:
                        _log("⚠️ 浏览器尚未连上——若浏览器出现授权弹窗请点击「允许」；"
                             "没有弹窗则检查目标浏览器是否在运行、调试开关是否开启")
                hint_shown = True
            time.sleep(0.5)
        self._report_ready_timeout(attach, s, ready_sec)
        return False

    def ensure_service_running(self) -> bool:
        """检测 → 验证服务身份 → 按需自动启动（AI 代理发命令前的标准调用）。"""
        status = self.get_status()
        verdict = classify(status)
        if verdict == OURS:
            _log(f"服务已就绪（会话: {status.get('session_id', '-')}）")
            return True
        if verdict == FOREIGN:
            _err(f"端口 {self.port} 已被其他服务占用（service={status.get('service')}）")
            return False
        if not self.auto_start:
            return True  # 在不自启动的调试模式下，始终放行进行 HTTP 尝试
        return self.start_service()

    # ── 执行 ──────────────────────────────────────────────

    def run(self, commands: Union[list, dict, str], compact: bool = False, report: bool = True,
            context: Optional[str] = None) -> dict:
        """
        发送命令批次，返回富报告。命令路由到 self.session_id 对应的会话。

        :param commands: 命令数组（[{"action": …}, …]）、单条命令对象（{"action": …}），
                        或存着它的 JSON 文本 / 文件路径。入参就是命令数组本身——不要再
                        包一层 {"commands": […]}（那是 HTTP 请求体的形状）。形状不对抛
                        CommandInputError（ValueError），此时既没连接也没启动任何服务。
        :param context: "isolated"（默认，隔离 context）或 "user"（共享 default
                        context；attach 模式=用户真实 profile，登录态免费）。
                        会话已存在时此参数被忽略（沿用建立时的模式）。
        返回字段：ok, session_id, executed_at, steps, screenshots, errors, summary, report_file
        compact=True 时精简响应（不含完整 data 和截图路径）。
        report=False 时跳过报告文件生成。
        """
        commands = self._parse_commands(commands)
        if not self.ensure_service_running():
            return {"ok": False, "error": "服务未运行", "steps": [], "screenshots": [], "errors": []}

        _log(f"发送 {len(commands)} 条命令...")
        payload = {"commands": commands, "compact": compact, "report": report,
                   "session_id": self.session_id, "owner": self.owner}
        if context:
            payload["context"] = context
        try:
            r = self._http.post(f"{self._base}/run", json=payload)
            try:
                result = r.json()
            except Exception as e_json:
                return {"ok": False, "error": f"JSON解析失败 [{r.status_code}]: {r.text[:200]} ({e_json})", "steps": [], "screenshots": [], "errors": []}
        except httpx.TimeoutException:
            return {"ok": False, "error": "客户端执行超时 (120s)，请检查是否有死循环或阻塞", "steps": [], "screenshots": [], "errors": []}
        except Exception as e:
            return {"ok": False, "error": f"服务通信异常: {e}", "steps": [], "screenshots": [], "errors": []}

        self._report_outcome(result)
        return result

    @staticmethod
    def _report_outcome(result: dict) -> None:
        """把服务的结果要点打出来。会话级失败（浏览器启动失败 / 排队超时 / 执行崩溃…）
        没有 summary：原因必须打出来，不能只留一个非零退出码让 agent 无从下手。"""
        summary = result.get("summary")
        if summary:
            _log(summary)
        if not result.get("ok") and result.get("error"):
            _err(result["error"])
        if result.get("report_file"):
            _log(f"报告: {result['report_file']}")
        for p in result.get("screenshots", []):
            _log(f"截图: {p}")
        for s in result.get("steps", []):
            if not s.get("ok") and not s.get("auto"):     # 服务插入的自动导航不算调用方的失败
                _err(f"  步骤 {s['step']} [{s['action']}] 失败: {s.get('error','')}")

    def check(self, check_type: str = "full") -> dict:
        """运行预设检验套件：full | panels | dom | perf | a11y | interact | all"""
        if not self.ensure_service_running():
            return {"ok": False, "error": "服务未运行"}

        _log(f"运行检验: {check_type}")
        try:
            r = self._http.post(
                f"{self._base}/check",
                json={"type": check_type, "session_id": self.session_id, "owner": self.owner},
            )
            result = r.json()
        except Exception as e:
            return {"ok": False, "error": str(e)}

        self._report_outcome(result)
        return result

    def session_start(self, url: str = "", context: Optional[str] = None) -> dict:
        """启动/获取本客户端会话。

        :param context: "isolated"（默认）或 "user"（共享 default context；
                        attach 模式=用户真实 profile，登录态免费）
        实例级配置只下发显式给出的；它们只在该请求触发浏览器冷启动时生效（浏览器
        已在运行时不采用），响应以 `ignored` + `warning` 如实列出没被采用的键。
        """
        if not self.ensure_service_running():
            return {"ok": False, "error": "服务未运行"}
        payload = {"session_id": self.session_id, "owner": self.owner}
        # 同 start_service：只下发显式给出的实例级配置
        target_url = url or self.base_url
        if target_url:
            payload["base_url"] = target_url.rstrip("/")
        if self.headless:
            payload["headless"] = True
        if self.slow_mo is not None:
            payload["slow_mo"] = self.slow_mo
        if context:
            payload["context"] = context
        try:
            r = self._http.post(f"{self._base}/session/start", json=payload)
            return r.json()
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def stop_session(self) -> dict:
        """关闭本客户端的会话（只关自己的 context；最后一个会话关闭时浏览器随之关闭）。

        多任务共享服务时用它代替 shutdown()——不影响其他会话与服务。
        """
        try:
            r = self._http.post(
                f"{self._base}/session/stop",
                json={"session_id": self.session_id},
            )
            return r.json()
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def reset_session(self) -> dict:
        """重置会话页面（当前会话 context 内新开 page，cookie/storage 一并清空）。"""
        try:
            r = self._http.post(
                f"{self._base}/session/reset",
                json={"session_id": self.session_id},
            )
            result = r.json()
            _log(f"会话页面已重置: {result.get('session_id','-')}")
            return result
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # ── 站点经验 ──────────────────────────────────────────

    def sites(self) -> dict:
        """列出已积累的站点经验。"""
        if not self.ensure_service_running():
            return {"ok": False, "error": "服务未运行"}
        try:
            r = self._http.get(f"{self._base}/sites", timeout=10)
            return r.json()
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def read_site(self, domain_or_url: str) -> dict:
        """读取目标站点经验（域名或 URL，自动匹配子域名/别名）。"""
        if not self.ensure_service_running():
            return {"ok": False, "error": "服务未运行"}
        try:
            r = self._http.get(f"{self._base}/site", params={"domain": domain_or_url}, timeout=10)
            return r.json()
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # ── 本地浏览器资源检索 ────────────────────────────────

    def find_url(self, keywords, only: Optional[str] = None,
                 browser: Optional[str] = None, limit=20,
                 since=None, sort: str = "recent") -> dict:
        """从本机浏览器书签/历史检索 URL（纯本地文件操作，无需服务在运行）。

        适用：公网搜不到的组织内部系统、用户之前访问过但不记得地址的页面、
        最近高频访问的网站（sort=visits）。参数校验/执行统一在
        local_search.search（与命令批共用一份错误形状）。
        """
        from .local_search import search
        return search(keywords=keywords, only=only, browser=browser,
                      limit=limit, since=since, sort=sort)

    # ── 附着日常浏览器 ────────────────────────────────────

    def attach_discover(self) -> dict:
        """列出本机可附着的浏览器（含远程调试开关状态；与 HTTP 端点共用构造）。"""
        from . import browser_probe
        return browser_probe.discover_payload()

    def attach_probe(self, folder: str) -> dict:
        """在应用数据根目录内受控探测 Chromium 数据目录（清单外浏览器）。"""
        from . import browser_probe
        return browser_probe.probe_app_data_folder(folder)

    def attach(self, target: str = "") -> bool:
        """保存附着偏好并以 attach 模式（重新）启动服务。

        :param target: 浏览器数据目录或 CDP 端点；空串 = 沿用已存偏好启动
        """
        from . import browser_attach
        launch = {"mode": ATTACH}
        if target:
            is_endpoint = "://" in target
            if not is_endpoint:
                # 目录校验/报错走 browser_attach 单点（与 POST /attach/select 同源）
                res = browser_attach.validate_attach_dir(target)
                if not res.get("ok"):
                    _err(browser_attach.format_attach_error(res))
                    return False
                target = res["dir"]
            browser_attach.save_preference(
                attach_dir="" if is_endpoint else target,
                cdp_endpoint=target if is_endpoint else "",
            )
            _log(f"附着偏好已保存: {target}")
            launch["cdp_endpoint" if is_endpoint else "attach_dir"] = target
        # 偏好已变 → 重启服务使其按新偏好连接。本次启动显式下发目标：不依赖
        # 「偏好文件刚写完就能被读到」的时序
        return self.restart_service(launch)

    def shutdown(self) -> bool:
        """优雅关闭服务（浏览器 + HTTP 服务）。

        关停是实例身份门控的维护操作：先 GET /status 取当前 instance_id，
        再随关停请求提交——服务被替换过（旧 id 失配）会得到 409 而不是误杀新实例。
        端口上不是本服务就不发请求：别人的服务不归这里关。
        """
        status = self.get_status()
        verdict = classify(status)
        if verdict == DOWN:
            _log("服务未运行")
            return True
        if verdict == FOREIGN:
            _err(f"端口 {self.port} 上不是本服务（service={status.get('service')}），不动它")
            return False
        _log("关闭服务...")
        try:
            r = self._http.post(f"{self._base}/shutdown",
                                json={"instance_id": status.get("instance_id", "")},
                                timeout=15)
            return r.json().get("ok", False)
        except Exception:
            return False

    def restart_service(self, launch: Optional[dict] = None) -> bool:
        """关闭并重启整个服务（用于切换附着目标等实例级配置）。

        :param launch: 透传给 start_service 的显式配置。
        """
        verdict = classify(self.get_status())
        if verdict not in (OURS, CLOSING):
            return self.start_service(launch)       # 没在跑：起一台；端口是别人的：如实拒绝
        if verdict == OURS:
            _log("重启服务...")
            self.shutdown()
        # CLOSING：它已经在关停了（比如别的会话刚发的 shutdown），不必再发一次——
        # 但要等它真正退出，新实例才绑得上端口
        # 等旧实例真正退出再启动：排水期间 /status 仍应答（维护态设计），
        # 固定 sleep 会把排水中的旧服务误判为「已在运行」→ 假成功、后继无人
        window = SERVICE_EXIT_STUCK_SEC + RESTART_MARGIN_SEC      # 服务退出最长时限 + 余量
        deadline = time.monotonic() + window
        while self.get_status() is not None:
            if time.monotonic() >= deadline:
                # 旧实例到期没退出（多半卡在关停排水）：如实失败。把它当成「已在运行」
                # 复用会报出一个假成功——它连的还是旧目标，而且马上就要退出
                _err(f"旧服务未在 {window:.0f}s 内退出（仍处于关停排水），未重启；"
                     f"稍后重试，或用 browser-agent-cleanup --port {self.port} 处理")
                return False
            time.sleep(0.3)
        return self.start_service(launch)

    def run_single(self, action: str, **kwargs) -> dict:
        """执行单条命令的快捷方法。"""
        cmd = {"action": action, **kwargs}
        return self.run(cmd)

    # ── 内部工具 ──────────────────────────────────────────

    def _parse_commands(self, commands: Union[list, dict, str]) -> list:
        """`run` 的入参 → 命令数组：命令数组、单条命令对象、JSON 文本或文件路径都认。

        形状不对抛 CommandInputError，说清是第几条、应该长什么样。先于一切服务交互
        调用：入参错了不该先拉起一台服务和浏览器，再由服务端回一句看不懂的 400。
        """
        if isinstance(commands, str):
            commands = _load_commands(commands.strip())
        if isinstance(commands, dict):
            commands = [commands]
        if not isinstance(commands, list):
            raise CommandInputError(
                f"命令批的顶层必须是 JSON 数组或对象，收到「{utils.json_type_name(commands)}」。"
                f"{_RUN_INPUT_SHAPE}")
        if not commands:
            raise CommandInputError("命令数组为空：run 至少要有一条命令")
        for index, item in enumerate(commands, 1):
            problem = utils.command_shape_problem(item, index)
            if problem:
                raise CommandInputError(_input_error_message(commands, problem))
        return commands


if __name__ == "__main__":
    from .cli import main as _cli_main

    sys.exit(_cli_main())
