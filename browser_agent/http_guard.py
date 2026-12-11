#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
本机 HTTP API 来源校验 — 让「绑 127.0.0.1」真正等于「仅本机可用」。

绑定回环只挡住了外网直连，挡不住两类本机攻击面（沙箱实测命中）：
- **跨站简单请求（CSRF）**：任意网页可用 `fetch(..., {mode:'no-cors'})` 发
  Content-Type 为 text/plain 的 POST——浏览器不预检、服务端 `request.json()`
  照样解析。attach + context=user 时 default 会话跑在用户真实登录态里，
  等于把一个已登录标签页的控制权交给了任意网页。
- **DNS rebinding**：不校验 Host 时，攻击者域名重绑定到 127.0.0.1 后即同源，
  响应可读，API 全量暴露。

三条规则（判定为纯函数，便于单测；中间件只做套用与打点）：
1. **Host 白名单**：必须是本机回环主机名（带不带 :port 均可）。
2. **拒绝一切带 Origin 的请求**：本服务的合法客户端（httpx/curl/Python）
   从不发 Origin；带 Origin = 来自浏览器页面。
3. **带 body 的请求必须 application/json**：非简单 content-type 会强制浏览器
   发 CORS 预检，服务无 CORS 头即被拦——这是 CSRF 的机制性防御，不止靠规则 2。

请求体校验（第二条中间件 json_body_guard，判定同样是纯函数）：
4. **带 body 的 JSON 请求顶层必须是对象**：解析失败、或顶层是数组 / 字符串 /
   数字 / null 一律 400。处理函数按对象取字段，这类请求体以前会以
   AttributeError 砸穿处理函数变成 500——破坏「业务端点恒返 200」的契约，
   也让调用方拿到一页无意义的 traceback 而不是一句原因。
5. **字段按路由 schema 校验**（ROUTE_SCHEMAS）：不认识的字段、类型不对、缺
   必填字段一律 400，并写明是哪个字段、应为哪种类型；类型对、内容不对的（命令
   数组里某一条不是命令对象、枚举取值不在可选项里、配置项超出范围、地址不带
   协议头）再说明具体是哪里不对。入口校验完，处理函数拿到的就是可信形状，不必
   在每个端点里各写一遍防御。

协议级拒绝不走「恒返 200」业务契约（用 400/403/415），便于运维侧一眼区分
「请求根本不该进来」与「业务执行失败」。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable, Optional, Tuple

import aiohttp.web as web

from . import config
from . import logs
from . import utils
from .run_check import CHECK_TYPES

# 回环主机名（Host 头可带 :port；端口写法由客户端决定，不参与判定）
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}


def _strip_port(host: str) -> str:
    """去掉 Host 头里的 :port（IPv6 的 [::1]:port 形态单独处理）。"""
    if host.startswith("["):
        return host.split("]", 1)[0] + "]"
    return host.split(":", 1)[0]


def guard_rejection(host: str, origin: str, content_type: str,
                    has_body: bool) -> Optional[Tuple[int, str, str]]:
    """纯判定：请求是否应被拒。返回 (status, error, reason) 或 None（放行）。

    - host：Host 头原值（aiohttp request.host；HTTP/1.0 可能缺省 → 空串放行）
    - origin：Origin 头值，无则空串
    - content_type：Content-Type 头值，无则空串
    - has_body：是否有请求体
    """
    if host:
        bare = _strip_port(host.strip().lower())
        if bare not in _LOOPBACK_HOSTS:
            return (403, f"拒绝非本机 Host: {host}", "bad-host")
    if origin:
        return (403, f"拒绝携带 Origin 的请求（浏览器页面不是本服务的客户端）: {origin}",
                "browser-origin")
    if has_body and not content_type.lower().startswith("application/json"):
        return (415, f"带请求体的调用必须 application/json（当前: {content_type or '未声明'}）",
                "content-type")
    return None


@web.middleware
async def request_guard(request: web.Request, handler):
    """aiohttp 中间件：来源校验（在维护态中间件之前，最先执行）。"""
    rejection = guard_rejection(
        host=request.host,
        origin=request.headers.get("Origin", ""),
        content_type=request.headers.get("Content-Type", ""),
        has_body=request.can_read_body,
    )
    if rejection is not None:
        status, error, reason = rejection
        # 与其他生命周期事件一致：文件 + 服务控制台各一份（拒绝该被看见）
        print(f"[防护] 来源校验拒绝 {reason}: {request.method} {request.path}", flush=True)
        logs.log(f"HTTP 来源校验拒绝: {reason} | {request.method} {request.path} "
                 f"host={request.host} origin={request.headers.get('Origin', '')}", "warning")
        return web.json_response(
            {"ok": False, "error": error, "rejected": reason}, status=status)
    return await handler(request)


# ── 请求体字段 schema（按路由）────────────────────────────
# 入口一次校验完，处理函数拿到的就是可信形状：字段齐不齐、类型对不对在这里
# 统一报 400，而不是让坏请求体以 AttributeError / KeyError / TypeError 砸穿处理函数。

@dataclass(frozen=True)
class Field:
    """请求体字段规格：类型说明（报错时展示）、判定、是否必填。

    detail 可选：判定不过时把「具体哪里不对」说完整，返回空串则退回通用的
    「收到「某类型」」——留给「类型对、内容不对」的字段：命令数组里某一条不合格时，
    只说「收到「数组」」等于什么都没说；枚举、取值范围、地址格式同理。detail 只说
    位置与形状，不回显请求体内容。
    """
    typ: str
    check: Callable[[Any], bool]
    required: bool = False
    detail: Optional[Callable[[Any], str]] = None


def Str() -> Field:
    return Field("字符串", lambda v: isinstance(v, str))


def Bool() -> Field:
    return Field("布尔值", lambda v: isinstance(v, bool))


def Enum(*values: str) -> Field:
    return Field(" / ".join(values), lambda v: v in values,
                 detail=lambda v: f"取值不在上面的可选项里（收到{utils.json_type_name(v)}）")


def _is_commands(value: Any) -> bool:
    return isinstance(value, list) and not utils.commands_problem(value)


def _commands_detail(value: Any) -> str:
    """命令数组不合格时的具体原因。不是数组时返回空串：用通用的类型报文就够了。"""
    if not isinstance(value, list):
        return ""
    if not value:
        return "收到「空数组」——命令批至少要有一条命令"
    return f"收到「数组」，其中{utils.commands_problem(value)}"


def Commands(*, nonempty: bool = False, required: bool = False) -> Field:
    """命令对象数组（每项是带非空字符串 action 的对象）。nonempty：空批次没有意义（/run）。"""
    if nonempty:
        return Field("非空的命令对象数组（每项是带非空字符串 action 的对象）",
                     lambda v: bool(v) and _is_commands(v), required=required, detail=_commands_detail)
    return Field("命令对象数组（每项是带非空字符串 action 的对象）", _is_commands,
                 required=required, detail=_commands_detail)


def StrOrStrList() -> Field:
    return Field("字符串或字符串数组",
                 lambda v: isinstance(v, str) or (isinstance(v, list) and all(isinstance(i, str) for i in v)))


def Configured(field: str) -> Field:
    """与配置项同规则的字段（类型、取值范围与「取值不对时补的那句」都取自
    config.FIELDS——同一份规格，配置文件与请求体不会一边放宽一边收紧）。"""
    spec = config.FIELDS[field]
    return Field(spec.typ, spec.check, detail=spec.detail)


_SESSION = {"session_id": Str(), "owner": Str(), "context": Enum("isolated", "user")}
# /session/start 的实例级配置：与配置文件里的同名项同一份规格
_INSTANCE = {name: Configured(name) for name in
             ("base_url", "headless", "slow_mo", "viewport_w", "viewport_h")}

ROUTE_SCHEMAS: dict = {
    ("POST", "/run"): {
        "commands": Commands(nonempty=True, required=True),
        "compact": Bool(), "report": Bool(), **_SESSION,
    },
    ("POST", "/check"): {"type": Enum(*CHECK_TYPES), **_SESSION},
    ("POST", "/session/start"): {**_INSTANCE, **_SESSION},
    ("POST", "/session/reset"): dict(_SESSION),
    ("POST", "/session/refresh"): dict(_SESSION),
    ("POST", "/session/stop"): dict(_SESSION),
    ("POST", "/macro/save"): {"name": Str(), "commands": Commands()},
    ("POST", "/macro/run"): {"name": Str(), **_SESSION},
    ("POST", "/site"): {"domain": Str(), "url": Str(), "aliases": StrOrStrList(),
                        "platform": StrOrStrList(), "patterns": StrOrStrList(),
                        "pitfalls": StrOrStrList()},
    ("POST", "/attach/select"): {"attach_dir": Str(), "cdp_endpoint": Str(), "forget": Bool()},
    ("POST", "/auth/ensure"): {"profile": Str(), "login_commands": Commands(),
                               "into": Enum("new", "current"), **_SESSION},
    # instance_id 不设必填：缺省 / 失配由关停实例门自己回 409（那是它的契约）
    ("POST", "/shutdown"): {"instance_id": Str()},
}

# 宏名与 profile 名同理是必填的业务键：缺了由处理函数按业务语义报错更清楚，
# schema 只管形状——所以 /macro/save、/macro/run、/auth/ensure 的 name / profile
# 不标 required。

def _bad_field_message(key: str, field: Field, value: Any) -> str:
    """字段不合格的报文。带 detail 的字段由它把话说完整；其余只说字段名、应为的
    类型与实收的类型。两种都不回显请求体内容。"""
    expected = f"字段 {key} 应为「{field.typ}」"
    specific = field.detail(value) if field.detail else ""
    return f"{expected}：{specific}" if specific else f"{expected}，收到「{utils.json_type_name(value)}」"


def body_rejection(method: str, path: str, body: Any) -> Optional[Tuple[int, str, str]]:
    """纯判定：请求体是否满足该路由的字段要求。返回 (status, error, reason) 或 None。

    通用规则：顶层必须是 JSON 对象。登记了 schema 的路由再逐字段校验——
    不认识的字段、类型不对、缺必填字段都拒（拼错的字段名不该被当成没传）。
    可选字段显式给 null 等同没给。报文只说字段名、类型与哪一条不合格，不回显请求体内容。
    """
    if not isinstance(body, dict):
        return (400, f"请求体必须是 JSON 对象（收到{utils.json_type_name(body)}）", "json-not-object")
    schema = ROUTE_SCHEMAS.get((method.upper(), path))
    if schema is None:
        return None
    allowed = " / ".join(sorted(schema))
    for key, value in body.items():
        if key not in schema:
            return (400, f"不认识的字段 {key}（可用：{allowed}）", "unknown-field")
        if value is None and not schema[key].required:
            continue
        if not schema[key].check(value):
            return (400, _bad_field_message(key, schema[key], value), "bad-field")
    for key, field in schema.items():
        if field.required and body.get(key) is None:
            return (400, f"缺少必填字段 {key}（应为「{field.typ}」）", "missing-field")
    return None


def normalize_body(method: str, path: str, body: dict) -> dict:
    """通过校验的请求体 → 处理函数实际拿到的：丢掉显式为 null 的可选字段
    （处理函数用 `.get(键, 默认值)` 取值，null 不该把默认值顶掉）。"""
    schema = ROUTE_SCHEMAS.get((method.upper(), path))
    if schema is None:
        return body
    return {k: v for k, v in body.items() if v is not None or schema[k].required}


# 入口校验并归一后的请求体在 request 存储里的键（处理函数经 server._read_body 取用）
VALIDATED_BODY = web.RequestKey("browser_agent_validated_body", dict)


@web.middleware
async def json_body_guard(request: web.Request, handler):
    """aiohttp 中间件：请求体校验（排在来源校验与维护态之后，最内层）。

    只处理声明为 JSON 且带 body 的请求——非 JSON content-type 已由来源校验拦下
    （415）。解析失败（400）之后按路由 schema 校验字段；通过的请求体缓存到
    request 的存储里（VALIDATED_BODY），处理函数直接取用已校验、已归一的这一份。
    """
    if not request.headers.get("Content-Type", "").lower().startswith("application/json"):
        return await handler(request)
    # read() 不依赖流的位置：无请求体得到 b""，已被读过则返回缓存的同一份；
    # 超过 client_max_size 等由 aiohttp 抛出，沿用其状态码
    raw = await request.read()
    if not raw.strip():
        return await handler(request)   # 没有请求体：处理函数按默认值处理
    try:
        parsed = json.loads(raw)
    except ValueError as e:
        return _reject(request, 400, f"请求体不是合法 JSON（{e}）", "json-invalid")
    rejection = body_rejection(request.method, request.path, parsed)
    if rejection is not None:
        return _reject(request, *rejection)
    request[VALIDATED_BODY] = normalize_body(request.method, request.path, parsed)
    return await handler(request)


def _reject(request: web.Request, status: int, error: str, reason: str) -> web.Response:
    """协议级拒绝：文件 + 服务控制台各留一份（拒绝该被看见）。"""
    print(f"[防护] 请求体校验拒绝 {reason}: {request.method} {request.path}", flush=True)
    logs.log(f"HTTP 请求体校验拒绝: {reason} | {request.method} {request.path}", "warning")
    return web.json_response(
        {"ok": False, "error": error, "rejected": reason}, status=status)
