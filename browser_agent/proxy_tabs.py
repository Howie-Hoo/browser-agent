from __future__ import annotations

"""
BrowserProxyTabs — 多标签页/iframe/网络拦截/状态持久化/断言 Mixin
由 BrowserProxy 通过多继承组合使用，不独立实例化。
"""
import asyncio
import json
import os
import time
from typing import Optional

from .utils import log, emit, safe_download_name, unique_download_path
from . import user_data

# 页面是否正在前台显示：每个浏览器窗口各有一个这样的标签页；focused 只有拿到键盘
# 焦点的那个窗口里的页才为真
_FRONT_STATE_JS = "() => ({visible: document.visibilityState === 'visible', focused: document.hasFocus()})"
_FRONT_STATE_TIMEOUT_SEC = 3
# 读一个标签页的标题最多等这么久：卡住的页只拖慢自己（标题记空串），不拖垮整张表
_TITLE_TIMEOUT_SEC = 3


def adopt_argument_problem(index, name, url, title, active, activate) -> str:
    """adopt_tab 入参的类型问题；合格返回空串。

    命令字段不经 HTTP 入口逐项校验，形状在这里把关；指认方式给没给、匹配不匹配得
    另判。url / title 只含空白时视同没给（否则会匹配到所有标签页）。
    """
    if index is not None and (isinstance(index, bool) or not isinstance(index, int)):
        return "index 必须是整数（list_user_tabs 的序号）"
    for label, value in (("name", name), ("url", url), ("title", title)):
        if value is not None and not isinstance(value, str):
            return f"{label} 必须是字符串"
    for label, value in (("active", active), ("activate", activate)):
        if not isinstance(value, bool):
            return f"{label} 必须是布尔值（true / false）"
    return ""


def _tab_listing(entries: list) -> list:
    """标签页条目的对外形状（list_user_tabs 的 tabs、adopt_tab 没挑中时的候选清单共用）。"""
    return [{"index": e["index"], "title": e["title"][:60], "url": e["url"][:120],
             "managed": e["managed"], "key": e["key"]} for e in entries]


def match_user_tabs(entries: list, url: str = "", title: str = "") -> list:
    """按地址 / 标题关键词筛标签页：子串匹配、不分大小写；两个都给时都要命中。"""
    url, title = url.strip().lower(), title.strip().lower()

    def _hit(entry: dict) -> bool:
        by_url = not url or url in entry["url"].lower()
        by_title = not title or title in entry["title"].lower()
        return by_url and by_title

    return [e for e in entries if _hit(e)]


async def _front_states(pages: list) -> list:
    """并发读取每个页面是否正在前台显示。读不了的页（chrome:// 这类内部页、已关的页）
    记 None——不参与判断，也不拖垮其余的页。"""
    async def _state(p):
        try:
            return await asyncio.wait_for(p.evaluate(_FRONT_STATE_JS), timeout=_FRONT_STATE_TIMEOUT_SEC)
        except Exception:
            return None

    return await asyncio.gather(*(_state(p) for p in pages))


async def _pick_front_tab(entries: list) -> dict:
    """用户此刻正在看的标签页。

    每个浏览器窗口都有一个「正在显示」的页：只有一个候选，或者其中恰好一个拿到了
    焦点，才算指认成功；多个窗口各有一个、又分不出焦点时把候选列出来，不猜。
    """
    states = await _front_states([e["page"] for e in entries])
    shown = [e for e, s in zip(entries, states) if s and s.get("visible")]
    focused = [e for e, s in zip(entries, states) if s and s.get("focused")]
    if len(shown) == 1:
        return {"ok": True, "entry": shown[0], "index": shown[0]["index"]}
    if len(focused) == 1:
        return {"ok": True, "entry": focused[0], "index": focused[0]["index"]}
    if not shown:
        return {"ok": False, "error": "没有正在显示的标签页（浏览器窗口最小化，或页面读不了）",
                "tabs": _tab_listing(entries),
                "ai_hint": "把浏览器窗口切到前台后重试，或改用 index / url / title 指认"}
    return {"ok": False, "error": f"有 {len(shown)} 个正在显示的标签页（多个浏览器窗口），不猜是哪一个",
            "candidates": _tab_listing(shown),
            "ai_hint": "用 candidates 里的 index 指认其中一个，或换 url / title 关键词"}


class BrowserProxyTabs:
    """多标签页、iframe、网络拦截、状态持久化、断言相关方法。"""

    # ── 多标签页管理 ──────────────────────────────────────────
    async def _home_context(self):
        """当前没有活跃页时，新页该落在哪个 context。

        批内带着会话归属的，问运行态要该会话自己的 context（isolated 会话独占一个，
        还没有就建）——不能落进 default context，那等于把隔离会话的页开进别人的
        cookie 空间。不认识会话的用法（直接调 API）回退到 default context。
        """
        sid = self._router_sid()
        if sid and self._context_resolver is not None:
            return await self._context_resolver(sid)
        return self._contexts.get("default")

    async def new_tab(self, name: str) -> dict:
        if name in self._pages:
            return {"ok": False, "error": f"标签页 '{name}' 已存在"}
        # 新 tab 落在当前活跃页所属 context（多会话隔离下不串到别的会话）；
        # 会话还没有页时落在会话自己的 context
        context = self._page.context if self._page else await self._home_context()
        if not context: return {"ok": False, "error": "当前上下文不存在"}
        await self._register_page(context, name)
        emit({"type": "new_tab", "name": name, "ok": True})
        return {"ok": True, "name": name}

    async def new_isolated_context(self, name: str, profile: Optional[str] = None) -> dict:
        """建会话独占的 context，不建页（页由调用方按需再开）。

        成功 → {"ok": True, "context": …}；名称被占 / profile 不合法 → {"ok": False, "error": …}。
        """
        if name in self._contexts or name in self._pages:
            return {"ok": False, "error": f"名称 '{name}' 已被占用"}
        context_args = {"viewport": self.viewport}
        if getattr(self, "ignore_https_errors", False):
            context_args["ignore_https_errors"] = True
        if self.record_video_dir: context_args["record_video_dir"] = self.record_video_dir
        # 注入命名 profile 的登录态（cookies + localStorage，原子且含 httpOnly/Secure）
        if profile:
            from .proxy_auth import validate_profile_name, _read_profile
            err = validate_profile_name(profile)
            if err:
                return {"ok": False, "error": err}
            data = _read_profile(profile)
            if data is None:
                return {"ok": False, "error": f"profile '{profile}' 不存在"}
            context_args["storage_state"] = data.get("storage_state") or {"cookies": [], "origins": []}
            # 不继承 record_har_path：多 context 抢同一 HAR 文件会损坏
        elif self.record_har_path:
            context_args["record_har_path"] = self.record_har_path
        context = await self._browser.new_context(**context_args)
        self._contexts[name] = context
        # attach 模式下自建 context 整体挂端口防护：弹窗（window.open）与
        # 该 context 的后续页全覆盖（用户 default context 不做 context 级
        # 挂载——不改动用户浏览环境的网络行为，只做自建页页级挂载）
        if self._attached_port:
            await self._guard_debug_port(context)
            self._guarded_contexts.add(context)
        return {"ok": True, "name": name, "context": context, "profile": profile}

    async def new_isolated_session(self, name: str, profile: Optional[str] = None) -> dict:
        """批内命令：建一个隔离会话（独占 context + 它的第一页）。"""
        res = await self.new_isolated_context(name, profile)
        if not res.get("ok", True):
            return res
        await self._register_page(res["context"], name)
        if profile:
            self._set_active_profile(profile)
        emit({"type": "new_isolated_session", "name": name, "profile": profile, "ok": True})
        return {"ok": True, "name": name, "profile": profile}

    async def new_shared_session(self, name: str) -> dict:
        """在 default context（managed=启动 context；attach=用户真实 profile）内建会话页。

        共享 cookie/storage：attach 模式下即「带着用户登录态操作」；
        会话关闭时只关自建标签页，绝不 close 共享 context。
        """
        if name in self._contexts:
            return {"ok": False, "error": f"名称 '{name}' 已被占用（isolated 会话同名）"}
        if any(k == name or k.startswith(self.tab_key(name, "")) for k in self._pages):
            return {"ok": False, "error": f"会话 '{name}' 已有标签页"}
        context = self._contexts.get("default")
        if not context:
            return {"ok": False, "error": "default context 不存在（浏览器未启动）"}
        await self._register_page(context, name)
        emit({"type": "new_shared_session", "name": name, "ok": True})
        return {"ok": True, "name": name, "context": "shared"}

    async def switch_tab(self, name: str) -> dict:
        if name not in self._pages:
            return {"ok": False, "error": f"标签页 '{name}' 不存在"}
        self._set_current_tab(name)
        self._note_tab_user(name)
        # attach 模式不抢用户焦点：只切换本服务的操作目标，不把标签页拉到前台。
        # 例外：adopt_tab 收养的页是用户明确要求操作的——切到它时照常激活
        if not self._shared_default_context or name in self._adopted_tabs:
            await self._page.bring_to_front()
        emit({"type": "switch_tab", "name": name, "ok": True})
        return {"ok": True, "name": name}

    async def _unregister_page(self, key: str, close: bool) -> None:
        """注销一个已注册页面。close=False 或页面属于用户（adopt_tab 收养）时
        只取消注册、绝不关闭浏览器里的页——最小侵入契约的唯一实现点；
        收养页注销时同步撤销我们装上的端口防护路由，不留残余拦截。"""
        was_adopted = key in self._adopted_tabs
        page = self._pages.pop(key, None)
        try:
            if page is not None and close and not was_adopted:
                try:
                    await page.close()
                except Exception:
                    pass
            if page is not None and was_adopted:
                # 用户的页：撤下端口防护，也撤掉这一批在它上面挂的路由拦截——登记马上要清掉，
                # 不撤的话拦截就一直留在用户的页上，之后连 clear_routes 都找不到它
                await self._unguard_debug_port(page)
                for pattern in self._routes.get(key, []):
                    try:
                        await page.unroute(pattern)
                    except Exception:
                        pass
        finally:
            # 登记的清理不等任何 await 的结果：撤防护 / 拦截途中被取消或卡住，也不能留下
            # 一截只挂在 _adopted_tabs 里的键——空闲回收只扫 _pages，永远轮不到它
            self._adopted_tabs.discard(key)
            self._adopted_users.pop(key, None)
            self._purge_tab_state(key)

    def _note_tab_user(self, key: str) -> None:
        """收养页的使用登记：这一批里在用它的是哪个会话。收养与切到收养页时调用；
        没有批（没有 router）时无从登记，那一页留给空闲回收取消注册。"""
        sid = self._router_sid()
        if key in self._adopted_tabs and sid:
            self._adopted_users.setdefault(key, set()).add(sid)

    def _owned_fallback_tab(self, closed_key: str, closed_ctx) -> Optional[str]:
        """关闭页后的回落目标：只在本会话名下（键前缀归属）且非收养的页里选。

        共享 default context 混着多个会话的页与收养的用户页——按 context 猜会
        落到别人的页上。找不到本会话的页时返回 None（后续命令会得到明确的
        「目标已关闭」失败，而不是静默污染他会有话）。
        """
        owner = self.tab_owner(closed_key)
        same_ctx = [k for k, p in self._pages.items()
                    if p.context is closed_ctx and k not in self._adopted_tabs]
        own = [k for k in same_ctx if owner and (k == owner or k.startswith(owner + "::"))]
        return own[0] if own else (same_ctx[0] if owner is None and same_ctx else None)

    async def close_tab(self, name: str) -> dict:
        if name not in self._pages:
            return {"ok": False, "error": f"标签页 '{name}' 不存在"}
        closed_ctx = self._pages[name].context
        adopted = name in self._adopted_tabs
        await self._unregister_page(name, close=not adopted)
        if self._tab() == name:
            # 只回落到本会话名下的其余 tab（绝不落到他会有话/收养页）
            fallback = self._owned_fallback_tab(name, closed_ctx)
            if fallback is not None:
                self._set_current_tab(fallback)
        if adopted:
            emit({"type": "close_tab", "name": name, "adopted": True, "ok": True})
            return {"ok": True, "name": name, "note": "已取消注册用户标签页（浏览器中保持打开）"}
        emit({"type": "close_tab", "name": name, "ok": True})
        return {"ok": True, "name": name}

    async def close_idle_tabs(self, idle_sec: float, protected: set,
                              releasable: set = frozenset()) -> list:
        """关闭超时无活动的**自建**标签页（protected 集合除外）。

        protected 由运行态传入各会话的 active_tab——活跃操作目标永不回收；
        页面整体生命周期归 /session/stop 与全局空闲回收管，这里只做页级兜底
        （长会话开一堆 tab 只用其一的场景）。收养的页绝不关闭；releasable 里的
        收养页到点只**取消注册**（撤下端口防护，浏览器里的页原样留着）。
        """
        now = time.monotonic()
        closed = []
        for key in list(self._pages):
            if key in protected:
                continue
            if key in self._adopted_tabs and key not in releasable:
                continue
            # 显式判空：monotonic 时间戳理论可为 0.0（falsy，不能用 or 链）
            last = self._tab_last_used.get(key)
            if last is None:
                last = now
            if now - last < idle_sec:
                continue
            try:
                await self._unregister_page(key, close=True)
                closed.append(key)
            except Exception as e:
                log(f"标签页空闲回收失败（{key}）: {e}")
        if closed:
            log(f"标签页空闲回收（>{int(idle_sec)}s 无活动）：{closed}")
        return closed

    # ── 用户标签页收养（attach 模式，需用户明确要求）─────────

    async def _user_tab_entries(self, ctx) -> list:
        """default context 里的全部标签页：[{index, page, title, url, managed, key}]。

        标题并发采集，每个页面各限 _TITLE_TIMEOUT_SEC：一个卡住的页只拖慢自己
        （标题记空串），不拖垮整张表。
        """
        pages = list(ctx.pages)            # 快照：之后要等标题，期间用户可能开关标签页

        async def _title(p):
            try:
                return await asyncio.wait_for(p.title(), timeout=_TITLE_TIMEOUT_SEC)
            except Exception:
                return ""

        titles = await asyncio.gather(*(_title(p) for p in pages))
        title_of = dict(zip(pages, titles))
        # 等标题的那一会儿用户可能开关了标签页：以此刻的列表为准、按此刻的序号编——
        # 关掉的不进表，这期间新开的页也列出来（标题来不及采，记空串）。表里的 index
        # 紧接着交给 adopt_tab(index=…) 指认的就是这一页
        return [self._tab_entry(p, i, title_of.get(p) or "") for i, p in enumerate(ctx.pages)]

    def _tab_entry(self, page, index: int, title: str = "") -> dict:
        """一个标签页的条目；managed / key 取的是此刻的登记表。"""
        known = {p: k for k, p in self._pages.items()}
        return {"index": index, "page": page, "title": title, "url": page.url,
                "managed": page in known,       # 是否已在服务注册（自建或已收养）
                "key": known.get(page, "")}

    async def list_user_tabs(self) -> dict:
        """列出 default context 里的全部标签页（含用户已打开的）。

        最小侵入契约的默认是不碰用户标签页；本命令与 adopt_tab 仅供
        **用户明确要求**操作其某个标签页时使用。
        """
        ctx = self._contexts.get("default")
        if not ctx:
            return {"ok": False, "error": "default context 不存在（浏览器未启动/未附着）"}
        entries = await self._user_tab_entries(ctx)
        return {"ok": True, "tabs": _tab_listing(entries), "count": len(entries)}

    async def adopt_tab(self, index: Optional[int] = None, name: Optional[str] = "",
                        activate: bool = True, url: Optional[str] = None,
                        title: Optional[str] = None, active: bool = False) -> dict:
        """把 default context 里的一个已有标签页纳入服务操作（attach 模式即用户
        已打开的标签页）。用户明确要求操作其标签页时的唯一入口。

        指认方式给一种：index（list_user_tabs 的序号）、url / title（子串，不分大小写，
        可以同时给）、active（用户此刻正在看的那个）。匹配到多个不猜，把候选列出来
        让调用方指认。收养的页原样使用——服务不会替它导航；activate（缺省 true）把它
        切到前台。收养只管它所在的这一批：批结束就取消注册，绝不关闭该页——后面还要
        用它的批自己再指认一次。
        """
        ctx = self._contexts.get("default")
        if not ctx:
            return {"ok": False, "error": "default context 不存在（浏览器未启动/未附着）"}
        problem = adopt_argument_problem(index, name, url, title, active, activate)
        if problem:
            return {"ok": False, "error": problem,
                    "ai_hint": "index 给 list_user_tabs 的整数序号；url / title / name 给字符串；"
                               "active / activate 给 true 或 false"}
        picked = await self._pick_user_tab(ctx, index, (url or "").strip(), (title or "").strip(), active)
        if not picked.get("ok"):
            return picked
        entry, pos = picked["entry"], picked["index"]
        page = entry["page"]
        # 按此刻的登记表再认一次：等标题 / 等页面状态的那一会儿，别的批可能已经把这一页收养了
        registered = next((k for k, p in self._pages.items() if p is page), None)
        if registered is not None:
            self._set_current_tab(registered)
            self._note_tab_user(registered)
            await self._bring_to_front(page, activate)
            return {"ok": True, "name": registered, "index": pos, "adopted": False,
                    "note": "该标签页已注册，直接切换"}
        key = name or self._next_adopt_key()
        if key in self._pages:
            return {"ok": False, "error": f"键 '{key}' 已被占用，换一个 name"}
        self._adopted_tabs.add(key)
        self._adopted_users[key] = set()
        self._note_tab_user(key)     # 先登记使用方再 await：登记途中被步骤超时打断，这一页也有人负责放开
        # 收养走统一注册咽喉（活动时间/端口防护与自建页同一套不变式）
        await self._register_existing_page(key, page)
        await self._bring_to_front(page, activate)
        emit({"type": "adopt_tab", "index": pos, "name": key, "ok": True})
        return {"ok": True, "name": key, "index": pos, "adopted": True,
                "url": page.url[:120], "title": entry["title"][:60]}

    def _next_adopt_key(self) -> str:
        """没给 name 时的收养键：自增序号——不用标签页当时的 index，那个会随开关
        标签页而变，拿它当键会和之后收养的另一个页撞名。"""
        seq = getattr(self, "_adopt_seq", 0) + 1
        self._adopt_seq = seq
        return f"user-tab-{seq}"

    async def _pick_user_tab(self, ctx, index: Optional[int], url: str, title: str,
                             active: bool) -> dict:
        """按指认方式挑出要收养的标签页。

        挑出唯一的一个 → {"ok": True, "entry": 条目, "index": 序号}；否则 →
        {"ok": False, "error": …}，带候选清单（tabs / candidates）供调用方重新指认。
        """
        if index is not None:
            # 按序号指认不读任何页面的标题：default context 里有一个页卡住，不该耽误它
            if index < 0 or index >= len(ctx.pages):
                return {"ok": False, "error": f"index 越界（共 {len(ctx.pages)} 个标签页）",
                        "ai_hint": "先执行 list_user_tabs 查看有效 index"}
            return {"ok": True, "entry": self._tab_entry(ctx.pages[index], index), "index": index}
        entries = await self._user_tab_entries(ctx)
        if active:
            return await _pick_front_tab(entries)
        if not (url or title):
            return {"ok": False, "error": "需要指认标签页：index、url、title 或 active 给一个",
                    "tabs": _tab_listing(entries),
                    "ai_hint": "用 list_user_tabs 的 index，或 url / title 关键词（子串），"
                               "或 active=true 选正在看的那个"}
        hits = match_user_tabs(entries, url, title)
        if len(hits) == 1:
            return {"ok": True, "entry": hits[0], "index": hits[0]["index"]}
        wanted = " / ".join(x for x in (url, title) if x)
        if not hits:
            return {"ok": False, "error": f"没有地址或标题包含「{wanted}」的标签页",
                    "tabs": _tab_listing(entries),
                    "ai_hint": "tabs 是当前全部标签页；换关键词，或用 index 指认"}
        return {"ok": False, "error": f"有 {len(hits)} 个标签页匹配「{wanted}」，不猜是哪一个",
                "candidates": _tab_listing(hits),
                "ai_hint": "用 candidates 里的 index 指认其中一个，或换更具体的关键词"}

    @staticmethod
    async def _bring_to_front(page, activate: bool) -> None:
        """把收养的页切到前台（用户明确要求操作它；失败不影响收养结果）。"""
        if not activate:
            return
        try:
            await page.bring_to_front()
        except Exception:
            pass

    # ── 网络拦截 ──────────────────────────────────────────
    async def mock_route(self, url_pattern: str, response_data: dict) -> dict:
        async def handle_route(route, request):
            await route.fulfill(
                status=response_data.get("status", 200),
                body=json.dumps(response_data.get("body", {})),
                content_type="application/json"
            )
        await self._page.route(url_pattern, handle_route)
        self._routes.setdefault(self._tab(), []).append(url_pattern)
        emit({"type": "mock_route", "pattern": url_pattern, "ok": True})
        return {"ok": True, "pattern": url_pattern}

    async def clear_routes(self) -> dict:
        for p in self._routes.pop(self._tab(), []):
            try:
                await self._page.unroute(p)
            except Exception:
                pass
        emit({"type": "clear_routes", "ok": True})
        return {"ok": True}

    async def analyze_network(self) -> dict:
        if not self.record_har_path or not os.path.exists(self.record_har_path):
            return {"ok": False, "error": "HAR 文件未配置或抓包尚未落盘生成"}
        try:
            with open(self.record_har_path, "r", encoding="utf-8") as f:
                har_data = json.load(f)
            api_calls = []
            for entry in har_data.get("log", {}).get("entries", []):
                req = entry.get("request", {})
                res = entry.get("response", {})
                url = req.get("url", "")
                mime = res.get("content", {}).get("mimeType", "")
                if "api" in url.lower() or "json" in url.lower() or mime.startswith("application/json"):
                    api_calls.append({
                        "url": url,
                        "method": req.get("method"),
                        "status": res.get("status"),
                        "req_body": req.get("postData", {}).get("text", "")[:500],
                        "res_body": res.get("content", {}).get("text", "")[:500]
                    })
            return {"ok": True, "api_calls": api_calls, "total_apis": len(api_calls)}
        except Exception as e:
            return {"ok": False, "error": f"解析 HAR 失败: {e}"}

    # ── 状态持久化 ──────────────────────────────────────────
    async def save_cookies(self, path: str) -> dict:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        cookies = await self._page.context.cookies()
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cookies, f)
        emit({"type": "save_cookies", "path": path, "count": len(cookies), "ok": True})
        return {"ok": True, "path": path, "count": len(cookies)}

    async def load_cookies(self, path: str) -> dict:
        if not os.path.exists(path):
            return {"ok": False, "error": f"文件不存在: {path}"}
        with open(path, "r", encoding="utf-8") as f:
            cookies = json.load(f)
        await self._page.context.add_cookies(cookies)
        emit({"type": "load_cookies", "path": path, "count": len(cookies), "ok": True})
        return {"ok": True, "loaded": len(cookies)}

    async def save_storage(self, path: str) -> dict:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        await self._page.context.storage_state(path=path)
        emit({"type": "save_storage", "path": path, "ok": True})
        return {"ok": True, "path": path}

    async def clear_storage(self) -> dict:
        # 安全边界（咽喉点拦截：/run、ensure_auth 的 login_commands、loop 子命令、
        # 宏——全部经 _dispatch 走到这里）：
        # 1) attach 的用户日常浏览器上下文 → 拒绝（不清用户真实登录态）
        # 2) server 注册的守卫钩子按 sid 判定（managed 下 default context 多会话共享 → 拒绝）
        if self._in_user_context():
            return {
                "ok": False,
                "error": "当前会话运行在共享用户上下文（attach/user 模式 default context），拒绝清除",
                "ai_hint": "需要干净环境时用隔离会话（new_isolated_session / context=isolated）",
            }
        if self._storage_guard is not None:
            refusal = self._storage_guard(self._router_sid())
            if refusal:
                return {
                    "ok": False,
                    "error": refusal,
                    "ai_hint": "需要干净环境时改用隔离会话（session/start 传 context=isolated）",
                }
        cleared_files = []
        for name, path in [("cookies.json", user_data.cookies_file()), ("state.json", user_data.state_file())]:
            if os.path.isfile(path):
                try:
                    os.remove(path)
                    cleared_files.append(name)
                except OSError:
                    pass
        scope = await self._clear_live_storage()
        emit({"type": "clear_storage", "cleared_files": cleared_files, "scope": scope, "ok": True})
        res = {"ok": True, "cleared_files": cleared_files, "scope": scope}
        if scope == "context":
            res["note"] = "会话还没有页面：清了所在 context 的 cookie 与磁盘文件（没有页面，localStorage 未动）"
        elif scope == "none":
            res["note"] = "会话还没有页面与 context：没有内存态可清，只删了磁盘文件"
        return res

    async def _existing_session_context(self):
        """当前批所属会话已经在的 context——会话还没有页、但名下已经有 context 时拿得到
        （isolated 会话的页都被关了；default 会话在 managed 下带着启动时载入的凭证）。
        没有会话归属、会话还没有 context 时为 None；不为这次调用新建 context。"""
        sid = self._router_sid()
        if not sid or self._context_resolver is None:
            return None
        return await self._context_resolver(sid, create=False)

    async def _clear_live_storage(self) -> str:
        """清除当前页所在 context 的内存态（cookies + localStorage/sessionStorage）。

        clear_storage 命令与 /session/refresh 端点共用；守卫在各入口做。会话还没有页
        时退到它名下已有的 context：cookie 是 context 的，有没有页都在——只删磁盘文件、
        报一句成功，等于什么都没清。返回清理落在哪里：page / context / none。
        """
        page = self._page
        ctx = page.context if page is not None else await self._existing_session_context()
        if ctx is not None:
            await ctx.clear_cookies()
        if page is not None:
            try:
                await page.evaluate("try { localStorage.clear(); sessionStorage.clear(); } catch(e){}")
            except Exception:
                pass
        self._cache_invalidate()
        return "page" if page is not None else ("context" if ctx is not None else "none")

    # ── 断言 ──────────────────────────────────────────
    async def assert_text(self, selector: str, expected: str) -> dict:
        actual = await self._page.locator(selector).first.inner_text()
        passed = expected in actual
        res = {"ok": passed, "passed": passed, "expected": expected, "actual": actual}
        if not passed: res["error"] = f"断言失败: 期望包含 '{expected}'，实际为 '{actual}'"
        emit({**res, "type": "assert_text", "selector": selector})
        return res

    async def assert_url(self, expected: str) -> dict:
        actual = self._page.url
        passed = expected in actual
        res = {"ok": passed, "passed": passed, "expected": expected, "actual": actual}
        if not passed: res["error"] = f"断言失败: 期望 URL 包含 '{expected}'，实际为 '{actual}'"
        emit({**res, "type": "assert_url"})
        return res

    async def assert_visible(self, selector: str) -> dict:
        passed = await self._page.locator(selector).first.is_visible()
        res = {"ok": passed, "passed": passed, "selector": selector}
        if not passed: res["error"] = f"断言失败: 元素 '{selector}' 不可见"
        emit({**res, "type": "assert_visible"})
        return res

    async def assert_value(self, selector: str, expected: str) -> dict:
        actual = await self._page.locator(selector).first.input_value()
        passed = expected == actual
        res = {"ok": passed, "passed": passed, "expected": expected, "actual": actual}
        if not passed: res["error"] = f"断言失败: 期望值 '{expected}'，实际为 '{actual}'"
        emit({**res, "type": "assert_value", "selector": selector})
        return res

    # ── iframe 切换 ──────────────────────────────────────────
    async def list_frames(self) -> dict:
        """列出主文档**直系** iframe（文档顺序，带 index/id/name/src，便于指认）。

        与 switch_frame 失败时的全量回显互补：这里只列一层、只读不切状态，
        认出目标后再 switch_frame(selector/name/url_contains) 进入；嵌套 iframe
        先进入外层，再次 list_frames 即见下一层。
        """
        page = self._main_page
        if page is None:
            return {"ok": False, "error": "无可用页面"}
        main = page.main_frame
        frames = []
        for i, f in enumerate(fr for fr in page.frames if fr.parent_frame is main):
            entry = {"index": i, "name": f.name or "", "url": f.url}
            try:
                el = await f.frame_element()
                for attr in ("id", "name", "src"):
                    v = await el.get_attribute(attr)
                    if v:
                        entry[attr] = v
            except Exception:
                pass  # 跨进程/已导航中的 frame 可能拿不到元素属性——基础字段照给
            frames.append(entry)
        cur = self._frames.get(self._tab())
        res = {"ok": True, "frames": frames, "count": len(frames),
               "in_frame": cur is not None}
        if cur is not None:
            res["current_frame_url"] = cur.url
        if not frames:
            res["ai_hint"] = "主文档没有直接 iframe"
        return res

    async def switch_frame(self, selector: str = None, name: str = None, url_contains: str = None) -> dict:
        """
        切换到指定 iframe/frame 上下文。切换后所有 click/fill 等操作均在该 frame 内执行。
        三种定位方式：CSS selector(包含 iframe 标签) / frame name / URL 包含字符串。
        找不到时返回所有可用 frame 清单供 AI 选择。
        """
        page = self._main_page
        target_frame = None

        try:
            if selector:
                el = await page.query_selector(selector)
                if el:
                    target_frame = await el.content_frame()
            elif name:
                target_frame = page.frame(name=name)
            elif url_contains:
                target_frame = next((f for f in page.frames if url_contains in f.url), None)
        except Exception as e:
            return {"ok": False, "error": str(e).split(chr(10))[0]}

        if not target_frame:
            frames_info = [{"name": f.name or "(unnamed)", "url": f.url} for f in page.frames]
            emit({"type": "switch_frame", "ok": False})
            return {
                "ok": False,
                "error": "未找到指定 frame",
                "available_frames": frames_info,
                "ai_hint": (
                    "请从 available_frames 中选择目标 frame："
                    " 用 url_contains 匹配 URL 片段，或用 name 匹配 frame name，"
                    "或用 selector 定位 <iframe> 元素（如 'iframe#payment'）"
                )
            }

        self._frames[self._tab()] = target_frame
        emit({"type": "switch_frame", "url": target_frame.url, "ok": True})
        return {"ok": True, "frame_url": target_frame.url, "frame_name": target_frame.name or "(unnamed)"}

    async def switch_to_main_frame(self) -> dict:
        """退出 iframe 上下文，切回主页面。所有后续操作回归主页面执行。"""
        key = self._tab()
        if key in self._frames:
            del self._frames[key]
        emit({"type": "switch_to_main_frame", "ok": True})
        return {"ok": True, "note": "已切回主页面上下文"}

    # ── 下载等待 ──────────────────────────────────────────
    async def wait_for_download(self, filename: str) -> dict:
        for _ in range(30):
            if filename in self._downloads:
                return {"ok": True, "path": self._downloads[filename]}
            import asyncio
            await asyncio.sleep(1)
        return {"ok": False, "error": f"等待文件 '{filename}' 下载超时"}

    async def _on_download(self, download) -> None:
        """页面下载事件 → 落到用户数据目录的 downloads/ 下。

        文件名来自网页，不可信：清洗后再落盘，且不覆盖已有文件。此前直接拼接
        suggested_filename——一个页面就能借下载往下载目录之外的任意位置写文件。
        """
        try:
            root = user_data.downloads_dir()
            os.makedirs(root, exist_ok=True)
            path = unique_download_path(root, safe_download_name(download.suggested_filename))
            await download.save_as(path)
        except Exception as e:
            log(f"⚠️ 下载保存失败: {' '.join(str(e).split())[:200]}")
            return
        # 等待方按页面给的文件名查（wait_for_download），落点以实际保存路径为准
        self._downloads[download.suggested_filename] = path
        log(f"文件已下载至: {path}")
