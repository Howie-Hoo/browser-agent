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

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import app_state  # noqa: E402  运行态
from browser_agent import browser_attach  # noqa: E402  attach 解析
from browser_agent import proxy_tabs  # noqa: E402  标签页命令（收养 / 存储清除）
from browser_agent import routes  # noqa: E402  HTTP 处理函数
from browser_agent.proxy import BrowserProxy  # noqa: E402  浏览器操作核心（底下是假栈）
from browser_agent.utils import (BATCH_MACROS, PAGE_ACTIONS, PAGELESS_ACTIONS,  # noqa: E402
                        command_needs_page)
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


def test_the_adopted_tab_stays_with_the_session_for_its_next_batches(monkeypatch):
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")
    _run([{"action": "adopt_tab", "url": "mail.example"}])
    report = _run([{"action": "get_url"}])                  # 同一会话的下一个批：还在那一页上
    assert _actions(report) == ["get_url"]
    assert report["steps"][0]["data"]["url"] == inbox.url
    assert open_tabs(proxy) == [inbox]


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
