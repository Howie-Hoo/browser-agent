#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""会话的页面 — 会话 ↔ 页面键 ↔ context 的归属，以及惰性建页（AppState 的 mixin）。

一条规则：会话登记时不建页、不建 context；到第一条用到页面的命令，才在会话自己的
context 里开一页。连接 / 启动浏览器因此不在浏览器里留下空白标签页；用户指定了
已有标签页（adopt_tab）时，一个新页都不用开。

由 AppState 通过继承组合使用，不独立实例化：读写 AppState 的 sessions 与 proxy，
不认识 HTTP。
"""
from __future__ import annotations

import time
from typing import Optional

from .logs import service as _log   # 服务日志：stdout + 全生命周期日志文件（单点实现在 logs）
from .utils import failure_reason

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

    def __init__(self, sid: str, owner: str = "", tab: Optional[str] = None,
                 context_mode: str = "isolated"):
        self.sid = sid
        self.owner = owner
        # 当前操作的页键（proxy._pages 中的键）。登记时不建页：先是会话自己那一页的键，
        # 第一条用到页面的命令才真的把它建出来（SessionPages.ensure_page）
        self.active_tab = tab or self.home_tab
        self.context_mode = context_mode
        self.created_at = time.time()
        self.last_active = time.time()

    @property
    def home_tab(self) -> str:
        """会话自己那一页的键：default 会话沿用 'default'，其余会话用裸会话名
        （带 :: 前缀的键留给批内另开的页）。"""
        return DEFAULT_SESSION if self.sid == DEFAULT_SESSION else self.sid

    def touch(self):
        self.last_active = time.time()


class SessionPages:
    """AppState 的页面一侧：会话该操作哪一页、页开在哪个 context、什么时候开。

    sessions / proxy / browser_usable 由 AppState 提供。
    """

    def resolve_active_tab(self, sess: Session) -> Optional[str]:
        """会话当前应操作的页键：active_tab 有效则用之，否则回落到名下任一存留页。
        一页都没有（刚登记，都被关了，或浏览器已不在）返回 None。"""
        if self.proxy and sess.active_tab in self.proxy._pages:
            return sess.active_tab
        return next(iter(self._session_pages(sess.sid)), None)

    def operating_on_adopted_tab(self) -> bool:
        """本批此刻的操作目标是不是收养的用户标签页。"""
        return self.proxy is not None and self.proxy._tab() in self.proxy._adopted_tabs

    def page_in_default_context(self) -> bool:
        """当前批的操作目标页是否落在共享的 default context 里（收养的用户标签页、
        别的 user 会话的页都在那儿）。"""
        page = self.proxy._page if self.proxy else None
        return bool(page is not None and page.context is self.proxy._contexts.get("default"))

    def _session_pages(self, sid: str) -> list:
        """会话名下的页面键：sid 前缀键 + 初始页（default 会话的 'default' / 其余会话的裸 sid 键）。"""
        if not self.proxy:
            return []
        own = [k for k in self.proxy._pages if k.startswith(f"{sid}::")]
        if sid in self.proxy._pages and sid not in own:
            own.append(sid)
        return own

    def has_session(self, sid: str) -> bool:
        """会话已登记，且登记它的那个浏览器还在跑。登记不建页——有没有页面另问
        has_live_page。"""
        return sid in self.sessions and self.browser_usable()

    def has_live_page(self, sid: str) -> bool:
        """会话此刻有没有可操作的页面。刚登记、或名下的页都被关了时为 False——
        这不是错误：下一条用到页面的命令会重新开一页（ensure_page）。"""
        sess = self.sessions.get(sid)
        return bool(sess and self.browser_usable() and self.resolve_active_tab(sess) is not None)

    async def session_context(self, sid: str, create: bool = True):
        """会话的新页该落在哪个 browser context（注入 BrowserProxy：批内没有活跃页时
        new_tab 经它问到这里）。

        user 会话与 default 会话用共享的 default context；isolated 会话用自己独占的
        那个——还没有就建（create=False 时不建，直接回 None：只想看看有没有、不想
        为了看一眼凭空造一个出来）。会话没登记、浏览器不在或建不出来时返回 None。
        """
        sess = self.sessions.get(sid)
        proxy = self.proxy
        if not sess or not proxy or not proxy.is_browser_open():
            return None
        if sess.context_mode != "isolated" or sid == DEFAULT_SESSION:
            return proxy._contexts.get("default")
        ctx = proxy._contexts.get(sid)
        if ctx is None and create:
            res = await proxy.new_isolated_context(sid)
            if not res.get("ok", True):
                _log(f"会话 {sid} 的 context 建不出来: {res.get('error')}")
                return None
            ctx = res.get("context")
        return ctx

    async def ensure_page(self, sess: Session) -> Optional[str]:
        """会话此刻可操作的页键；会话还没有页时在它自己的 context 里开一页。

        惰性建页的唯一入口：命令批在第一条用到页面的命令之前调用。刚登记的会话、
        名下的页都被关了的会话都在这里重新拿到自己那一页（home_tab）。回落到名下
        别的存留页时顺手把本批的路由切过去——否则路由还指着刚被关掉的那个键。
        浏览器不在、context 建不出来、建页出错时返回 None（原因落服务日志）。
        """
        tab = self.resolve_active_tab(sess)
        proxy = self.proxy
        if tab is not None:
            if proxy._tab() != tab:
                proxy._set_current_tab(tab)
            return tab
        return await self._open_home_page(sess)

    async def ensure_own_page(self, sess: Session) -> Optional[str]:
        """会话自己建的一页——不是收养的用户标签页。

        当前操作目标是自建页就原样返回；否则回到这一批入口所在的那一页（还活着、还是
        自己的），再不行用名下别的自建页，一页都没有才另开一页并切过去。收养的用户
        标签页原样留着。用于收养没成功之后的降级链：调用方为失败准备的另一条路，不该
        跑在一个这一批并没有指认到的用户标签页上。
        """
        proxy = self.proxy
        if proxy is None:
            return None
        current = proxy._tab()
        if current is not None and current in proxy._pages and not self._foreign_tab(sess.sid, current):
            return current                 # 当前操作目标已经是自建页（批里 new_tab 开的也算）：原样返回
        tab = self._restore_tab(sess, self._batch_own_tab.get(sess.sid))
        if tab is not None:
            if proxy._tab() != tab:
                proxy._set_current_tab(tab)
            return tab
        return await self._open_home_page(sess)

    def note_own_tab(self, sid: str, key: Optional[str]) -> None:
        """命令批里每条命令之后调用：会话这一刻停在自建页上就记下来。之后离开去收养用户的
        页，收养没成功之后的降级命令、批结束时的回落都回到这一页——批里自己 new_tab 开的
        工作页优先于批入口那一页。只在批进行中记（没有这一批的记录就不建）。"""
        if key is not None and sid in self._batch_own_tab and not self._foreign_tab(sid, key):
            self._batch_own_tab[sid] = key

    def _foreign_tab(self, sid: str, key: Optional[str]) -> bool:
        """这一页是不是「别人的」：收养的用户标签页，或别的会话名下的页。profile 页
        （profile::名字）按 profile 名跨批复用，不算别人的。"""
        if not key or self.proxy is None:
            return False
        if key in self.proxy._adopted_tabs:
            return True
        return key != sid and not key.startswith(f"{sid}::") and not key.startswith("profile::")

    def _restore_tab(self, sess: Session, recent: Optional[str]) -> Optional[str]:
        """离开别人的页之后该回到哪一页：这一批最近停过的自建页（还活着、还是自己的），
        其次是会话自己那一页，再次是名下其余的自建页；都没有返回 None（调用方另开）。"""
        proxy = self.proxy
        if recent is not None and recent in proxy._pages and not self._foreign_tab(sess.sid, recent):
            return recent
        adopted = proxy._adopted_tabs
        own = self._session_pages(sess.sid)
        if sess.home_tab in own and sess.home_tab not in adopted:
            return sess.home_tab
        return next((k for k in own if k not in adopted), None)

    async def _open_home_page(self, sess: Session) -> Optional[str]:
        """在会话自己的 context 里开它那一页（home_tab），并切成本批的操作目标。
        这个键上已经登记着一页时不开，直接切过去——同一个键再登记会把原来那一页
        顶出登记表，从此没人关得了它（attach 模式下就留在用户的浏览器里）。"""
        proxy = self.proxy
        if proxy is None or not proxy.is_browser_open():
            return None
        home = sess.home_tab
        try:
            if home not in proxy._pages:
                ctx = await self.session_context(sess.sid)
                if ctx is None:
                    return None
                await proxy._register_page(ctx, home, label=f"session:{sess.sid}")
        except Exception as e:
            _log(f"会话 {sess.sid} 建页失败: {failure_reason(e)}")
            return None
        proxy._set_current_tab(home)
        sess.active_tab = home
        return home

    async def release_adopted_tabs(self, sid: str) -> None:
        """命令批结束：收养只管这一批——本会话这一批用过的用户标签页就此与它脱钩，
        操作目标挪回这一批最近停过的自建页。

        还有别的会话的批在用的留着；没人用了就取消注册（浏览器里的页原样留着）。
        不做这一步，同一会话后面的批没有指认也会落在用户的那一页上。adopt_tab 指到
        一个已在服务注册的页（别的会话的自建页）时同样只管这一批。
        """
        proxy = self.proxy
        if proxy is None:
            return
        recent = self._batch_own_tab.get(sid)      # session_batch 的收尾负责清掉它
        sess = self.sessions.get(sid)
        if sess is not None and self._foreign_tab(sid, sess.active_tab):
            # 先把会话的操作目标挪回自己的一页（同步，不会被打断）：后面取消注册出岔子，
            # 也不会让下一个批落在别人的页上
            sess.active_tab = self._restore_tab(sess, recent) or sess.home_tab
        for key, users in list(proxy._adopted_users.items()):
            if sid not in users:
                continue
            users.discard(sid)
            if not users:
                try:
                    await proxy._unregister_page(key, close=False)
                except Exception as e:
                    _log(f"取消注册收养的标签页 {key} 失败（留给空闲回收）: {failure_reason(e)}")

    def page_is_blank(self, tab: str) -> bool:
        """这一页是不是服务自己的空白页（该不该先导航到 base_url）。

        收养的页不算：那是用户已经打开的内容，原样使用，不替他导航。
        """
        return bool(tab is not None and tab not in self.proxy._adopted_tabs
                    and self.proxy.current_url in ("about:blank", ""))
