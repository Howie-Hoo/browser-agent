"""ensure_auth 与 /auth/ensure — 开工前否决、带 profile 时不为会话开页；登录链路失败时报得出
原因（哪条登录命令没做成、profile 的 origin 打不开、手写的 profile 哪里不对）。

运行：pytest tests/test_auth_ensure.py -q
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import routes  # noqa: E402  HTTP 处理函数
from browser_harness import (  # noqa: E402
    actions as _actions,
    attached_with_user_tabs as _attached_with_user_tabs,
    post as _post,
    run_batch as _run,
    tab_urls as _tab_urls,
    unreachable as _unreachable,
    wired as _wired,
)
import fake_browser  # noqa: E402
from fake_browser import open_tabs  # noqa: E402

SHOP = "https://shop.example"
URL_CHECK = {"type": "url_pattern", "pattern": "shop\\.example"}          # 打开 origin 就算登录
CONSOLE_CHECK = {"type": "url_pattern", "pattern": "/console"}         # 要到了 /console 才算登录
LOGIN_CHECK = CONSOLE_CHECK
DOWN = "http://intranet.example/"
REFUSED = f"net::ERR_CONNECTION_REFUSED at {DOWN}"
DOWN_CHECK = {"type": "url_pattern", "pattern": "/dashboard"}


def test_auth_ensure_opens_the_page_for_the_login_flow(monkeypatch):
    state, proxy = _wired(monkeypatch)
    out = _post(routes.handle_auth_ensure, {"session_id": "s"})
    assert out["ok"], out
    assert _tab_urls(proxy) == ["about:blank"]             # 开了页；去哪儿由登录命令自己说


# ── ensure_auth：只复用或续登已有的 profile ────────────────────

def test_auth_ensure_for_a_missing_profile_is_refused_without_opening_a_page(monkeypatch):
    """profile 不存在时 ensure_auth 什么都做不成（没有 profile 就没有 auth.check，登录之后
    判不了登录态）：请求直接拒——不登记会话、不开页，也不拿登录命令去动任何页。"""
    state, proxy = _wired(monkeypatch)
    out = _post(routes.handle_auth_ensure, {
        "profile": "never-saved", "session_id": "s",
        "login_commands": [{"action": "navigate", "url": "http://login.example/"}]})
    assert out["ok"] is False and out["result"] == "unknown_profile"
    assert "save_profile" in out["ai_hint"] and state.sessions == {} and open_tabs(proxy) == []


def test_auth_ensure_for_a_profile_without_a_check_rule_is_refused(monkeypatch):
    """profile 在、但没有 auth.check（只存了一份登录态）：判不了登录态，续登之后也落不了
    盘——同样开工前就拒，不执行登录命令。"""
    state, proxy = _wired(monkeypatch)
    out = _run([{"action": "navigate", "url": "http://target.example/"},
                {"action": "save_profile", "name": "ruleless"}])
    assert out["ok"], out
    out = _post(routes.handle_auth_ensure, {
        "profile": "ruleless", "session_id": "fresh",
        "login_commands": [{"action": "navigate", "url": "http://login.example/"}]})
    assert out["ok"] is False and out["result"] == "no_auth_check"
    assert "fresh" not in state.sessions and _tab_urls(proxy) == ["http://target.example/"]


def test_the_ensure_auth_command_for_a_missing_profile_runs_no_login_command(monkeypatch):
    state, proxy = _wired(monkeypatch)
    _run([{"action": "navigate", "url": "http://target.example/"}])
    report = _run([{"action": "ensure_auth", "name": "never-saved",
                    "login_commands": [{"action": "navigate", "url": "http://login.example/"}]}])
    assert _actions(report) == ["ensure_auth"] and report["ok"] is False
    assert "不存在" in report["steps"][0]["error"] and _tab_urls(proxy) == ["http://target.example/"]


# ── ensure_auth 命令：带 name 时不开页 ─────────────────────────

def test_a_doomed_ensure_auth_command_opens_no_page(monkeypatch):
    """attach 的 default 会话（用户的 context）里一条注定被否决的 ensure_auth：不开页——
    开了就是留在用户浏览器里的一张空白页。"""
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")
    report = _run([{"action": "ensure_auth", "name": "ghost"}], sid="default")
    assert _actions(report) == ["ensure_auth"] and report["ok"] is False
    assert "不存在" in report["steps"][0]["error"] and open_tabs(proxy) == [inbox]


def test_ensure_auth_for_an_existing_profile_needs_no_page_of_the_session(monkeypatch):
    """带 name 的 ensure_auth 在 profile 自己的隔离 context 里判定，用不到会话的页：
    刚登记、还没有页的会话照常走通，也不为它开页。"""
    from browser_agent.proxy_auth import profile_path
    state, proxy = _wired(monkeypatch)
    os.makedirs(os.path.dirname(profile_path("shop")), exist_ok=True)
    with open(profile_path("shop"), "w", encoding="utf-8") as f:
        json.dump({"name": "shop",
                   "auth": {"origin": "https://shop.example",
                            "check": {"type": "url_pattern", "pattern": "shop\\.example"}},
                   "storage_state": {"cookies": [], "origins": []}}, f)
    report = _run([{"action": "ensure_auth", "name": "shop"}])
    assert report["ok"] and report["steps"][0]["data"]["result"] == "reused", report
    assert "s" not in proxy._pages and state.sessions["s"].active_tab == "profile::shop"


def test_auth_ensure_with_a_profile_opens_no_page_of_the_session(monkeypatch):
    """带 profile 的 /auth/ensure：判定与登录命令都在 profile 自己的隔离 context 里，
    不为这个请求开页（attach 的 default 会话里，开了就是留在用户浏览器里的一张空白页）。"""
    from browser_agent.proxy_auth import profile_path
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")
    os.makedirs(os.path.dirname(profile_path("shop")), exist_ok=True)
    with open(profile_path("shop"), "w", encoding="utf-8") as f:
        json.dump({"name": "shop",
                   "auth": {"origin": "https://shop.example",
                            "check": {"type": "url_pattern", "pattern": "shop\\.example"}},
                   "storage_state": {"cookies": [], "origins": []}}, f)
    out = _post(routes.handle_auth_ensure, {"profile": "shop", "session_id": "default"})
    assert out["ok"] and out["result"] == "reused", out
    assert proxy._contexts["default"].pages == [inbox] and "default" not in proxy._pages


def test_auth_ensure_for_an_unreadable_profile_file_says_so(monkeypatch):
    """profile 文件在但读不出来：报「读不出来」，不是「不存在」。"""
    from browser_agent.proxy_auth import profile_path
    state, proxy = _wired(monkeypatch)
    os.makedirs(os.path.dirname(profile_path("broken")), exist_ok=True)
    with open(profile_path("broken"), "w", encoding="utf-8") as f:
        f.write("{not json")
    out = _post(routes.handle_auth_ensure, {"profile": "broken", "session_id": "s"})
    assert out["ok"] is False and out["result"] == "unreadable_profile" and "读不出来" in out["error"]


# ── 登录链路的失败报文 ──────────────────────────────────────────────

def _profile(name: str, origin: str, check: dict, cookies: list = None) -> None:
    """在测试自己的 HOME 里写一个 profile。"""
    from browser_agent.proxy_auth import profile_path
    os.makedirs(os.path.dirname(profile_path(name)), exist_ok=True)
    with open(profile_path(name), "w", encoding="utf-8") as f:
        json.dump({"name": name, "auth": {"origin": origin, "check": check},
                   "storage_state": {"cookies": cookies or [], "origins": []}}, f)


def _ensure(profile, login_commands, sid="s"):
    return _post(routes.handle_auth_ensure, {"profile": profile, "session_id": sid,
                                              "login_commands": login_commands})


def test_a_login_command_that_fails_stops_the_flow_and_names_it(monkeypatch, capsys):
    """登录命令没做成：停在那一 条，后面的不执行；error 说是第几条、哪个命令、为什么（Playwright
    自己报的原因），steps 是每条登录命令的成败；服务日志里也留一行。"""
    state, proxy = _wired(monkeypatch)
    _unreachable(monkeypatch, "http://login.example/")
    _profile("shop", SHOP, LOGIN_CHECK)
    out = _ensure("shop", [{"action": "navigate", "url": "http://login.example/", "timeout": 5000},
                           {"action": "navigate", "url": f"{SHOP}/console"}])
    failure = "net::ERR_CONNECTION_REFUSED at http://login.example/"
    assert out["ok"] is False and out["result"] == "login_failed" and out["name"] == "shop"
    assert out["error"] == f"登录命令第 1 条（navigate）失败: {failure}"
    assert out["steps"] == [{"index": 1, "action": "navigate", "ok": False, "error": failure}]
    assert "后面的登录命令没有执行" in out["ai_hint"] and "重新 ensure_auth" in out["ai_hint"]
    assert f"{SHOP}/console" not in proxy._pages["profile::shop"].goto_calls      # 第二条没有执行
    assert "登录命令 1/2（navigate）失败" in capsys.readouterr().out


def test_a_failed_login_step_is_the_error_of_the_ensure_auth_step(monkeypatch):
    state, proxy = _wired(monkeypatch)
    _unreachable(monkeypatch, "http://login.example/")
    _profile("shop", SHOP, LOGIN_CHECK)
    report = _run([{"action": "ensure_auth", "name": "shop",
                    "login_commands": [{"action": "navigate", "url": "http://login.example/"}]}])
    step = report["steps"][0]
    assert report["ok"] is False
    assert step["error"] == "登录命令第 1 条（navigate）失败: net::ERR_CONNECTION_REFUSED at http://login.example/"
    assert "未提供详细信息" not in step["error"] and "后面的登录命令没有执行" in step["hint"]["suggestion"]
    assert step["data"]["steps"][0]["ok"] is False


def test_a_hanging_login_command_is_cut_at_its_step_limit(monkeypatch):
    """登录命令的时限与命令批里的同一条规则：卡住的命令到点被截断，不会把这次请求永远占住。"""
    state, proxy = _wired(monkeypatch)
    _profile("shop", SHOP, LOGIN_CHECK)
    out = _ensure("shop", [{"action": "wait_ms", "ms": 60000, "timeout": 200}])
    assert out["ok"] is False and out["result"] == "login_failed"
    assert out["error"] == "登录命令第 1 条（wait_ms）失败: 操作超时 (>200ms)"


@pytest.mark.parametrize("bad", ["1500", 0, -1, True])
def test_a_malformed_timeout_on_a_login_command_is_reported_not_raised(monkeypatch, bad):
    """/auth/ensure 的处理函数不兜异常：登录命令的 timeout 写坏了要报成一条失败，不能让它抛出去。"""
    state, proxy = _wired(monkeypatch)
    _profile("shop", SHOP, LOGIN_CHECK)
    out = _ensure("shop", [{"action": "navigate", "url": "http://login.example/", "timeout": bad}])
    assert out["ok"] is False and out["result"] == "login_failed"
    assert out["error"] == "登录命令第 1 条（navigate）失败: timeout 需为正数（毫秒）"
    assert "http://login.example/" not in proxy._pages["profile::shop"].goto_calls   # 这条没有执行


def test_ensure_auth_cannot_nest_itself(monkeypatch):
    state, proxy = _wired(monkeypatch)
    _profile("shop", SHOP, LOGIN_CHECK)
    out = _ensure("shop", [{"action": "ensure_auth", "name": "shop"}])
    assert out["error"] == "登录命令第 1 条（ensure_auth）失败: 登录命令里不能再写 ensure_auth"


def test_login_commands_without_a_profile_report_a_failure_too(monkeypatch):
    state, proxy = _wired(monkeypatch)
    out = _post(routes.handle_auth_ensure, {"session_id": "s", "login_commands": [
        {"action": "get_url"}, {"action": "zzz"}, {"action": "get_title"}]})
    assert out["ok"] is False and out["result"] == "login_failed" and "name" not in out
    assert out["steps"][1]["ok"] is False and "未知命令" in out["steps"][1]["error"]
    assert len(out["steps"]) == 2 and out["error"].startswith("登录命令第 2 条（zzz）失败: ")
    out = _post(routes.handle_auth_ensure, {"session_id": "s", "login_commands": [
        {"action": "get_url"}, {"action": "get_title"}]})
    assert out["ok"] and out["result"] == "login_executed" and out["login_steps"] == 2
    assert out["steps"] == [{"index": 1, "action": "get_url", "ok": True},
                            {"index": 2, "action": "get_title", "ok": True}]


def test_logging_in_without_passing_the_check_says_so(monkeypatch):
    """登录命令都成功了、但没通过判定：说清是这一种，原因里不藏。"""
    state, proxy = _wired(monkeypatch)
    _profile("shop", SHOP, LOGIN_CHECK)
    out = _ensure("shop", [{"action": "navigate", "url": f"{SHOP}/"}])
    assert out["ok"] is False and out["result"] == "unauthenticated"
    assert out["error"] == "登录命令都执行成功了，但没有通过 profile 的 auth.check 判定"
    assert out["steps"] == [{"index": 1, "action": "navigate", "ok": True}]
    assert "auth.check" in out["ai_hint"]


def test_a_profile_that_cannot_be_saved_after_logging_in_is_reported(monkeypatch):
    state, proxy = _wired(monkeypatch)
    _profile("shop", SHOP, LOGIN_CHECK)

    async def save_profile(name, include_auth=True):
        return {"ok": False, "error": "导出 storage_state 失败: 磁盘满了"}

    monkeypatch.setattr(proxy, "save_profile", save_profile)
    out = _ensure("shop", [{"action": "navigate", "url": f"{SHOP}/console"}])
    assert out["ok"] is False and out["result"] == "save_failed"
    assert out["error"] == "已经登录，但 profile 没存上: 导出 storage_state 失败: 磁盘满了"


# ── profile 的 origin 打不开 ───────────────────────────────────────

def test_check_auth_does_not_call_it_logged_out_when_the_origin_is_down(monkeypatch):
    """判定规则读的是页面，站点打不开就判不了：ok=false、authenticated 是 null、error 说原因
    ——不是在空白页 / 错误页上判一个「未登录」。"""
    state, proxy = _wired(monkeypatch)
    _unreachable(monkeypatch, DOWN)
    _profile("intranet", DOWN, DOWN_CHECK)
    step = _run([{"action": "check_auth", "name": "intranet"}])["steps"][0]
    assert step["ok"] is False
    assert step["error"] == f"打不开 profile 的 origin {DOWN}，判不了登录态：{REFUSED}"
    assert step["data"]["name"] == "intranet" and step["data"]["authenticated"] is None
    assert "这不是登录态失效" in step["data"]["ai_hint"] and "稍后重试 check_auth" in step["hint"]["suggestion"]


def test_a_cookie_check_still_judges_when_the_origin_is_down(monkeypatch):
    """cookie_exists 不读页面：站点打不开照样判得了。"""
    state, proxy = _wired(monkeypatch)
    _unreachable(monkeypatch, DOWN)
    _profile("intranet", DOWN, {"type": "cookie_exists", "name": "sid"})
    asked = []

    async def has_valid_cookie(name, domain):
        asked.append((name, domain))
        return True

    monkeypatch.setattr(proxy, "_has_valid_cookie", has_valid_cookie)
    data = _run([{"action": "check_auth", "name": "intranet"}])["steps"][0]["data"]
    assert data["ok"] is True and data["authenticated"] is True and data["method"] == "cookie_exists"
    assert asked == [("sid", None)]


def test_ensure_auth_runs_no_login_command_on_a_page_that_is_not_the_origin(monkeypatch):
    state, proxy = _wired(monkeypatch)
    _unreachable(monkeypatch, DOWN)
    _profile("intranet", DOWN, DOWN_CHECK)
    out = _ensure("intranet", [{"action": "navigate", "url": "http://login.example/"},
                               {"action": "click", "selector": "#login"}])
    assert out["ok"] is False and out["result"] == "check_failed"
    assert out["error"] == f"打不开 profile 的 origin {DOWN}，判不了登录态：{REFUSED}"
    assert "steps" not in out                                   # 一条登录命令都没跑
    assert proxy._pages["profile::intranet"].url == "about:blank" and "http://login.example/" \
        not in proxy._pages["profile::intranet"].goto_calls


def test_load_profile_reports_an_origin_it_could_not_open(monkeypatch):
    """登录态注入了、origin 没打开：ok 仍是 true（context 建出来了、操作目标在它那一页上），
    但 navigated=false、navigation_error 是原因——不报成一次干净的加载。"""
    state, proxy = _wired(monkeypatch)
    _unreachable(monkeypatch, DOWN)
    _profile("intranet", DOWN, DOWN_CHECK)
    data = _run([{"action": "load_profile", "name": "intranet"}])["steps"][0]
    assert data["ok"] is True
    assert data["data"] == {"ok": True, "success": True, "name": "intranet", "into": "new",
                            "context": "profile::intranet", "origin": DOWN, "navigated": False,
                            "navigation_error": REFUSED, "ai_hint": data["data"]["ai_hint"]}
    assert "登录态已注入" in data["data"]["ai_hint"] and REFUSED in data["data"]["ai_hint"]


def test_load_profile_says_when_it_did_open_the_origin(monkeypatch):
    state, proxy = _wired(monkeypatch)
    _profile("shop", SHOP, URL_CHECK)
    data = _run([{"action": "load_profile", "name": "shop"}])["steps"][0]["data"]
    assert data["navigated"] is True and "navigation_error" not in data
    assert proxy._pages["profile::shop"].url == SHOP
    _profile("shop2", SHOP, URL_CHECK)        # 没要求导航（navigate=false）：不带 navigated
    plain = _run([{"action": "load_profile", "name": "shop2", "navigate": False}], sid="s2")["steps"][0]["data"]
    assert plain["ok"] is True and "navigated" not in plain and "navigation_error" not in plain


def test_a_handwritten_profile_with_a_bad_cookie_says_what_is_wrong_with_it(monkeypatch):
    """手写的 profile 里 cookie 少了字段：Playwright 的原因在报文的第二行（首行只是个开头），要带上。"""
    state, proxy = _wired(monkeypatch)
    _profile("handwritten", SHOP, URL_CHECK,
             cookies=[{"name": "sid", "value": "x", "domain": "shop.example"}])

    async def new_context(**kwargs):
        raise RuntimeError("Browser.new_context: Error setting storage state:\n"
                           "Cookie should have a url or a domain/path pair")

    monkeypatch.setattr(proxy._browser, "new_context", new_context)
    step = _run([{"action": "load_profile", "name": "handwritten"}])["steps"][0]
    assert step["ok"] is False
    assert step["error"] == ("创建 context 失败: Browser.new_context: Error setting storage state: "
                             "Cookie should have a url or a domain/path pair")


# ── 意外失败也不抛出去：/auth/ensure 恒返 200 ──────────────────────

def test_a_profile_that_cannot_be_written_to_disk_is_reported(monkeypatch):
    """登录成功了、profile 落盘时磁盘满了：报 save_failed 与原因，不把 OSError 抛给 HTTP 层。"""
    state, proxy = _wired(monkeypatch)
    _profile("shop", SHOP, LOGIN_CHECK)

    def no_space(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(json, "dump", no_space)       # 读 profile 用的是 json.load，不受影响
    out = _ensure("shop", [{"action": "navigate", "url": f"{SHOP}/console"}])
    assert out["ok"] is False and out["result"] == "save_failed"
    assert out["error"] == "已经登录，但 profile 没存上: 写入 profile 失败: [Errno 28] No space left on device"
    assert out["detail"]["authenticated"] is True
    report = _run([{"action": "navigate", "url": "http://target.example/"},
                   {"action": "save_profile", "name": "handmade"}], sid="writer")
    assert report["steps"][1]["ok"] is False
    assert report["steps"][1]["error"] == "写入 profile 失败: [Errno 28] No space left on device"


def test_a_profile_page_that_cannot_be_opened_is_reported_and_its_context_closed(monkeypatch):
    """context 建出来了、页没开出来（浏览器中途断开）：报原因，刚建的 context 关掉。"""
    state, proxy = _wired(monkeypatch)
    _profile("shop", SHOP, URL_CHECK)

    async def new_page(self):
        raise RuntimeError("Target closed")

    monkeypatch.setattr(fake_browser.Context, "new_page", new_page)
    step = _run([{"action": "load_profile", "name": "shop"}])["steps"][0]
    assert step["ok"] is False and step["error"] == "创建 profile 页失败: Target closed"
    assert "profile::shop" not in proxy._pages and proxy._browser.contexts[-1].closed


def test_an_unexpected_crash_inside_ensure_auth_comes_back_as_a_failure(monkeypatch, capsys):
    """/auth/ensure 与 /run 同一口径：意外崩溃时 traceback 落服务日志，调用方拿一行原因、恒返 200。"""
    state, proxy = _wired(monkeypatch)
    _profile("shop", SHOP, URL_CHECK)

    async def ensure_auth(name=None, login_commands=None):
        raise RuntimeError("boom")

    monkeypatch.setattr(proxy, "ensure_auth", ensure_auth)
    out = _post(routes.handle_auth_ensure, {"profile": "shop", "session_id": "s"})
    assert out["ok"] is False and out["error"] == "登录确保崩溃: RuntimeError: boom"
    assert "登录确保意外崩溃: RuntimeError: boom" in capsys.readouterr().out
