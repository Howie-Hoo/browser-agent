#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""浏览器生命周期（BrowserProxy 的 mixin）— 两种模式的连接 / 启动 / 关闭，页注册的咽喉，
attach 调试端口防护，按页隔离的健康监听。

- managed：自拉隔离 Chromium（沙箱起不来时降级并如实记录）；start() 只备好浏览器与
  default context，不建页
- attach：经 CDP 附着用户日常浏览器（硬错不降级，契约见 browser_attach）；有现成的
  context 就是用户的 profile，共享、只加页不关它

由 BrowserProxy 通过继承组合使用，不独立实例化：运行态（_browser / _contexts / _pages…）
由 BrowserProxy.__init__ 提供。
"""
from __future__ import annotations

import asyncio
import os
from typing import Optional

from . import user_data
from .utils import BROWSER_STOP_SEC, log


# Chromium 沙箱初始化失败的报错特征（Playwright 透传的浏览器 stderr 摘要）
_SANDBOX_MARKERS = (
    "running as root without --no-sandbox",
    "no usable sandbox",
    "failed to move to new namespace",
)
_PERMISSION_MARKERS = ("operation not permitted", "permission denied", "operation not allowed")


def is_sandbox_failure(error: BaseException) -> bool:
    """启动异常是否是「Chromium 沙箱起不来」。纯函数，任意平台可测。

    只有明确的沙箱特征才降级：其余启动失败（没装浏览器 / 端口占用 / 参数错）
    必须原样抛出，降级只会把真正的原因藏起来。
    """
    text = str(error).lower()
    if any(m in text for m in _SANDBOX_MARKERS):
        return True
    return "sandbox" in text and any(m in text for m in _PERMISSION_MARKERS)


def _running_as_root() -> bool:
    geteuid = getattr(os, "geteuid", None)   # Windows 没有这个接口
    return bool(geteuid and geteuid() == 0)


def _first_line(error: BaseException) -> str:
    return " ".join(str(error).split())[:300]


class BrowserProxyLifecycle:
    """连接 / 启动 / 关闭浏览器，以及把页纳入服务管理的注册咽喉。"""


    async def _apply_stealth(self, page) -> None:
        """按配置注入 stealth（attach 模式自动跳过）。"""
        if not self.stealth_enabled:
            return
        from playwright_stealth import Stealth
        await Stealth().apply_stealth_async(page)

    def _debug_port_patterns(self) -> list:
        """端口防护的拦截模式（无端口 → 空表）。只拦 http 探测；WebSocket
        握手不经 page.route，不在拦截范围（文档已注明）。"""
        port = self._attached_port
        return [f"http://127.0.0.1:{port}/**", f"http://localhost:{port}/**"] if port else []

    async def _guard_debug_port(self, target) -> None:
        """attach 端口防护：拦截页面脚本对本机 CDP 调试端口的探测（反风控）。

        页面可用 fetch 127.0.0.1:{调试端口} 探测浏览器是否开着自动化接口，
        这是常见的自动化检测面。只拦本连接的端口，不影响其他本地服务；
        挂载失败不阻断建页（防护尽力而为）。managed 模式无端口暴露，不调用。
        target 为 Page 或自建 Context——context 级挂载可覆盖弹窗与其后续页。
        """
        if not self._attached_port:
            return

        async def _abort(route) -> None:
            try:
                await route.abort()
            except Exception:
                pass

        for pattern in self._debug_port_patterns():
            try:
                await target.route(pattern, _abort)
            except Exception as e:
                log(f"⚠️ 调试端口防护未挂载（{pattern}）: {e}")

    async def _unguard_debug_port(self, page) -> None:
        """撤销页面上的端口防护路由（收养结束时调用——最小侵入不留残余拦截）。

        unroute(模式) 移除该模式全部 handler；页面从未挂过时静默。
        """
        if not self._attached_port:
            return
        for pattern in self._debug_port_patterns():
            try:
                await page.unroute(pattern)
            except Exception:
                pass

    async def _register_page(self, context, key: str, label: str = ""):
        """在指定 context 建页并注册：stealth / 超时 / 崩溃与下载监听统一在此。

        新页成为当前任务上下文的操作目标（contextvar），并初始化其按页隔离的运行态。
        """
        page = await context.new_page()
        await self._apply_stealth(page)
        page.set_default_timeout(self.default_timeout)
        page.on("crash", lambda p: log(f"⚠️ 页面 '{label or key}' 崩溃！状态已失效"))
        page.on("download", self._on_download)
        await self._register_existing_page(key, page, health_listeners=True)
        return page

    async def _register_existing_page(self, key: str, page,
                                      health_listeners: bool = False) -> None:
        """把已存在的页纳入服务管理——建页与 adopt_tab 收养的**唯一注册咽喉**：
        注册、切换操作目标（顺带刷新活动时间）、健康监听、网络记录、端口防护。

        端口防护挂页级，但所在 context 已整体挂过（自建 context）则跳过——
        同一套模式重复注册只是死代码加一次 CDP 往返。
        """
        self._pages[key] = page
        if health_listeners:
            self._setup_health_listeners(page, key)
        self._watch_network(page, key)
        self._set_current_tab(key)  # 切页即刷新 _tab_last_used（无需再显式 touch）
        if self._attached_port and \
                getattr(page, "context", None) not in self._guarded_contexts:
            await self._guard_debug_port(page)

    def _base_context_args(self) -> dict:
        """所有新建 context 共用的基础选项（viewport、HTTPS 忽略、录屏）。"""
        args: dict = {"viewport": self.viewport}
        if getattr(self, "ignore_https_errors", False):
            args["ignore_https_errors"] = True
        if self.record_video_dir:
            args["record_video_dir"] = self.record_video_dir
        return args

    def _har_context_args(self) -> dict:
        """服务自己建 default context 时的 HAR 录制参数。

        HAR 文件只由 default context 用 Playwright 原生录制（这个 context 关闭时落盘）：
        多个 context 写同一个文件会互相覆盖，别的 context 里的接口调用走实时记录
        （proxy_network）。
        """
        if not self.record_har_path:
            return {}
        os.makedirs(os.path.dirname(os.path.abspath(self.record_har_path)) or ".", exist_ok=True)
        return {"record_har_path": self.record_har_path}

    async def start(self) -> None:
        from playwright.async_api import async_playwright
        self._closing = False          # 新的一次连接：断连告警重新生效
        self._playwright = await async_playwright().start()
        if self.mode == "attach":
            await self._start_attached()
        else:
            await self._start_managed()

        # 这里不建页：连接 / 启动只把浏览器与 default context 备好，标签页等第一条
        # 用到页面的命令再在会话自己的 context 里开（AppState.ensure_page）
        self._watch_disconnect()
        if self.mode == "attach":
            # 连接与 default context 都就绪才落 pin：半启动失败不留幽灵 pin，
            # 否则会把用户重试时换到正确浏览器的第一次连接也挡掉
            from .browser_attach import attach_identity, set_pinned_dir
            set_pinned_dir(attach_identity(self._attach_info))
            log(f"已附着用户浏览器 [{'无头' if self.headless else '有头'}] "
                f"{self._attach_info.get('browser_dir') or self._attach_info.get('endpoint')}")
        else:
            log(f"浏览器已启动 [{'无头' if self.headless else '有头'}] "
                f"{self.viewport['width']}x{self.viewport['height']}")

    def _watch_disconnect(self) -> None:
        """意外断连才告警（用户关了浏览器、浏览器崩溃）；stop() 主动关闭时
        disconnected 是预期内的，结果由 stop() 记，这里不出声。"""
        self._browser.on("disconnected", lambda _browser: None if self._closing
                         else log("⚠️ 浏览器连接断开！"))

    def _managed_launch_args(self) -> dict:
        """Chromium 启动参数。沙箱默认开启：本服务就是用来访问任意网站的，
        关掉沙箱等于把用户权限直接交给一个被攻破的渲染进程。"""
        args = ["--disable-dev-shm-usage"]
        if self.no_sandbox:
            self._sandbox = {"state": "off", "reason": "配置了 no_sandbox"}
            args.append("--no-sandbox")
        elif _running_as_root():
            # root 下 Chromium 拒绝带沙箱启动；root 容器里没有别的选择
            self._sandbox = {"state": "off", "reason": "以 root 运行，Chromium 不支持带沙箱"}
            args.append("--no-sandbox")
        launch_args = {"headless": self.headless, "slow_mo": self.slow_mo, "args": args}
        if self.proxy_server:
            proxy = {"server": self.proxy_server}
            if self.proxy_username or self.proxy_password:
                proxy["username"] = self.proxy_username
                proxy["password"] = self.proxy_password
            launch_args["proxy"] = proxy
        return launch_args

    def sandbox_info(self) -> dict:
        """沙箱状态（attach 模式是用户自己的浏览器，不适用 → None）。"""
        return dict(self._sandbox) if self.mode != "attach" else None

    async def _start_managed(self) -> None:
        launch_args = self._managed_launch_args()
        try:
            self._browser = await self._playwright.chromium.launch(**launch_args)
        except Exception as e:
            if not is_sandbox_failure(e):
                raise
            # 环境不支持 Chromium 沙箱（容器的 seccomp / AppArmor 策略、内核未放开
            # user namespaces…）：降级为无沙箱继续启动并如实记录——启动失败会让
            # 服务整体不可用，静默降级则让人以为有沙箱
            reason = _first_line(e)
            self._sandbox = {"state": "degraded", "reason": reason}
            log(f"⚠️ Chromium 沙箱无法启动，已降级为无沙箱运行（安全性下降）: {reason}")
            launch_args["args"] = sorted(set(launch_args["args"]) | {"--no-sandbox"})
            self._browser = await self._playwright.chromium.launch(**launch_args)

        if self.record_video_dir:
            os.makedirs(self.record_video_dir, exist_ok=True)
        context_args = {**self._base_context_args(), **self._har_context_args()}

        state_path = user_data.state_file()
        if os.path.isfile(state_path) and not self.no_storage:
            context_args["storage_state"] = state_path
            log(f"自动复用持久化会话凭证: {state_path}")
        elif self.no_storage:
            log("沙箱模式已开启: 本次会话不加载任何持久化状态")

        self._contexts["default"] = await self._browser.new_context(**context_args)

    async def _start_attached(self) -> None:
        """CDP 附着用户日常浏览器（硬错不降级，契约见 browser_attach 模块头）。"""
        from .browser_attach import (resolve_endpoint, format_attach_error,
                                     attach_identity, pin_mismatch_error,
                                     endpoint_port)
        # 解析含同步文件 IO + TCP 探测（失败路径还会全盘重扫发现根，最坏秒级）：
        # 下线程执行，不阻塞事件循环上其他会话的批与 /status 轮询
        info = await asyncio.to_thread(resolve_endpoint,
                                       self.attach_dir, self.cdp_endpoint)
        if not info.get("ok"):
            raise RuntimeError(format_attach_error(info))
        # 进程级身份 pin：本进程已附着过别的浏览器/端点 → 硬错（不静默换目标）。
        # 身份令牌含端点直连（目录与端点两种身份不互通）
        identity = attach_identity(info)
        pin_err = pin_mismatch_error(identity)
        if pin_err:
            raise RuntimeError(pin_err)
        # 连接超时给足用户在浏览器里点「允许」的时间（Chrome 新式开关每条新连接
        # 都要授权一次；Playwright 默认 30s 太短，用户来不及点「允许」）。
        # BROWSER_AGENT_CONNECT_TIMEOUT_MS 可调。
        try:
            connect_timeout_ms = int(os.getenv("BROWSER_AGENT_CONNECT_TIMEOUT_MS", "120000"))
        except ValueError:
            connect_timeout_ms = 120000
        self._browser = await self._playwright.chromium.connect_over_cdp(
            info["endpoint"], timeout=connect_timeout_ms)
        contexts = self._browser.contexts
        # 有既有 context = 用户真实 profile（登录态即来自它）→ 共享，只加页不关它
        self._shared_default_context = bool(contexts)
        if contexts:
            self._contexts["default"] = contexts[0]     # 用户自己的 context：没法再给它加原生 HAR 录制
        else:
            self._contexts["default"] = await self._browser.new_context(**self._har_context_args())
        self._attached_port = endpoint_port(info["endpoint"])
        self._attach_info = {
            "endpoint": info["endpoint"],
            "browser_dir": info.get("browser_dir"),
            "browser_version": self._browser.version,
            "source": info.get("source"),
            "debug_port": self._attached_port,
        }

    async def stop(self) -> bool:
        """关闭浏览器与 driver。返回 True = 干净关闭；False = 超时放弃（不抛异常）。

        driver 挂死时 Playwright 的 close 永不返回——不限时的话，POST /shutdown
        被受理后服务会卡在关浏览器这一步，永久停在维护态、拒绝一切请求。所以限时
        等待；放弃之后残留的进程由服务端按记录在案的进程树回收（records 模块）。
        """
        self._closing = True           # 主动关闭：disconnected 事件不告警（结果由下面记）
        try:
            await asyncio.wait_for(self._close_all(), timeout=BROWSER_STOP_SEC)
            # 关没关只有这里知道：日志记在这一层、只记一次（调用方不重复记）。
            # attach 只断开连接、用户浏览器原样保留——按模式说，不看连接时有没有现成的 context
            log("已断开浏览器连接（用户浏览器保持运行）" if self.mode == "attach" else "浏览器已关闭")
            return True
        except asyncio.TimeoutError:
            log(f"⚠️ 浏览器在 {BROWSER_STOP_SEC}s 内未关闭（driver 无响应），放弃等待")
        except Exception as e:
            log(f"⚠️ 关闭浏览器时出错（残留进程由进程树回收兜底）: {e}")
        return False

    async def _close_all(self) -> None:
        if self._browser:
            if self._shared_default_context:
                # attach：只关自建标签页（adopt_tab 收养的用户页除外），
                # close() 对连接型浏览器仅断开连接——用户浏览器与其余标签页原样保留
                for key, page in list(self._pages.items()):
                    if key in self._adopted_tabs:
                        continue
                    try:
                        await page.close()
                    except Exception:
                        pass
                self._pages.clear()
                self._adopted_tabs.clear()
                self._adopted_users.clear()
            else:
                # default context 是服务自己建的：显式关掉它。Playwright 只在 context.close()
                # 时才把 HAR 落盘；连接型浏览器（attach）断开时也不会替我们关自建的 context
                context = self._contexts.get("default")
                if context is not None:
                    try:
                        await context.close()
                    except Exception:
                        pass
            await self._browser.close()
        if self._playwright:
            await self._playwright.stop()

    @property
    def current_url(self) -> str:
        return self._page.url if self._page else ""

    def is_browser_open(self) -> bool:
        return self._browser is not None and self._browser.is_connected()

    def _setup_health_listeners(self, page, tab_key: Optional[str] = None) -> None:
        """为页面绑定运行时健康监控事件（缓冲按标签页键隔离，并发批不串扰）。"""
        key = tab_key or self._tab()

        def on_console(msg):
            if msg.type in ("error", "warning"):
                buf = self._console_errors.setdefault(key, [])
                buf.append({
                    "type": msg.type, "text": msg.text[:300],
                    "url": (msg.location or {}).get("url", "")
                })
                if len(buf) > 50:
                    buf.pop(0)

        def on_request_failed(req):
            buf = self._failed_requests.setdefault(key, [])
            buf.append({
                "url": req.url[:200],
                "reason": req.failure or "unknown"
            })
            if len(buf) > 50:
                buf.pop(0)

        page.on("console", on_console)
        page.on("requestfailed", on_request_failed)
