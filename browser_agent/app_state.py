#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""应用运行态（AppState）— 浏览器的拉起与关闭、会话注册与关闭、空闲回收、浏览器树登记。

一个服务进程只有一份运行态（模块级 STATE）。它不认识 HTTP：路由层（routes）把请求
翻译成对它的调用，执行层（executor）通过它操作浏览器，关停流程（shutdown）经由它收尾。

几条贯穿始终的规矩：
- 配置分层：服务级配置（AppState.config）启动后不再变；请求带入的实例级配置只作用于
  它触发的那一次浏览器冷启动——browser_config 记下当前浏览器实际采用的那一套。
- 谁拉起谁清理：浏览器一拉起（含半途失败）就把进程树登记进实例记录（records）；
  关闭没关干净、服务退出时都按登记回收——登记在案才回收，绝不按名全局查杀。
- 并发模型：命令批按会话加锁（跨会话并行、同会话串行）；操作目标页由 proxy 的
  contextvar router 决定，这里只做会话与页键的登记。
"""
from __future__ import annotations

import asyncio
import os
import time
from contextlib import asynccontextmanager
from typing import Optional

from . import instance
from . import proc_tree
from . import records
from . import user_data
from .config import ATTACH, Config, displayless_reason
from .logs import service as _log   # 服务日志：stdout + 全生命周期日志文件（单点实现在 logs）
from .proxy import BrowserProxy
from .utils import BROWSER_STOP_SEC, SHUTDOWN_LOCK_WAIT_SEC


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


# 命令批排队等待上限：多任务共享服务时，后来的批等待锁的最长时间
QUEUE_TIMEOUT_SEC = _env_int("BROWSER_AGENT_QUEUE_TIMEOUT", 600)
# 空闲自动回收：所有会话超过该秒数无活动 → 自动关闭浏览器释放内存（0=禁用）
IDLE_SHUTDOWN_SEC = _env_int("BROWSER_AGENT_IDLE_SHUTDOWN_SEC", 900)
# 页级空闲回收：自建标签页超过该秒数无活动自动关闭（0=禁用；
# 收养页、各会话 active 页、在途批会话名下的页除外——会话整体归
# /session/stop 与全局空闲回收管）。批完成后事件驱动扫描（节流），心跳兜底。
TAB_IDLE_SEC = _env_int("BROWSER_AGENT_TAB_IDLE_SEC", 1800)

DEFAULT_SESSION = "default"


class Session:
    """一个会话 = page 集 + 自己的 active tab + context 归属模式。

    context_mode：
    - "isolated"：独占一个 browser context（cookie/storage 与他人互不干扰）
    - "user"：落在共享 default context（managed=启动 context；attach=用户真实
      profile——登录态免费）。关闭时只关自建标签页，绝不 close 共享 context。

    多任务共享同一浏览器实例：命令批**按会话加锁**——不同会话的批真并行
    （proxy 的 contextvar 标签上下文保证各批路由到各自的页），同一会话内
    串行（页面状态有序变更）。
    """

    def __init__(self, sid: str, owner: str = "", tab: str = "default",
                 context_mode: str = "isolated"):
        self.sid = sid
        self.owner = owner
        self.active_tab = tab      # proxy._pages 中的键（含 sid 前缀）
        self.context_mode = context_mode
        self.created_at = time.time()
        self.last_active = time.time()

    def touch(self):
        self.last_active = time.time()


class AppState:
    def __init__(self):
        self.proxy: Optional[BrowserProxy] = None
        self.session_id: Optional[str] = None
        # 多会话注册表：sid -> Session。旧客户端不带 session_id 的请求归入 DEFAULT_SESSION
        self.sessions: dict = {}
        # 运行态配置：默认值与配置解析同源（config.Config）；main() 启动时用解析结果整体覆盖
        self.config = Config().as_dict()
        # 最近一次浏览器启动失败的原因（None = 没有失败在身）。client 据此在 start 时
        # 如实报告「浏览器起不来」及其原因，而不是服务一应答就返回成功
        self.browser_error: Optional[str] = None
        # 当前浏览器实例实际采用的配置（拉起那一刻的 服务级配置 + 请求带入的实例级配置）；
        # 没有浏览器时为 None。服务级配置 self.config 启动后不再变
        self.browser_config: Optional[dict] = None
        self.macros = {}
        self.stream_clients = set()
        self._broker_lock = asyncio.Lock()
        # O2（升级）：命令批按**会话**排队——不同会话的批真并行（contextvar 标签
        # 上下文隔离操作目标页），同一会话内仍串行（页面状态有序变更）
        self._session_locks: dict = {}
        self._registry_lock = asyncio.Lock()  # 会话注册的 check-and-create 互斥
        self.inflight = 0                    # 正在执行的命令批数（关停排水用）
        # 浏览器启动中（attach 时≈等待用户在浏览器点「允许」）：/status 可见，
        # client 据此提示授权弹窗，而不是让 agent 对着 120s 盲等
        self.browser_starting = False
        # 关停维护态：/shutdown 触发后置位，排水期间拒绝新命令批/新会话，
        # 防止排水永远等不完、或新批刚起步就被 SIGTERM 腰斩
        self.maintenance = False

    def session_lock(self, sid: str) -> asyncio.Lock:
        """会话级命令锁（按需创建；创建互斥防两个请求各造一把）。"""
        lock = self._session_locks.get(sid)
        if lock is None:
            lock = asyncio.Lock()
            self._session_locks[sid] = lock
        return lock

    async def _acquire_session_lock(self, sid: str,
                                     timeout_sec: Optional[int] = None) -> Optional[asyncio.Lock]:
        """带超时获取会话锁。timeout None/0 = 无限等待；超时返回 None（排队失败）。

        命令执行路径用 QUEUE_TIMEOUT_SEC；控制路径（stop/reset/refresh）用短超时——
        会话忙（有命令批在跑）时拒绝而不是干等，防止控制请求被长批卡死。
        返回已持有的锁或 None；调用方负责 release。
        """
        lock = self.session_lock(sid)
        timeout = QUEUE_TIMEOUT_SEC if timeout_sec is None else timeout_sec
        if timeout <= 0:
            await lock.acquire()
            return lock
        try:
            await asyncio.wait_for(lock.acquire(), timeout=timeout)
            return lock
        except asyncio.TimeoutError:
            return None

    def resolve_active_tab(self, sess: Session) -> Optional[str]:
        """会话当前应操作的页键：active_tab 有效则用之，否则回落到名下任一存留页。"""
        if sess.active_tab in self.proxy._pages:
            return sess.active_tab
        return next(iter(self._session_pages(sess.sid)), None)

    def _session_pages(self, sid: str) -> list:
        """会话名下的页面键：sid 前缀键 + 初始页（default 会话的 'default' / 其余会话的裸 sid 键）。"""
        if not self.proxy:
            return []
        own = [k for k in self.proxy._pages if k.startswith(f"{sid}::")]
        if sid in self.proxy._pages and sid not in own:
            own.append(sid)
        return own

    @asynccontextmanager
    async def session_batch(self, sid: str, control: bool = False):
        """命令批/控制操作的会话锁协议：获取 → 锁内重钉 → 保证释放。

        control=True 用短时限（忙时拒绝，不被长批卡死）；否则用 QUEUE_TIMEOUT。
        yield True（持锁）或 False（忙/超时，调用方返回自己的错误报文）。
        """
        timeout = CONTROL_LOCK_TIMEOUT_SEC if control else None
        acquired = await self._acquire_session_lock(sid, timeout_sec=timeout)
        try:
            if acquired and sid in self.sessions:
                # 锁内重钉：同会话的前一批可能换了页（new_tab 等），必须以拿锁后
                # 的会话 active_tab 为准；router 带 sid → dispatch 命名空间生效
                tab = self.resolve_active_tab(self.sessions[sid])
                if tab is not None:
                    self.proxy._begin_batch(sid, tab)
            yield acquired is not None
        finally:
            if acquired is not None:
                acquired.release()

    def _session_context(self, sid: str):
        """会话对应的 browser context（user 模式 / default 会话 = 共享 default context）。"""
        if not self.proxy:
            return None
        sess = self.sessions.get(sid)
        if sid == DEFAULT_SESSION or (sess and sess.context_mode == "user"):
            return self.proxy._contexts.get("default")
        return self.proxy._contexts.get(sid)

    def effective_config(self) -> dict:
        """当前生效的实例级配置：浏览器在跑就是它启动时采用的那一份，否则是服务级
        配置（下一次冷启动、没带实例级配置时会用的那一套）。"""
        if self.proxy is not None and self.proxy.is_browser_open() and self.browser_config:
            return self.browser_config
        return self.config

    async def ensure_proxy(self, launch: Optional[dict] = None) -> bool:
        """启动浏览器（幂等）。返回 launch 是否被采用：True = 本次冷启动按它启动；
        浏览器已在运行 = False（调用方据此如实回「未生效」）。

        launch 是请求带入的实例级配置，只作用于它触发的这一次冷启动——服务级
        配置启动后不再变。以前是把请求体写进全局配置：浏览器空闲回收之后，下一个
        会话的冷启动就沿用了别人请求里的地址 / 无头设置。
        """
        async with self._broker_lock:
            if self.proxy is not None and self.proxy.is_browser_open():
                return False
            c = {**self.config, **(launch or {})}
            attach_mode = c["mode"] == ATTACH
            # 无显示的 Linux 上有头 Chromium 起不来。决策放在**拉起浏览器的地方**：
            # 配置文件 / CLI / 请求体都盖不掉它
            if not attach_mode and displayless_reason():
                c["headless"] = True
            self.browser_starting = True
            try:
                if not attach_mode:
                    # 资源预检兜底（client 侧已查，此处防直接 HTTP 调 server 绕过）：
                    # 低配机器余量不足时拒绝拉起 Chromium，防整机被压垮。
                    # attach 模式不拉浏览器、几乎零内存开销，跳过预检
                    from .utils import check_system_resources

                    ok, detail = check_system_resources()
                    if not ok:
                        raise RuntimeError(f"资源预检未通过：{detail}")
                _log(f"浏览器启动中（{c.get('mode')}；attach 时如浏览器出现授权弹窗，"
                     f"需用户点击「允许」）")
                try:
                    self.proxy = BrowserProxy(
                        base_url=c["base_url"],
                        headless=c["headless"],
                        slow_mo=c["slow_mo"],
                        viewport_w=c["viewport_w"],
                        viewport_h=c["viewport_h"],
                        timeout=c["timeout_ms"],
                        proxy_server=c["proxy_server"],
                        proxy_username=c["proxy_username"],
                        proxy_password=c["proxy_password"],
                        record_video_dir=c["record_video_dir"],
                        record_har_path=c["record_har_path"],
                        no_storage=not c["auto_load_state"],
                        no_sandbox=c["no_sandbox"],
                        ignore_https_errors=c["ignore_https_errors"],
                        mode=c["mode"],
                        attach_dir=c["attach_dir"],
                        cdp_endpoint=c["cdp_endpoint"],
                        stealth_enabled=c["stealth_enabled"],
                        storage_guard=self.shared_context_refusal,
                    )
                    await self.proxy.start()
                except BaseException as e:
                    # 启动失败（附着被拒/端点死/资源不足…）：原因留在运行态，client 的
                    # start 据此如实报告，不必去翻服务日志
                    self.browser_error = _launch_failure_reason(e)
                    _log(f"浏览器启动失败: {self.browser_error}")
                    await self._abandon_launch()
                    raise
                self.browser_error = None
                self.browser_config = c
                # 把这棵浏览器树登记进实例记录（清理工具据此回收残留）——
                # 浏览器可用之前就记好，硬杀之后才有据可查
                await asyncio.to_thread(record_browser_tree)
                self.sessions.clear()
                # 首个（通常是 default）会话直接落在浏览器自带的 default context 上
                self._register_session(DEFAULT_SESSION, context_mode="user")
                _log(f"浏览器已就绪（{self.proxy.mode}），初始会话: {self.session_id}")
                return True
            finally:
                self.browser_starting = False

    async def _abandon_launch(self) -> None:
        """启动失败后清掉半启动的实例，防泄漏 playwright driver 子进程。

        先把这一棵登记下来再关：关不掉（driver 挂死）时残留才有据可查；没关干净
        就按登记回收。
        """
        if self.proxy is None:       # 构造阶段就抛出：什么都还没启动
            return
        await asyncio.to_thread(record_browser_tree)
        closed = await self.proxy.stop()
        self.proxy = None
        self.browser_config = None
        if not closed:
            await asyncio.to_thread(reap_recorded_tree, "浏览器启动失败后未能正常关闭")
            await asyncio.to_thread(_clear_tree_if_gone)

    def _register_session(self, sid: str, owner: str = "", tab: Optional[str] = None,
                          context_mode: str = "isolated") -> Session:
        """登记会话。tab 缺省按 context 归属自动探测（歧义场景务必显式传入）。"""
        ctx = self._session_context(sid)
        if tab is None:
            tab = next((k for k, p in self.proxy._pages.items()
                        if p.context is ctx and self._page_owner(k) in (None, sid)), "default")
        sess = Session(sid, owner, tab=tab, context_mode=context_mode)
        self.sessions[sid] = sess
        if not self.session_id:
            self.session_id = sid
        return sess

    def _page_owner(self, page_key: str) -> Optional[str]:
        """页面键归属的会话：'sid::tab' → sid；裸键（default / 会话初始页）→ None（歧义）。"""
        if "::" in page_key:
            return page_key.split("::", 1)[0]
        return None

    def shared_context_refusal(self, sid: str) -> Optional[str]:
        """storage 清除类操作（session/refresh、clear_storage）的共享上下文守卫。

        返回拒绝原因；None = 允许。规则：
        - isolated 会话独占 context → 允许
        - user 模式（default context）在 attach 下 = 用户真实浏览器 → 拒绝
        - user 模式在 managed 下与他人（default 会话或其他 user 会话）共享 → 拒绝
        - user 模式独占（仅 default 会话自身，legacy 单会话用法）→ 允许
        """
        sess = self.sessions.get(sid)
        if not sess or sess.context_mode != "user":
            return None
        if self.proxy is not None and self.proxy._shared_default_context:
            return ("当前会话运行在用户日常浏览器上下文（attach/user），拒绝清除——"
                    "会波及用户真实登录态")
        sharers = sorted(s.sid for s in self.sessions.values() if s.context_mode == "user")
        if len(sharers) > 1:
            return f"default context 由多个会话共享 {sharers}，清除会波及他人"
        return None

    async def _heal_session_page(self, sess: Session) -> None:
        """user 模式会话的初始页已被关闭时，在共享 default context 内重开（无断点自愈）。"""
        if sess.context_mode != "user" or not self.proxy:
            return
        if sess.active_tab in self.proxy._pages:
            return
        ctx = self.proxy._contexts.get("default")
        if not ctx:
            return
        await self.proxy._register_page(ctx, sess.active_tab, label=f"session:{sess.sid}")
        _log(f"会话 {sess.sid} 初始页已失效，已在 default context 重开")

    async def ensure_session(self, sid: str, owner: str = "",
                             context_mode: str = "isolated",
                             launch: Optional[dict] = None) -> tuple:
        """确保会话存在。

        :param context_mode: "isolated"（默认，独占 context，cookie/storage 隔离）；
                             "user"（共享 default context——attach 模式即用户真实
                             profile，登录态免费；关闭时只关自建标签页）。
                             DEFAULT_SESSION 恒为 "user"。
        :param launch: 请求带入的实例级配置，只作用于它触发的浏览器冷启动。
        返回 (session, created, launch_applied)。launch_applied=False 表示浏览器
        已在运行、这次带入的配置没被采用——由调用方按实际传入的键如实说明。

        整个 ensure 阶段计入 inflight：CDP 授权等待可达 120s，关停排水必须看得见
        （所有调用方——run/check/session_start/macro/auth_ensure——由此统一覆盖）。
        """
        self.inflight += 1
        try:
            return await self._ensure_session_inner(sid, owner, context_mode, launch)
        finally:
            self.inflight -= 1

    def browser_usable(self) -> bool:
        """浏览器此刻在跑（可能随时会变：调用方要么在同一把锁内使用，要么自己容错）。"""
        return self.proxy is not None and self.proxy.is_browser_open()

    def has_live_page(self, sid: str) -> bool:
        """会话的当前页还在不在。浏览器刚被回收 / 页面已关时为 False——调用方按
        「无可用页面」如实返回，而不是对着 None 取属性砸成 500。"""
        sess = self.sessions.get(sid)
        return bool(sess and self.browser_usable() and sess.active_tab in self.proxy._pages)

    async def _ensure_session_inner(self, sid: str, owner: str = "",
                                    context_mode: str = "isolated",
                                    launch: Optional[dict] = None) -> tuple:
        # 快路径：浏览器在跑、会话已在。绝大多数请求到这里就返回，不进登记锁
        if self.has_live_page(sid):
            sess = self.sessions[sid]
            await self._heal_session_page(sess)
            sess.touch()
            return sess, False, False

        # 慢路径（建会话 / 重新拉起浏览器）整个在登记锁里，拉起浏览器也在锁内：
        # 「已确认浏览器在跑」到「真正用它」之间，浏览器可能被别的请求关掉（最后一个
        # 会话被 /session/stop 关掉、空闲回收）——拿到的就是一个已被丢弃的实例。
        # 同 sid 并发首请求也由此只建一次会话。
        async with self._registry_lock:
            if self.has_live_page(sid):  # 双检：等锁期间可能已被并发请求建好
                sess = self.sessions[sid]
                sess.touch()
                return sess, True, False
            # 「传入的实例级配置是否生效」在拉起浏览器的地方（锁内）判定，不看调用前的快照：
            # 并发首请求里谁真正冷启动了浏览器，谁的配置才算数
            applied = await self.ensure_proxy(launch)
            if sid in self.sessions:
                # 冷启动成功时 default 会话已由 ensure_proxy 登记好；此时会话表一定与
                # 当前这个浏览器实例一致——之后不会再有别的请求能把它换掉（锁内）
                sess = self.sessions[sid]
                await self._heal_session_page(sess)
                sess.touch()
                return sess, False, applied

            if sid == DEFAULT_SESSION:
                # default 的 context 由浏览器启动时创建，这里只补登记（浏览器刚重启等场景）
                sess = self._register_session(sid, owner, context_mode="user")
                await self._heal_session_page(sess)
                return sess, True, applied

            if context_mode == "user":
                res = await self.proxy.new_shared_session(sid)
                if not res.get("ok", True):
                    return None, False, applied
                sess = self._register_session(sid, owner, tab=sid, context_mode="user")
                return sess, True, applied

            # 新会话：在共享浏览器上开隔离 context（独立 cookie/storage）
            res = await self.proxy.new_isolated_session(sid)
            if not res.get("ok", True):
                return None, False, applied
            sess = self._register_session(sid, owner, tab=sid, context_mode="isolated")
            return sess, True, applied

    def switch_to_session(self, sid: str) -> bool:
        """把本任务上下文的操作目标切到该会话的 tab（命令执行前调用）。

        实际页路由由 proxy 的 contextvar 完成（每个命令批任务独立），这里只做
        校验与会话回落；并发批互不影响。
        """
        sess = self.sessions.get(sid)
        if not sess or not self.proxy:
            return False
        tab = self.resolve_active_tab(sess)
        if tab is None:
            return False
        sess.active_tab = tab
        self.proxy._begin_batch(sid, tab)
        sess.touch()
        self.session_id = sid
        return True

    async def close_session(self, sid: str, shutdown_if_last: bool = True) -> dict:
        """关闭单个会话（只关自己名下的页面/context，不动其他会话）。

        - isolated 会话：close 自己的 context（其下页面随之关闭）
        - user 会话 / default 会话：只关自建标签页，绝不 close 共享 default context；
          attach 模式下它就是用户的日常浏览器 profile
        - 最后一个会话关闭且 shutdown_if_last：managed 关浏览器；attach 断开连接
          （用户浏览器保持运行）。attach 的空闲回收传 False——清标签页但连接永驻
        """
        sess = self.sessions.pop(sid, None)
        proxy = self.proxy
        if not proxy or not sess:
            return {"ok": True, "closed": sid, "note": "会话不存在或已关闭"}
        # 只操作进入时捕获的那个浏览器实例：中途浏览器被别的路径回收，下面这些关闭
        # 最多是无害的空操作，不会对着已丢弃的实例取属性
        shared = sess.context_mode == "user"
        pages = proxy._pages
        adopted = proxy._adopted_tabs
        if shared:
            for key in self._session_pages(sid):
                if key in adopted:
                    # 用户收养的标签页：只取消注册，绝不当用户的页关掉
                    pages.pop(key, None)
                    adopted.discard(key)
                    proxy._purge_tab_state(key)
                    continue
                page = pages.pop(key, None)
                proxy._purge_tab_state(key)
                if page is not None:
                    try:
                        await page.close()
                    except Exception:
                        pass
        else:
            ctx = proxy._contexts.get(sid)
            if ctx:
                # context.close() 自动关闭其下全部 page；注册表按 context 归属清理
                for key in [k for k, p in list(pages.items()) if p.context is ctx]:
                    pages.pop(key, None)
                    proxy._purge_tab_state(key)
                try:
                    await ctx.close()
                except Exception:
                    pass
                proxy._contexts.pop(sid, None)
        # 批内 new_isolated_session 建的 context（键为 sid::name）一并回收，防泄漏
        for ck in [k for k in list(proxy._contexts)
                   if k.startswith(BrowserProxy.tab_key(sid, ""))]:
            ctx = proxy._contexts.pop(ck)
            for key in [k for k, p in list(pages.items()) if p.context is ctx]:
                pages.pop(key, None)
                proxy._purge_tab_state(key)
            try:
                await ctx.close()
            except Exception:
                pass
        if shutdown_if_last and not self.sessions and await self.shutdown_browser(when_idle=True):
            return {"ok": True, "closed": sid, "browser_shutdown": True}
        if self.session_id == sid:
            self.session_id = next(iter(self.sessions), None)
        return {"ok": True, "closed": sid}

    async def reset_session_page(self, sid: str) -> str:
        """重置会话页面：当前会话 context 内新开 page（替换 active tab）。"""
        sess = self.sessions.get(sid)
        if not self.proxy or not sess:
            return "会话不存在"
        ctx = self.proxy._contexts.get(
            "default" if sess.context_mode == "user" else sid)
        if not ctx:
            return "会话上下文不存在"
        old = self.proxy._pages.get(sess.active_tab)
        await self.proxy._register_page(ctx, sess.active_tab, label=f"session:{sid}")
        if old:
            try:
                await old.close()
            except Exception:
                pass
        sess.touch()
        _log(f"会话 {sid} 页面已重置")
        return ""

    def effective_idle_sec(self) -> int:
        """空闲回收阈值（两模式共用，BROWSER_AGENT_IDLE_SHUTDOWN_SEC 控制，0=禁用）。

        调用时动态读 env（改环境变量即时生效，无需重启服务）。回收的语义按模式
        区分（见 idle_recycle）：managed 关浏览器；attach 只关超时会话的自建
        标签页、**连接保持**——新式开关下每条新连接都要用户在浏览器里重新授权。
        """
        return _env_int("BROWSER_AGENT_IDLE_SHUTDOWN_SEC", IDLE_SHUTDOWN_SEC)

    def sessions_info(self) -> list:
        now = time.time()
        return [
            {
                "session_id": s.sid,
                "owner": s.owner,
                "active_tab": s.active_tab,
                "context_mode": s.context_mode,
                "idle_sec": int(now - s.last_active),
                "age_sec": int(now - s.created_at),
            }
            for s in self.sessions.values()
        ]

    async def idle_recycle(self):
        """所有会话空闲超阈值 → 回收（HTTP 服务保留）。

        - managed：关闭 Chromium 释放内存（下次请求自动重启）
        - attach：只关超时会话的自建标签页与隔离 context，**CDP 连接保持不断**——
          重连需要用户在浏览器里再次授权；同时防 agent 异常退出留下的孤儿标签页
        """
        idle_sec = self.effective_idle_sec()
        if idle_sec <= 0 or not self.sessions:
            return
        # 在途命令批存在（含单步长命令如 watch_for_change 数分钟）→ 不回收，
        # 防止把正在执行的批腰斩（显式 /shutdown 走排水路径）
        if self.inflight > 0:
            return
        now = time.time()
        # 任一会话仍在活跃期即不回收（须所有会话全部超时才回收）
        if any(now - s.last_active < idle_sec for s in self.sessions.values()):
            return
        idle = {s.sid: int(now - s.last_active) for s in self.sessions.values()}
        if self.proxy.mode == "attach":
            _log(f"空闲回收（attach）：会话 {list(idle)} 的自建标签页已关闭，连接保持"
                 f"（断连需用户重新授权；{idle_sec}s 阈值）")
            for sid in list(self.sessions):
                await self.close_session(sid, shutdown_if_last=False)
            self.session_id = None
            return
        _log(f"空闲回收：所有会话超时无活动 {idle}，关闭浏览器释放内存（{idle_sec}s 阈值）")
        await self.shutdown_browser()

    async def recycle_idle_tabs(self, exclude_sid: Optional[str] = None) -> list:
        """页级空闲回收：自建标签页超时无活动自动关闭。

        保护集 = 各会话 active_tab ∪ **在途批会话**名下的页。批中途
        switch_tab 的目标页要等批结束才回写 Session.active_tab——期间该页
        只被 _set_current_tab 的触碰保活，锁被持有即视为在途，整组跳过，
        回收由此在并发批下天然安全（不需要"全局 inflight 就不扫"的粗退避）。
        exclude_sid：触发本次扫描的批所属会话——它刚完成 active_tab 回写，
        自身按 active_tab 保护即可，不因自持锁被误跳过。
        """
        if TAB_IDLE_SEC <= 0 or not self.proxy or not self.proxy.is_browser_open():
            return []
        protected = {s.active_tab for s in self.sessions.values()}
        for sid, lock in self._session_locks.items():
            if sid != exclude_sid and lock.locked():
                # 裸 sid 键（会话初始页）与 sid:: 前缀键都算该会话名下
                protected.update(k for k in self.proxy._pages
                                 if k == sid or self.proxy.tab_owner(k) == sid)
        return await self.proxy.close_idle_tabs(TAB_IDLE_SEC, protected)

    async def _auto_save_state(self) -> None:
        """关浏览器前保存活跃会话（storage_state 需活跃 context）。安全边界：活跃页位于
        共享用户上下文（attach/user）时跳过——不把用户日常浏览器的全部登录态悄悄落盘。"""
        state_path = user_data.state_file()
        await self.proxy.save_storage(state_path)
        active = self.proxy._active_profile_name()
        if active:
            await self.proxy.save_profile(active)
        _log(f"auto_save 已落盘 state.json{' + profile ' + active if active else ''}")

    async def initial_launch(self, base_url: str) -> None:
        """启动后自动拉起浏览器并导航到 base_url（避免首个请求白屏）。

        在后台任务里跑：HTTP 服务先开始应答——浏览器冷启动慢（低配机器上好几秒）不该
        拖住 /status 与维护端点，两个会话同时冷启动时后到的 client 也才能立刻看见
        「已经在跑的那台」。拉起失败不阻断服务：资源允许后首个带会话的请求会自动重试。
        计入 inflight 并与建会话同在登记锁内：关停排水、空闲回收、启动途中来的
        /session/stop 都会等它结束再做决定，不会在半启动的浏览器上各走各的。
        """
        self.inflight += 1
        try:
            async with self._registry_lock:
                await self.ensure_proxy()
                if self.proxy is not None:
                    try:
                        await self.proxy.navigate(base_url)
                    except Exception as e:
                        _log(f"初始导航失败: {e}")
        except Exception as e:
            if self.maintenance:
                _log(f"启动拉起被关停中断：{e}")
            else:
                _log(f"浏览器暂不启动：{e}")
                _log("HTTP 服务正常监听，资源允许后首个请求会自动拉起浏览器")
        finally:
            self.inflight -= 1

    async def shutdown_browser(self, when_idle: bool = False) -> Optional[bool]:
        """关闭浏览器并清空会话。True = 干净关闭；False = 没能关干净（已按登记回收）；
        when_idle=True 且此刻还有会话在用时返回 None（不动浏览器）。

        与「拉起浏览器」「建会话」互斥（先登记锁、再浏览器锁，与建会话路径同一把、同
        一个顺序）：两边同时进行，会出现「这边把实例丢掉、那边还拿着它在建会话」的
        交错。但两把锁都只等很短的一会儿：拿不到，说明有建会话 / 拉起浏览器正卡在一个
        不再应答的 driver 上（实测：driver 在启动导航途中被冻结）——排水阶段已经等过
        它，不能让整个进程陪它一起卡死。这时照样往下关，并把卡住的那一半也按进程表
        补登记后回收。返回之后调用方用 records.leftovers() 可以确认登记在案的进程树
        是否真的都已退出（可能为 None = 进程表拿不到，无从确认）。
        """
        got_registry = await _acquire_briefly(self._registry_lock, SHUTDOWN_LOCK_WAIT_SEC)
        try:
            if when_idle and self.sessions:
                return None       # 等锁期间有新会话登记进来——它还要用这个浏览器
            got_broker = await _acquire_briefly(
                self._broker_lock, SHUTDOWN_LOCK_WAIT_SEC if got_registry else 0.0)
            try:
                return await self._close_browser(when_idle, stuck=not (got_registry and got_broker))
            finally:
                if got_broker:
                    self._broker_lock.release()
        finally:
            if got_registry:
                self._registry_lock.release()

    async def _close_browser(self, stopping: bool, stuck: bool) -> bool:
        if self.proxy is None:
            return True
        attached = self.proxy.mode == "attach"
        if self.config.get("auto_save_state") and self.proxy._page:
            if self.proxy._in_user_context():
                _log("auto_save 跳过：活跃页在共享用户上下文（attach/user），不导出用户全部登录态")
            else:
                # 限时：页面已失效时 storage_state 也可能永不返回，不能拖住关停
                try:
                    await asyncio.wait_for(self._auto_save_state(), timeout=BROWSER_STOP_SEC)
                except Exception as e:
                    _log(f"auto_save 失败: {e}")
        closed = await self.proxy.stop()
        # 从这里到清空运行态之间不让出事件循环：卡住的建会话 / 拉起一旦恢复，
        # 看到的就是「浏览器已不在」，而不是一个关到一半的实例
        self.proxy = None
        self.browser_config = None
        self.session_id = None
        self.sessions.clear()
        if closed:
            records.clear_tree()          # 关干净了就不留过期的 pid
            _log("已断开浏览器连接（用户浏览器保持运行）" if attached else "浏览器已关闭")
            return True
        # 没关干净（driver 挂死 / 无响应）：按登记回收——attach 模式的登记里只有
        # driver，用户自己的浏览器不在其中，永远轮不到这里去动它
        _log("浏览器未能正常关闭（driver 无响应），按登记回收它的进程树")
        if stuck:
            # 有建会话 / 拉起浏览器卡住了：它们拉起了一半的进程树可能还不在登记里
            # ——先按进程表补登记（顺带把上一次登记的残留核一遍），否则无从回收
            await asyncio.to_thread(register_stray_tree)
        await asyncio.to_thread(reap_recorded_tree, "浏览器未能正常关闭")
        await asyncio.to_thread(_clear_tree_if_gone)
        return False

STATE = AppState()


# 控制操作（reset/stop/refresh）等待会话锁的短时限：会话忙（有命令批在跑）时
# 拒绝而不是干等，防止控制请求被长批卡死
CONTROL_LOCK_TIMEOUT_SEC = 10

async def _acquire_briefly(lock: asyncio.Lock, timeout: float) -> bool:
    """短时间内拿锁：拿到返回 True（调用方负责释放）；超时返回 False（锁未被持有）。"""
    if not lock.locked():
        await lock.acquire()
        return True
    if timeout <= 0:
        return False
    try:
        await asyncio.wait_for(lock.acquire(), timeout)
        return True
    except asyncio.TimeoutError:
        return False


def _launch_failure_reason(error: BaseException) -> str:
    """浏览器启动失败的原因（单行、限长）。空消息的异常以类名代之——原因会进运行态
    供 client 的就绪等待判断「已经失败、不必再等」，不能是空串。"""
    return " ".join(str(error).split())[:500] or type(error).__name__


# ── 浏览器树的登记与回收（实例记录里的那一棵）──────────────

def write_instance_record() -> None:
    """把本实例的记录写盘（原子）。写不进去不阻断服务，但要留痕：清理工具会找不到它。"""
    try:
        records.write(STATE.config["port"], os.getpid(), instance.INSTANCE_ID, records.current_tree())
    except OSError as e:
        _log(f"⚠️ 实例记录写入失败（清理工具将找不到本实例）: {e}")


def record_browser_tree() -> None:
    """刷新浏览器树登记并写进实例记录（在工作线程里跑：Windows 取进程表要起 PowerShell）。

    先回收上一次登记的残留（driver 挂死时留下的那一棵——服务自己能收，不必等外部
    清理工具），再记下当前的。managed 模式记 driver + 浏览器（以本次启动独有的
    user-data-dir 为身份）；attach 模式只有 driver 是我们拉起的，用户浏览器不登记、
    也永远不被回收。
    """
    reaped, tree = records.refresh_tree(os.getpid())
    if reaped:
        _log(f"回收上一次启动遗留的 {len(reaped)} 个浏览器进程: {[pid for pid, _ in reaped]}")
    if tree.get("profile_dir") or tree.get("driver_pid"):
        _log(f"浏览器进程树已登记: driver={tree['driver_pid']} browser={tree['browser_pid']}")
    else:
        _log("⚠️ 未能在进程表里认出浏览器树（清理工具将无从回收残留）")
    write_instance_record()


def reap_recorded_tree(what: str) -> list:
    """回收当前登记在案的浏览器树残留（阻塞——在工作线程里跑）；有收获才落日志。"""
    reaped = records.reap_recorded()
    if reaped:
        _log(f"{what}：回收记录在案的残留浏览器进程 {[pid for pid, _ in reaped]}")
    return reaped


def register_stray_tree() -> None:
    """（阻塞）把此刻进程表里属于本进程的浏览器树补登记。

    用于有建会话 / 拉起浏览器卡在不响应的 driver 上的场合：它们拉起了一半的 driver
    还不在登记里，不补登记就无从回收，进程一退出它就成了没人认领的孤儿。顺带把上一次
    登记的残留核一遍。"""
    reaped, tree = records.refresh_tree(os.getpid())
    if reaped:
        _log(f"回收登记在案的残留浏览器进程: {[pid for pid, _ in reaped]}")
    if proc_tree.has_members(tree):
        _log(f"补登记卡住的拉起留下的浏览器树: driver={tree['driver_pid']} browser={tree['browser_pid']}")


def _clear_tree_if_gone() -> None:
    """登记在案的树确认已全部退出 → 清空登记（阻塞；在工作线程里跑）。
    还有残留、或进程表拿不到无从确认时保留：之后退出时、下一次拉起时还会再按它回收。"""
    if records.leftovers() == []:
        records.clear_tree()


def reap_predecessor(port: int) -> None:
    """同端口前任实例留下的记录：端口此刻在我们手里，说明那台实例已经不在。它登记
    在案的浏览器树——driver 挂死时被硬杀留下的孤儿——此时无人认领，顺手回收，
    不必等谁来跑清理工具。

    回收之后要确认真的收干净了；确认不了（进程表拿不到）或还有残留，就把这份登记
    接过来——随后写本实例的记录时不至于把它覆盖掉、让残留从此无人认领。
    """
    stale = records.read(port)
    if not stale:
        return
    tree = proc_tree.sanitize_tree(stale.get("tree"))
    if not proc_tree.has_members(tree):
        return
    try:
        reaped = proc_tree.reap_tree(tree)
        if reaped:
            _log(f"回收了同端口前任实例（pid {stale.get('pid')}）遗留的 {len(reaped)} 个浏览器进程: "
                 f"{[pid for pid, _ in reaped]}")
        left = records_leftovers_of(tree)
    except Exception as e:
        left = None
        _log(f"⚠️ 核对前任实例（pid {stale.get('pid')}）登记的残留时出错: {e}")
    if left is None or left:
        records.adopt_tree(tree)
        _log(f"⚠️ 前任实例（pid {stale.get('pid')}）登记的浏览器树"
             + ("仍有残留" if left else "无法确认已全部回收（进程表拿不到）")
             + "：已接管这份登记，之后拉起浏览器 / 退出时会再回收，清理工具也还能按它认")


def records_leftovers_of(tree: dict):
    """登记在案的树里此刻还活着的成员（阻塞；None = 进程表拿不到）。"""
    return proc_tree.tree_leftovers(tree)
