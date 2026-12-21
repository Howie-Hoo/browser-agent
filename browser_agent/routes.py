#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HTTP 处理函数 — 把已通过入口校验（http_guard）的请求翻译成对运行态与执行层的调用。

职责边界：
- 这里不做业务：浏览器与会话的逻辑在 app_state，命令执行在 executor，关停在 shutdown；
  处理函数只负责取请求体、调用、把结果包成报文。
- 业务端点恒返 200（成败看 ok 字段）；协议级拒绝（来源校验 400/403/415、关停实例门
  409）才用真实状态码。
- 请求体经 read_body 取到的就是入口校验并归一过的那一份。
"""
from __future__ import annotations

import asyncio
import json
import os

from aiohttp import web

from . import SERVICE_NAME as _SERVICE_NAME
from . import __version__ as _VERSION
from . import app_state
from . import executor
from . import instance
from . import logs
from . import site_patterns
from . import user_data
from .config import ATTACH, ConfigError, resolve_config
from .http_guard import VALIDATED_BODY
from .proxy_auth import ensure_auth_blocker
from .run_check import CHECK_TYPES
from .logs import service as _log   # 服务日志：stdout + 全生命周期日志文件（单点实现在 logs）
from .utils import AUTO_NAV_TIMEOUT_MS, failure_reason, report_dir


async def handle_stream(request: web.Request) -> web.Response:
    response = web.StreamResponse(headers={
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
    })
    await response.prepare(request)
    app_state.STATE.stream_clients.add(response)
    try:
        while True:
            await asyncio.sleep(1)
    except asyncio.CancelledError:
        pass
    finally:
        app_state.STATE.stream_clients.discard(response)
    return response

async def handle_macro_save(request: web.Request) -> web.Response:
    body = await read_body(request)
    name = body.get("name")
    commands = body.get("commands", [])
    if not name or not commands:
        return json_response({"ok": False, "error": "需要 name 和 commands 字段"})
    app_state.STATE.macros[name] = commands
    return json_response({"ok": True, "name": name, "steps_count": len(commands)})

async def handle_macro_list(request: web.Request) -> web.Response:
    return json_response({"ok": True, "macros": {k: len(v) for k, v in app_state.STATE.macros.items()}})

async def handle_macro_run(request: web.Request) -> web.Response:
    body = await read_body(request)
    name = body.get("name")
    if name not in app_state.STATE.macros:
        return json_response({"ok": False, "error": f"宏 '{name}' 不存在"})
    sid = _sid_from_body(body)
    try:
        await app_state.STATE.ensure_session(sid, str(body.get("owner") or ""),
                                   context_mode=body.get("context") or "isolated")
    except Exception as e:
        return json_response({"ok": False, "error": f"浏览器启动失败: {e}"})
    async with app_state.STATE.session_batch(sid) as ok:
        if not ok:
            return json_response({"ok": False, "error": ok.error})   # 排队超时 / 等锁期间会话被关掉
        try:
            report = await executor.execute_commands(app_state.STATE.macros[name], report_dir(), session_id=sid)
        except Exception:
            return json_response({"ok": False, "error": executor.crash_report("宏执行")})
    return json_response(report)

async def handle_status(request: web.Request) -> web.Response:
    return json_response(_status_snapshot())


def _status_snapshot() -> dict:
    """/status 的报文：服务身份、浏览器、会话与回收参数的当前值。浏览器连着但还没有任何
    会话开过页时 current_url 为 null（标签页到用的时候才开）。"""
    state = app_state.STATE
    browser_active = state.proxy is not None and state.proxy.is_browser_open()
    try:
        sites = site_patterns.list_patterns()
    except Exception:
        sites = {"patterns": []}
    resp = {**_service_status(browser_active), **_browser_status(browser_active)}
    # 前置检查输出站点经验列表（带别名：用户说「小红书」也能对上
    # xiaohongshu.com，选入口前就能 read_site 取先验——SKILL.md 契约）
    resp["site_patterns"] = [
        {"domain": p["domain"], "aliases": (p.get("aliases") or [])[:5]}
        for p in sites.get("patterns", [])
    ]
    resp["user_data_dir"] = user_data.data_dir()
    if browser_active:
        attach_info = getattr(state.proxy, "_attach_info", None)
        if attach_info:
            resp["attach"] = attach_info
    return resp


def _service_status(browser_active: bool) -> dict:
    """服务身份、当前生效的配置与会话 / 回收参数。"""
    state = app_state.STATE
    effective = state.effective_config()
    return {
        "service": _SERVICE_NAME,
        "version": _VERSION,
        "status": "running",
        # 服务实例身份：客户端/维护操作据此确认连的是同一实例；revision 为
        # 核心源码指纹——升级代码后旧服务仍在跑可被识别（升级需重启生效）
        "instance_id": instance.INSTANCE_ID,
        "pid": os.getpid(),
        "started_at": instance.STARTED_AT,
        "revision": instance.REVISION,
        "maintenance": state.maintenance,
        "browser_active": browser_active,
        "browser_mode": state.config.get("mode", "managed"),
        "session_id": state.session_id,
        # 浏览器连着但还没有任何会话开过页时为 null（标签页到用的时候才开）
        "current_url": (state.proxy.current_url or None) if browser_active else None,
        # 实例级字段报**当前生效**的值：浏览器在跑就是它启动时采用的那一套（请求带入的
        # 实例级配置只作用于那一次冷启动），否则是服务级配置
        "base_url": effective["base_url"],
        "headless": effective["headless"],
        "port": state.config["port"],
        "sessions": state.sessions_info(),
        "active_batches": state.inflight,
        "queue_timeout_sec": app_state.QUEUE_TIMEOUT_SEC,
        "idle_shutdown_sec": state.effective_idle_sec(),
        "tab_idle_sec": app_state.TAB_IDLE_SEC,
    }


def _browser_status(browser_active: bool) -> dict:
    """浏览器的连接状态、最近一次启动失败的原因、配置来源与日志位置。"""
    state = app_state.STATE
    return {
        # 浏览器连接中（attach ≈ 等待用户在浏览器点「允许」）：client 据此提示
        "browser_starting": state.browser_starting,
        # 最近一次浏览器启动失败的原因（None = 没有失败在身）：client 的 start 据此
        # 如实报告，agent 不必去翻服务日志
        "browser_error": state.browser_error,
        # 配置来源：有配置文件时给出路径；headless_auto 表示无头不是用户设的
        "config_file": state.config.get("config_file", ""),
        "headless_auto": bool(state.config.get("headless_auto", False)),
        "sandbox": state.proxy.sandbox_info() if browser_active else None,
        # 全生命周期日志文件（client 失败时把路径带给用户/agent 排障）
        "log_file": logs.log_path(state.config["port"]),
    }


# /session/start 可带入的实例级配置（只影响浏览器启动；浏览器运行期间固定）
INSTANCE_KEYS = ("base_url", "headless", "slow_mo", "viewport_w", "viewport_h")


async def handle_session_start(request: web.Request) -> web.Response:
    """启动/获取会话 — 单 Chromium 多会话模型。

    浏览器未运行则拉起——此时请求体里的实例级配置（INSTANCE_KEYS）生效，但**只作用于
    这一次冷启动**，不写服务级配置；浏览器已在运行则在其上为本会话开 context，这些值
    不生效，响应以 `ignored` + `warning` 如实列出没被采用的键（要改先关掉浏览器）。
    context=isolated（默认，cookie/storage 互不干扰）或 context=user（共享 default
    context；attach 模式即用户真实 profile，登录态免费，关闭时只关自建标签页）。
    多任务命令批按会话并行（同会话内串行保序）。
    """
    body = await read_body(request)
    sid = _sid_from_body(body)
    context_mode = body.get("context") or "isolated"
    requested = {k: body[k] for k in INSTANCE_KEYS if k in body}
    try:
        sess, created, applied = await app_state.STATE.ensure_session(
            sid, str(body.get("owner") or ""), context_mode=context_mode, launch=requested)
    except Exception as e:
        return json_response({"ok": False, "error": f"浏览器启动失败: {e}"})
    if sess is None:
        return json_response({"ok": False, "error": "会话创建失败"})
    app_state.STATE.switch_to_session(sid)
    effective = app_state.STATE.effective_config()
    resp = {
        "ok": True,
        "session_id": sid,
        "created": created,
        "context_mode": sess.context_mode,
        "base_url": effective["base_url"],
        "headless": effective["headless"],
        "active_sessions": len(app_state.STATE.sessions),
    }
    if not applied:
        # 与**正在运行的那个浏览器**实际采用的配置比，而不是与服务级配置比：
        # 值本来就一致就不算被忽略
        ignored = {k: v for k, v in requested.items() if effective.get(k) != v}
        if ignored:
            resp["ignored"] = sorted(ignored)
            resp["warning"] = ("浏览器已在运行，实例级配置在其存活期间固定：本次传入的 "
                               f"{' / '.join(sorted(ignored))} 未生效（先 shutdown 再带参启动才能改）")
    return json_response(resp)



async def handle_session_reset(request: web.Request) -> web.Response:
    """重置会话页面（当前会话 context 内新开 page，cookie/storage 一并清空）。"""
    body = await read_body(request)
    sid = _sid_from_body(body)
    async with app_state.STATE.session_batch(sid, control=True) as ok:
        if not ok:
            return json_response({"ok": False, "error": ok.error})   # 会话忙
        try:
            err = await app_state.STATE.reset_session_page(sid)
            if err:
                return json_response({"ok": False, "error": err})
            return json_response({"ok": True, "session_id": sid})
        except Exception as e:
            return json_response({"ok": False, "error": str(e)})


async def handle_session_stop(request: web.Request) -> web.Response:
    """关闭单个会话（只关自己的 context；最后一个会话关闭时顺带关浏览器，HTTP 服务保留）。"""
    body = await read_body(request)
    sid = _sid_from_body(body)
    async with app_state.STATE.session_batch(sid, control=True) as ok:
        if not ok:
            return json_response({"ok": False, "error": ok.error})   # 会话忙
        try:
            res = await app_state.STATE.close_session(sid)
            res["message"] = "会话已关闭" + ("，浏览器随之关闭（最后一个会话）" if res.get("browser_shutdown") else "，浏览器仍在运行（其他会话活跃）")
            return json_response(res)
        except Exception as e:
            return json_response({"ok": False, "error": str(e)})


async def handle_session_refresh(request: web.Request) -> web.Response:
    """清除当前会话的 cookies + localStorage/sessionStorage，保留浏览器实例。"""
    body = await read_body(request)
    sid = _sid_from_body(body)
    try:
        proxy = app_state.STATE.proxy
        if not proxy or sid not in app_state.STATE.sessions or not app_state.STATE.switch_to_session(sid):
            return json_response({"ok": False, "error": "无活跃页面"})
        async with app_state.STATE.session_batch(sid, control=True) as ok:
            if not ok:
                return json_response({"ok": False, "error": ok.error})
            if sid not in app_state.STATE.sessions:
                # 排在 /session/stop 后面拿到锁：会话已经不在了，它的路由可能还钉在
                # 用户的一个标签页上——不清任何东西
                return json_response({"ok": False,
                                      "error": f"会话 '{sid}' 已关闭：等锁期间被 /session/stop 关掉，没有清除任何东西"})
            # 守卫在锁内做：拿到锁之前，这个会话的操作目标可能已经被它自己的前一批换掉
            # （比如换成了收养的用户标签页）——按换掉之后的页判，才拦得住对用户日常
            # 浏览器上下文的清除
            refusal = app_state.STATE.shared_context_refusal(sid)
            if refusal:
                return json_response({
                    "ok": False,
                    "error": refusal,
                    "ai_hint": "需要干净环境时改用隔离会话（session/start 传 context=isolated）",
                })
            await proxy._clear_live_storage()
            app_state.STATE.sessions[sid].touch()
            _log(f"会话 {sid} 已刷新（cookies + storage 已清除）")
            return json_response({"ok": True, "session_id": sid})
    except Exception as e:
        return json_response({"ok": False, "error": str(e)})


# 维护态统一拒绝：关停排水期不收变更类请求；开放路由白名单与
# AGENTS.md / command-reference 契约一致（/status /sites /macro/list /attach/*，
# 以及 /shutdown——排水中同 instance_id 的重试应得到 ok:true 而非误报失败，
# 身份校验在 handler 内先于一切）。
# 策略在此编码一次——新端点默认受保护，无需逐处粘贴守卫
_MAINTENANCE_OPEN = {"/", "/status", "/stream", "/sites", "/macro/list",
                     "/attach/discover", "/attach/select", "/shutdown"}


@web.middleware
async def maintenance_middleware(request, handler):
    if app_state.STATE.maintenance and request.path not in _MAINTENANCE_OPEN:
        return json_response({"ok": False, "maintenance": True,
                      "error": "服务正在关停（排水排除在途命令批），请稍后重试"})
    return await handler(request)


async def handle_run(request: web.Request) -> web.Response:
    # 请求体形状由入口的 json_body_guard 按路由 schema 校验过：commands 必为
    # 非空命令对象数组，字段都是已知键（不认识的字段 / 类型不对已在入口 400）
    body = await read_body(request)
    commands = body["commands"]
    sid = _sid_from_body(body)
    try:
        await app_state.STATE.ensure_session(sid, str(body.get("owner") or ""),
                                   context_mode=body.get("context") or "isolated")
    except Exception as e:
        return json_response({"success": False, "ok": False, "error": f"浏览器启动失败: {e}"})
    async with app_state.STATE.session_batch(sid) as ok:
        if not ok:
            return json_response({"success": False, "ok": False, "error": ok.error})   # 排队超时 / 等锁期间会话被关掉
        # 锁内重钉已由 session_batch 完成（前一批可能换了页）。页面不在这里开：
        # 执行层到第一条用到页面的命令才在会话里开页，空白页的自动导航也在那里做
        try:
            report = await executor.execute_commands(
                commands, report_dir(),
                compact=body.get("compact", False),
                generate_report=body.get("report", True),
                session_id=sid,
            )
            return json_response(report)
        except Exception:
            return json_response({"success": False, "ok": False, "error": executor.crash_report("命令批")})


async def handle_check(request: web.Request) -> web.Response:
    body = await read_body(request)
    if not body:
        body = {}
    check_type = body.get("type", "full")
    if check_type not in CHECK_TYPES:       # 先校验：请求被拒不登记会话，更不开页
        return json_response({"success": False, "ok": False,
                              "error": f"未知类型: {check_type}，可用: {sorted(CHECK_TYPES)}"})

    sid = _sid_from_body(body)
    try:
        await app_state.STATE.ensure_session(sid, str(body.get("owner") or ""),
                                   context_mode=body.get("context") or "isolated")
    except Exception as e:
        return json_response({"success": False, "ok": False, "error": f"浏览器启动失败: {e}"})
    async with app_state.STATE.session_batch(sid) as ok:
        if not ok:
            return json_response({"success": False, "ok": False, "error": ok.error})
        try:
            # 检验要读页面：会话还没有页就在这里开（空白页先导航到 base_url）
            sess = app_state.STATE.sessions.get(sid)
            tab = await app_state.STATE.ensure_page(sess) if sess is not None else None
            if tab is None:
                return json_response({"success": False, "ok": False, "error": f"会话 '{sid}' 无可用页面"})
            if app_state.STATE.page_is_blank(tab):
                # 空白页先尽量导航到 base_url：打不开就在空白页上检验（与启动导航同一口径，
                # base_url 没起不该让检验报崩溃）
                try:
                    await asyncio.wait_for(
                        app_state.STATE.proxy.navigate(
                            app_state.STATE.effective_config()["base_url"], "load"),
                        timeout=AUTO_NAV_TIMEOUT_MS / 1000)
                except Exception as e:
                    _log(f"检验前的 base_url 导航失败，在空白页上检验: {failure_reason(e)}")
            report = await executor.execute_check(check_type, report_dir(), session_id=sid)
            return json_response(report)
        except Exception:
            return json_response({"success": False, "ok": False, "error": executor.crash_report("检验")})


def json_response(data: dict, status: int = 200) -> web.Response:
    """业务报文恒返 200（成败看 ok 字段）——避免中间层代理把 5xx 当网关故障掐断。

    status 参数只供**协议级拒绝**（来源校验 403/415、关停实例门 409）使用；
    业务失败一律 200 + ok:false，不传 4xx/5xx。分工：协议层拒绝看状态码，
    业务层成败看 ok。
    """
    if "ok" not in data:
        data["ok"] = data.get("success", True)
    return web.Response(
        text=json.dumps(data, ensure_ascii=False, indent=2),
        status=status,
        content_type="application/json",
    )


async def read_body(request: web.Request) -> dict:
    # 入口中间件校验并归一过的请求体（已按路由 schema 校验、丢掉了 null 可选字段）
    validated = request.get(VALIDATED_BODY) if hasattr(request, "get") else None
    if isinstance(validated, dict):
        return validated
    # 没经过中间件（直调处理函数的测试替身、或请求没有 body）：自己读。
    # 直接 read()（aiohttp 缓存请求体）：不能先看 can_read_body——中间件读过之后
    # 流已到末尾，那个属性恒为 False，会误判成「没有请求体」
    raw = await request.read()
    if not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except Exception as e:
        _log(f"解析请求体 JSON 失败（{request.path}）: {e}")
        return {}


def _sid_from_body(body: dict) -> str:
    """请求归属的会话；不带 session_id 的旧客户端归入 default 会话（向后兼容）。"""
    sid = str(body.get("session_id") or "").strip()
    return sid or app_state.DEFAULT_SESSION


# ─────────────────────────────────────────────────────────
# 认证会话端点（profile 管理）
# ─────────────────────────────────────────────────────────
async def handle_auth_profiles(request: web.Request) -> web.Response:
    """GET /auth/profiles — 列出所有 profile 元数据。纯文件读，不拉浏览器也不加锁：
    先 ensure_proxy() 的话，attach 模式下为了列个清单就凭空触发一次授权请求。"""
    from .proxy_auth import list_profiles
    try:
        return json_response(await asyncio.to_thread(list_profiles))
    except Exception as e:
        return json_response({"ok": False, "error": f"读取 profile 清单失败: {e}"})


async def handle_auth_ensure(request: web.Request) -> web.Response:
    """POST /auth/ensure {profile, login_commands} — 确保已登录，失效时执行登录命令并落盘。"""
    body = await read_body(request)
    profile_name = body.get("profile")
    # 先校验：请求注定达不到目的（profile 名不合法、profile 不存在）时不登记会话，
    # 更不开页——开了也只是一张留在用户 default context 里的空白页
    blocked = ensure_auth_blocker(profile_name)
    if blocked:
        return json_response(blocked)
    sid = _sid_from_body(body)
    try:
        await app_state.STATE.ensure_session(sid, str(body.get("owner") or ""),
                                   context_mode=body.get("context") or "isolated")
    except Exception as e:
        return json_response({"ok": False, "error": f"浏览器启动失败: {e}"})
    async with app_state.STATE.session_batch(sid) as ok:
        if not ok:
            return json_response({"ok": False, "error": ok.error})
        if not profile_name:
            # 不带 profile：登录命令在会话自己的页上跑，还没有页就在这里开。带 profile 时
            # 判定与登录命令都在 profile 自己的隔离 context 里——不为这个请求开页
            # （attach 的 default 会话里，开了就是留在用户浏览器里的一张空白页）
            sess = app_state.STATE.sessions.get(sid)
            tab = await app_state.STATE.ensure_page(sess) if sess is not None else None
            if tab is None:
                return json_response({"ok": False, "error": f"会话 '{sid}' 无可用页面"})
        try:
            res = await app_state.STATE.proxy.ensure_auth(profile_name, body.get("login_commands"))
        except Exception:                    # 意外崩溃：traceback 落服务日志，调用方拿一行原因（与 /run 同一口径）
            res = {"ok": False, "error": executor.crash_report("登录确保")}
    return json_response(res)


# ─────────────────────────────────────────────────────────
# 站点经验端点（纯文件操作，无需浏览器）
# ─────────────────────────────────────────────────────────
async def handle_sites_list(request: web.Request) -> web.Response:
    """GET /sites — 已积累的站点经验列表。"""
    return json_response(site_patterns.list_patterns())


async def handle_site_get(request: web.Request) -> web.Response:
    """GET /site?domain=（或 ?url=）— 匹配并返回站点经验全文。"""
    target = request.query.get("domain") or request.query.get("url") or ""
    if not target:
        return json_response({"ok": False, "error": "需要 domain 或 url 查询参数"})
    return json_response(site_patterns.match_site(target))


async def handle_site_write(request: web.Request) -> web.Response:
    """POST /site {domain, aliases?, platform?, patterns?, pitfalls?} — 追加站点经验（带日期）。"""
    body = await read_body(request)
    domain = body.get("domain") or body.get("url")
    if not domain:
        return json_response({"ok": False, "error": "需要 domain 字段"})
    try:
        res = site_patterns.write_pattern(
            domain,
            aliases=body.get("aliases"),
            platform=body.get("platform"),
            patterns=body.get("patterns"),
            pitfalls=body.get("pitfalls"),
        )
    except Exception as e:
        # 恒 200 契约：任何异常转为结构化失败（如 aliases 传了不可迭代对象）
        return json_response({"ok": False, "error": f"写入失败: {str(e).splitlines()[0]}"})
    # 写入日志由 write_pattern 单点落（命令批与 HTTP 两条入口同一份，不双记）
    return json_response(res)


# ─────────────────────────────────────────────────────────
# 附着偏好端点（attach 模式）
# ─────────────────────────────────────────────────────────
async def handle_attach_select(request: web.Request) -> web.Response:
    """POST /attach/select {attach_dir | cdp_endpoint | forget} — 保存/清除附着偏好。

    偏好落 ~/.browser-agent/attach.env；服务需重启（shutdown 后自动拉起）才按新偏好连接。
    目录校验走 browser_attach.validate_attach_dir 单点（与 client.attach 同源）；
    发现类文件 IO/TCP 一律下线程，不占事件循环。
    """
    from . import browser_attach
    body = await read_body(request)
    if body.get("forget"):
        browser_attach.save_preference(attach_dir="", cdp_endpoint="")
        return json_response({"ok": True, "message": "附着偏好已清除；下次启动按配置文件 / 环境变量"
                                             "指定的模式（都没写就是 managed 模式）"})
    attach_dir = body.get("attach_dir") or ""
    cdp_endpoint = body.get("cdp_endpoint") or ""
    if not attach_dir and not cdp_endpoint:
        return json_response({
            "ok": False,
            "error": "需要 attach_dir 或 cdp_endpoint（或 forget: true 清除偏好）",
            "candidates": await asyncio.to_thread(browser_attach.discover_browsers),
        })
    if attach_dir:
        res = await asyncio.to_thread(browser_attach.validate_attach_dir, attach_dir)
        if not res.get("ok"):
            return json_response(res)
        attach_dir = res["dir"]
    res = browser_attach.save_preference(attach_dir=attach_dir, cdp_endpoint=cdp_endpoint)
    # 如实说明重启后到底会连谁：配置文件 / 环境变量显式指定的模式与目标优先于偏好
    res["message"] = await asyncio.to_thread(_attach_select_message, attach_dir or cdp_endpoint)
    return json_response(res)


def _attach_select_message(target: str) -> str:
    """保存偏好后重启服务会不会按它连接——按配置优先级说，别让人以为存了就一定生效。"""
    try:
        cfg = resolve_config()
    except ConfigError as e:
        return f"偏好已保存，但当前配置有误（{e}）——修正后重启服务才连得上"
    explicit = cfg.attach_dir or cfg.cdp_endpoint
    if cfg.mode == ATTACH and explicit == target:
        return "偏好已保存；重启服务后按它连接（POST /shutdown 后下次请求自动拉起）"
    if cfg.mode == ATTACH:
        return (f"偏好已保存，但重启后不会按它连接：配置文件 / 环境变量显式指定了另一个"
                f"目标（{explicit}），显式配置优先于偏好")
    return (f"偏好已保存，但重启后不会进入 attach 模式：配置文件 / 环境变量显式指定了 "
            f"mode={cfg.mode}，显式配置优先于偏好")


async def handle_attach_discover(request: web.Request) -> web.Response:
    """GET /attach/discover — 列出本机可附着的浏览器（含远程调试开关状态）。"""
    from . import browser_probe
    # 根目录 readdir + 逐项 stat 是文件 IO：下线程，不占事件循环
    return json_response(await asyncio.to_thread(browser_probe.discover_payload))


# ─────────────────────────────────────────────────────────
# 实例记录（pid / 端口 / 实例 id / 浏览器树）——落 ~/.browser-agent/run/<端口>.json
