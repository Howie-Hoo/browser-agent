#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
浏览器代理客户端 (Browser Agent Client)
AI 代理与浏览器代理服务通信的标准入口。

CLI（pip 安装后为 browser-agent-client；未安装用 python -m browser_agent.client）：
  browser-agent-client status
  browser-agent-client start [--url=http://...] [--headless] [--port=7788]
  browser-agent-client run <json文件或JSON字符串>
  browser-agent-client check <类型>
  browser-agent-client reset
  browser-agent-client stop-session        关闭本客户端会话（多任务共享服务时用它代替 shutdown）
  browser-agent-client sites               列出已积累的站点经验
  browser-agent-client sites <域名或URL>   读取该站点经验
  browser-agent-client find-url [关键词…] [--only bookmarks|history] [--browser <名>]
                                [--limit N] [--since 1d|7h|YYYY-MM-DD] [--sort recent|visits]
                                          本地检索浏览器书签/历史（内部系统、之前看过的页面）
  browser-agent-client attach --discover   列出可附着的本机浏览器（含远程调试开关状态）
  browser-agent-client attach --probe <文件夹>  探测清单外浏览器（应用数据根目录下的文件夹名）
  browser-agent-client attach <数据目录>   保存附着偏好并以 attach 模式启动服务
  browser-agent-client attach --forget     清除附着偏好
  browser-agent-client shutdown

退出码（agent 可据此分支，不必解析输出文本）：
  0  成功
  1  硬失败（服务未起 / 命令批失败 / 参数错误）
  2  需要用户动作——服务已在但浏览器未连上（attach 等待授权弹窗、目标浏览器
     未开/未开调试开关）；处理完用户侧重试即可

Python API：
  from browser_agent.client import BrowserAgentClient
  client = BrowserAgentClient(port=7788, base_url="http://localhost:3000")
  client.ensure_service_running()
  report = client.run(commands)
  client.shutdown()
"""
import sys
import json
import os
import time
import uuid
import subprocess
from typing import Optional, Union

from . import SERVICE_NAME as _SERVICE_NAME
from .config import ATTACH, MANAGED, ConfigError, resolve_config
from .utils import SERVER_DRAIN_SEC, is_pid_alive, check_system_resources, use_utf8_stdio

use_utf8_stdio()

_PKG_DIR = os.path.dirname(os.path.abspath(__file__))


def _attach_pending(status: Optional[dict]) -> bool:
    """「attach 且浏览器未连上」谓词——/status 字段知识的单点（三个调用方共用）。"""
    return bool(status and status.get("browser_mode") == "attach"
                and not status.get("browser_active"))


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


def _env_seconds(name: str, default: float) -> float:
    """环境变量形式的秒数窗口（坏值回默认值——窗口坏了不该让启动直接失败）。"""
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


# attach 就绪窗口：新式开关下每条新调试连接都要用户在浏览器点「允许」
def _attach_ready_sec() -> float:
    return _env_seconds("BROWSER_AGENT_ATTACH_READY_SEC", 20.0)


# managed 就绪窗口：Chromium 冷启动一般 1–3 秒，给足余量
MANAGED_READY_SEC = 60.0

try:
    import httpx
except ImportError:
    print("[错误] 缺少 httpx，请执行: pip install httpx", file=sys.stderr)
    sys.exit(1)


def _log(msg: str):
    print(f"[客户端] {msg}", flush=True)


def _err(msg: str):
    print(f"[错误] {msg}", file=sys.stderr, flush=True)


# ─────────────────────────────────────────────────────────
# PID 工具
# ─────────────────────────────────────────────────────────
def _read_pid() -> Optional[dict]:
    from . import user_data
    try:
        with open(user_data.pid_file()) as f:
            return json.load(f)
    except Exception:
        return None


# ─────────────────────────────────────────────────────────
# Client
# ─────────────────────────────────────────────────────────
class BrowserAgentClient:
    """
    浏览器代理客户端（AI 代理与服务通信的标准入口）。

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
        s = self.get_status()
        if s is not None and s.get("service") == _SERVICE_NAME:
            _log("服务已在运行")
            # 维持「返回 True = 浏览器真可用」的契约：浏览器没连上（attach 等授权）
            # 或已被空闲回收时，在这里补一次就绪等待 / 重新拉起，不假成功
            return self._await_browser_ready(s)

        overrides = {**self.overrides, **(launch or {})}
        attach_mode = overrides.get("mode") == ATTACH
        if not attach_mode and resolve_config(overrides).mode == MANAGED:
            # 资源预检 fail-fast：低配机器余量不足时拒绝拉起 Chromium，防整机被压垮。
            # attach 模式不拉浏览器、几乎零内存开销，跳过预检
            ok, detail = check_system_resources()
            if not ok:
                _log(f"资源预检未通过：{detail}")
                return False

        _log(f"启动服务 → :{self.port} | {self.base_url or '地址由服务端配置决定'} | "
             f"{'attach' if attach_mode else ('无头' if self.headless else '有头')}")
        # 只下发显式给出的实例级配置：没给的不传，服务端按配置文件 / 偏好 / 默认值决定
        cmd = [sys.executable, "-m", "browser_agent.server", f"--port={self.port}"]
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

        subprocess.Popen(cmd, env=_server_env(), **kwargs)
        self.started_by_me = True

        for i in range(60):
            time.sleep(0.5)
            if self.is_running():
                _log(f"服务就绪 ✓ ({(i+1)*0.5:.1f}s)")
                return self._await_browser_ready()
        _err("服务启动超时（30s）")
        from . import logs
        _err(f"服务日志: {logs.log_path()}（启动/连接失败原因见此文件）")
        return False

    def _await_browser_ready(self, status: Optional[dict] = None) -> bool:
        """等浏览器真正可用——两种模式一个口径，返回 True 才算 `start` 成功。

        此前只有 attach 会等：managed 下 Chromium 起不来（没装浏览器 / 资源不足 /
        沙箱问题）时服务一应答 client 就返回成功，问题要等到下一条命令才暴露。

        - attach：新式开关下每条新调试连接都要用户在浏览器点「允许」。等待窗口
          BROWSER_AGENT_ATTACH_READY_SEC（默认 20s），超时**不杀服务**（用户点完
          允许后下一个请求即连上），由 CLI 以退出码 2 告知「需要用户动作」。
        - managed：窗口 MANAGED_READY_SEC；服务报告了启动失败原因就立即带原因返回。
        """
        s = status if status is not None else self.get_status()
        if s and s.get("browser_active"):
            _log("浏览器已就绪 ✓")
            return True
        attach = bool(s and s.get("browser_mode") == "attach")
        ready_sec = _attach_ready_sec() if attach else MANAGED_READY_SEC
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
                _log("浏览器已就绪 ✓（登录态可用）" if attach else "浏览器已就绪 ✓")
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
        if attach:
            if s and s.get("browser_error"):
                _err(f"附着日常浏览器失败：{s['browser_error']}")
            else:
                _err(f"浏览器在 {ready_sec:.0f}s 内未连上（等待授权 / 目标浏览器不可用）。"
                     "服务保持运行：完成授权或打开目标浏览器后，下一个请求会自动重试")
            from . import logs
            _err(f"排障: browser-agent-client attach --discover 查看状态；"
                 f"服务日志 {logs.log_path()}")
        else:
            _err(f"浏览器在 {ready_sec:.0f}s 内未就绪；服务保持运行，稍后重试或查看服务日志")
        return False

    def ensure_service_running(self) -> bool:
        """检测 → 验证服务身份 → 按需自动启动（AI 代理发命令前的标准调用）。"""
        status = self.get_status()
        if status is not None:
            if status.get("service") == _SERVICE_NAME:
                _log(f"服务已就绪（会话: {status.get('session_id','-')}）")
                return True
            _err(f"端口 {self.port} 已被其他服务占用（service={status.get('service')}）")
            return False

        pid_info = _read_pid()
        if pid_info and pid_info.get("port") == self.port:
            if is_pid_alive(pid_info["pid"]):
                # 测试模式下不再试图自杀重启
                pass

        if not self.auto_start:
            return True # 在不自启动的调试模式下，始终放行进行 HTTP 尝试

        return self.start_service()

    # ── 执行 ──────────────────────────────────────────────

    def run(self, commands: Union[list, dict, str], compact: bool = False, report: bool = True,
            context: Optional[str] = None) -> dict:
        """
        发送命令批次，返回富报告。命令路由到 self.session_id 对应的会话。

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

        summary = result.get("summary")
        if summary:
            _log(summary)
        if not result.get("ok") and result.get("error"):
            # 会话级失败（浏览器启动失败 / 排队超时 / 执行崩溃…）没有 summary：
            # 原因必须打出来，不能只留一个非零退出码让 agent 无从下手
            _err(result["error"])
        if result.get("report_file"):
            _log(f"报告: {result['report_file']}")
        for p in result.get("screenshots", []):
            _log(f"截图: {p}")
        for s in result.get("steps", []):
            if not s.get("ok"):
                _err(f"  步骤 {s['step']} [{s['action']}] 失败: {s.get('error','')}")
        return result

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

        summary = result.get("summary")
        if summary:
            _log(summary)
        if not result.get("ok") and result.get("error"):
            # 会话级失败（浏览器启动失败 / 排队超时 / 执行崩溃…）没有 summary：
            # 原因必须打出来，不能只留一个非零退出码让 agent 无从下手
            _err(result["error"])
        if result.get("report_file"):
            _log(f"报告: {result['report_file']}")
        return result

    def session_start(self, url: str = "", context: Optional[str] = None) -> dict:
        """启动/获取本客户端会话。

        :param context: "isolated"（默认）或 "user"（共享 default context；
                        attach 模式=用户真实 profile，登录态免费）
        """
        if not self.ensure_service_running():
            return {"ok": False, "error": "服务未运行"}
        payload = {"session_id": self.session_id, "owner": self.owner}
        # 同 start_service：只下发显式给出的实例级配置（服务端按「键在场才采用」处理）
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
        from . import browser_attach
        return browser_attach.discover_payload()

    def attach_probe(self, folder: str) -> dict:
        """在应用数据根目录内受控探测 Chromium 数据目录（清单外浏览器）。"""
        from . import browser_attach
        return browser_attach.probe_app_data_folder(folder)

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
        """
        status = self.get_status()
        if status is None:
            _log("服务未运行")
            return True
        _log("关闭服务...")
        try:
            r = self._http.post(f"{self._base}/shutdown",
                                json={"instance_id": status.get("instance_id", "")},
                                timeout=15)
            return r.json().get("ok", False)
        except Exception:
            return False

    def restart_service(self, launch: Optional[dict] = None) -> bool:
        """关闭并重启整个服务（用于切换附着目标 / headless 等实例级配置）。

        :param launch: 透传给 start_service 的显式配置。
        """
        if not self.is_running():
            return self.start_service(launch)
        _log("重启服务...")
        self.shutdown()
        # 等旧实例真正退出再启动：排水期间 /status 仍应答（维护态设计），
        # 固定 sleep 会把排水中的旧服务误判为「已在运行」→ 假成功、后继无人
        deadline = time.time() + SERVER_DRAIN_SEC + 15  # 服务排水上限 + 浏览器关闭余量
        while time.time() < deadline:
            if self.get_status() is None:
                break
            time.sleep(0.3)
        return self.start_service(launch)

    def run_single(self, action: str, **kwargs) -> dict:
        """执行单条命令的快捷方法。"""
        cmd = {"action": action, **kwargs}
        return self.run(cmd)

    # ── 内部工具 ──────────────────────────────────────────

    def _parse_commands(self, commands) -> list:
        if isinstance(commands, dict):
            return [commands]
        if isinstance(commands, list):
            return commands
        if isinstance(commands, str):
            path = commands.strip()
            if os.path.isfile(path):
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            else:
                data = json.loads(path)
            return [data] if isinstance(data, dict) else data
        raise ValueError(f"无法解析命令类型: {type(commands)}")


# ─────────────────────────────────────────────────────────
# CLI
# ─────────────────────────────────────────────────────────
# 取值型旗标：支持 "--flag 值" 与 "--flag=值" 两种写法（文档示例用空格式）
_VALUE_FLAGS = {"--port", "--url", "--slow-mo", "--only", "--browser",
                "--limit", "--since", "--sort", "--probe"}


def _parse_args(args):
    sub = args[0] if args else "status"
    # url / slow_mo 缺省 None：不传就不覆盖服务端配置（browser.base_url / browser.slow_mo）；
    # --headless 保持「无头即无延迟」的既有语义，显式下发 slow_mo=0
    # port / url / slow_mo 缺省 None：不传就按配置文件解析（server.port / browser.base_url / slow_mo）
    pos, opts = [], {"port": None, "url": None, "headless": False, "slow_mo": None}
    i = 1
    while i < len(args):
        a = args[i]
        if a == "--headless":
            opts["headless"] = True; opts["slow_mo"] = 0
        elif a.startswith("--"):
            name, sep, val = a.partition("=")
            if not sep and name in _VALUE_FLAGS and i + 1 < len(args):
                val = args[i + 1]  # 空格式取值
                i += 1
            if sep or val:
                if name == "--port":
                    opts["port"] = int(val)
                elif name == "--slow-mo":
                    opts["slow_mo"] = int(val)
                elif name in ("--url", "--only", "--browser", "--since",
                              "--sort", "--probe", "--limit"):
                    # limit 保持字符串：int 校验统一交给 from_params（坏值干净报错）
                    opts[name.lstrip("-").replace("-", "_")] = val
        elif a.startswith("http://") or a.startswith("https://"):
            opts["url"] = a
        elif not a.startswith("-"):
            pos.append(a)
        i += 1
    return sub, pos, opts


def _print_find_url(result: dict, sort: str = "recent") -> None:
    """格式化输出本地检索结果（书签/历史分节，| 分隔字段）。"""
    if not result.get("ok"):
        _err(result.get("error", "检索失败"))
        if result.get("remedy"):
            _log(f"处理步骤: {result['remedy']}")
        return
    bookmarks = result.get("bookmarks", [])
    history = result.get("history", [])
    if bookmarks:
        print(f"[书签] {len(bookmarks)} 条")
        for b in bookmarks:
            segs = [b.get("name") or "(无标题)", b.get("url", "")]
            if b.get("folder"):
                segs.append(b["folder"])
            print("  " + " | ".join(segs))
    if bookmarks and history:
        print()
    if history:
        print(f"[历史] {len(history)} 条（{'按访问次数' if sort == 'visits' else '按最近访问'}）")
        for h in history:
            segs = [h.get("title") or "(无标题)", h.get("url", ""),
                    h.get("visited_at_iso", "")]
            if h.get("visit_count", 0) > 1:
                segs.append(f"visits={h['visit_count']}")
            print("  " + " | ".join(segs))
    if not bookmarks and not history:
        print("（无匹配结果）")


def _needs_user_action(client: "BrowserAgentClient") -> bool:
    """服务已在但浏览器未连上（attach 等授权/目标浏览器不可用）→ 退出码 2。"""
    s = client.get_status()
    return bool(s and s.get("service") == _SERVICE_NAME and _attach_pending(s))


def main():
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        sys.exit(0)

    sub, pos, opts = _parse_args(args)

    # 要与服务打交道的子命令：配置有问题在这里就报错（退出码 2 + 指明哪一项），
    # 不带着错误配置去启动任何东西。纯本地操作（find-url、attach 的发现 / 探测 / 清除
    # 偏好）不依赖服务配置，不受影响
    local_only = sub == "find-url" or (
        sub == "attach" and any(a in args[1:] for a in ("--discover", "--probe", "--forget")))
    if not local_only:
        try:
            resolve_config({"port": opts["port"], "base_url": opts["url"], "slow_mo": opts["slow_mo"]})
        except ConfigError as e:
            _err(f"配置有误：{e}")
            sys.exit(2)

    with BrowserAgentClient(
        port=opts["port"], base_url=opts["url"],
        headless=opts["headless"], slow_mo=opts["slow_mo"],
    ) as client:
        if sub == "status":
            s = client.get_status()
            if s:
                print(json.dumps(s, ensure_ascii=False, indent=2))
            else:
                print(f"服务未运行（端口 {opts['port']}）")
                sys.exit(1)

        elif sub == "start":
            if client.start_service():
                sys.exit(0)
            sys.exit(2 if _needs_user_action(client) else 1)

        elif sub == "run":
            if not pos:
                _err("用法: browser-agent-client run <json文件或JSON字符串>")
                sys.exit(1)
            result = client.run(pos[0])
            sys.exit(0 if result.get("ok") else 1)

        elif sub == "check":
            result = client.check(pos[0] if pos else "full")
            sys.exit(0 if result.get("ok") else 1)

        elif sub == "shutdown":
            sys.exit(0 if client.shutdown() else 1)

        elif sub == "reset":
            result = client.reset_session()
            sys.exit(0 if result.get("ok") else 1)

        elif sub == "stop-session":
            result = client.stop_session()
            sys.exit(0 if result.get("ok") else 1)

        elif sub == "sites":
            if pos:
                result = client.read_site(pos[0])
                if result.get("matched"):
                    print(f"# {result['domain']}（更新于 {result.get('updated','-')}，匹配方式 {result.get('match_type')}）")
                    print(result.get("content", "（无内容）"))
                else:
                    print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                result = client.sites()
                print(json.dumps(result, ensure_ascii=False, indent=2))
            sys.exit(0 if result.get("ok") else 1)

        elif sub == "find-url":
            result = client.find_url(
                pos, only=opts.get("only"), browser=opts.get("browser"),
                limit=opts.get("limit", 20), since=opts.get("since"),
                sort=opts.get("sort", "recent"))
            _print_find_url(result, sort=opts.get("sort", "recent"))
            sys.exit(0 if result.get("ok") else 1)

        elif sub == "attach":
            # --discover 列出本机浏览器；--probe 探测清单外浏览器（空格/等值两种
            # 写法都经 _parse_args 归一为 opts["probe"]）；--forget 清除偏好；
            # 带参数 = 保存偏好并启动
            discover = "--discover" in args[1:]
            forget = "--forget" in args[1:]
            probe = opts.get("probe")  # 空格/等值两种写法已由 _parse_args 归一
            if discover:
                res = client.attach_discover()
                print(json.dumps(res, ensure_ascii=False, indent=2))
                sys.exit(0)
            if probe is not None or "--probe" in args[1:]:
                folder = probe or (pos[0] if pos else "")
                if not folder:
                    _err("用法: browser-agent-client attach --probe <应用数据根目录下的文件夹>")
                    sys.exit(1)
                res = client.attach_probe(folder)
                print(json.dumps(res, ensure_ascii=False, indent=2))
                sys.exit(0 if res.get("ok") else 1)
            if forget:
                from . import browser_attach
                browser_attach.save_preference(attach_dir="", cdp_endpoint="")
                _log("附着偏好已清除（下次 start 回到 managed 模式）")
                sys.exit(0)
            target = pos[0] if pos else ""
            if client.attach(target):
                sys.exit(0)
            sys.exit(2 if _needs_user_action(client) else 1)

        else:
            _err(f"未知子命令: {sub}")
            print("可用: status | start | run | check | reset | stop-session | sites | "
                  "find-url | attach | shutdown")
            sys.exit(1)


if __name__ == "__main__":
    main()
