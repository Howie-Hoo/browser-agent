"""网络记录 — 配置了 record_har_path 之后，服务登记过的页的接口调用实时可读；
HAR 文件只由服务自己建的 default context 用 Playwright 原生录制。

真实 BrowserProxy + 真实运行态，底下是假浏览器（tests/fake_browser.py）。
运行：pytest tests/test_network_log.py -q
"""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import proxy_network  # noqa: E402  网络记录所在的模块
from browser_agent import routes  # noqa: E402  HTTP 处理函数
from browser_harness import actions, post, run_batch, wired  # noqa: E402  台架（与惰性建页的用例共用）
import fake_browser  # noqa: E402
from fake_browser import Browser, patch_playwright  # noqa: E402

def _recording(monkeypatch, mode="managed", har="/tmp/net-test.har"):
    """配置了 record_har_path 的一套运行态（路径是假的：这些用例不读它）。"""
    state, proxy = wired(monkeypatch, mode=mode)
    proxy.record_har_path = har
    return state, proxy


def _respond(page, url, **kwargs):
    """页上来了一个响应，并等记它的后台任务跑完。"""

    async def _go():
        page.respond(url, **kwargs)
        for _ in range(3):
            await asyncio.sleep(0)

    asyncio.run(_go())


def _analyze_step() -> dict:
    report = run_batch([{"action": "analyze_network"}])
    assert actions(report) == ["analyze_network"]
    return report["steps"][0]


def _analyze() -> dict:
    """analyze_network 成功时的 data（分发器补上的 success 标志不算内容）。"""
    step = _analyze_step()
    assert step["ok"], step
    return {k: v for k, v in step["data"].items() if k != "success"}


# ── 实时记录 ───────────────────────────────────────────────────

def test_nothing_is_watched_or_recorded_without_the_setting(monkeypatch):
    """没配 record_har_path：不挂监听、不留记录，analyze_network 一句话说明怎么开。"""
    state, proxy = wired(monkeypatch)
    report = run_batch([{"action": "get_url"}])
    assert report["ok"] and "response" not in proxy._page.handlers and proxy._network == {}
    step = _analyze_step()
    assert step["ok"] is False and step["error"] == "未配置 record_har_path：不记录网络请求"
    assert "record_har_path" in step["data"]["ai_hint"]


def test_api_calls_of_the_open_page_are_readable_right_away(monkeypatch):
    """页面开着就能读到：只记地址像 API / JSON、或响应类型是 JSON 的请求；请求体与响应体各截 500 字符。"""
    state, proxy = _recording(monkeypatch)
    assert run_batch([{"action": "get_url"}])["ok"]
    page = proxy._pages["s"]
    _respond(page, "https://shop.example/api/cart", method="POST", req_body='{"add":1}', res_body='{"count":3}')
    _respond(page, "https://shop.example/data/latest", mime="application/json", res_body='{"v":2}')
    _respond(page, "https://shop.example/feed.json", mime="text/plain", res_body="[" + "1" * 900)
    _respond(page, "https://shop.example/static/app.js", mime="application/javascript")   # 不像接口调用
    out = _analyze()
    assert out["ok"] and out["source"] == "live" and out["total_apis"] == 3
    assert [c["url"] for c in out["api_calls"]] == [
        "https://shop.example/api/cart", "https://shop.example/data/latest", "https://shop.example/feed.json"]
    assert out["api_calls"][0] == {"url": "https://shop.example/api/cart", "method": "POST", "status": 200,
                                   "req_body": '{"add":1}', "res_body": '{"count":3}'}
    assert len(out["api_calls"][2]["res_body"]) == proxy_network.NETWORK_BODY_CHARS


def test_a_page_with_no_calls_yet_says_so(monkeypatch):
    state, proxy = _recording(monkeypatch)
    assert run_batch([{"action": "get_url"}])["ok"]
    out = _analyze()
    assert out["ok"] and out["total_apis"] == 0 and "还没有记到" in out["ai_hint"]


def test_an_adopted_user_tab_is_recorded_too(monkeypatch):
    """attach：收养的用户标签页也在记（default context 是用户浏览器自己的，没法原生录 HAR，
    接口调用靠实时记录）。"""
    state, proxy = _recording(monkeypatch, mode="attach")
    inbox = proxy._contexts["default"].add_page("https://mail.example/inbox")

    async def _go():
        await state.ensure_session("s")
        async with state.session_batch("s"):
            await proxy._dispatch({"action": "adopt_tab", "url": "mail.example"})
            inbox.respond("https://mail.example/api/unread", res_body='{"n":4}')
            for _ in range(3):
                await asyncio.sleep(0)
            return await proxy.analyze_network()

    out = asyncio.run(_go())
    assert out["source"] == "live" and out["api_calls"][0]["url"] == "https://mail.example/api/unread"


def test_a_page_takes_its_record_with_it_when_it_closes(monkeypatch):
    state, proxy = _recording(monkeypatch)
    assert run_batch([{"action": "new_tab", "name": "work"}])["ok"]
    page = proxy._pages["s::work"]
    _respond(page, "https://x.example/api/one", res_body="{}")
    assert len(proxy._network["s::work"]) == 1
    assert run_batch([{"action": "close_tab", "name": "work"}])["ok"]
    assert "s::work" not in proxy._network and page.listeners("response") == []
    assert "s::work" not in proxy._network_listeners
    _respond(page, "https://x.example/api/two", res_body="{}")     # 页关掉之后才到的响应
    assert proxy._network == {}


def test_an_unreadable_body_still_leaves_the_call_on_record(monkeypatch):
    state, proxy = _recording(monkeypatch)
    assert run_batch([{"action": "get_url"}])["ok"]
    _respond(proxy._pages["s"], "https://x.example/api/gone", res_body="", body_error=RuntimeError("Target closed"))
    out = _analyze()
    assert out["total_apis"] == 1 and out["api_calls"][0]["res_body"] == ""


def test_each_page_keeps_only_the_most_recent_calls(monkeypatch):
    monkeypatch.setattr(proxy_network, "NETWORK_LOG_SIZE", 5)
    state, proxy = _recording(monkeypatch)
    assert run_batch([{"action": "get_url"}])["ok"]
    for i in range(8):
        _respond(proxy._pages["s"], f"https://x.example/api/{i}", res_body="{}")
    assert [c["url"] for c in _analyze()["api_calls"]] == [f"https://x.example/api/{i}" for i in range(3, 8)]


# ── HAR 文件：只由服务自己建的 default context 写 ──────────────

def _launch(monkeypatch, record_har_path, mode="managed", user_contexts=None):
    """走一遍真实的 start()。返回（proxy, 假浏览器）——假浏览器记下了每次 new_context 收到的参数。"""
    state, proxy = wired(monkeypatch, mode=mode)
    proxy.record_har_path = record_har_path
    browser = Browser(contexts=list(user_contexts or []))
    patch_playwright(monkeypatch, launch=browser, connect=browser)
    asyncio.run(proxy.start())
    return proxy, browser


def test_the_managed_default_context_records_the_har_file(monkeypatch, tmp_path):
    har = str(tmp_path / "rec" / "net.har")
    proxy, browser = _launch(monkeypatch, record_har_path=har)
    assert browser.context_args == [{"viewport": proxy.viewport, "record_har_path": har}]
    assert os.path.isdir(os.path.dirname(har))                 # 目录不在就建


def test_the_default_context_records_nothing_without_the_setting(monkeypatch):
    proxy, browser = _launch(monkeypatch, record_har_path="")
    assert browser.context_args == [{"viewport": proxy.viewport}]


def test_other_contexts_never_write_the_har_file(monkeypatch, tmp_path):
    """多个 context 写同一个 HAR 文件会互相覆盖：隔离 context（带不带 profile 都一样）不录文件，
    它们里面的接口调用走实时记录。"""
    har = str(tmp_path / "net.har")
    proxy, browser = _launch(monkeypatch, record_har_path=har)
    assert asyncio.run(proxy.new_isolated_context("box"))["ok"]
    assert "record_har_path" not in browser.context_args[-1]


def test_an_attached_browser_records_the_har_file_only_when_the_service_made_the_context(monkeypatch, tmp_path):
    """attach：default context 是用户浏览器自己的——没法再给它加录制；没有现成的 context、
    服务自己建的那一个可以带。"""
    har = str(tmp_path / "net.har")
    from browser_agent import browser_attach
    monkeypatch.setattr(browser_attach, "resolve_endpoint", lambda d, e: {
        "ok": True, "endpoint": "http://127.0.0.1:9/devtools/browser/x", "browser_dir": "/c", "source": "dir"})
    monkeypatch.setattr(browser_attach, "attach_identity", lambda info: "identity")
    monkeypatch.setattr(browser_attach, "pin_mismatch_error", lambda identity: "")
    monkeypatch.setattr(browser_attach, "set_pinned_dir", lambda identity: None)
    _, browser = _launch(monkeypatch, record_har_path=har, mode="attach")
    assert browser.context_args == [{"record_har_path": har}]
    # 用户浏览器已经有自己的 context：原样共享，不建新的、不挂录制
    user = fake_browser.Context("user")
    _, browser = _launch(monkeypatch, record_har_path=har, mode="attach", user_contexts=[user])
    assert browser.context_args == [] and browser.contexts == [user]


def test_the_service_closes_its_own_default_context_before_the_browser(monkeypatch, tmp_path):
    """Playwright 只在 context.close() 时才把 HAR 落盘：关浏览器之前先显式关掉服务自己建的
    default context（浏览器关闭不会替我们保存 HAR）。"""
    proxy, browser = _launch(monkeypatch, record_har_path=str(tmp_path / "net.har"))
    assert asyncio.run(proxy.stop()) is True
    assert browser.contexts[0].closed is True


def test_the_users_own_context_is_never_closed(monkeypatch, tmp_path):
    """attach：default context 是用户浏览器自己的，关服务只断开连接。"""
    user = fake_browser.Context("user")
    proxy, browser = _launch(monkeypatch, record_har_path=str(tmp_path / "net.har"),
                             mode="attach", user_contexts=[user])
    assert asyncio.run(proxy.stop()) is True
    assert user.closed is False


# ── 没有操作目标页时：退回读 HAR 文件 ──────────────────────────

def test_without_a_current_page_the_har_file_is_read_if_it_exists(monkeypatch, tmp_path):
    har = str(tmp_path / "net.har")
    state, proxy = _recording(monkeypatch, har=har)
    step = _analyze_step()                                     # 会话还没有页，文件也还没落盘
    assert step["ok"] is False and "还没落盘" in step["error"]
    with open(har, "w", encoding="utf-8") as f:
        f.write("{not json")
    assert "解析 HAR 失败" in _analyze_step()["error"]
    with open(har, "w", encoding="utf-8") as f:
        json.dump({"log": {"entries": [
            {"request": {"url": "https://x.example/api/a", "method": "GET", "postData": {"text": "q=1"}},
             "response": {"status": 200, "content": {"mimeType": "application/json", "text": '{"ok":1}'}}},
            {"request": {"url": "https://x.example/logo.png", "method": "GET"},
             "response": {"status": 200, "content": {"mimeType": "image/png", "text": ""}}}]}}, f)
    assert _analyze() == {"ok": True, "source": "har", "total_apis": 1,
                          "api_calls": [{"url": "https://x.example/api/a", "method": "GET", "status": 200,
                                         "req_body": "q=1", "res_body": '{"ok":1}'}]}


# ── 页注销时撤掉监听器：不残留、不叠加 ─────────────────────────────

def test_re_adopting_the_same_user_tab_does_not_stack_listeners(monkeypatch):
    """attach：收养只管一批，批结束就摘掉挂在用户标签页上的监听。同一个标签页被再次收养
    （哪怕键同名）时页上只有一个监听——Playwright 的事件监听是追加的，不摘会越挂越多，
    一次响应记多份。"""
    state, proxy = _recording(monkeypatch, mode="attach")
    inbox = proxy._contexts["default"].add_page("https://mail.example/inbox")

    async def _adopt_then_read():
        await state.ensure_session("s")
        async with state.session_batch("s"):
            await proxy._dispatch({"action": "adopt_tab", "url": "mail.example", "name": "inbox"})
            inbox.respond("https://mail.example/api/unread", res_body="{}")
            for _ in range(3):
                await asyncio.sleep(0)
            return await proxy.analyze_network(), len(inbox.listeners("response"))

    out, listeners = asyncio.run(_adopt_then_read())
    assert out["total_apis"] == 1 and listeners == 1
    assert inbox.listeners("response") == []                   # 批结束：监听摘掉了
    out, listeners = asyncio.run(_adopt_then_read())          # 同名再收养一次
    assert out["total_apis"] == 1 and listeners == 1
    assert inbox.listeners("response") == []


def test_reregistering_a_key_on_a_new_page_removes_the_old_listener(monkeypatch):
    """/session/reset 把会话的页键换成新的一页：旧页上的监听撤掉，新页上只有一个。"""
    state, proxy = _recording(monkeypatch)
    assert run_batch([{"action": "get_url"}])["ok"]
    old = proxy._pages["s"]
    assert len(old.listeners("response")) == 1
    out = post(routes.handle_session_reset, {"session_id": "s"})
    assert out["ok"] and old.listeners("response") == []
    assert proxy._pages["s"] is not old and len(proxy._pages["s"].listeners("response")) == 1
    _respond(proxy._pages["s"], "https://x.example/api/one", res_body="{}")
    assert _analyze()["total_apis"] == 1
