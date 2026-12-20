#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
BrowserProxy — Playwright 浏览器操作核心类，由服务端持久托管，client 经 HTTP 调用。

本文件是内核：构造参数、标签页路由（并发模型：操作目标页由任务级 router 决定）与基础的
页面命令（导航 / 等待 / DOM 读取 / 求值）。其余按关注点拆成 mixin，经多继承组合：
- proxy_lifecycle：两种模式的连接 / 启动 / 关闭，页注册的咽喉，调试端口防护
- proxy_dispatch：命令分发 _dispatch（一切执行路径的咽喉点）
- proxy_dom / proxy_wait / proxy_extract / proxy_act / proxy_capture / proxy_input：命令族
- proxy_tabs / proxy_auth / proxy_network：标签页与收养、登录态、网络记录
- site_patterns / local_search：站点经验、本地检索
"""
from __future__ import annotations

import asyncio
import contextvars
import sys
import time
from typing import Optional

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

from .proxy_dom import BrowserProxyDOM
from .proxy_wait import BrowserProxyWait
from .proxy_extract import BrowserProxyExtract
from .proxy_act import BrowserProxyAct
from .proxy_capture import BrowserProxyCapture
from .proxy_input import BrowserProxyInput
from .proxy_tabs import BrowserProxyTabs
from .proxy_auth import BrowserProxyAuth
from .proxy_network import BrowserProxyNetwork
from .proxy_lifecycle import BrowserProxyLifecycle
from .proxy_dispatch import BrowserProxyDispatch
from .timeouts import playwright_timeout_kw
from .site_patterns import BrowserProxySites
from .local_search import BrowserProxyLocalSearch
from .utils import log, emit


class BrowserProxy(BrowserProxyDOM, BrowserProxyWait, BrowserProxyExtract, BrowserProxyAct,
                   BrowserProxyCapture, BrowserProxyTabs, BrowserProxyAuth,
                   BrowserProxySites, BrowserProxyLocalSearch, BrowserProxyInput,
                   BrowserProxyNetwork, BrowserProxyLifecycle, BrowserProxyDispatch):
    """Playwright 浏览器操作封装，由服务端持久托管。

    两种模式：
    - managed（默认）：自拉隔离 Chromium，配合 profile 注入登录态
    - attach：经 CDP 附着用户日常浏览器（登录态免费，最小侵入契约见 browser_attach.py）
    """

    # 主动关闭期间 browser 的 disconnected 事件是预期内的：不告警（结果由 stop() 记）
    _closing = False

    def __init__(
        self,
        base_url: str = "http://localhost:3000",
        headless: bool = False,
        viewport_w: int = 1440,
        viewport_h: int = 900,
        timeout: int = 30000,
        slow_mo: int = 0,
        proxy_server: Optional[str] = None,
        proxy_username: str = "",
        proxy_password: str = "",
        record_video_dir: Optional[str] = None,
        record_har_path: Optional[str] = None,
        no_storage: bool = False,
        ignore_https_errors: bool = False,
        no_sandbox: bool = False,
        mode: str = "managed",
        attach_dir: str = "",
        cdp_endpoint: str = "",
        stealth_enabled: bool = True,
        storage_guard=None,
        context_resolver=None,
    ):
        self.base_url = base_url.rstrip("/")
        self.headless = headless
        self.viewport = {"width": viewport_w, "height": viewport_h}
        self.default_timeout = timeout
        self.slow_mo = slow_mo
        self.proxy_server = proxy_server
        self.proxy_username = proxy_username
        self.proxy_password = proxy_password
        self.no_sandbox = no_sandbox
        # 沙箱状态（仅 managed 模式有意义）：on / off（用户或 root 显式关闭）/ degraded（环境不支持，降级）
        self._sandbox = {"state": "on", "reason": ""}
        self.record_video_dir = record_video_dir
        self.record_har_path = record_har_path
        self.no_storage = no_storage
        self.ignore_https_errors = ignore_https_errors
        self.mode = mode
        self.attach_dir = attach_dir
        self.cdp_endpoint = cdp_endpoint
        # attach 模式禁用 stealth：真实用户浏览器即指纹，注入反而画蛇添足
        self.stealth_enabled = stealth_enabled and mode != "attach"
        self._init_runtime_state(storage_guard, context_resolver)

    def _init_runtime_state(self, storage_guard=None, context_resolver=None) -> None:
        """浏览器句柄、标签页路由与按页隔离的运行态（并发批不串扰）。

        storage_guard / context_resolver 由运行态在构造时注入（见各自的注释）。
        """
        self._playwright = None
        self._browser = None
        self._contexts = {}
        self._pages = {}
        # 当前标签页的权威来源是任务级 ContextVar，值是**可变 router 字典**
        # （{"tab": 键, "sid": 会话}）：asyncio.wait_for 在 Python < 3.12 会把协程
        # 包进子任务（复制上下文，ContextVar.set 不回传父任务），而子任务复制的是
        # router 的**引用**——批内命令（switch_tab 等，运行在 wait_for 之下）对
        # router 的写入对所有版本都对外层批任务可见。每个批任务入口 set 自己的
        # router，多会话批真并行互不串页；_active_tab 仅作无 router 时的回退默认。
        self._current_tab: contextvars.ContextVar = contextvars.ContextVar("ba_current_tab")
        self._active_tab = "default"
        # storage 清除类操作的服务器侧守卫（构造注入：按 sid 判共享上下文）
        self._storage_guard = storage_guard
        # 批内没有活跃页时（会话还没建过页）新页该落在哪个 context：运行态注入，
        # 按会话归属给出（isolated 会话用自己独占的 context，见 AppState.session_context）
        self._context_resolver = context_resolver
        # adopt_tab 收养的用户标签页键集合：这些页属于用户，
        # 服务/会话关闭时只取消注册、绝不关闭它们
        self._adopted_tabs: set = set()
        # 收养页键 → 这一批里在用它的会话（{sid, …}）：收养只管当前这一批，批结束由
        # 运行态把本会话减掉，没人用了就取消注册（AppState.release_adopted_tabs）
        self._adopted_users: dict = {}
        # ── 以下运行态全部按标签页键隔离（并发批不串扰）──
        self._downloads = {}
        self._frames: dict = {}                      # tab_key -> 当前 iframe Frame
        self._routes: dict = {}                      # tab_key -> [url_pattern]
        self._console_errors: dict = {}              # tab_key -> 环形缓冲
        self._failed_requests: dict = {}             # tab_key -> 环形缓冲
        self._element_caches: dict = {}              # tab_key -> {url, time, data}
        self._active_profiles: dict = {}             # tab_key -> profile 名
        self._network: dict = {}                     # tab_key -> 记到的接口调用（配置了 record_har_path 才有）
        self._network_listeners: dict = {}           # tab_key -> (页, 挂在它上面的 response 监听器)
        # default context 是否与他人共享（attach 模式的用户 profile context）：
        # 共享则绝不 close 该 context、不抢焦点、不清 storage
        self._shared_default_context = False
        self._attach_info: dict = {}
        # attach：本连接的 CDP 调试端口（页面级端口防护用；managed 模式为 None）
        self._attached_port: Optional[int] = None
        # 已挂 context 级端口防护的自建 context（页级挂载据此跳过，防重复注册）
        self._guarded_contexts: set = set()
        # 标签页空闲回收用的活动时间（monotonic）：批入口/切页两个路由写入点刷新
        self._tab_last_used: dict = {}

    # ── 标签页上下文（并发模型核心）──────────────────────
    # 键约定唯一属主："sid::name"。server 与 proxy 都只经这一对函数拼/拆。

    @staticmethod
    def tab_key(sid: str, name: str) -> str:
        return f"{sid}::{name}"

    @staticmethod
    def tab_owner(key: str) -> Optional[str]:
        return key.split("::", 1)[0] if "::" in key else None

    def _tab(self) -> Optional[str]:
        """当前任务上下文的标签页键（router 优先，回退全局默认）。

        router 在而 tab 为空 = 这个批所属的会话还没有页面：返回 None，不回落到别的
        会话的页上——批内随后建的页才知道该落在会话自己的 context 里。
        """
        router = self._current_tab.get(None)
        if router is not None:
            return router.get("tab")
        return self._active_tab

    def _begin_batch(self, sid: str, tab: Optional[str]) -> None:
        """命令批入口：为本任务装上带 sid 的路由上下文（唯一合法写入点）。

        tab 为 None 表示会话还没有页面：会话归属照钉——批内的建页 / 收养命令靠它
        知道页属于谁。进程级的回退值 `_active_tab` 只在有页时才改写：批外读它的地方
        （/status 的 current_url、关浏览器前的 auto_save、心跳探测）在不开页的批跑过
        之后，看到的仍然是最近一个有页的批所在的页。
        """
        self._current_tab.set({"tab": tab, "sid": sid})
        if tab is not None:
            self._active_tab = tab
            # 标签页空闲回收的活动信号：批到达即视为该页活跃
            self._tab_last_used[tab] = time.monotonic()

    def _router_sid(self) -> Optional[str]:
        """当前批所属会话（server 在批入口写入 router；守卫钩子用）。"""
        router = self._current_tab.get(None)
        return router.get("sid") if router else None

    def _set_current_tab(self, key: Optional[str]) -> None:
        """切换当前任务上下文的操作目标页；同时更新回退默认值。

        写入 router（可变字典）：wait_for 子任务内调用也能被外层批任务看到
        （Python ≥3.10 一致）；本任务没有 router 时创建一个——此后该任务与
        其他任务完全隔离。
        """
        if key is None:
            return
        router = self._current_tab.get(None)
        if router is None:
            router = {}
            self._current_tab.set(router)
        router["tab"] = key
        self._active_tab = key
        # 切页即刷新活动时间：批中途 switch_tab 的目标页不能被当成陈旧页回收
        # （Session.active_tab 要到批结束才回写，期间全靠这里的触碰保活）
        self._tab_last_used[key] = time.monotonic()

    def _purge_tab_state(self, key: str) -> None:
        """清理某标签页键关联的全部运行态（页已关闭时调用）。"""
        self._frames.pop(key, None)
        self._routes.pop(key, None)
        self._console_errors.pop(key, None)
        self._failed_requests.pop(key, None)
        self._element_caches.pop(key, None)
        self._active_profiles.pop(key, None)
        self._tab_last_used.pop(key, None)
        self._forget_network(key)    # 撤掉页上的监听器，不只是丢掉记录

    def _cache_invalidate(self) -> None:
        """清除当前标签页的元素缓存（改变页面状态的操作后调用）。"""
        self._element_caches.pop(self._tab(), None)

    def _active_profile_name(self) -> Optional[str]:
        return self._active_profiles.get(self._tab())

    def _set_active_profile(self, name: str) -> None:
        self._active_profiles[self._tab()] = name

    @property
    def _page(self):
        key = self._tab()
        return self._frames.get(key) or self._pages.get(key)

    @property
    def _main_page(self):
        """始终返回主页面（绕过 iframe）。"""
        return self._pages.get(self._tab())

    def _in_user_context(self) -> bool:
        """当前活跃页是否位于共享的用户 default context。"""
        p = self._page
        return bool(
            self._shared_default_context
            and p is not None
            and getattr(p, "context", None) is self._contexts.get("default")
        )

    def _resolve_url(self, url: Optional[str]) -> str:
        if not url:
            return self.base_url
        if url.startswith(("http://", "https://", "data:", "file:")):
            return url
        return self.base_url + ("/" if not url.startswith("/") else "") + url

    # ── 导航 ──────────────────────────────────────────────

    async def navigate(self, url: Optional[str] = None, wait_until: str = "networkidle",
                       timeout: Optional[int] = None) -> dict:
        """timeout（毫秒）：等到 wait_until 指定的加载阶段最多等多久，原样转给 Playwright；
        不给就沿用它的缺省超时（配置项 timeout）。"""
        target = self._resolve_url(url)
        log(f"导航: {target}")
        await self._page.goto(target, wait_until=wait_until, **playwright_timeout_kw(timeout))
        title = await self._page.title()
        emit({"type": "navigate", "url": target, "title": title})
        return {"url": target, "title": title}

    # ── 等待 ──────────────────────────────────────────────

    async def wait_for(self, selector: str, state: str = "visible", timeout: Optional[int] = None) -> dict:
        await self._page.wait_for_selector(selector, state=state, timeout=timeout or self.default_timeout)
        emit({"type": "wait_for", "selector": selector, "state": state, "ok": True})
        return {"ok": True}

    async def wait_for_text(self, text: str, timeout: Optional[int] = None) -> dict:
        await self._page.wait_for_selector(f"text={text}", timeout=timeout or self.default_timeout)
        emit({"type": "wait_for_text", "text": text, "ok": True})
        return {"ok": True}

    async def wait_ms(self, ms: int) -> dict:
        await asyncio.sleep(ms / 1000)
        emit({"type": "wait_ms", "ms": ms, "ok": True})
        return {"ok": True}

    # ── DOM 读取 ──────────────────────────────────────────

    async def get_text(self, selector: str) -> dict:
        text = await self._page.locator(selector).first.inner_text()
        emit({"type": "get_text", "selector": selector, "text": text})
        return {"text": text}

    async def get_all_text(self, selector: str) -> dict:
        texts = await self._page.locator(selector).all_inner_texts()
        emit({"type": "get_all_text", "selector": selector, "texts": texts})
        return {"texts": texts}

    async def get_attr(self, selector: str, attr: str) -> dict:
        value = await self._page.get_attribute(selector, attr)
        emit({"type": "get_attr", "selector": selector, "attr": attr, "value": value})
        return {"value": value}

    async def get_count(self, selector: str) -> dict:
        count = await self._page.locator(selector).count()
        emit({"type": "get_count", "selector": selector, "count": count})
        return {"count": count}

    async def get_html(self, selector: Optional[str] = None, outer: bool = False) -> dict:
        if selector:
            el = await self._page.wait_for_selector(selector)
            html = await el.outer_html() if outer else await el.inner_html()
        else:
            html = await self._page.content()
        emit({"type": "get_html", "selector": selector, "html": html[:8000]})
        return {"html": html}

    async def get_style(self, selector: str, prop: str) -> dict:
        value = await self._page.locator(selector).first.evaluate(
            f"el => getComputedStyle(el).getPropertyValue('{prop}')"
        )
        emit({"type": "get_style", "selector": selector, "prop": prop, "value": value})
        return {"value": value}

    async def get_bounding_box(self, selector: str) -> dict:
        box = await self._page.locator(selector).first.bounding_box()
        emit({"type": "get_bounding_box", "selector": selector, "box": box})
        return {"box": box}

    async def get_value(self, selector: str) -> dict:
        value = await self._page.locator(selector).first.input_value()
        emit({"type": "get_value", "selector": selector, "value": value})
        return {"value": value}

    async def is_visible(self, selector: str) -> dict:
        visible = await self._page.locator(selector).first.is_visible()
        emit({"type": "is_visible", "selector": selector, "visible": visible})
        return {"visible": visible}

    async def is_enabled(self, selector: str) -> dict:
        enabled = await self._page.locator(selector).first.is_enabled()
        emit({"type": "is_enabled", "selector": selector, "enabled": enabled})
        return {"enabled": enabled}

    async def is_checked(self, selector: str) -> dict:
        checked = await self._page.locator(selector).first.is_checked()
        emit({"type": "is_checked", "selector": selector, "checked": checked})
        return {"checked": checked}

    # ── JavaScript ────────────────────────────────────────

    async def eval_js(self, script: str, selector: Optional[str] = None,
                      isolated: bool = False) -> dict:
        """执行 JS 表达式（底层万能工具）。

        isolated=True：在主文档的**隔离环境**（isolated world）执行——页面脚本
        对 document.querySelectorAll / elementFromPoint 等 DOM API 的改写不影响
        结果，反自动化页面也拿不到干净 DOM 视图。代价：看不到页面自己的 JS
        全局变量（window.__APP__ 之类）；隔离求值只作用于主文档，当前若已
        switch_frame 进 iframe，请用默认模式或先 switch_to_main_frame。
        """
        if isolated:
            if selector:
                return {"ok": False,
                        "error": "isolated 求值不支持 selector（隔离环境作用于主文档全局，"
                                 "拿不到元素作用域）。元素级求值请去掉 isolated，"
                                 "或在 script 内自行 querySelector"}
            return await self._eval_js_isolated(script)
        if selector:
            value = await self._page.locator(selector).first.evaluate(script)
        else:
            value = await self._page.evaluate(script)
        return self._wrap_eval_value(value)

    async def _eval_js_isolated(self, script: str) -> dict:
        """经 CDP 在主文档隔离环境求值（每次独立建/撤会话，无共享状态）。"""
        page = self._main_page
        if page is None:
            return {"ok": False, "error": "无可用页面"}
        try:
            session = await page.context.new_cdp_session(page)
        except Exception as e:
            return {"ok": False,
                    "error": f"隔离环境需要 CDP 会话（仅 Chromium）：{str(e).splitlines()[0]}"}
        try:
            tree = await session.send("Page.getFrameTree")
            frame_id = tree["frameTree"]["frame"]["id"]
            world = await session.send("Page.createIsolatedWorld",
                                       {"frameId": frame_id,
                                        "worldName": "browser-agent-isolated"})
            ctx_id = world.get("executionContextId")
            if not ctx_id:
                return {"ok": False, "error": "隔离执行环境创建失败"}
            resp = await session.send("Runtime.evaluate", {
                "expression": script, "returnByValue": True,
                "awaitPromise": True, "contextId": ctx_id})
        except Exception as e:
            return {"ok": False, "error": f"隔离求值失败: {str(e).splitlines()[0]}"}
        finally:
            try:
                await session.detach()
            except Exception:
                pass
        if resp.get("exceptionDetails"):
            text = (resp["exceptionDetails"].get("exception", {}).get("description")
                    or resp["exceptionDetails"].get("text", "JS 执行异常"))
            return {"ok": False, "error": text.splitlines()[0]}
        # 隔离环境结果没有 Python 侧对象，只有 CDP RemoteObject 描述
        result = resp.get("result", {})
        value = result.get("value")
        value_type = result.get("type", "undefined")
        emit({"type": "eval_js", "isolated": True, "value": value, "value_type": value_type})
        return {"value": value, "raw_value": value, "value_type": value_type}

    @staticmethod
    def _wrap_eval_value(value) -> dict:
        # 类型保留
        if isinstance(value, bool):
            value_type = "boolean"
        elif isinstance(value, (int, float)):
            value_type = "number"
        elif value is None:
            value_type = "null"
        elif isinstance(value, str):
            value_type = "string"
        elif isinstance(value, (list, tuple)):
            value_type = "array"
        elif isinstance(value, dict):
            value_type = "object"
        else:
            value_type = type(value).__name__
        emit({"type": "eval_js", "value": value, "value_type": value_type})
        return {"value": value, "raw_value": value, "value_type": value_type}

    # ── 页面信息 ──────────────────────────────────────────

    async def get_title(self) -> dict:
        title = await self._page.title()
        emit({"type": "get_title", "title": title})
        return {"title": title}

    async def get_url(self) -> dict:
        url = self._page.url
        emit({"type": "get_url", "url": url})
        return {"url": url}

    async def reload(self, wait_until: str = "networkidle") -> dict:
        await self._page.reload(wait_until=wait_until)
        emit({"type": "reload", "ok": True})
        return {"ok": True}

    async def go_back(self, wait_until: str = "load") -> dict:
        """后退一页（无历史时不报错，went_back=false 如实回报）。

        导航是页级操作：当前在 iframe 上下文时也作用于主文档（Frame 没有
        go_back），且导航后原 iframe 上下文必然失效——顺带退出 frame 上下文。
        """
        page = self._main_page
        if page is None:
            return {"ok": False, "error": "无可用页面"}
        resp = await page.go_back(wait_until=wait_until)
        self._frames.pop(self._tab(), None)
        went = resp is not None
        emit({"type": "go_back", "went_back": went, "ok": True})
        if went:
            return {"ok": True, "went_back": True, "url": page.url}
        return {"ok": True, "went_back": False, "note": "没有可后退的历史"}
