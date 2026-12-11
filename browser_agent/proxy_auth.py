from __future__ import annotations

"""
BrowserProxyAuth — 认证会话管理 Mixin（跨项目通用）

提供「命名 profile」抽象：把一组浏览器登录态（cookies + localStorage）按名字落盘到
~/.browser-agent/profiles/{name}.json（用户数据目录，pip 升级不丢），可跨会话/跨重启
恢复，支持多账号隔离。

设计原则：**本 mixin 零项目知识**。它不知道 JWT、不知道 localStorage 键名、不知道任何
登录端点。项目特定的「登录态长什么样」「怎么判定已登录」由 profile 文件里的 `auth.check`
规则描述（js / url_pattern / cookie_exists 三种）。项目侧负责生成 profile 文件（profile 格式
与接入步骤见仓库 SKILL.md「认证会话管理」）。

由 BrowserProxy 通过多继承组合使用，不独立实例化。
"""
import json
import os
import re
import time
from typing import Optional

from .utils import log, emit
from .user_data import profiles_dir

# profile 名校验：字母/数字/下划线/连字符/点，首字符不能是点或斜杠类，限 63 字符。
# 拒绝前导点（.bashrc / ../）、斜杠（路径穿越）、空字节等。
_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-.]{0,62}$")


def validate_profile_name(name: str) -> Optional[str]:
    """返回错误信息；None 表示合法。"""
    if not isinstance(name, str) or not _PROFILE_NAME_RE.match(name):
        return "profile 名只能含字母数字、下划线、连字符、点，且以字母数字开头（限 63 字符）"
    return None


def ensure_auth_blocker(name: Optional[str]) -> Optional[dict]:
    """ensure_auth 开工前的否决，None = 可以做。profile 名不合法、profile 不存在、或
    profile 没有 auth.check：判不了登录态，就既复用不了、续登之后也落不了盘——命令跑了
    也只会以 unauthenticated 收场。新登录态在登录后用 save_profile 存，判定规则写进
    profile 文件的 auth.check。HTTP 的 /auth/ensure 先问它，被否决的请求不登记会话、
    不开页。"""
    if not name:
        return None
    err = validate_profile_name(name)
    if err:
        return {"ok": False, "error": err}
    data = _read_profile(name)
    if data is None:
        if os.path.isfile(profile_path(name)):
            return {"ok": False, "name": name, "result": "unreadable_profile",
                    "error": f"profile '{name}' 的文件读不出来（不是合法的 JSON）",
                    "ai_hint": "修好这个文件或删掉它（GET /auth/profiles 对它报 parse_failed）；"
                               "只存一份登录态用 save_profile"}
        return {"ok": False, "name": name, "result": "unknown_profile",
                "error": f"profile '{name}' 不存在",
                "ai_hint": "ensure_auth 只复用或续登已有的 profile；新登录态在登录后用 "
                           "save_profile 存，并把判定规则写进 profile 的 auth.check"}
    if not (data.get("auth") or {}).get("check"):
        return {"ok": False, "name": name, "result": "no_auth_check",
                "error": f"profile '{name}' 没有判定规则（auth.check），判不了登录态",
                "ai_hint": "把判定规则写进这个 profile 的 auth.check 再用 ensure_auth；"
                           "只存一份登录态用 save_profile"}
    return None


def profile_path(name: str) -> str:
    """计算 profile 文件绝对路径（纵深防御：safe_join 保证仍在 profiles/ 内）。"""
    err = validate_profile_name(name)
    if err:
        raise ValueError(err)
    from .utils import safe_join
    return safe_join(profiles_dir(), name, ".json", "profile 名")


def _read_profile(name: str) -> Optional[dict]:
    path = profile_path(name)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log(f"读取 profile '{name}' 失败: {e}")
        return None


def list_profiles() -> dict:
    """全部 profile 的元数据。**绝不返回 storage_state 内容**（防凭证泄露 / 爆破响应体积）。

    纯文件读、不依赖浏览器实例：HTTP 的 GET /auth/profiles 直接调它——以前那个
    端点为了列个清单先把浏览器拉起来，attach 模式下等于凭空弹一次授权请求。
    """
    root = profiles_dir()
    if not os.path.isdir(root):
        return {"ok": True, "profiles": [], "count": 0}
    items = []
    for fn in os.listdir(root):
        if not fn.endswith(".json"):
            continue
        data = _read_profile(fn[:-5])
        if data is None:
            items.append({"name": fn[:-5], "has_auth": False, "error": "parse_failed"})
            continue
        auth = data.get("auth") or {}
        items.append({
            "name": data.get("name", fn[:-5]),
            "has_auth": bool(auth.get("check")),
            "origin": auth.get("origin"),
            "updated_at": data.get("updated_at"),
        })
    items.sort(key=lambda x: x.get("updated_at") or "", reverse=True)
    return {"ok": True, "profiles": items, "count": len(items)}


class _UnknownCheckType(Exception):
    """profile 的 auth.check.type 不是三型规则之一。"""


class BrowserProxyAuth:
    """认证会话 / 命名 profile 管理方法。"""

    # ── profile 元信息 ────────────────────────────────────
    async def has_profile(self, name: str) -> dict:
        err = validate_profile_name(name)
        if err:
            return {"ok": False, "error": err}
        return {"ok": True, "name": name, "exists": os.path.isfile(profile_path(name))}

    async def list_profiles(self) -> dict:
        """列出所有 profile 元数据（实现在模块级 list_profiles：纯文件读，不依赖浏览器）。"""
        return list_profiles()

    async def delete_profile(self, name: str) -> dict:
        err = validate_profile_name(name)
        if err:
            return {"ok": False, "error": err}
        path = profile_path(name)
        if not os.path.exists(path):
            return {"ok": False, "error": f"profile '{name}' 不存在"}
        os.remove(path)
        emit({"type": "delete_profile", "name": name, "ok": True})
        return {"ok": True, "name": name}

    # ── profile 保存 / 加载 ────────────────────────────────
    async def save_profile(self, name: str, include_auth: bool = True) -> dict:
        """把当前活跃 context 的完整 storage_state 落盘为命名 profile。"""
        err = validate_profile_name(name)
        if err:
            return {"ok": False, "error": err}
        if not self._page or not getattr(self._page, "context", None):
            return {"ok": False, "error": "无活跃页面/context，无法导出会话状态"}
        try:
            state = await self._page.context.storage_state()
        except Exception as e:
            return {"ok": False, "error": f"导出 storage_state 失败: {str(e).splitlines()[0]}"}

        os.makedirs(profiles_dir(), exist_ok=True)
        path = profile_path(name)
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        # 保留旧 profile 的 created_at 与（include_auth=False 时）auth 块 → 支持「只刷新 token 不动判定规则」
        created_at = now
        auth_block = None
        old = _read_profile(name)
        if old:
            created_at = old.get("created_at", now)
            auth_block = old.get("auth")
        if include_auth and auth_block is None:
            # 尝试沿用当前活跃 profile 的 auth 规则
            active = self._active_profile_name()
            if active:
                ap = _read_profile(active)
                if ap:
                    auth_block = ap.get("auth")

        profile = {
            "name": name,
            "created_at": created_at,
            "updated_at": now,
            "auth": auth_block,
            "storage_state": {
                "cookies": state.get("cookies", []),
                "origins": state.get("origins", []),
            },
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(profile, f, ensure_ascii=False, indent=2)
        self._set_active_profile(name)
        emit({"type": "save_profile", "name": name, "ok": True,
              "cookies": len(state.get("cookies", [])), "origins": len(state.get("origins", []))})
        return {"ok": True, "name": name,
                "cookies": len(state.get("cookies", [])), "origins": len(state.get("origins", []))}

    async def load_profile(self, name: str, into: str = "new", navigate: bool = True) -> dict:
        """
        加载命名 profile 的登录态。

        :param into: "new"（默认，推荐）= 用 storage_state 新建隔离 context，原子注入
                     cookies+localStorage（含 httpOnly/Secure，最可靠）；
                     "current" = 注入当前活跃 page（add_cookies + goto(origin) + setItem + reload，
                     较慢且需同源，仅在不能丢当前 context 时用）。
        :param navigate: 加载后是否导航到 profile.auth.origin。
        """
        if into not in ("new", "current"):
            return {"ok": False, "error": "into 必须是 'new' 或 'current'"}
        data = _read_profile(name)
        if data is None:
            return {"ok": False, "error": f"profile '{name}' 不存在"}
        state = data.get("storage_state") or {"cookies": [], "origins": []}
        origin = (data.get("auth") or {}).get("origin")

        if into == "new":
            return await self._load_profile_isolated(name, state, origin, navigate)
        return await self._inject_profile_current(name, state, origin)

    async def _load_profile_isolated(self, name: str, state: dict, origin: Optional[str],
                                     navigate: bool) -> dict:
        """into="new"：建一个隔离 context，把 profile 的登录态原子注入（new_context 的
        storage_state，含 httpOnly / Secure，最可靠），操作目标切到它的新页上。建出来的
        context 以 profile 名为键（profile::<名字>），不随会话关闭。"""
        ctx_name = f"profile::{name}"
        if ctx_name in self._contexts or ctx_name in self._pages:
            return {"ok": False, "error": f"已存在隔离 profile 会话 '{ctx_name}'，请先 close_tab 再加载"}
        context_args = {"viewport": self.viewport, "storage_state": state}
        if getattr(self, "ignore_https_errors", False):
            context_args["ignore_https_errors"] = True
        if self.record_video_dir:
            context_args["record_video_dir"] = self.record_video_dir
        # 不继承 record_har_path：多 context 抢同一 HAR 文件会损坏
        try:
            context = await self._browser.new_context(**context_args)
        except Exception as e:
            return {"ok": False, "error": f"创建 context 失败: {str(e).splitlines()[0]}"}
        page = await self._register_page(context, ctx_name, label=f"profile:{name}")
        self._set_active_profile(name)
        if navigate and origin:
            # 新建的页要接住返回值再导航——以前这里用了一个不存在的名字 page，
            # NameError 被下面的 except 吞掉：默认路径（into="new"）从来没有真的
            # 导航到过 profile 的 origin，只在日志里留一行「导航失败」
            try:
                await page.goto(origin, wait_until="domcontentloaded")
            except Exception as e:
                log(f"load_profile 导航到 {origin} 失败（登录态已注入）: {e}")
        emit({"type": "load_profile", "name": name, "into": "new", "ok": True})
        return {"ok": True, "name": name, "into": "new", "context": ctx_name, "origin": origin}

    async def _inject_profile_current(self, name: str, state: dict, origin: Optional[str]) -> dict:
        """into="current"：把 profile 的登录态注入当前活跃页所在的 context。较慢且需同源
        （localStorage 只有在 origin 上才写得进去），仅在不能丢当前 context 时用。"""
        if not self._page:
            return {"ok": False, "error": "无活跃页面"}
        ctx = self._page.context
        try:
            await ctx.add_cookies(state.get("cookies", []))  # httpOnly / Secure 在此生效
            if origin:
                await self._page.goto(origin, wait_until="domcontentloaded")  # 必须同源才能写 localStorage
                for o in state.get("origins", []):
                    if o.get("origin") == origin:
                        for item in o.get("localStorage", []):
                            await self._page.evaluate(
                                "(a)=>localStorage.setItem(a[0],a[1])",
                                [item["name"], item["value"]],
                            )
                await self._page.reload(wait_until="networkidle")
        except Exception as e:
            return {"ok": False, "error": f"注入当前 context 失败: {str(e).splitlines()[0]}"}
        self._set_active_profile(name)
        self._cache_invalidate()
        emit({"type": "load_profile", "name": name, "into": "current", "ok": True})
        return {"ok": True, "name": name, "into": "current", "origin": origin}

    # ── 登录态检测 ────────────────────────────────────────
    async def check_auth(self, name: Optional[str] = None) -> dict:
        """
        判定登录态是否有效。

        :param name: 给定时，先把它 load 到隔离 context 再检测（不破坏当前活跃 page）；
                     不给时检测当前活跃 page（按其 profile 的 auth.check，或返回无判定规则）。
        """
        data, problem = await self._profile_to_check(name)
        if problem is not None:
            return problem
        auth = (data or {}).get("auth") or {}
        check = auth.get("check")
        if not check:
            return {"ok": True, "authenticated": False,
                    "reason": "profile 未定义 auth.check（仅是存储快照，无法判定登录态）"}
        if not self._page:
            return {"ok": False, "error": "无活跃页面"}
        await self._goto_origin(auth.get("origin"))
        try:
            authed = await self._run_auth_check(check)
        except _UnknownCheckType as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            return {"ok": False, "error": f"check_auth 执行失败: {str(e).splitlines()[0]}"}

        emit({"type": "check_auth", "name": name, "authenticated": authed, "ok": True})
        return {"ok": True, "name": name, "authenticated": authed, "method": check.get("type")}

    async def _profile_to_check(self, name: Optional[str]) -> tuple:
        """判定登录态要用的 profile 数据，返回 (数据, None) 或 (None, 给调用方的失败结果)。

        给了 name：先把那个 profile 备好——已加载就切过去判定（避免重复 load 触发
        「已存在会话」报错；_page 按 contextvar 取当前标签页，切换 tab 即可），没加载就
        加载进它自己的隔离 context（不破坏当前活跃页）。没给 name：当前页的 active profile。
        """
        if not name:
            active = self._active_profile_name()
            return (_read_profile(active) if active else None), None
        err = validate_profile_name(name)
        if err:
            return None, {"ok": False, "error": err}
        data = _read_profile(name)
        if data is None:
            return None, {"ok": False, "error": f"profile '{name}' 不存在"}
        ctx_name = f"profile::{name}"
        if ctx_name in self._pages:
            self._set_current_tab(ctx_name)
            self._set_active_profile(name)
            self._cache_invalidate()
        else:
            loaded = await self.load_profile(name, into="new", navigate=False)
            if not loaded.get("ok"):
                return None, loaded
        return data, None

    async def _goto_origin(self, origin: Optional[str]) -> None:
        """确保在 origin 上，JS / URL / cookie 读取才一致；打不开也不影响判定。"""
        if origin and not self._page.url.startswith(origin.rstrip("/")):
            try:
                await self._page.goto(origin, wait_until="domcontentloaded")
            except Exception:
                pass

    async def _run_auth_check(self, check: dict) -> bool:
        """按 auth.check 判定是否已登录。三型规则：js（页面上求值）、url_pattern（地址匹配
        pattern）、cookie_exists（指定名字的 cookie 存在且没过期，可再限定 domain）；
        negative 为真时结果取反。规则类型不认识时抛 _UnknownCheckType。"""
        ctype = check.get("type")
        if ctype == "js":
            return bool(await self._page.evaluate(check["script"]))
        if ctype == "url_pattern":
            hit = bool(re.search(check["pattern"], self._page.url))
        elif ctype == "cookie_exists":
            hit = await self._has_valid_cookie(check["name"], check.get("domain"))
        else:
            raise _UnknownCheckType(f"未知 auth.check.type: {ctype}（支持 js / url_pattern / cookie_exists）")
        return (not hit) if check.get("negative") else hit

    async def _has_valid_cookie(self, name: str, domain: Optional[str]) -> bool:
        """指定名字的 cookie 存在且没过期（expires=-1 是会话 cookie，视为有效）；给了 domain
        时还要求它落在 cookie 的 domain 里。"""
        cookies = await self._page.context.cookies()
        now = time.time()
        return any(
            c.get("name") == name
            and (not domain or domain in c.get("domain", ""))
            and (c.get("expires", -1) == -1 or c.get("expires", 0) >= now)
            for c in cookies
        )

    async def ensure_auth(self, name: Optional[str] = None,
                          login_commands: Optional[list] = None) -> dict:
        """
        确保处于已登录状态（name 是已有的 profile 时）：
        1. check_auth 通过 → 直接复用；
        2. 否则执行 login_commands（复用 _dispatch，所以 navigate/fill_form/detect_captcha
           等任何现有命令都能当登录流程）；
        3. 再 check；通过则 save_profile 落盘。判定与登录命令都在 profile 自己的
           隔离 context 里的那一页上。
        name 不给时只执行 login_commands（当前页上）。profile 不存在时什么都不做：
        没有 profile 就没有 auth.check，判不了登录态——见 ensure_auth_blocker。
        """
        blocked = ensure_auth_blocker(name)
        if blocked:
            return blocked
        if name:
            res = await self.check_auth(name)
            if res.get("authenticated"):
                return {"ok": True, "name": name, "result": "reused", "detail": res}

        if login_commands:
            for cmd in login_commands:
                await self._dispatch(cmd)

        res = await self.check_auth()
        if name:
            if res.get("authenticated"):
                await self.save_profile(name)
                return {"ok": True, "name": name, "result": "fresh", "detail": res}
            return {"ok": False, "name": name, "result": "unauthenticated", "detail": res}
        return {"ok": True, "result": "login_executed", "login_steps": len(login_commands or []),
                "detail": res}
