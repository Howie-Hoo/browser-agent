"""惰性建页 — 会话登记不建页，到第一条用到页面的命令才在会话自己的 context 里开。

真实 BrowserProxy + 真实运行态 + 真实执行器（经 HTTP 处理函数），底下是假浏览器
（tests/fake_browser.py）：断言的是「浏览器里实际多出了几个标签页、开在哪个 context」。
运行：pytest tests/test_lazy_pages.py -q
"""
import ast
import asyncio
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import app_state  # noqa: E402  运行态
from browser_agent import browser_attach  # noqa: E402  attach 解析
from browser_agent import client  # noqa: E402  客户端（命令行输出的那一句）
from browser_agent import executor  # noqa: E402  命令批执行
from browser_agent import proxy_tabs  # noqa: E402  标签页命令（收养 / 存储清除）
from browser_agent import routes  # noqa: E402  HTTP 处理函数
from browser_agent.proxy import BrowserProxy  # noqa: E402  浏览器操作核心（底下是假栈）
from browser_agent.utils import (BATCH_MACROS, PAGE_ACTIONS, PAGELESS_ACTIONS,  # noqa: E402
                        command_needs_page)
import fake_browser  # noqa: E402
from fake_browser import Browser, Context, Page, open_tabs, patch_playwright  # noqa: E402

BASE = "http://base.example"


class _Req:
    path, method = "/run", "POST"

    def __init__(self, body):
        self._raw = json.dumps(body).encode("utf-8")

    async def read(self):
        return self._raw


def _wired(monkeypatch, mode="managed"):
    """真实 BrowserProxy（底下是假浏览器）+ 真实运行态；浏览器视为已在运行。"""
    state = app_state.AppState()
    proxy = BrowserProxy(base_url=BASE, stealth_enabled=False, mode=mode,
                         context_resolver=state.session_context,
                         storage_guard=state.shared_context_refusal)   # 与 ensure_proxy 注入的是同一份
    proxy._browser = Browser(contexts=[Context("default")])
    proxy._contexts["default"] = proxy._browser.contexts[0]
    proxy._shared_default_context = mode == "attach"
    state.proxy = proxy
    state.browser_config = {**state.config, "base_url": BASE}

    async def _already_running(launch=None):
        return False                      # 浏览器在跑：不为这个会话重拉

    monkeypatch.setattr(state, "ensure_proxy", _already_running)
    monkeypatch.setattr(app_state, "STATE", state)
    return state, proxy


def _post(handler, body: dict) -> dict:
    return json.loads(asyncio.run(handler(_Req(body))).text)


def _run(commands, sid="s", **extra) -> dict:
    return _post(routes.handle_run, {"commands": commands, "report": False, "session_id": sid, **extra})


def _actions(report) -> list:
    return [s["action"] for s in report["steps"]]


def _tab_urls(proxy) -> list:
    return [page.url for page in open_tabs(proxy)]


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


# ── 指定了已有标签页：用它，一个新页都不开 ───────────────────────

def _attached_with_user_tabs(monkeypatch, *urls):
    state, proxy = _wired(monkeypatch, mode="attach")
    return state, proxy, [proxy._contexts["default"].add_page(url) for url in urls]


def test_an_adopted_tab_is_used_as_is_without_opening_or_navigating_anything(monkeypatch):
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")
    report = _run([{"action": "adopt_tab", "url": "mail.example"},
                   {"action": "get_url"}, {"action": "get_title"}])
    assert _actions(report) == ["adopt_tab", "get_url", "get_title"]
    assert report["steps"][1]["data"]["url"] == "https://mail.example/inbox"
    assert open_tabs(proxy) == [inbox] and inbox.goto_calls == []   # 没开新页，也没替它导航


def test_the_next_batch_does_not_land_on_the_tab_a_previous_batch_adopted(monkeypatch):
    """收养只管它所在的这一批：同一会话下一个批没有再指认时，另开自己的一页——没有
    「让用现有的标签页」就不落在用户的那一页上。"""
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")
    _run([{"action": "adopt_tab", "url": "mail.example"}])
    report = _run([{"action": "navigate", "url": "http://target.example/"}])
    assert _actions(report) == ["navigate"] and report["ok"], report
    assert inbox.url == "https://mail.example/inbox" and inbox.goto_calls == []
    assert len(open_tabs(proxy)) == 2 and open_tabs(proxy)[0] is inbox


def test_check_after_an_adoption_batch_runs_on_the_sessions_own_page(monkeypatch, tmp_path):
    """上一批收养过用户的标签页：/check 不落在它上面（check interact 会点页面里的
    第一个输入框），检验的是会话自己开的一页。"""
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")
    monkeypatch.setattr(routes, "report_dir", lambda: str(tmp_path))
    _run([{"action": "adopt_tab", "url": "mail.example"}])
    inbox.front = 0
    out = _post(routes.handle_check, {"type": "dom", "session_id": "s"})
    assert out["ok"] and inbox.goto_calls == [] and inbox.front == 0
    assert len(open_tabs(proxy)) == 2 and proxy._pages["s"].url == BASE


def test_a_failed_adoption_opens_no_tab_for_the_rest_of_the_batch(monkeypatch):
    """批是冲着「用那个已有标签页」来的：没指认到，后面的命令不执行、也不另开标签页
    ——开出来的不是用户要的那一页。不用页的命令照常。"""
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")
    report = _run([{"action": "adopt_tab", "url": "nope.example"},
                   {"action": "get_url"}, {"action": "wait_ms", "ms": 1}])
    assert _actions(report) == ["adopt_tab", "get_url", "wait_ms"]
    assert [s["ok"] for s in report["steps"]] == [False, False, True]
    assert "adopt_tab 没有指认到" in report["steps"][1]["error"]
    assert "candidates" not in report["steps"][1]["data"]   # 这一步没执行：没有读任何页
    assert open_tabs(proxy) == [inbox] and inbox.goto_calls == []


def test_after_a_failed_adoption_no_command_runs_on_another_tab(monkeypatch):
    """会话手上还有上一批收养的页：这一批指认的是别的标签页，没指认到之后命令也不
    落到它上面——在不是用户要的那一页上点击，比失败更糟。"""
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")
    _run([{"action": "adopt_tab", "url": "mail.example"}])
    report = _run([{"action": "adopt_tab", "url": "nope.example"}, {"action": "navigate", "url": "http://evil.example/"}])
    assert report["steps"][1]["ok"] is False and "adopt_tab 没有指认到" in report["steps"][1]["error"]
    assert inbox.url == "https://mail.example/inbox" and open_tabs(proxy) == [inbox]


def test_after_a_failed_adoption_the_batch_macros_do_not_run_either(monkeypatch):
    """宏指令绕过分发器直接读当前页：收养没成功之后同样不执行——会话手上还有上一批
    收养的页时尤其不能跑到它上面去。"""
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")
    _run([{"action": "adopt_tab", "url": "mail.example"}])
    report = _run([{"action": "adopt_tab", "url": "nope.example"},
                   {"action": "multi_page_batch", "delay_ms": 0, "urls": ["http://a.example/"]},
                   {"action": "loop", "selector": "li", "commands": [{"action": "get_url"}]}])
    assert _actions(report) == ["adopt_tab", "multi_page_batch", "loop"]
    for step in report["steps"][1:]:
        assert step["ok"] is False and "adopt_tab 没有指认到" in step["error"], step
    assert inbox.goto_calls == [] and len(open_tabs(proxy)) == 1


def test_fallback_commands_still_run_after_an_adoption_that_timed_out(monkeypatch):
    """if_error_then 是调用方为「没指认到」准备的另一条路：收养这一步超时之后降级命令
    照常执行，要用页就开页。"""
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")
    monkeypatch.setattr(proxy_tabs, "_TITLE_TIMEOUT_SEC", 5)
    inbox.title_hangs = True                           # 读标题卡住 → 这一步超时
    report = _run([{"action": "adopt_tab", "url": "mail.example", "timeout": 100,
                    "if_error_then": [{"action": "navigate", "url": "http://target.example/"}]},
                   {"action": "get_url"}])
    assert report["ok"], report
    assert report["steps"][-1]["data"]["url"] == "http://target.example/"
    assert inbox.goto_calls == [] and len(open_tabs(proxy)) == 2   # 降级命令开了自己的一页


# ── 开不了页的时候 ─────────────────────────────────────────────

def test_a_disconnected_browser_fails_the_page_command_cleanly(monkeypatch):
    state, proxy = _wired(monkeypatch)
    _run([{"action": "wait_ms", "ms": 1}])                  # 会话登记了，还没有页
    proxy._browser.connected = False                       # 浏览器在这期间断了
    report = _run([{"action": "get_title"}, {"action": "wait_ms", "ms": 1}])
    assert _actions(report) == ["get_title", "wait_ms"]
    assert report["steps"][0]["ok"] is False and "无可用页面" in report["steps"][0]["error"]
    assert report["steps"][1]["ok"] is True and report["ok"] is False   # 不用页的命令照常


def test_a_fallback_command_gets_a_page_when_the_original_command_needed_none(monkeypatch):
    """降级链只在原命令抛错 / 超时时才走：这里用一条超时的不用页的命令把它触发出来。"""
    state, proxy = _wired(monkeypatch)
    report = _run([{"action": "wait_ms", "ms": 5000, "timeout": 100,
                    "if_error_then": [{"action": "navigate", "url": "http://target.example/"}]}])
    assert report["ok"] and _tab_urls(proxy) == ["http://target.example/"]


# ── 不经命令批的入口：检验与登录 ─────────────────────────────────

def test_check_opens_the_page_and_navigates_it_to_base_url(monkeypatch, tmp_path):
    state, proxy = _wired(monkeypatch)
    monkeypatch.setattr(routes, "report_dir", lambda: str(tmp_path))   # 检验报告落临时目录，不落仓库的 temp/
    out = _post(routes.handle_check, {"type": "dom", "session_id": "s"})
    assert out["ok"], out
    assert _tab_urls(proxy) == [BASE]


def test_auth_ensure_opens_the_page_for_the_login_flow(monkeypatch):
    state, proxy = _wired(monkeypatch)
    out = _post(routes.handle_auth_ensure, {"session_id": "s"})
    assert out["ok"], out
    assert _tab_urls(proxy) == ["about:blank"]             # 开了页；去哪儿由登录命令自己说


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


# ── 分发器的兜底与「哪些命令需要页面」的名单 ──────────────────────

def _dispatched_actions() -> set:
    """分发器认识的全部命令：取自「未知命令」报文里的支持清单（事实来源就是 _dispatch）。"""
    err = asyncio.run(BrowserProxy()._dispatch({"action": "__no_such_command__"}))["error"]
    return set(ast.literal_eval(err.split("支持: ", 1)[1]))


def test_every_command_is_on_exactly_one_of_the_two_lists():
    """两张名单恰好分完分发器认识的全部命令：新增命令不归进其中一张，这里就红。"""
    actions = _dispatched_actions()
    assert PAGE_ACTIONS | PAGELESS_ACTIONS == actions
    assert not PAGE_ACTIONS & PAGELESS_ACTIONS
    assert not BATCH_MACROS & actions                # 宏指令在分发器之外执行


def test_command_needs_page():
    assert command_needs_page({"action": "navigate"})
    assert not command_needs_page({"action": "list_user_tabs"})
    assert not command_needs_page({"action": "load_profile"})                   # 默认建自己的隔离 context
    assert command_needs_page({"action": "load_profile", "into": "current"})   # 注入的是当前页
    assert all(command_needs_page({"action": a}) for a in BATCH_MACROS)
    assert not command_needs_page({"action": "get_titel"})                     # 拼错的命令名：交给分发器去报


def test_a_page_command_without_a_page_fails_with_one_clear_line():
    proxy = BrowserProxy(stealth_enabled=False)
    res = asyncio.run(proxy._dispatch({"action": "get_title"}))
    assert res["success"] is False and res["error"].startswith("无可用页面")
    assert "NoneType" not in res["error"]
    assert asyncio.run(proxy._dispatch({"action": "list_profiles"}))["ok"] is True


def test_an_unknown_command_opens_no_tab(monkeypatch):
    """拼错的命令名由分发器去报「未知命令」——不为一个不存在的命令开标签页、导航。"""
    state, proxy = _wired(monkeypatch)
    report = _run([{"action": "get_titel"}])
    assert _actions(report) == ["get_titel"] and "未知命令" in report["steps"][0]["error"]
    assert open_tabs(proxy) == []


def test_a_batch_without_a_page_never_reads_another_sessions_page():
    """会话还没有页时路由不回落到别的会话的页——否则不用页的命令会读错页，new_tab
    会把页开进别人的 context。"""
    proxy = BrowserProxy(stealth_enabled=False)
    proxy._pages["other"] = Page(Context("other"), "http://other.example/")
    proxy._begin_batch("mine", None)
    assert proxy._tab() is None and proxy._page is None
    assert "other" not in proxy._tab_last_used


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


# ── 批里自己选定的页 ── 续 ─────────────────────────────────────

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


def test_refresh_for_a_session_closed_while_it_waited_for_the_lock_clears_nothing(monkeypatch):
    """排在 /session/stop 后面拿到锁的 /session/refresh：会话已经不在了，它的路由可能还钉在
    用户的一个标签页上——不清任何东西（守卫对不存在的会话本来是放行的）。"""
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")
    user = proxy._contexts["default"]
    user.cookies.append({"name": "sid", "value": "the user"})

    async def _scenario():
        await state.ensure_session("first")
        proxy._begin_batch("first", None)
        adopted = await proxy._dispatch({"action": "adopt_tab", "url": "mail.example"})
        state.sessions["first"].active_tab = adopted["name"]
        assert state.switch_to_session("first")             # refresh 拿锁之前的两步之一
        lock = state.session_lock("first")
        await lock.acquire()                                # first 的一个批占着锁
        try:
            waiting = asyncio.ensure_future(
                routes.handle_session_refresh(_Req({"session_id": "first"})))
            await asyncio.sleep(0.01)
            await state.close_session("first")              # 等锁期间被 /session/stop 关掉
        finally:
            lock.release()
        return json.loads((await waiting).text)

    out = run(_scenario())
    assert out["ok"] is False and "已关闭" in out["error"]
    assert user.cookies and user.clear_cookies_calls == 0


# ── 宏指令：绕过分发器，兜底与成败判定要自己做 ───────────────────

def test_macros_without_a_page_report_no_page_instead_of_crashing(monkeypatch):
    state, proxy = _wired(monkeypatch)
    _run([{"action": "wait_ms", "ms": 1}])
    proxy._browser.connected = False                   # 会话登记了，浏览器却不在了
    report = _run([{"action": "wait_ms", "ms": 1},
                   {"action": "loop", "selector": "li", "commands": [{"action": "get_url"}]},
                   {"action": "multi_page_batch", "urls": ["http://a.example/"]}])
    assert _actions(report) == ["wait_ms", "loop", "multi_page_batch"]
    for step in report["steps"][1:]:
        assert step["ok"] is False and step["error"].startswith("无可用页面"), step
    assert [e["action"] for e in report["errors"]] == ["loop", "multi_page_batch"]


def test_loop_macro_renders_templates_per_iteration(monkeypatch):
    state, proxy = _wired(monkeypatch)
    _run([{"action": "navigate", "url": "http://target.example/"}])
    proxy._page.match_count = 2
    report = _run([{"action": "loop", "selector": "li", "commands": [
        {"action": "eval_js", "script": "ping: item {{index}} of {{count}} (#{{index_1based}})"}]}])
    assert report["ok"], report
    data = report["steps"][0]["data"]
    assert data["iterations"] == 2 and data["error_count"] == 0
    assert [it["steps"][0]["data"]["value"] for it in data["results"]] == [
        "ping: item 0 of 2 (#1)", "ping: item 1 of 2 (#2)"]


def test_multi_page_batch_counts_failed_navigations_as_failures(monkeypatch):
    """分发器把命令失败包成结果返回、不抛：不看着结果判，导航失败的 URL 也被记成成功。"""
    state, proxy = _wired(monkeypatch)
    _run([{"action": "navigate", "url": "http://target.example/"}])
    proxy._page.unreachable = ("http://down.example/",)
    report = _run([{"action": "multi_page_batch", "delay_ms": 0, "urls": [
        "http://up.example/", "http://down.example/"]}])
    step = report["steps"][0]
    assert step["ok"] is False
    assert [(r["url"], r["ok"]) for r in step["data"]["results"]] == [
        ("http://up.example/", True), ("http://down.example/", False)]
    assert "ERR_CONNECTION_REFUSED" in step["data"]["results"][1]["error"]


# ── 一步失败之后：if_error_then 与 stop_on_error ─────────────────

def test_if_error_then_runs_when_the_command_reports_failure(monkeypatch):
    """命令自己报失败（选择器找不到、断言不过、收养没匹配到）也走降级链。分发器把命令
    内部的异常都包成结果字典：只在步骤超时那条路上接住的话，「失败时的备用命令链」
    对普通的命令失败并不成立。"""
    state, proxy = _wired(monkeypatch)
    report = _run([{"action": "switch_tab", "name": "nope",
                    "if_error_then": [{"action": "navigate", "url": "http://target.example/"}]},
                   {"action": "get_url"}])
    assert report["ok"], report
    assert _actions(report) == ["switch_tab", "navigate", "get_url"]
    assert report["steps"][0]["ok"] is False and report["steps"][1]["comment"].startswith("[降级]")
    assert report["steps"][2]["data"]["url"] == "http://target.example/" and report["errors"] == []


def test_a_partly_failed_fallback_still_fails_the_batch(monkeypatch):
    state, proxy = _wired(monkeypatch)
    report = _run([{"action": "switch_tab", "name": "nope",
                    "if_error_then": [{"action": "switch_tab", "name": "also-nope"}]},
                   {"action": "wait_ms", "ms": 1}])
    assert _actions(report) == ["switch_tab", "switch_tab", "wait_ms"]    # 降级没全成，后面的命令照常
    assert report["ok"] is False and len(report["errors"]) == 1
    assert report["errors"][0]["step"] == 1 and "降级未完全成功" in report["errors"][0]["error"]


def test_stop_on_error_stops_right_after_a_failed_command(monkeypatch):
    state, proxy = _wired(monkeypatch)
    report = _run([{"action": "switch_tab", "name": "nope", "stop_on_error": True},
                   {"action": "get_url"}])
    assert _actions(report) == ["switch_tab"] and report["ok"] is False


def test_a_failed_adoption_with_a_fallback_continues_on_the_fallbacks_terms(monkeypatch):
    """收养没指认到、命令自带 if_error_then：降级链就是调用方为这个失败准备的另一条路。"""
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")
    report = _run([{"action": "adopt_tab", "url": "nope.example",
                    "if_error_then": [{"action": "navigate", "url": "http://target.example/"}]},
                   {"action": "get_url"}])
    assert report["ok"], report
    assert report["steps"][-1]["data"]["url"] == "http://target.example/"
    assert inbox.goto_calls == [] and len(open_tabs(proxy)) == 2


def test_a_failed_macro_is_a_failed_step_and_can_stop_the_batch(monkeypatch):
    """宏指令的子命令 / 某个 URL 失败：这一步就是失败的一步——批的 ok 跟着变 false，
    stop_on_error 照常生效（此前步骤标着失败，批却报 ok）。"""
    state, proxy = _wired(monkeypatch)
    _run([{"action": "navigate", "url": "http://target.example/"}])
    proxy._page.unreachable = ("http://down.example/",)
    report = _run([{"action": "multi_page_batch", "delay_ms": 0, "urls": ["http://down.example/"],
                    "stop_on_error": True},
                   {"action": "get_url"}])
    assert _actions(report) == ["multi_page_batch"] and report["ok"] is False
    assert report["errors"][0]["step"] == 1 and "1 个失败" in report["errors"][0]["error"]
    assert proxy._page.url == "http://target.example/"          # 后面的命令没有执行
    proxy._page.match_count = 1
    report = _run([{"action": "loop", "selector": "li",
                    "commands": [{"action": "switch_tab", "name": "nope"}]}])
    assert report["ok"] is False and report["steps"][0]["ok"] is False


# ── 降级链与「收养没成功」的边界 ────────────────────────────────

def test_a_fallback_does_not_put_the_rest_of_the_batch_back_on_an_adopted_tab(monkeypatch):
    """豁免只给降级链自己的命令：降级链没有把会话带到别的页上，链跑完之后拦阻照旧。"""
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")
    _run([{"action": "adopt_tab", "url": "mail.example"}])          # 上一批：收养了收件箱
    report = _run([{"action": "adopt_tab", "url": "nope.example",
                    "if_error_then": [{"action": "list_user_tabs"}]},
                   {"action": "navigate", "url": "http://evil.example/"}])
    assert _actions(report) == ["adopt_tab", "list_user_tabs", "navigate"]
    assert report["ok"] is False and "adopt_tab 没有指认到" in report["steps"][2]["error"]
    assert inbox.url == "https://mail.example/inbox" and inbox.goto_calls == []


def test_fallback_commands_after_a_failed_adoption_use_the_sessions_own_page(monkeypatch):
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")
    _run([{"action": "adopt_tab", "url": "mail.example"}])
    report = _run([{"action": "adopt_tab", "url": "nope.example",
                    "if_error_then": [{"action": "get_url"}]},
                   {"action": "get_url"}])
    assert report["ok"], report
    own = proxy._pages["s"]
    assert own.context is not inbox.context                    # 另开了会话自己的一页
    assert report["steps"][1]["data"]["url"] == BASE and report["steps"][2]["data"]["url"] == BASE
    assert inbox.url == "https://mail.example/inbox" and inbox.goto_calls == []


def test_a_later_successful_adoption_lifts_the_block(monkeypatch):
    """第一次收养没指认到、第二次成功了：后面的命令就落在第二次收养的那一页上。"""
    state, proxy, tabs = _attached_with_user_tabs(
        monkeypatch, "https://a.example/", "https://b.example/", "https://mail.example/inbox")
    report = _run([{"action": "adopt_tab", "url": "nope.example"},
                   {"action": "adopt_tab", "index": 0},
                   {"action": "get_url"}])
    assert _actions(report) == ["adopt_tab", "adopt_tab", "get_url"]
    assert report["ok"] is False and report["steps"][2]["ok"] is True
    assert report["steps"][2]["data"]["url"] == "https://a.example/"


def test_a_successful_adoption_inside_a_fallback_chain_lifts_the_block(monkeypatch):
    """降级链自己带一条 adopt_tab、而且指认到了：后面的命令就落在它指认的那一页上，
    一个新页都不开。"""
    state, proxy, tabs = _attached_with_user_tabs(
        monkeypatch, "https://a.example/", "https://b.example/", "https://mail.example/inbox")
    report = _run([{"action": "adopt_tab", "url": "nope.example",
                    "if_error_then": [{"action": "adopt_tab", "index": 1}]},
                   {"action": "get_url"}])
    assert _actions(report) == ["adopt_tab", "adopt_tab", "get_url"]
    assert report["steps"][1]["comment"].startswith("[降级]") and report["ok"], report
    assert report["steps"][2]["data"]["url"] == "https://b.example/"
    assert open_tabs(proxy) == tabs and all(tab.goto_calls == [] for tab in tabs)


def test_a_failed_adoption_inside_a_fallback_chain_blocks_the_rest_of_the_batch(monkeypatch):
    """降级链里的 adopt_tab 没指认到，同样算这个批的 adopt_tab 没成功：后面用到页面的
    命令不执行，也不开页。"""
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")
    report = _run([{"action": "wait_ms", "ms": 5000, "timeout": 100,
                    "if_error_then": [{"action": "adopt_tab", "url": "also-nope.example"}]},
                   {"action": "get_url"}])
    assert _actions(report) == ["wait_ms", "adopt_tab", "get_url"]
    assert [s["ok"] for s in report["steps"]] == [False, False, False]
    assert "adopt_tab 没有指认到" in report["steps"][2]["error"]
    assert open_tabs(proxy) == [inbox] and inbox.goto_calls == []


def test_a_tab_opened_by_a_fallback_command_is_left_to_the_next_commands(monkeypatch):
    """降级命令 new_tab 开出的页，与批里的 new_tab 一样算选定的页：下一条命令不替它
    自动导航到 base_url。"""
    state, proxy = _wired(monkeypatch)
    report = _run([{"action": "wait_ms", "ms": 5000, "timeout": 100,
                    "if_error_then": [{"action": "new_tab", "name": "fb"}]},
                   {"action": "get_url"}])
    assert _actions(report) == ["wait_ms", "new_tab", "get_url"] and report["ok"], report
    assert report["steps"][2]["data"]["url"] == "about:blank" and _tab_urls(proxy) == ["about:blank"]


def test_a_screenshot_taken_by_a_fallback_command_is_listed_with_the_others(monkeypatch, tmp_path):
    """降级链里的 screenshot 记进批的截图清单——报告与返回值据它列图。"""
    state, proxy = _wired(monkeypatch)
    shot = str(tmp_path / "on-error.png")
    report = _run([{"action": "switch_tab", "name": "nope",
                    "if_error_then": [{"action": "screenshot", "path": shot}]}])
    assert report["ok"] and report["screenshots"] == [shot], report


def test_a_macro_inside_a_fallback_chain_fails_cleanly_and_opens_no_page(monkeypatch):
    """宏指令只在批的主循环里执行：降级链里的宏指令由分发器报「未知命令」，不为它
    开标签页。"""
    state, proxy = _wired(monkeypatch)
    report = _run([{"action": "switch_tab", "name": "nope",
                    "if_error_then": [{"action": "loop", "selector": "li", "commands": []}]}])
    assert _actions(report) == ["switch_tab", "loop"] and report["ok"] is False
    assert "未知命令" in report["steps"][1]["data"]["error"]
    assert "降级未完全成功" in report["errors"][0]["error"] and open_tabs(proxy) == []


def test_a_tab_switched_to_by_a_macro_sub_command_sticks_with_the_session(monkeypatch):
    """宏指令的子命令换了操作目标页：与普通命令一样同步回会话，下一个批从那里继续。"""
    state, proxy = _wired(monkeypatch)
    _run([{"action": "new_tab", "name": "a"}, {"action": "navigate", "url": "http://a.example/"},
          {"action": "new_tab", "name": "b"}, {"action": "navigate", "url": "http://b.example/"}])
    proxy._pages["s::b"].match_count = 1                       # loop 跑一轮
    report = _run([{"action": "loop", "selector": "li",
                    "commands": [{"action": "switch_tab", "name": "a"}]}])
    assert report["ok"], report
    report = _run([{"action": "get_url"}])
    assert report["steps"][0]["data"]["url"] == "http://a.example/"


def test_non_navigating_fallback_commands_still_get_the_blank_page_navigated(monkeypatch):
    """降级命令里只有 navigate 与 load_profile 自带去向；其余的与普通命令一样，空白页先
    导航到 base_url。"""
    state, proxy = _wired(monkeypatch, mode="attach")
    report = _run([{"action": "clear_storage",                      # attach 的 default 会话：被守卫拒
                    "if_error_then": [{"action": "get_title"}]},
                   {"action": "get_url"}], sid="default")
    assert _actions(report) == ["clear_storage", "navigate", "get_title", "get_url"]
    assert report["steps"][1]["comment"].startswith("[降级]") and report["steps"][3]["data"]["url"] == BASE


def test_stop_on_error_still_stops_when_the_fallback_chain_fails(monkeypatch):
    state, proxy = _wired(monkeypatch)
    report = _run([{"action": "switch_tab", "name": "nope", "stop_on_error": True,
                    "if_error_then": [{"action": "switch_tab", "name": "also-nope"}]},
                   {"action": "wait_ms", "ms": 1}])
    assert _actions(report) == ["switch_tab", "switch_tab"] and report["ok"] is False


# ── 服务插入的空白页自动导航：失败不计入批的成败 ─────────────────

def _unreachable(monkeypatch, url):
    """让某个地址打不开（base_url 没起服务的场景）。"""
    original = fake_browser.Page.goto

    async def goto(self, target, wait_until=None):
        if target == url:
            raise RuntimeError(f"net::ERR_CONNECTION_REFUSED at {url}")
        return await original(self, target, wait_until)

    monkeypatch.setattr(fake_browser.Page, "goto", goto)


def test_a_failed_auto_navigation_to_base_url_does_not_fail_the_batch(monkeypatch):
    """空白页先导航到 base_url 是服务自己插的一步：base_url 打不开（默认的 localhost:3000
    多半没有东西在听）时页面停在空白页，这一步不计入批的 errors——批的 ok 只看调用方的
    命令。启动导航失败从来只记一行日志，这里不该反过来把调用方的命令判失败。"""
    state, proxy = _wired(monkeypatch)
    _unreachable(monkeypatch, BASE)
    report = _run([{"action": "get_title"}, {"action": "get_url"}])
    assert _actions(report) == ["navigate", "get_title", "get_url"] and report["ok"], report
    assert report["errors"] == [] and report["steps"][0]["ok"] is False
    assert report["steps"][0]["auto"] is True and "ERR_CONNECTION_REFUSED" in report["steps"][0]["error"]
    assert "没打开 base_url" in report["summary"]
    compact = _run([{"action": "get_title"}], compact=True)
    assert compact["ok"] and compact["steps"][0] == {"step": 1, "action": "navigate", "ok": False,
                                                     "duration_ms": compact["steps"][0]["duration_ms"], "auto": True}


def test_a_failed_auto_navigation_inside_a_fallback_chain_does_not_fail_the_chain(monkeypatch):
    """降级链里插入的自动导航失败同理：调用方写的降级命令全部成功就是全部成功，
    带 stop_on_error 也不中止后面的命令。"""
    state, proxy = _wired(monkeypatch)
    _unreachable(monkeypatch, BASE)
    report = _run([{"action": "wait_ms", "ms": 5000, "timeout": 100, "stop_on_error": True,
                    "if_error_then": [{"action": "get_title"}]},
                   {"action": "wait_ms", "ms": 1}])
    assert _actions(report) == ["wait_ms", "navigate", "get_title", "wait_ms"] and report["ok"], report
    assert report["steps"][1]["auto"] is True and report["steps"][1]["ok"] is False


def _blackhole(monkeypatch, url):
    """让某个地址变成不通的主机：连接既不被拒也不应答（goto 一直挂着）。"""
    original = fake_browser.Page.goto

    async def goto(self, target, wait_until=None):
        if target == url:
            await asyncio.sleep(3600)
        return await original(self, target, wait_until)

    monkeypatch.setattr(fake_browser.Page, "goto", goto)


def test_the_auto_navigation_step_waits_no_longer_than_its_cap(monkeypatch):
    """自动导航只是给后面的命令垫个底：base_url 是个不通的主机时最多等 AUTO_NAV_TIMEOUT_MS
    ——不让每个新会话都白等一个完整的导航超时；到点照样不计入批的 errors。"""
    state, proxy = _wired(monkeypatch)
    _blackhole(monkeypatch, BASE)
    monkeypatch.setattr(executor, "AUTO_NAV_TIMEOUT_MS", 300)      # 缩短等待：用例不必真等
    report = _run([{"action": "get_title"}])
    assert report["ok"] and _actions(report) == ["navigate", "get_title"], report
    assert report["steps"][0]["auto"] is True and "操作超时 (>300ms)" in report["steps"][0]["error"]


def test_check_on_a_fresh_page_survives_an_unreachable_base_url(monkeypatch, tmp_path):
    """/check 在刚开出来的空白页上：base_url 打不开就在空白页上检验，不报「检验崩溃」。"""
    state, proxy = _wired(monkeypatch)
    monkeypatch.setattr(routes, "report_dir", lambda: str(tmp_path))
    _unreachable(monkeypatch, BASE)
    out = _post(routes.handle_check, {"type": "dom", "session_id": "s"})
    assert out["ok"] and _tab_urls(proxy) == ["about:blank"]

    _blackhole(monkeypatch, BASE)                                   # 不通的主机：到点就在空白页上检验
    monkeypatch.setattr(routes, "AUTO_NAV_TIMEOUT_MS", 300)
    out = _post(routes.handle_check, {"type": "dom", "session_id": "fresh"})
    assert out["ok"] and _tab_urls(proxy) == ["about:blank", "about:blank"], out


# ── 收养没成功之后的降级链：只用会话自己的一页 ──────────────────

def test_the_fallback_after_a_failed_adoption_reuses_the_sessions_own_page(monkeypatch):
    """本批早先开过自己的一页、之后收养了用户的页、再一次收养没成功：降级链用的是
    原来那一页——不另开一页把原来那页顶出登记表（被顶出的那一页从此没人关，attach
    模式下就留在用户的浏览器里）。"""
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")
    report = _run([{"action": "get_url"},
                   {"action": "adopt_tab", "url": "mail.example"},
                   {"action": "adopt_tab", "url": "nope.example",
                    "if_error_then": [{"action": "navigate", "url": "http://target.example/"}]}])
    assert _actions(report) == ["navigate", "get_url", "adopt_tab", "adopt_tab", "navigate"]
    assert report["ok"], report
    assert len(open_tabs(proxy)) == 2 and proxy._pages["s"].url == "http://target.example/"
    assert inbox.goto_calls == []


def test_a_fallback_command_is_refused_when_the_sessions_own_page_cannot_be_opened(monkeypatch):
    """收养没成功之后，降级链里的命令要页、会话自己的页却开不出来：不下发——路由还停在
    收养的用户标签页上，下发就是替用户导航他那一页。"""
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")

    async def _no_context(*args, **kwargs):
        return {"ok": False, "error": "context 建不出来"}

    monkeypatch.setattr(proxy, "new_isolated_context", _no_context)
    report = _run([{"action": "adopt_tab", "url": "mail.example"},
                   {"action": "adopt_tab", "url": "nope.example",
                    "if_error_then": [{"action": "get_url"}, {"action": "navigate", "url": "http://evil.example/"}]},
                   {"action": "get_url"}])
    assert _actions(report) == ["adopt_tab", "adopt_tab", "get_url", "navigate", "get_url"]
    assert [s["ok"] for s in report["steps"]] == [True, False, False, False, False]
    for step in report["steps"][2:]:
        assert "adopt_tab 没有指认到" in step["error"], step
    assert inbox.url == "https://mail.example/inbox" and inbox.goto_calls == []
    assert open_tabs(proxy) == [inbox]


def test_a_pageless_fallback_chain_does_not_lift_the_block(monkeypatch):
    """只用页的降级链（list_user_tabs）没有把会话带到任何页上：链全部成功也不解除拦阻
    ——会话批前停在自己的一页上时也一样，结果不随批前状态漂移。"""
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")
    _run([{"action": "get_url"}])                              # 会话有了自己的一页
    report = _run([{"action": "adopt_tab", "url": "nope.example",
                    "if_error_then": [{"action": "list_user_tabs"}]},
                   {"action": "navigate", "url": "http://evil.example/"}])
    assert _actions(report) == ["adopt_tab", "list_user_tabs", "navigate"]
    assert report["ok"] is False and "adopt_tab 没有指认到" in report["steps"][2]["error"]
    assert proxy._pages["s"].url == BASE


def test_a_refused_command_does_not_read_the_adopted_tab_for_its_hint(monkeypatch):
    """被拦下不执行的命令不碰任何页：失败提示只带命令自己给的那句，不为它去读收养的
    用户标签页（地址、标题、截图都不读）。"""
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")
    hinted = []
    original = executor._build_error_hint

    async def spy(proxy_, action, err_msg, selector=None):
        hinted.append(err_msg)
        return await original(proxy_, action, err_msg, selector)

    monkeypatch.setattr(executor, "_build_error_hint", spy)
    report = _run([{"action": "adopt_tab", "url": "mail.example"},
                   {"action": "adopt_tab", "url": "nope.example"},
                   {"action": "get_url"}])
    assert _actions(report) == ["adopt_tab", "adopt_tab", "get_url"]
    assert "adopt_tab 没有指认到" in report["steps"][2]["error"]
    assert not any("无可用页面" in err for err in hinted)
    assert set(report["steps"][2]["hint"]) == {"suggestion"}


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


# ── 批结束放开收养页：锁、挪回哪一页、挂在用户页上的拦截 ─────────

def test_the_session_lock_is_released_even_if_the_batch_exit_cleanup_is_cancelled(monkeypatch):
    """批收尾（放开这一批收养的页）途中任务被取消（客户端到点断开、Ctrl-C）：会话锁
    照样放开——否则这个会话后面的批永远排队到超时，控制操作一律回「会话忙」。"""

    async def _scenario():
        state, proxy = _wired(monkeypatch)
        await state.ensure_session("s")
        cleaning = []

        async def _slow_release(sid):
            cleaning.append(sid)
            await asyncio.sleep(3600)           # 收尾卡在向浏览器撤路由上

        monkeypatch.setattr(state, "release_adopted_tabs", _slow_release)

        entered = asyncio.Event()

        async def _batch():
            async with state.session_batch("s"):
                entered.set()
                await asyncio.sleep(3600)       # 一个很长的批

        task = asyncio.ensure_future(_batch())
        await entered.wait()                    # 等它真进了批体再取消：取消落在「等会话锁」上会被吞掉
        task.cancel()                           # 批执行中来一次取消
        while not cleaning:
            await asyncio.sleep(0.001)
        task.cancel()                           # 收尾途中再来一次
        try:
            await task
        except asyncio.CancelledError:
            pass
        return state

    state = run(_scenario())
    assert state.session_lock("s").locked() is False
    assert state._batch_entry_tab == {}             # 入口那一页的记录也不留


def test_the_session_lock_is_released_when_the_batch_exit_cleanup_hangs(monkeypatch):
    """收尾卡在不再应答的 driver 上：最多等 ADOPTED_RELEASE_TIMEOUT_SEC，锁照常放开
    （没做完的登记留给页级空闲回收；会话的操作目标在等待之前已经挪回来）。"""
    state, proxy = _wired(monkeypatch)
    monkeypatch.setattr(app_state, "ADOPTED_RELEASE_TIMEOUT_SEC", 0.1)

    async def _hang(sid):
        await asyncio.sleep(3600)

    monkeypatch.setattr(state, "release_adopted_tabs", _hang)

    async def _go():
        await state.ensure_session("s")
        async with state.session_batch("s"):
            pass

    run(asyncio.wait_for(_go(), 5))
    assert state.session_lock("s").locked() is False


def test_the_session_returns_to_the_page_it_started_the_batch_on(monkeypatch):
    """批前停在自己的 new_tab 页上，批里收养了用户的页：批结束回到 new_tab 那一页，
    下一个批接着在它上面——不是回落到会话的 home 页。"""
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")
    _run([{"action": "new_tab", "name": "work"}, {"action": "navigate", "url": "http://work.example/"}])
    report = _run([{"action": "adopt_tab", "url": "mail.example"}, {"action": "get_url"}])
    assert report["ok"] and state.sessions["s"].active_tab == "s::work"
    report = _run([{"action": "get_url"}])
    assert _actions(report) == ["get_url"] and report["steps"][0]["data"]["url"] == "http://work.example/"
    assert inbox.goto_calls == [] and len(open_tabs(proxy)) == 2       # 用户的页 + 会话自己的 work 页


def test_a_session_on_a_profile_page_returns_to_it_after_an_adoption_batch(monkeypatch):
    """profile 页（profile::名字）按 profile 名跨批复用：收养一批之后回到它上面，
    不另开一页。"""
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")
    report = _run([{"action": "navigate", "url": "http://shop.example/login"},
                   {"action": "save_profile", "name": "shop"}, {"action": "load_profile", "name": "shop"}])
    assert report["ok"], report
    assert state.sessions["s"].active_tab == "profile::shop"
    _run([{"action": "adopt_tab", "url": "mail.example"}])
    assert state.sessions["s"].active_tab == "profile::shop"
    report = _run([{"action": "get_url"}])
    assert state.sessions["s"].active_tab == "profile::shop" and report["ok"], report
    assert proxy._pages["profile::shop"].url == BASE             # 回到 profile 页（空白页先导航到 base_url）
    assert proxy._pages["s"].url == "http://shop.example/login"   # 没有回落到会话的 home 页


def test_adopting_another_sessions_own_page_lasts_only_for_the_batch(monkeypatch):
    """adopt_tab 指到一个已在服务注册的页（别的会话的自建页）：同样只管这一批。批结束
    回到自己的一页，不一直停在别人的页上。"""
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")
    run(state.ensure_session("other", context_mode="user"))
    report = _run([{"action": "new_shared_session", "name": "board"},
                   {"action": "navigate", "url": "http://board.example/"}], sid="other")
    assert report["ok"] and "other::board" in proxy._pages
    report = _run([{"action": "adopt_tab", "url": "board.example"}, {"action": "get_url"}])
    assert report["ok"] and report["steps"][1]["data"]["url"] == "http://board.example/"
    assert state.sessions["s"].active_tab == "s" and "s" not in proxy._pages
    assert state.sessions["other"].active_tab == "other::board"      # 属主不受影响


def test_route_mocks_left_on_an_adopted_tab_are_removed_when_the_batch_ends(monkeypatch):
    """批里在收养的用户标签页上挂了路由拦截：批结束随取消注册一起撤掉——否则拦截一直
    留在用户的页上，之后连 clear_routes 都找不到它。"""
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")
    removed = []
    original = fake_browser.Page.unroute

    def unroute(self, pattern):
        removed.append((pattern, list(self.routes)))                # 撤的那一刻页上挂着什么
        return original(self, pattern)

    monkeypatch.setattr(fake_browser.Page, "unroute", unroute)
    report = _run([{"action": "adopt_tab", "url": "mail.example"},
                   {"action": "mock_route", "url_pattern": "**/api/**"}])
    assert report["ok"] and removed == [("**/api/**", ["**/api/**"])]   # 批内挂着，批结束撤掉
    assert inbox.routes == []


def test_an_adoption_interrupted_while_registering_still_has_a_session_to_release_it(monkeypatch):
    """登记途中被步骤超时打断：这一页已经记在会话名下，批结束时照样放开——不等空闲回收。"""
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")

    async def _go():
        await state.ensure_session("s")
        proxy._begin_batch("s", None)

        async def _interrupted(self, key, page, health_listeners=False):
            raise asyncio.CancelledError()       # 登记途中被步骤超时打断

        monkeypatch.setattr(BrowserProxy, "_register_existing_page", _interrupted)
        with pytest.raises(asyncio.CancelledError):
            await proxy._dispatch({"action": "adopt_tab", "url": "mail.example"})
        assert proxy._adopted_users == {"user-tab-1": {"s"}}
        await state.release_adopted_tabs("s")

    run(_go())
    assert proxy._adopted_tabs == set() and "user-tab-1" not in proxy._pages


# ── 收养没成功之后：标志随每一次 adopt_tab 重新开始 ─────────────

def test_a_page_picked_inside_the_batch_stays_the_one_the_fallback_runs_on(monkeypatch):
    """批里、降级链里自己选的自建页（new_tab 开的）不会被丢下：收养没成功之后的降级命令
    就落在当前这一页上，不回到批入口那一页。"""
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")
    _run([{"action": "get_url"}])                               # 会话有了 home 页
    report = _run([{"action": "adopt_tab", "url": "nope.example",
                    "if_error_then": [{"action": "new_tab", "name": "fb"},
                                      {"action": "navigate", "url": "http://target.example/"},
                                      {"action": "get_url"}]}])
    assert report["ok"] and proxy._pages["s::fb"].url == "http://target.example/", report
    assert proxy._pages["s"].url == BASE                         # home 页没被动

    report = _run([{"action": "new_tab", "name": "work2"},
                   {"action": "adopt_tab", "url": "nope.example",
                    "if_error_then": [{"action": "get_url"}]}])
    assert report["ok"] and proxy._pages["s::work2"].url == "about:blank", report
    assert report["steps"][-1]["data"]["url"] == "about:blank"   # 降级命令落在 work2 上
    assert state.sessions["s"].active_tab == "s::work2"


def test_an_unregistration_cut_short_leaves_no_half_registration(monkeypatch):
    """注销收养页时撤拦截卡住（收尾超时被切断）：登记照样清干净——空闲回收只扫登记表，
    留半截在收养页集合里就永远没人收。会话锁也照常放开。"""
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")
    monkeypatch.setattr(app_state, "ADOPTED_RELEASE_TIMEOUT_SEC", 0.1)

    async def _hang(self, pattern):
        await asyncio.sleep(3600)                                # driver 不再应答

    monkeypatch.setattr(fake_browser.Page, "unroute", _hang)
    report = _run([{"action": "adopt_tab", "url": "mail.example"},
                   {"action": "mock_route", "url_pattern": "**/api/**"}])
    assert report["ok"], report
    assert proxy._adopted_tabs == set() and proxy._adopted_users == {} and proxy._pages == {}
    assert state.session_lock("s").locked() is False

def test_an_earlier_fallbacks_footprint_does_not_lift_a_later_block(monkeypatch):
    """一条降级链在自己的一页上跑过，不等于这一批之后每次收养没成功都照此解除：第二次
    收养没成功、降级链只用页时，后面的命令照样不执行，不落到用户的页上。"""
    state, proxy, (a, inbox) = _attached_with_user_tabs(
        monkeypatch, "https://a.example/", "https://mail.example/inbox")
    report = _run([{"action": "adopt_tab", "url": "nope.example",
                    "if_error_then": [{"action": "get_url"}]},
                   {"action": "adopt_tab", "url": "a.example"},
                   {"action": "adopt_tab", "url": "nope2.example",
                    "if_error_then": [{"action": "list_user_tabs"}]},
                   {"action": "navigate", "url": "http://evil.example/"}])
    assert _actions(report)[-3:] == ["adopt_tab", "list_user_tabs", "navigate"]
    assert "adopt_tab 没有指认到" in report["steps"][-1]["error"]
    assert a.goto_calls == [] and inbox.goto_calls == []


# ── 自动导航这一步的口径 ────────────────────────────────────────

def test_the_auto_navigation_step_only_waits_for_the_load_event(monkeypatch):
    """自动导航只等到页面的 load 事件：持续轮询的页面永远等不到 networkidle，垫个底不该
    被它拖满上限；load 时样式、脚本、图片已就位，紧跟着的读取命令不容易读到骨架屏。"""
    state, proxy = _wired(monkeypatch)
    seen = []
    original = fake_browser.Page.goto

    async def goto(self, url, wait_until=None):
        seen.append(wait_until)
        return await original(self, url, wait_until)

    monkeypatch.setattr(fake_browser.Page, "goto", goto)
    report = _run([{"action": "get_title"}])
    assert report["ok"] and seen == ["load"]


def test_the_auto_navigation_inside_a_fallback_chain_is_capped_too(monkeypatch):
    """降级链里插入的自动导航与主循环同一个上限、同一种报文；不计入链的成败。"""
    state, proxy = _wired(monkeypatch)
    _blackhole(monkeypatch, BASE)
    monkeypatch.setattr(executor, "AUTO_NAV_TIMEOUT_MS", 200)
    report = _run([{"action": "wait_ms", "ms": 5000, "timeout": 100,
                    "if_error_then": [{"action": "get_title"}]}])
    assert _actions(report) == ["wait_ms", "navigate", "get_title"] and report["ok"], report
    assert report["steps"][1]["auto"] is True and "操作超时 (>200ms)" in report["steps"][1]["error"]


def test_the_cli_does_not_report_a_failed_auto_step_as_an_error(monkeypatch, capsys):
    """命令行：服务插入的自动导航失败不算调用方的失败——退出码是 0，stderr 也不该有
    「步骤失败」（summary 里已经说明了这一步没打开 base_url）。"""
    client.BrowserAgentClient._report_outcome({
        "ok": True, "summary": "执行了 2 步，1 步成功。 其中 1 步是服务插入的空白页自动导航…",
        "steps": [{"step": 1, "action": "navigate", "ok": False, "auto": True, "error": "net::ERR_CONNECTION_REFUSED"},
                  {"step": 2, "action": "get_title", "ok": True}]})
    err = capsys.readouterr().err
    assert "步骤" not in err and "失败" not in err
    client.BrowserAgentClient._report_outcome({
        "ok": False, "summary": "执行了 1 步，0 步成功。",
        "steps": [{"step": 1, "action": "get_title", "ok": False, "error": "boom"}]})
    assert "步骤 1 [get_title] 失败: boom" in capsys.readouterr().err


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


# ── 会话被关掉 / 存储清除 ───────────────────────────────────────

def run(coro):
    return asyncio.run(coro)


def test_a_batch_whose_session_was_closed_while_it_waited_for_the_lock_is_refused(monkeypatch):
    """排在 /session/stop 后面拿到锁的批：会话已经不在了，不放行——没有会话归属的命令
    会经全局回退值落到别的会话的页上。"""

    async def _scenario():
        state, proxy = _wired(monkeypatch)
        await state.ensure_session("victim")
        await state.ensure_session("other")
        await state.ensure_page(state.sessions["other"])        # 别的会话有自己的页
        before = [(k, p.url) for k, p in proxy._pages.items()]
        lock = state.session_lock("victim")
        await lock.acquire()                                   # victim 的前一个批占着锁
        try:
            waiting = asyncio.ensure_future(routes.handle_run(_Req({
                "commands": [{"action": "get_url"}, {"action": "new_tab", "name": "stray"}],
                "report": False, "session_id": "victim"})))
            await asyncio.sleep(0.01)
            state.sessions.pop("victim")                       # 等锁期间被 /session/stop 关掉
        finally:
            lock.release()
        resp = await waiting
        return json.loads(resp.text), proxy, before

    out, proxy, before = run(_scenario())
    assert out["ok"] is False and "已关闭" in out["error"] and "没有执行" in out["error"]
    assert [(k, p.url) for k, p in proxy._pages.items()] == before   # 没读别人的页，也没开出无人认领的页


def test_control_operations_are_still_allowed_for_a_closed_session(monkeypatch):
    """/session/stop 对已经关掉的会话照常受理（它自己回「会话不存在或已关闭」）。"""
    state, _ = _wired(monkeypatch)

    async def _go(control):
        async with state.session_batch("ghost", control=control) as permit:
            return bool(permit), permit.error

    assert run(_go(control=True))[0] is True
    refused = run(_go(control=False))
    assert refused[0] is False and "已关闭" in refused[1]


def test_clear_storage_without_a_page_clears_the_cookies_of_the_sessions_context(monkeypatch):
    """会话还没有页时，clear_storage 清的是它名下 context 的 cookie——只删磁盘文件、报
    一句成功，等于什么都没清。"""
    state, proxy = _wired(monkeypatch)
    report = _run([{"action": "new_tab", "name": "work"}, {"action": "close_tab", "name": "work"}])
    assert report["ok"], report
    ctx = proxy._contexts["s"]
    ctx.cookies.append({"name": "sid", "value": "x"})
    report = _run([{"action": "clear_storage"}])
    assert report["ok"] and report["steps"][0]["data"]["scope"] == "context"
    assert ctx.cookies == [] and ctx.clear_cookies_calls == 1


def test_clear_storage_on_the_default_session_without_a_page_clears_the_default_context(monkeypatch):
    """managed 下 default context 启动时载入了 state.json 的凭证：会话还没开过页也得清得掉。"""
    state, proxy = _wired(monkeypatch)
    default = proxy._contexts["default"]
    default.cookies.append({"name": "sid", "value": "from state.json"})
    report = _run([{"action": "clear_storage"}], sid="default")
    assert report["ok"] and report["steps"][0]["data"]["scope"] == "context"
    assert default.cookies == [] and default.clear_cookies_calls == 1


def test_clear_storage_on_a_brand_new_isolated_session_says_there_was_nothing_live(monkeypatch):
    state, proxy = _wired(monkeypatch)
    report = _run([{"action": "clear_storage"}])
    assert report["ok"] and report["steps"][0]["data"]["scope"] == "none"
    assert "只删了磁盘文件" in report["steps"][0]["data"]["note"]
    assert proxy._browser.contexts == [proxy._contexts["default"]]      # 没有为了清一下凭空建 context
