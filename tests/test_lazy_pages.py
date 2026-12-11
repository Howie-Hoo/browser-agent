"""惰性建页 — 会话登记不建页，到第一条用到页面的命令才在会话自己的 context 里开。

真实 BrowserProxy + 真实运行态 + 真实执行器（经 HTTP 处理函数），底下是假浏览器
（tests/fake_browser.py）：断言的是「浏览器里实际多出了几个标签页、开在哪个 context」。
运行：pytest tests/test_lazy_pages.py -q
"""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import browser_attach  # noqa: E402  attach 解析
from browser_agent import routes  # noqa: E402  HTTP 处理函数
from browser_agent.proxy import BrowserProxy  # noqa: E402  浏览器操作核心（底下是假栈）
from browser_harness import (  # noqa: E402
    BASE,
    actions as _actions,
    attached_with_user_tabs as _attached_with_user_tabs,
    post as _post,
    run_batch as _run,
    tab_urls as _tab_urls,
    wired as _wired,
)
import fake_browser  # noqa: E402
from fake_browser import Browser, Context, open_tabs, patch_playwright  # noqa: E402


# ── 连接 / 启动：不开页 ─────────────────────────────────────────

def test_launching_a_managed_browser_opens_no_tab(monkeypatch):
    patch_playwright(monkeypatch, launch=Browser())
    proxy = BrowserProxy(stealth_enabled=False, headless=True)
    asyncio.run(proxy.start())
    assert len(proxy._browser.contexts) == 1             # 只有 default context
    assert proxy._browser.contexts[0].pages == []       # 没有标签页
    assert proxy._pages == {} and proxy.current_url == ""


def test_connecting_to_the_users_browser_opens_no_tab(monkeypatch):
    """attach：连接只多出一条 CDP 连接。用户原本的标签页原样，不多出一个空白页。"""
    user = Context("user")
    inbox = user.add_page("https://mail.example/inbox")
    patch_playwright(monkeypatch, connect=Browser(contexts=[user]))
    pinned = []
    monkeypatch.setattr(browser_attach, "resolve_endpoint", lambda attach_dir, cdp_endpoint: {
        "ok": True, "endpoint": "http://127.0.0.1:9/devtools/browser/x",
        "browser_dir": "/users/chrome", "source": "dir"})
    monkeypatch.setattr(browser_attach, "attach_identity", lambda info: "identity")
    monkeypatch.setattr(browser_attach, "pin_mismatch_error", lambda identity: "")
    monkeypatch.setattr(browser_attach, "set_pinned_dir", lambda identity: pinned.append(identity))

    proxy = BrowserProxy(mode="attach", stealth_enabled=False)
    asyncio.run(proxy.start())

    assert user.pages == [inbox]
    assert proxy._contexts["default"] is user and proxy._pages == {}
    assert proxy._shared_default_context and pinned == ["identity"]


# ── 命令批：第一条用到页面的命令才开页 ───────────────────────────

def test_a_batch_that_needs_no_page_opens_no_tab(monkeypatch):
    state, proxy = _wired(monkeypatch)
    report = _run([{"action": "get_session_context"}, {"action": "wait_ms", "ms": 1}])
    assert report["ok"], report
    assert _tab_urls(proxy) == [] and proxy._browser.contexts == [proxy._contexts["default"]]
    assert state.has_session("s") and not state.has_live_page("s")


def test_the_first_page_command_opens_one_tab_navigated_to_base_url(monkeypatch):
    state, proxy = _wired(monkeypatch)
    report = _run([{"action": "get_title"}, {"action": "get_url"}])
    assert _actions(report) == ["navigate", "get_title", "get_url"]
    assert report["steps"][0]["comment"] == "空白页：先导航到 base_url"
    tabs = open_tabs(proxy)
    assert len(tabs) == 1 and tabs[0].url == BASE          # 只开了一页，已经在 base_url 上
    assert tabs[0] is proxy._pages["s"]
    assert tabs[0].context is not proxy._contexts["default"]   # 开在会话自己独占的 context 里


def test_a_batch_that_brings_its_own_navigate_opens_one_tab_and_nothing_else(monkeypatch):
    state, proxy = _wired(monkeypatch)
    report = _run([{"action": "navigate", "url": "http://target.example/"}, {"action": "get_url"}])
    assert _actions(report) == ["navigate", "get_url"]
    assert _tab_urls(proxy) == ["http://target.example/"]


def test_pageless_commands_in_front_do_not_change_what_gets_opened(monkeypatch):
    state, proxy = _wired(monkeypatch)
    report = _run([{"action": "wait_ms", "ms": 1}, {"action": "get_url"}])
    assert _actions(report) == ["wait_ms", "navigate", "get_url"]
    assert _tab_urls(proxy) == [BASE]


def test_later_batches_of_the_session_reuse_that_tab(monkeypatch):
    state, proxy = _wired(monkeypatch)
    _run([{"action": "navigate", "url": "http://target.example/"}])
    report = _run([{"action": "get_url"}])
    assert _actions(report) == ["get_url"]                 # 页上有内容：不再自动导航
    assert _tab_urls(proxy) == ["http://target.example/"]


def test_a_blank_tab_left_by_an_earlier_batch_is_navigated_by_the_next_one(monkeypatch):
    """批里 new_tab 开出来的页是空白的；下一个批不带 navigate 时，自动导航落在它上面
    （锁内重钉到会话当前那一页）。"""
    state, proxy = _wired(monkeypatch)
    assert _run([{"action": "new_tab", "name": "work"}])["ok"]
    assert _tab_urls(proxy) == ["about:blank"]
    report = _run([{"action": "get_url"}])
    assert _actions(report) == ["navigate", "get_url"]
    assert _tab_urls(proxy) == [BASE] and proxy._pages["s::work"].url == BASE


def test_new_tab_as_the_first_command_opens_that_tab_only(monkeypatch):
    state, proxy = _wired(monkeypatch)
    report = _run([{"action": "new_tab", "name": "work"},
                   {"action": "navigate", "url": "http://target.example/"}], sid="iso")
    assert _actions(report) == ["new_tab", "navigate"]
    tabs = open_tabs(proxy)
    assert len(tabs) == 1 and tabs[0] is proxy._pages["iso::work"]
    assert tabs[0].context is proxy._contexts["iso"]
    assert proxy._contexts["iso"] is not proxy._contexts["default"]   # 没开进别人的 cookie 空间


def test_new_tab_without_a_session_goes_to_the_default_context():
    """不认识会话的用法（直接调 API）：没有当前页时新页落在 default context。"""
    proxy = BrowserProxy(stealth_enabled=False)
    proxy._browser = Browser()
    proxy._contexts["default"] = Context("default")
    asyncio.run(proxy.new_tab("x"))
    assert proxy._pages["x"].context is proxy._contexts["default"]


def test_auto_navigation_follows_the_running_browser(monkeypatch):
    """请求带入的地址只作用于那一次冷启动——之后的自动导航跟着当前这个浏览器走，
    服务级配置不被改写。"""
    state, proxy = _wired(monkeypatch)
    service_level = state.config["base_url"]
    state.browser_config = {**state.config, "base_url": "http://launched.example"}
    report = _run([{"action": "get_title"}])
    assert report["steps"][0]["data"]["url"] == "http://launched.example"
    assert state.config["base_url"] == service_level


def test_a_user_session_opens_its_tab_in_the_shared_default_context(monkeypatch):
    state, proxy = _wired(monkeypatch, mode="attach")
    report = _run([{"action": "navigate", "url": "http://target.example/"}], sid="u", context="user")
    assert _actions(report) == ["navigate"]
    assert open_tabs(proxy)[0] is proxy._pages["u"]
    assert proxy._pages["u"].context is proxy._contexts["default"]
    assert len(proxy._browser.contexts) == 1               # 没有另建 context


# ── 开不了页的时候 ─────────────────────────────────────────────

def test_a_disconnected_browser_fails_the_page_command_cleanly(monkeypatch):
    state, proxy = _wired(monkeypatch)
    _run([{"action": "wait_ms", "ms": 1}])                  # 会话登记了，还没有页
    proxy._browser.connected = False                       # 浏览器在这期间断了
    report = _run([{"action": "get_title"}, {"action": "wait_ms", "ms": 1}])
    assert _actions(report) == ["get_title", "wait_ms"]
    assert report["steps"][0]["ok"] is False and "无可用页面" in report["steps"][0]["error"]
    assert report["steps"][1]["ok"] is True and report["ok"] is False   # 不用页的命令照常


# ── 不经命令批的入口：检验与状态 ─────────────────────────────────

def test_check_opens_the_page_and_navigates_it_to_base_url(monkeypatch, tmp_path):
    state, proxy = _wired(monkeypatch)
    monkeypatch.setattr(routes, "report_dir", lambda: str(tmp_path))   # 检验报告落临时目录，不落仓库的 temp/
    out = _post(routes.handle_check, {"type": "dom", "session_id": "s"})
    assert out["ok"], out
    assert _tab_urls(proxy) == [BASE]


def test_check_navigates_a_fresh_page_to_base_url_by_the_same_rule(monkeypatch, tmp_path):
    """/check 前的那次 base_url 导航与命令批里的自动导航同一个口径：只等 load 事件。"""
    state, proxy = _wired(monkeypatch)
    monkeypatch.setattr(routes, "report_dir", lambda: str(tmp_path))
    seen = []
    original = fake_browser.Page.goto

    async def goto(self, url, wait_until=None):
        seen.append(wait_until)
        return await original(self, url, wait_until)

    monkeypatch.setattr(fake_browser.Page, "goto", goto)
    out = _post(routes.handle_check, {"type": "dom", "session_id": "s"})
    assert out["ok"] and seen == ["load"] and _tab_urls(proxy) == [BASE]


def test_status_reports_no_url_until_a_session_opens_a_page(monkeypatch):
    state, proxy = _wired(monkeypatch)
    out = _post(routes.handle_status, {})
    assert out["browser_active"] is True and out["current_url"] is None
    _run([{"action": "navigate", "url": "http://target.example/"}])
    assert _post(routes.handle_status, {})["current_url"] == "http://target.example/"


def test_status_still_reports_the_last_page_after_a_pageless_batch(monkeypatch):
    """/status 的 current_url、关浏览器前的 auto_save、心跳探测读的是进程级回退值：不开页
    的批跑过之后，它仍然指向最近一个有页的批所在的页。"""
    state, proxy = _wired(monkeypatch)
    _run([{"action": "navigate", "url": "http://target.example/"}], sid="a")
    _run([{"action": "list_sites"}], sid="quiet")            # 别的会话跑了一个不开页的批
    assert _post(routes.handle_status, {})["current_url"] == "http://target.example/"


# ── 批里自己选定的页 ─────────────────────────────────────────────

def test_a_page_opened_inside_the_batch_is_left_as_it_is(monkeypatch):
    """批里 new_tab 开出来的空白页，同一批里不替它导航到 base_url——去向由后面的命令给。"""
    state, proxy = _wired(monkeypatch)
    report = _run([{"action": "new_tab", "name": "work"}, {"action": "get_url"}])
    assert _actions(report) == ["new_tab", "get_url"]
    assert report["steps"][1]["data"]["url"] == "about:blank"


def test_load_profile_into_current_gets_a_page_first(monkeypatch, isolated_home):
    """load_profile 的 into="current" 注入的是会话当前的页：没有页就先开，且不先导航。"""
    state, proxy = _wired(monkeypatch)
    profiles = isolated_home / "profiles"
    profiles.mkdir(parents=True)
    (profiles / "work.json").write_text(json.dumps({
        "name": "work",
        "auth": {"origin": "http://intranet.example/",
                 "check": {"type": "url_pattern", "pattern": "/login"}},
        "storage_state": {"cookies": [{"name": "sid", "value": "dummy-session-value",
                                        "domain": "intranet.example"}],
                          "origins": []}}), encoding="utf-8")
    report = _run([{"action": "load_profile", "name": "work", "into": "current"},
                   {"action": "get_url"}, {"action": "eval_js", "script": "ping: ok"}])
    assert report["ok"], report
    assert _actions(report) == ["load_profile", "get_url", "eval_js"]       # 没有自动导航那一步
    tab = proxy._pages["s"]
    assert report["steps"][1]["data"]["url"] == "http://intranet.example/"    # 注入时自己 goto 到 origin
    assert tab.goto_calls == ["http://intranet.example/"]
    assert tab.context.cookies[0]["name"] == "sid"


def test_closing_the_tab_a_command_picked_restores_the_blank_page_navigation(monkeypatch):
    """new_tab 选的页随后被关掉：之后开出来的会话首页是空白页，照常先导航到 base_url。"""
    state, proxy = _wired(monkeypatch)
    report = _run([{"action": "new_tab", "name": "work"}, {"action": "close_tab", "name": "work"},
                   {"action": "get_url"}])
    assert _actions(report) == ["new_tab", "close_tab", "navigate", "get_url"]
    assert report["steps"][3]["data"]["url"] == BASE


def test_a_page_opened_by_check_auth_is_not_auto_navigated(monkeypatch, isolated_home):
    """check_auth(name) 会加载 profile、开一个它自己的空白页：那也是批里命令选定的页。"""
    state, proxy = _wired(monkeypatch)
    profiles = isolated_home / "profiles"
    profiles.mkdir(parents=True)
    (profiles / "work.json").write_text(json.dumps(
        {"name": "work", "auth": {}, "storage_state": {"cookies": [], "origins": []}}), encoding="utf-8")
    report = _run([{"action": "check_auth", "name": "work"}, {"action": "get_url"}])
    assert report["ok"], report
    assert _actions(report) == ["check_auth", "get_url"]
    assert report["steps"][1]["data"]["url"] == "about:blank"


def test_check_auth_without_a_name_does_not_count_as_picking_a_page(monkeypatch):
    state, proxy = _wired(monkeypatch)
    report = _run([{"action": "check_auth"}, {"action": "get_url"}])
    assert report["ok"] and report["steps"][-1]["data"]["url"] == BASE


def test_falling_back_to_another_page_of_the_session_repins_the_batch(monkeypatch):
    """关掉收养的页之后，会话回落到名下自己那一页——回落页要钉到本批路由上，同一条批里
    紧接着的命令才找得到它。"""
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")
    _run([{"action": "navigate", "url": "http://target.example/"}])            # 会话自己的一页
    _run([{"action": "adopt_tab", "name": "inbox", "url": "mail.example"}])    # 当前落在收养的页上
    report = _run([{"action": "close_tab", "name": "inbox"}, {"action": "get_url"}])
    assert _actions(report) == ["close_tab", "get_url"], report
    assert report["steps"][1]["data"]["url"] == "http://target.example/"


def test_rejected_check_and_auth_requests_open_no_page(monkeypatch):
    """类型不认识的检验、profile 名不合法的登录确保：请求被拒，不登记会话，浏览器里
    不该多出一页。"""
    state, proxy = _wired(monkeypatch)
    out = _post(routes.handle_check, {"type": "nope", "session_id": "s"})
    assert out["ok"] is False and "未知类型" in out["error"]
    out = _post(routes.handle_auth_ensure, {"profile": "../etc", "session_id": "s"})
    assert out["ok"] is False and state.sessions == {} and open_tabs(proxy) == []
