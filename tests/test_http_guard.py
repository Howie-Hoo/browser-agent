"""HTTP 来源校验与关停实例门 — 纯判定函数 + build_app 真实中间件链集成测试。

覆盖两类本机攻击面（实测可命中后才加的防线，回归防退化）：
- 跨站简单请求（CSRF）：text/plain POST + Origin
- DNS rebinding：伪造 Host
以及 /shutdown 的 instance_id 门。
运行：pytest tests/test_http_guard.py -q
"""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from browser_agent import app_state  # noqa: E402
from browser_agent import instance  # noqa: E402
from browser_agent import routes  # noqa: E402  HTTP 处理函数
from browser_agent import server  # noqa: E402  进程入口（build_app）
from browser_agent import shutdown  # noqa: E402
from browser_agent.http_guard import (  # noqa: E402
    ROUTE_SCHEMAS, body_rejection, guard_rejection, normalize_body,
)


# ── 纯判定函数 ───────────────────────────────────────────

def test_pure_function_rejects_foreign_host():
    assert guard_rejection("evil.example:7788", "", "", False)[2] == "bad-host"
    assert guard_rejection("evil.example", "", "", False) is not None


def test_pure_function_allows_loopback_hosts_with_or_without_port():
    for host in ("127.0.0.1:7788", "127.0.0.1", "localhost:7788", "localhost",
                 "[::1]:7788", "[::1]"):
        assert guard_rejection(host, "", "", False) is None


def test_pure_function_rejects_any_origin():
    for origin in ("https://evil.example", "http://localhost:3000", "null"):
        assert guard_rejection("127.0.0.1:7788", origin, "", False)[2] == "browser-origin"


def test_pure_function_requires_json_content_type_for_body():
    assert guard_rejection("127.0.0.1", "", "text/plain;charset=UTF-8", True)[2] == "content-type"
    assert guard_rejection("127.0.0.1", "", "", True)[2] == "content-type"
    assert guard_rejection("127.0.0.1", "", "application/json", True) is None
    assert guard_rejection("127.0.0.1", "", "application/json; charset=utf-8", True) is None
    # 无 body 的 GET 不受 content-type 约束
    assert guard_rejection("127.0.0.1", "", "", False) is None


# ── 请求体字段校验（按路由 schema）────────────────────────

_RUN = ("POST", "/run")


@pytest.mark.parametrize("body", [[], ["x"], "text", 42, 3.14, True, None])
def test_body_must_be_json_object_on_any_route(body) -> None:
    """顶层不是对象一律拒——不管该路由有没有登记 schema。"""
    for path in ("/run", "/not/a/route"):
        status, error, reason = body_rejection("POST", path, body)
        assert (status, reason) == (400, "json-not-object") and "JSON 对象" in error


def test_run_requires_non_empty_command_object_list() -> None:
    assert body_rejection(*_RUN, {"commands": [{"action": "get_title"}]}) is None
    for commands in ([], "get_title", {"action": "get_title"}, [1], ["x"], [{}], [{"action": ""}],
                     [{"action": 3}]):
        status, error, reason = body_rejection(*_RUN, {"commands": commands})
        assert (status, reason) == (400, "bad-field") and "commands" in error, (commands, error)
    status, _, reason = body_rejection(*_RUN, {})
    assert (status, reason) == (400, "missing-field")


def test_bad_command_batch_says_which_command_and_what_is_wrong() -> None:
    """类型对、内容不对的命令数组：报文要说清是第几条、哪里不对——此前只说
    「应为「命令对象数组」，收到「数组」」，字面自相矛盾，调用方只能瞎试。"""
    def error(body: dict) -> str:
        status, message, reason = body_rejection(*_RUN, body)
        assert (status, reason) == (400, "bad-field")
        return message

    wrapped = error({"commands": [{"commands": [{"action": "get_title"}]}]})
    assert "第 1 条不是命令对象" in wrapped and "不要再包一层" in wrapped
    assert "第 2 条不是命令对象（缺 action）" in error(
        {"commands": [{"action": "get_title"}, {"foo": 1}]})
    assert "第 1 条的 action 不是非空字符串" in error({"commands": [{"action": 3}]})
    assert "action 不是非空字符串（收到空串）" in error({"commands": [{"action": ""}]})
    assert "第 1 条不是命令对象（是一个字符串" in error({"commands": ["get_title"]})
    assert "空数组" in error({"commands": []})
    # 类型本身就不对的：通用报文已经说清了（应为数组、收到字符串），不画蛇添足
    assert error({"commands": "get_title"}).endswith("，收到「字符串」")


def test_bad_command_batch_message_never_echoes_request_content() -> None:
    """报文只说位置与形状：不合格的那一条里带着口令 / token，一个字都不能回显
    （前面那条合格的命令也不提）。"""
    body = {"commands": [{"action": "fill", "selector": "#pw", "value": "S3cret-Passw0rd"},
                         {"login": [{"action": "fill", "value": "T0ken-xyz"}]}]}
    _, error, _ = body_rejection(*_RUN, body)
    assert all(part not in error for part in ("S3cret", "T0ken", "#pw", "fill", "login"))


def test_every_commands_field_gets_the_same_diagnosis() -> None:
    """/macro/save 与 /auth/ensure 的命令数组走同一份判定、同一句报文。"""
    for route, body in ((("POST", "/macro/save"), {"name": "m", "commands": [1]}),
                        (("POST", "/auth/ensure"), {"profile": "p", "login_commands": [{}]})):
        _, error, _ = body_rejection(*route, body)
        assert "第 1 条不是命令对象" in error, (route, error)
    # 这两处的空数组由处理函数按业务语义报错，schema 不拦（只有 /run 要求非空）
    assert body_rejection("POST", "/macro/save", {"name": "m", "commands": []}) is None


def test_auth_ensure_no_longer_accepts_the_into_field() -> None:
    """`into` 从来不起作用（登录命令固定在 profile 自己的隔离 context 里跑）：收着不用
    等于让调用方以为生效了。现在按不认识的字段拒，报文列出可用字段。"""
    _, error, kind = body_rejection("POST", "/auth/ensure", {"profile": "p", "into": "current"})
    assert kind == "unknown-field" and "into" in error and "login_commands" in error


def test_range_and_choice_fields_say_what_is_wrong_too() -> None:
    """/check 的类型、/session/start 的配置项：类型对、取值不对时也要把话说完整——
    「应为「1–10000 的整数」，收到「整数」」和命令数组当年那句一样，等于什么都没说。"""
    assert "取值不在上面的可选项里" in body_rejection("POST", "/check", {"type": "nope"})[1]
    out_of_range = body_rejection("POST", "/session/start", {"session_id": "s", "viewport_w": 0})[1]
    assert out_of_range.endswith("：收到的整数不在该范围内")
    bad_url = body_rejection("POST", "/session/start",
                             {"session_id": "s", "base_url": "localhost:3000"})[1]
    assert "要以 http://" in bad_url and "localhost" not in bad_url      # 提示怎么改，不回显取值
    # 类型本身就不对的仍是通用报文（枚举收到非字符串也一样）
    for route, body, received in (
            (("POST", "/session/start"), {"session_id": "s", "viewport_w": "wide"}, "字符串"),
            (("POST", "/session/start"), {"session_id": "s", "headless": "false"}, "字符串"),
            (("POST", "/check"), {"type": 5}, "整数")):
        assert body_rejection(*route, body)[1].endswith(f"，收到「{received}」"), body


def test_bad_base_url_hint_matches_what_is_actually_wrong() -> None:
    """地址的提示要对症：已经带了协议头的，不能再被告知「要以 http:// 开头」。"""
    def hint(url: str) -> str:
        return body_rejection("POST", "/session/start", {"session_id": "s", "base_url": url})[1]

    assert "要以 http://" in hint("localhost:3000")
    assert "前后不能留空白" in hint(" http://a.example ")
    for url in ("http://", "https://", "http:///path", "http://[::1"):
        assert "主机名" in hint(url), url
    for url in ("file:", "data:"):
        assert "冒号后面要有内容" in hint(url), url
    assert body_rejection("POST", "/session/start",
                          {"session_id": "s", "base_url": "http://a.example"}) is None


def test_unknown_field_is_rejected_with_the_allowed_list() -> None:
    """拼错的字段名不该被当成没传：报错里列出该路由的全部可用字段。"""
    status, error, reason = body_rejection(*_RUN, {"commands": [{"action": "get_title"}], "slowmo": 1})
    assert (status, reason) == (400, "unknown-field")
    assert "slowmo" in error and "compact" in error and "session_id" in error
    # 已下线的旧别名同样不再被接受
    assert body_rejection(*_RUN, {"steps": [{"action": "get_title"}]})[2] == "unknown-field"


def test_field_types_and_ranges_are_enforced() -> None:
    cases = [
        (_RUN, {"commands": [{"action": "get_title"}], "compact": "yes"}),
        (_RUN, {"commands": [{"action": "get_title"}], "context": "shared"}),
        (("POST", "/session/start"), {"slow_mo": "fast"}),
        (("POST", "/session/start"), {"viewport_w": 0}),
        (("POST", "/session/start"), {"headless": "false"}),   # 字符串 "false" 不是布尔值
        (("POST", "/check"), {"type": "nope"}),
        (("POST", "/attach/select"), {"forget": "yes"}),
        (("POST", "/site"), {"patterns": "ok", "aliases": [1]}),
    ]
    for route, body in cases:
        status, error, reason = body_rejection(*route, body)
        assert (status, reason) == (400, "bad-field"), (route, body, error)
    assert body_rejection("POST", "/check", {"type": "dom"}) is None
    assert body_rejection("POST", "/session/start", {"context": "user", "slow_mo": 0}) is None
    assert body_rejection("POST", "/site", {"domain": "a.com", "patterns": "p"}) is None


def test_null_optional_field_means_absent() -> None:
    assert body_rejection("POST", "/session/start", {"slow_mo": None, "base_url": None}) is None
    assert normalize_body("POST", "/session/start", {"slow_mo": None, "context": "user"}) == {"context": "user"}


def test_route_without_schema_gets_object_check_only() -> None:
    assert body_rejection("POST", "/future/endpoint", {"anything": [1, 2]}) is None


def test_field_errors_do_not_echo_payload() -> None:
    status, error, _ = body_rejection(*_RUN, {"commands": [{"action": "get_title"}],
                                              "session_id": {"token": "s3cr3t-value"}})
    assert status == 400 and "s3cr3t-value" not in error and "session_id" in error


def test_every_post_route_has_a_schema(app) -> None:
    """新增 POST 端点必须同时登记字段 schema——入口校验靠它，漏登记等于回到
    「坏请求体砸穿处理函数」的旧路。"""
    posted = {(r.method, r.resource.canonical)
              for r in app.router.routes() if r.method == "POST"}
    assert posted == set(ROUTE_SCHEMAS), (posted ^ set(ROUTE_SCHEMAS))


# ── 真实应用集成（guard → maintenance → handler 全链）────────

@pytest.fixture
def app(monkeypatch, isolated_home):
    async def _noop_shutdown():
        return
    # 集成测试不真关停进程（do_shutdown 里有 SIGTERM）
    monkeypatch.setattr(shutdown, "do_shutdown", _noop_shutdown)
    app_state.STATE.maintenance = False
    return server.build_app()


def _run(app, coro_fn):
    async def _inner():
        async with TestClient(TestServer(app)) as client:
            return await coro_fn(client)
    return asyncio.run(_inner())


def test_get_status_passes_guard(app):
    async def check(client):
        r = await client.get("/status")
        return r.status, (await r.json()).get("service")
    status, service = _run(app, check)
    assert status == 200 and service == "browser_agent"


def test_browser_origin_get_rejected(app):
    async def check(client):
        r = await client.get("/status", headers={"Origin": "https://evil.example"})
        return r.status, (await r.json()).get("rejected")
    status, reason = _run(app, check)
    assert status == 403 and reason == "browser-origin"


def test_spoofed_host_rejected(app):
    async def check(client):
        r = await client.get("/status", headers={"Host": "evil.example:7788"})
        return r.status, (await r.json()).get("rejected")
    status, reason = _run(app, check)
    assert status == 403 and reason == "bad-host"


def test_csrf_style_simple_post_rejected(app, isolated_home):
    """no-cors 简单请求（text/plain body + Origin）必须在中间件层被拦。"""
    async def check(client):
        r = await client.post(
            "/site", data='{"domain":"csrf-probe.example","patterns":["p"]}',
            headers={"Content-Type": "text/plain;charset=UTF-8",
                     "Origin": "https://evil.example"})
        body = await r.json()
        written = (isolated_home / "site-patterns" / "csrf-probe.example.md").exists()
        return r.status, body.get("rejected"), written
    status, reason, written = _run(app, check)
    assert status == 403 and reason == "browser-origin" and written is False


def test_text_plain_without_origin_still_rejected(app):
    async def check(client):
        r = await client.post("/site", data="{}",
                              headers={"Content-Type": "text/plain"})
        return r.status, (await r.json()).get("rejected")
    status, reason = _run(app, check)
    assert status == 415 and reason == "content-type"


def test_proper_json_post_passes(app, isolated_home):
    async def check(client):
        r = await client.post("/site", json={"domain": "ok.example",
                                             "patterns": ["p1"]})
        return r.status, (await r.json()).get("ok")
    status, ok = _run(app, check)
    assert status == 200 and ok is True
    assert (isolated_home / "site-patterns" / "ok.example.md").exists()


def test_shutdown_gate_rejects_wrong_or_missing_instance_id(app):
    async def check(client):
        r1 = await client.post("/shutdown", json={})
        b1 = await r1.json()
        r2 = await client.post("/shutdown", json={"instance_id": "stale-id"})
        b2 = await r2.json()
        return (r1.status, b1.get("ok"), b1.get("instance_id"),
                r2.status, b2.get("ok"))
    s1, ok1, cur_id, s2, ok2 = _run(app, check)
    assert s1 == 409 and ok1 is False and cur_id == instance.INSTANCE_ID
    assert s2 == 409 and ok2 is False
    assert app_state.STATE.maintenance is False  # 拒绝不动维护态


def test_shutdown_gate_accepts_current_instance_id(app):
    async def check(client):
        r = await client.post("/shutdown",
                              json={"instance_id": instance.INSTANCE_ID})
        return r.status, (await r.json()).get("ok")
    status, ok = _run(app, check)
    assert status == 200 and ok is True
    assert app_state.STATE.maintenance is True
    app_state.STATE.maintenance = False


# ── 全路由攻防矩阵：每个端点 × {正常, 伪 Origin, 伪 Host, text/plain} ────

_POST_ROUTES = [
    ("/session/start", {}),
    ("/session/reset", {}),
    ("/session/refresh", {}),
    ("/session/stop", {}),
    ("/run", {"commands": [{"action": "get_title"}]}),
    ("/check", {"type": "dom"}),
    ("/auth/ensure", {}),
    ("/site", {"domain": "matrix.example", "patterns": ["p"]}),
    ("/attach/select", {"forget": True}),
    ("/macro/save", {"name": "m", "commands": [{"action": "get_title"}]}),
    ("/macro/run", {"name": "m"}),
    ("/shutdown", {}),
]

_GET_ROUTES = ["/status", "/", "/sites", "/site?domain=example.com",
               "/macro/list", "/auth/profiles", "/attach/discover"]


def _bogus_attach_state(monkeypatch):
    """attach 指向不存在的目录：ensure 快速失败，不启动任何浏览器。"""
    monkeypatch.setitem(app_state.STATE.config, "mode", "attach")
    monkeypatch.setitem(app_state.STATE.config, "attach_dir",
                        "/nonexistent-ba-guard-matrix")
    # 封闭性：discover 端点打桩，矩阵测试不读真机浏览器目录
    from browser_agent import browser_attach
    monkeypatch.setattr(browser_attach, "discover_payload",
                        lambda: {"ok": True, "browsers": [], "app_data_folders": [],
                                 "next_steps": [], "probe_hint": "", "remedy": ""})


def test_route_matrix_all_post_routes_guarded(app, monkeypatch):
    """三条攻击面（Origin / Host / text/plain）与三种坏请求体（非对象 / 非法 JSON /
    未知字段）在**每一个** POST 端点上一致拦截；正常 JSON 请求全部放行到业务层
    （业务成败 200+ok 字段，绝不因防护误伤）。"""
    _bogus_attach_state(monkeypatch)

    json_hdr = {"Content-Type": "application/json"}

    async def sweep(client):
        results = {}
        for path, payload in _POST_ROUTES:
            r_ok = await client.post(path, json=payload)
            r_ct = await client.post(path, json=payload,
                                     headers={"Content-Type": "text/plain"})
            r_or = await client.post(path, json=payload,
                                     headers={"Origin": "https://evil.example"})
            r_host = await client.post(path, json=payload,
                                       headers={"Host": "evil.example"})
            r_list = await client.post(path, data="[]", headers=json_hdr)
            r_bad = await client.post(path, data="{not json", headers=json_hdr)
            r_key = await client.post(path, json={**payload, "__bogus__": 1})
            results[path] = (r_ok.status, (await r_ok.json()).get("ok"),
                             r_ct.status, r_or.status, r_host.status,
                             r_list.status, (await r_list.json()).get("rejected"),
                             r_bad.status, (await r_bad.json()).get("rejected"),
                             r_key.status, (await r_key.json()).get("rejected"))
        return results
    res = _run(app, sweep)
    for path, (s_ok, ok_ok, s_ct, s_or, s_host, s_list, rs_list, s_bad, rs_bad,
               s_key, rs_key) in res.items():
        expect_ok = 409 if path == "/shutdown" else 200  # 空instance_id → 409（门自身）
        assert s_ok == expect_ok, f"{path} 正常请求被误伤: {s_ok}"
        assert ok_ok is not None, f"{path} 正常请求没走到业务层（请求体丢了？）"
        assert s_ct == 415, f"{path} text/plain 未拦"
        assert s_or == 403, f"{path} Origin 未拦"
        assert s_host == 403, f"{path} 伪 Host 未拦"
        # 非对象 / 非法 JSON 请求体：每个端点都是干净的 400（此前会砸穿处理函数变 500）
        assert (s_list, rs_list) == (400, "json-not-object"), f"{path} 数组请求体: {s_list}"
        assert (s_bad, rs_bad) == (400, "json-invalid"), f"{path} 非法 JSON: {s_bad}"
        # 不认识的字段：每个端点一致拒绝，且报错里列出该端点的可用字段
        assert (s_key, rs_key) == (400, "unknown-field"), f"{path} 未知字段: {s_key}"


def test_body_guard_reads_body_once_and_handler_still_gets_it(app, isolated_home):
    """中间件读过请求体后，处理函数拿到的仍是同一份（aiohttp 缓存）。"""
    async def check(client):
        r = await client.post("/site", json={"domain": "cached.example", "patterns": ["p"]})
        return r.status, (await r.json()).get("ok")
    status, ok = _run(app, check)
    assert status == 200 and ok is True
    assert (isolated_home / "site-patterns" / "cached.example.md").exists()


def test_bad_fields_never_reach_the_handler(app, monkeypatch):
    """字段不合规的请求体在入口就被拒：处理函数一次都不该被调用（以前会砸穿成 500）。"""
    calls = []
    real_run = routes.handle_run

    async def _spy(request):
        calls.append(1)
        return await real_run(request)

    monkeypatch.setattr(routes, "handle_run", _spy)
    app2 = server.build_app()

    async def check(client):
        out = []
        for body in ([{"action": "get_title"}], {"steps": [{"action": "get_title"}]},
                     {"commands": []}, {"commands": "get_title"}, {"commands": [{"action": "x"}], "slowmo": 1}):
            r = await client.post("/run", json=body)
            out.append((r.status, (await r.json()).get("rejected")))
        return out

    assert _run(app2, check) == [(400, "json-not-object"), (400, "unknown-field"),
                                 (400, "bad-field"), (400, "bad-field"), (400, "unknown-field")]
    assert calls == []


def test_wrapped_command_batch_gets_the_pointed_hint_through_the_real_chain(app) -> None:
    """全链路：把请求体的形状包进了命令数组的那个请求，拿到的 400 直接点破
    「不要再包一层」，并且不回显请求内容。"""
    async def check(client):
        r = await client.post("/run", json={"commands": [
            {"commands": [{"action": "fill", "value": "S3cret-Passw0rd"}]}]})
        return r.status, (await r.json()).get("error")

    status, error = _run(server.build_app(), check)
    assert status == 400 and "不要再包一层" in error and "S3cret" not in error


def test_handlers_receive_normalized_body(app, isolated_home):
    """显式给 null 的可选字段等同没给：处理函数的默认值不被顶掉。"""
    async def check(client):
        r = await client.post("/site", json={"domain": "null.example", "patterns": ["p"], "pitfalls": None})
        return r.status, (await r.json()).get("ok")
    status, ok = _run(app, check)
    assert status == 200 and ok is True
    assert (isolated_home / "site-patterns" / "null.example.md").exists()


def test_empty_body_with_json_content_type_passes_body_guard(app):
    """空请求体不算坏请求：走到处理函数（/shutdown 的实例门自己回 409）。"""
    async def check(client):
        r = await client.post("/shutdown", data=b"",
                              headers={"Content-Type": "application/json"})
        return r.status, (await r.json()).get("rejected")
    status, rejected = _run(app, check)
    assert status == 409 and rejected is None
    assert app_state.STATE.maintenance is False


def test_route_matrix_all_get_routes_guarded(app, monkeypatch):
    _bogus_attach_state(monkeypatch)

    async def sweep(client):
        out = {}
        for path in _GET_ROUTES:
            r_ok = await client.get(path)
            r_or = await client.get(path, headers={"Origin": "https://evil.example"})
            out[path] = (r_ok.status, r_or.status)
        # /stream 是 SSE：正常请求会挂住，只验证防护面
        r_stream = await client.get("/stream", headers={"Origin": "https://evil.example"})
        out["/stream"] = (None, r_stream.status)
        return out
    res = _run(app, sweep)
    for path, (s_ok, s_or) in res.items():
        if s_ok is not None:
            assert s_ok == 200, f"{path} 正常请求被误伤: {s_ok}"
        assert s_or == 403, f"{path} Origin 未拦"
