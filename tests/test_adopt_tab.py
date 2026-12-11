"""收养用户已打开的标签页 — 四种指认方式、匹配到多个不猜、只取消注册绝不关闭。

真实 BrowserProxy + 真实运行态，底下是假浏览器（tests/fake_browser.py）。
运行：pytest tests/test_adopt_tab.py -q
"""
import asyncio
import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import app_state  # noqa: E402  运行态
from browser_agent import executor  # noqa: E402  命令批执行
from browser_agent import proxy_tabs  # noqa: E402  标签页命令所在的模块
from browser_agent import routes  # noqa: E402  HTTP 处理函数
from browser_agent.proxy import BrowserProxy  # noqa: E402  浏览器操作核心（底下是假栈）
from browser_agent.proxy_tabs import match_user_tabs  # noqa: E402  关键词匹配（纯函数）
from fake_browser import Browser, Context  # noqa: E402

# 用户开着的三页：(地址, 标题)
TABS = (
    ("https://github.com/howie-hoo/browser-agent/pulls", "Pull requests · howie-hoo/browser-agent"),
    ("https://github.com/notifications", "Notifications"),
    ("https://mail.example/inbox", "收件箱 (3) - Mail"),
)


def _attached(monkeypatch, mode="attach"):
    """真实 BrowserProxy：default context 里是用户自己打开的三页。mode 缺省 attach
    （default context 就是用户的日常浏览器）；managed 下它是服务自己的启动 context。"""
    state = app_state.AppState()
    proxy = BrowserProxy(base_url="http://base.example", stealth_enabled=False, mode=mode,
                         context_resolver=state.session_context,
                         storage_guard=state.shared_context_refusal)   # 与 ensure_proxy 注入的是同一份
    proxy._browser = Browser(contexts=[Context("default")])
    proxy._contexts["default"] = proxy._browser.contexts[0]
    proxy._shared_default_context = mode == "attach"
    state.proxy = proxy

    async def _already_running(launch=None):
        return False                      # 浏览器在跑：不为这个会话重拉

    monkeypatch.setattr(state, "ensure_proxy", _already_running)
    monkeypatch.setattr(app_state, "STATE", state)
    state._register_session("default", context_mode="user")
    for url, title in TABS:
        proxy._contexts["default"].add_page(url, title)
    return state, proxy


def _user_tabs(proxy) -> list:
    return proxy._contexts["default"].pages


def _adopt(proxy, sid="s", **cmd) -> dict:
    """在会话 sid 的批内执行一条 adopt_tab——与命令批同一条路径（经 _dispatch，键按会话
    命名空间化）。限时 5 秒：指认不该等任何一个页面的标题。"""
    proxy._begin_batch(sid, None)

    async def _dispatch():
        return await asyncio.wait_for(proxy._dispatch({"action": "adopt_tab", **cmd}), timeout=5)

    return asyncio.run(_dispatch())


def _run(commands, sid) -> dict:
    """经 HTTP 处理函数跑一个命令批（真实执行器：命令后的页键回写、守卫都在这条路上）。"""
    body = {"commands": commands, "report": False, "session_id": sid}
    return json.loads(run(routes.handle_run(_Req(body))).text)


def _session_using(state, sid, **cmd) -> str:
    """会话 sid 收养一页，并模拟批结束时的回写（会话的操作目标 = 收养的页）。返回页键。"""
    run(state.ensure_session(sid))
    out = _adopt(proxy=state.proxy, sid=sid, **cmd)
    assert out["ok"], out
    state.sessions[sid].active_tab = out["name"]
    return out["name"]


def run(coro):
    return asyncio.run(coro)


class _Req:
    """aiohttp 请求替身：与真实请求同一接口——read() 返回请求体字节。"""

    path, method = "/run", "POST"

    def __init__(self, body):
        self._raw = json.dumps(body).encode("utf-8")

    async def read(self):
        return self._raw


# ── 列表与关键词匹配 ───────────────────────────────────────────

def test_listing_shows_the_users_tabs_with_indexes(monkeypatch):
    state, proxy = _attached(monkeypatch)
    out = run(proxy.list_user_tabs())
    assert out["count"] == 3 and [t["index"] for t in out["tabs"]] == [0, 1, 2]
    assert out["tabs"][2] == {"index": 2, "title": "收件箱 (3) - Mail",
                              "url": "https://mail.example/inbox", "managed": False, "key": ""}


def test_match_user_tabs_ignores_case_and_surrounding_space():
    entries = [{"url": "https://a.example/x", "title": "Hello"},
               {"url": "https://b.example/y", "title": "hello world"}]
    assert match_user_tabs(entries, url=" A.EXAMPLE ") == entries[:1]
    assert match_user_tabs(entries, title="hello") == entries
    assert match_user_tabs(entries, url="b", title="hello") == entries[1:]   # 两个都给：都要命中
    assert match_user_tabs(entries, url="zzz") == []


# ── 四种指认方式 ───────────────────────────────────────────────

def test_adopt_by_url_is_a_case_insensitive_substring_match(monkeypatch):
    state, proxy = _attached(monkeypatch)
    out = _adopt(proxy, url="GITHUB.COM/notifications")
    assert out["ok"] and out["adopted"] is True and out["index"] == 1
    assert proxy._adopted_tabs == {out["name"]}
    assert proxy._pages[out["name"]] is _user_tabs(proxy)[1] and proxy._tab() == out["name"]


def test_adopt_by_title(monkeypatch):
    state, proxy = _attached(monkeypatch)
    assert _adopt(proxy, title="收件箱")["index"] == 2


def test_adopt_by_url_and_title_requires_both(monkeypatch):
    state, proxy = _attached(monkeypatch)
    assert _adopt(proxy, url="github.com", title="Notifications")["index"] == 1
    miss = _adopt(proxy, url="github.com", title="收件箱")
    assert miss["ok"] is False and "没有" in miss["error"]


def test_adopt_by_index(monkeypatch):
    state, proxy = _attached(monkeypatch)
    out = _adopt(proxy, index=0)
    assert out["ok"] and out["index"] == 0 and out["name"] == "user-tab-1"
    assert proxy._pages["user-tab-1"] is _user_tabs(proxy)[0]


def test_index_out_of_range_is_reported_with_the_count(monkeypatch):
    state, proxy = _attached(monkeypatch)
    out = _adopt(proxy, index=3)
    assert out["ok"] is False and "index 越界（共 3 个标签页）" in out["error"]
    assert "list_user_tabs" in out["ai_hint"]


def test_the_default_key_increments_so_later_adoptions_never_collide(monkeypatch):
    """键不带标签页当时的序号：那个会随开关标签页而变，拿它当键会和之后收养的另一个页撞名。"""
    state, proxy = _attached(monkeypatch)
    assert _adopt(proxy, index=0)["name"] == "user-tab-1"
    assert _adopt(proxy, index=1)["name"] == "user-tab-2"


def test_a_given_name_is_scoped_to_the_session(monkeypatch):
    state, proxy = _attached(monkeypatch)
    out = _adopt(proxy, sid="job", name="work", url="notifications")
    assert out["name"] == "job::work"
    assert state._session_pages("job") == ["job::work"]        # 随会话关闭一起放出


def test_adopting_an_already_registered_tab_just_switches(monkeypatch):
    state, proxy = _attached(monkeypatch)
    first = _adopt(proxy, index=0)
    again = _adopt(proxy, sid="another", url="pulls")
    assert again["ok"] and again["adopted"] is False and again["name"] == first["name"]
    assert "直接切换" in again["note"]
    assert proxy._adopted_tabs == {first["name"]}              # 没有重复注册


# ── 正在看的那个标签页 ─────────────────────────────────────────

def test_adopt_the_tab_in_front(monkeypatch):
    state, proxy = _attached(monkeypatch)
    first, second, third = _user_tabs(proxy)
    for page in (first, third):
        page.state = (False, False)
    second.state = (True, False)                               # 在前台显示，但窗口没有焦点
    out = _adopt(proxy, active=True)
    assert out["ok"] and out["index"] == 1 and proxy._pages[out["name"]] is second


def test_several_windows_in_front_are_disambiguated_by_focus(monkeypatch):
    state, proxy = _attached(monkeypatch)
    first, second, third = _user_tabs(proxy)
    first.state, second.state, third.state = (True, False), (True, True), (False, False)
    assert _adopt(proxy, active=True)["index"] == 1            # 两个窗口各有一个在显示：拿焦点的那个


def test_several_windows_in_front_without_focus_are_listed_not_guessed(monkeypatch):
    state, proxy = _attached(monkeypatch)
    first, second, third = _user_tabs(proxy)
    first.state, second.state, third.state = (True, False), (True, False), (False, False)
    out = _adopt(proxy, active=True)
    assert out["ok"] is False and "不猜" in out["error"]
    assert [t["index"] for t in out["candidates"]] == [0, 1]
    assert "index" in out["ai_hint"]


def test_pages_that_cannot_be_read_do_not_count_as_in_front(monkeypatch):
    """chrome:// 这类内部页读不了页面状态：跳过，也不拖垮其余的页。"""
    state, proxy = _attached(monkeypatch)
    first, second, third = _user_tabs(proxy)
    first.state, second.state, third.state = None, (True, False), (False, False)
    assert _adopt(proxy, active=True)["index"] == 1


def test_nothing_in_front_is_reported_with_the_other_ways_to_pick(monkeypatch):
    state, proxy = _attached(monkeypatch)
    for page in _user_tabs(proxy):
        page.state = (False, False)                            # 窗口最小化
    out = _adopt(proxy, active=True)
    assert out["ok"] is False and "没有正在显示" in out["error"]
    assert len(out["tabs"]) == 3 and "index" in out["ai_hint"]


# ── 没挑中时把候选摆出来 ───────────────────────────────────────

def test_several_matches_are_listed_not_guessed(monkeypatch):
    state, proxy = _attached(monkeypatch)
    out = _adopt(proxy, url="github.com")
    assert out["ok"] is False and "不猜" in out["error"]
    assert [t["index"] for t in out["candidates"]] == [0, 1]
    assert "index" in out["ai_hint"] and proxy._adopted_tabs == set()


def test_no_match_lists_what_is_there(monkeypatch):
    state, proxy = _attached(monkeypatch)
    out = _adopt(proxy, url="nope.example")
    assert out["ok"] is False and "nope.example" in out["error"]
    assert [t["index"] for t in out["tabs"]] == [0, 1, 2]


def test_without_a_specifier_it_explains_how_to_pick(monkeypatch):
    state, proxy = _attached(monkeypatch)
    out = _adopt(proxy)
    assert out["ok"] is False and "index、url、title 或 active" in out["error"]
    assert "active=true" in out["ai_hint"]


def test_a_failed_step_carries_the_commands_own_details(monkeypatch):
    """失败步骤不只带一句 error：命令给的候选清单与建议要一起回到调用方手上，否则
    「列了候选让调用方指认」等于没说。"""
    state, proxy = _attached(monkeypatch)

    async def _generic_hint(*args):                 # 不截图：这里只看建议用是谁的
        return {"possible_cause": "未知错误", "suggestion": "调用 get_page_summary 了解当前页面状态后重新规划下一步"}

    monkeypatch.setattr(executor, "_build_error_hint", _generic_hint)
    body = {"commands": [{"action": "adopt_tab", "url": "github.com"}], "report": False, "session_id": "s"}
    report = json.loads(run(routes.handle_run(_Req(body))).text)
    step = report["steps"][0]
    assert step["ok"] is False and "不猜" in step["error"]
    assert [t["index"] for t in step["data"]["candidates"]] == [0, 1]
    assert step["hint"]["suggestion"] == "用 candidates 里的 index 指认其中一个，或换更具体的关键词"


# ── 收养的页只取消注册，绝不关闭 ───────────────────────────────

def test_closing_the_session_only_unregisters_the_adopted_tab(monkeypatch):
    state, proxy = _attached(monkeypatch)
    key = _session_using(state, "s", url="notifications")
    tab = _user_tabs(proxy)[1]
    run(state.close_session("s"))
    assert key not in proxy._pages and key not in proxy._adopted_tabs
    assert tab.closed is False and tab in _user_tabs(proxy)    # 用户的标签页原样开着


def test_an_adopted_tab_stays_registered_while_another_session_still_uses_it(monkeypatch):
    state, proxy = _attached(monkeypatch)
    first = _session_using(state, "first", name="work", url="notifications")
    second = _session_using(state, "second", url="notifications")   # 另一个会话收养了同一页
    assert second == first
    run(state.close_session("first"))
    assert first in proxy._pages                               # 还有人在用：留着
    run(state.close_session("second"))
    assert first not in proxy._pages and proxy._adopted_tabs == set()


def test_resetting_a_session_never_closes_the_adopted_tab(monkeypatch):
    """重置 = 会话换一页新的自己用。收养的是用户的页：只取消注册，不去动它。"""
    state, proxy = _attached(monkeypatch)
    key = _session_using(state, "s", url="notifications")
    tab = _user_tabs(proxy)[1]
    assert run(state.reset_session_page("s")) == ""
    assert tab.closed is False and tab in _user_tabs(proxy) and key not in proxy._pages
    assert proxy._pages["s"].context is proxy._contexts["s"]    # 重置落在会话自己新开的一页上
    assert state.sessions["s"].active_tab == "s"


def test_an_adopted_tab_nobody_uses_anymore_is_released_once_idle(monkeypatch):
    """会话换到了别的页：那一页不再是任何会话的操作目标，到空闲阈值只取消注册（不关页）。"""
    monkeypatch.setattr(app_state, "TAB_IDLE_SEC", 60)
    state, proxy = _attached(monkeypatch)
    key = _session_using(state, "s", url="notifications")
    tab = _user_tabs(proxy)[1]
    proxy._tab_last_used[key] = time.monotonic() - 999
    assert run(state.recycle_idle_tabs()) == []                # 还有会话在用：不动
    state.sessions["s"].active_tab = "s::other"
    assert run(state.recycle_idle_tabs()) == [key]
    assert key not in proxy._pages and tab.closed is False and tab in _user_tabs(proxy)


# ── 入参形状 ───────────────────────────────────────────────────

@pytest.mark.parametrize("cmd, expected", [
    ({"index": "1"}, "index 必须是整数"),
    ({"index": 1.0}, "index 必须是整数"),
    ({"index": True}, "index 必须是整数"),
    ({"index": 0, "url": 5}, "url 必须是字符串"),          # 按序号指认时别的参数不对也照报
    ({"title": ["a"]}, "title 必须是字符串"),
    ({"active": "false"}, "active 必须是布尔值"),
    ({"index": 0, "activate": "false"}, "activate 必须是布尔值"),
])
def test_malformed_arguments_are_named_not_crashed(monkeypatch, cmd, expected):
    """命令字段不经 HTTP 入口逐项校验，形状在这里把关：指出是哪个参数、要什么类型，
    而不是 'NoneType' has no attribute 'strip'。"""
    state, proxy = _attached(monkeypatch)
    out = _adopt(proxy, **cmd)
    assert out["ok"] is False and expected in out["error"]
    assert proxy._adopted_tabs == set() and all(p.front == 0 for p in _user_tabs(proxy))


def test_a_non_string_name_is_refused(monkeypatch):
    """经命令批时 name 先被按会话命名空间化成字符串；直接调用 API 时由 adopt_tab 自己把关。"""
    state, proxy = _attached(monkeypatch)
    out = asyncio.run(proxy.adopt_tab(index=0, name=7))
    assert out["ok"] is False and "name 必须是字符串" in out["error"]


def test_a_string_that_is_not_false_does_not_bring_the_tab_to_front(monkeypatch):
    state, proxy = _attached(monkeypatch)
    out = _adopt(proxy, index=0, activate=False)           # 合法的 false：不切到前台
    assert out["ok"] and _user_tabs(proxy)[0].front == 0


def test_whitespace_only_keywords_count_as_not_given(monkeypatch):
    """只有空格的关键词要是拿去匹配，会匹配到所有标签页。"""
    state, proxy = _attached(monkeypatch)
    out = _adopt(proxy, url="   ", title=" ")
    assert out["ok"] is False and "需要指认标签页" in out["error"]


def test_out_of_range_index_names_the_count(monkeypatch):
    state, proxy = _attached(monkeypatch)
    assert "index 越界（共 3 个标签页）" in _adopt(proxy, index=-1)["error"]


# ── 一个页面卡住，不耽误别的指认 ─────────────────────────────────

def test_adopting_by_index_does_not_wait_for_any_title(monkeypatch):
    """default context 里有一页卡住（主线程不应答）：按序号指认照常完成。"""
    state, proxy = _attached(monkeypatch)
    for page in _user_tabs(proxy):
        page.title_hangs = True
    out = _adopt(proxy, index=1)
    assert out["ok"] and out["index"] == 1 and out["title"] == ""


def test_listing_gives_up_on_a_hung_tab_after_a_timeout(monkeypatch):
    state, proxy = _attached(monkeypatch)
    monkeypatch.setattr(proxy_tabs, "_TITLE_TIMEOUT_SEC", 0.05)
    _user_tabs(proxy)[1].title_hangs = True
    out = asyncio.run(asyncio.wait_for(proxy.list_user_tabs(), 5))
    assert out["count"] == 3
    assert [t["title"] for t in out["tabs"]] == [TABS[0][1], "", TABS[2][1]]


# ── 收养页与别的会话 ───────────────────────────────────────────

def test_two_sessions_adopting_the_same_tab_at_once_register_it_once(monkeypatch):
    """两个批同时收养同一页：各读各的标题快照，登记却只能有一条——两条的话，先关的
    那个会话注销时会把另一个会话正在用的页上的端口防护一起撤掉。"""
    state, proxy = _attached(monkeypatch)

    async def _adopt_in(sid):
        await state.ensure_session(sid)
        proxy._begin_batch(sid, None)
        return await proxy._dispatch({"action": "adopt_tab", "title": "Notifications"})

    async def _both():
        return await asyncio.gather(_adopt_in("first"), _adopt_in("second"))

    first, second = asyncio.run(_both())
    assert first["ok"] and second["ok"] and first["name"] == second["name"]
    assert sorted(r["adopted"] for r in (first, second)) == [False, True]
    assert len(proxy._adopted_tabs) == 1 and len(proxy._pages) == 1


def test_reset_keeps_an_adopted_tab_that_another_session_still_uses(monkeypatch):
    state, proxy = _attached(monkeypatch)
    first = _session_using(state, "first", name="work", url="notifications")
    assert _session_using(state, "second", url="notifications") == first
    assert run(state.reset_session_page("first")) == ""
    # second 还在用它：注册与端口防护都留着；first 换到了自己新开的一页上
    assert first in proxy._pages and first in proxy._adopted_tabs
    assert state.sessions["first"].active_tab == "first"
    run(state.close_session("second"))
    assert first not in proxy._pages                          # 最后一个用它的会话走了才放


def test_a_tab_opened_after_adopting_is_closed_with_the_session(monkeypatch):
    """收养用户标签页之后 new_tab，新页落在用户的 default context 里：会话关闭时它照样
    要关——只关自己 context 里的页的话，它会一直留在用户的浏览器里。"""
    state, proxy = _attached(monkeypatch)
    run(state.ensure_session("iso"))
    report = _run([{"action": "adopt_tab", "url": "notifications"},
                   {"action": "new_tab", "name": "t2"},
                   {"action": "navigate", "url": "http://target.example/"}], sid="iso")
    assert report["ok"], report
    stray = proxy._pages["iso::t2"]
    assert stray.context is proxy._contexts["default"]         # 确实开在用户的 context 里
    run(state.close_session("iso"))
    assert "iso::t2" not in proxy._pages and stray.closed is True
    assert len(_user_tabs(proxy)) == 3                         # 用户的三个标签页原样


# ── 清除类操作的守卫看操作目标所在的 context，不只看会话声明的模式 ─────

def test_storage_clearing_is_refused_for_an_isolated_session_on_a_shared_context_page(monkeypatch):
    """managed：isolated 会话收养 / 切到 default context 里的一页之后，clear_storage 清的
    是大家共用的那份 cookie——必须拒。"""
    state, proxy = _attached(monkeypatch, mode="managed")
    shared = proxy._contexts["default"]
    shared.cookies.append({"name": "sid", "value": "everyone"})
    run(state.ensure_session("iso"))
    report = _run([{"action": "adopt_tab", "url": "notifications"}, {"action": "clear_storage"}], sid="iso")
    assert ok(report, "adopt_tab") and report["steps"][1]["ok"] is False
    assert "共享的 default context" in report["steps"][1]["error"]
    assert shared.cookies and shared.clear_cookies_calls == 0


def test_session_refresh_is_refused_for_an_isolated_session_that_adopted_a_user_tab(monkeypatch):
    """attach：isolated 会话此刻在用户的一个标签页上（批进行中）。/session/refresh 的
    守卫只看会话声明的模式的话，清掉的就是用户整个浏览器的 cookie。"""
    state, proxy = _attached(monkeypatch)
    user = proxy._contexts["default"]
    user.cookies.append({"name": "sid", "value": "the user"})
    _session_using(state, "iso", url="notifications")
    out = json.loads(run(routes.handle_session_refresh(_Req({"session_id": "iso"}))).text)
    assert out["ok"] is False and "用户日常浏览器" in out["error"]
    assert user.cookies and user.clear_cookies_calls == 0


def test_session_refresh_after_the_adoption_batch_clears_nothing_of_the_users(monkeypatch):
    """收养只管那一批：批一结束会话就不在用户的标签页上了。之后来的 /session/refresh
    轮不到用户的 cookie（会话自己还没有页，回「无活跃页面」）。"""
    state, proxy = _attached(monkeypatch)
    user = proxy._contexts["default"]
    user.cookies.append({"name": "sid", "value": "the user"})
    run(state.ensure_session("iso"))
    _run([{"action": "adopt_tab", "url": "notifications"}], sid="iso")
    out = json.loads(run(routes.handle_session_refresh(_Req({"session_id": "iso"}))).text)
    assert out["ok"] is False and "无活跃页面" in out["error"]
    assert user.cookies and user.clear_cookies_calls == 0


def test_an_adopted_tab_belongs_only_to_the_batch_that_adopted_it(monkeypatch):
    """收养只管它所在的这一批：批结束就取消注册（浏览器里的页原样留着）。同一会话
    下一个批没有再指认时，用的是会话自己开的一页，不落在上一批收养的用户标签页上。"""
    state, proxy = _attached(monkeypatch)
    run(state.ensure_session("iso"))
    report = _run([{"action": "adopt_tab", "url": "notifications"}, {"action": "get_url"}], sid="iso")
    assert ok(report, "adopt_tab") and report["ok"], report
    assert report["steps"][1]["data"]["url"] == "https://github.com/notifications"
    assert proxy._adopted_tabs == set() and proxy._pages == {}   # 批结束：只取消注册，没开过别的页

    report = _run([{"action": "get_url"}], sid="iso")
    assert proxy._adopted_tabs == set() and list(proxy._pages) == ["iso"]
    assert state.sessions["iso"].active_tab == "iso"
    assert report["steps"][-1]["data"]["url"] == state.effective_config()["base_url"]
    listing = run(proxy.list_user_tabs())["tabs"]
    assert [t["managed"] for t in listing] == [False, False, False]   # 用户的页只是取消了注册

    report = _run([{"action": "adopt_tab", "url": "notifications"}, {"action": "get_url"}], sid="iso")
    assert report["ok"] and report["steps"][1]["data"]["url"] == "https://github.com/notifications"
    assert len(_user_tabs(proxy)) == 3                              # 用户的 context 里只有他自己的三页
    assert len(proxy._contexts["iso"].pages) == 1                   # 会话自己的一页开在它自己的 context 里


def test_an_adopted_tab_stays_registered_while_another_sessions_batch_still_uses_it(monkeypatch):
    """两个会话的批同时落在用户的同一个标签页上：先结束的那一批只把自己摘掉，页留着
    给还在用的那个会话；最后一个批结束才取消注册。"""
    state, proxy = _attached(monkeypatch)
    notifications = _user_tabs(proxy)[1]
    run(state.ensure_session("a"))
    run(state.ensure_session("b"))
    key_a = _session_using(state, "a", url="notifications")       # a 的批进行中
    proxy._begin_batch("b", None)
    out_b = asyncio.run(proxy._dispatch({"action": "adopt_tab", "url": "notifications"}))
    assert out_b["ok"] and out_b["name"] == key_a
    assert proxy._adopted_users == {key_a: {"a", "b"}}

    run(state.release_adopted_tabs("a"))
    assert key_a in proxy._pages and proxy._adopted_users == {key_a: {"b"}}
    run(state.release_adopted_tabs("b"))
    assert key_a not in proxy._pages and proxy._adopted_users == {}
    assert notifications in _user_tabs(proxy) and not notifications.closed


def test_a_page_opened_during_the_title_read_is_listed_with_the_next_index(monkeypatch):
    """等标题的那一会儿用户新开了一页：这一页也列出来（标题来不及采，记空串），序号
    紧接着交给 adopt_tab(index=…) 指认的就是它。"""
    state, proxy = _attached(monkeypatch)
    fresh = Context().add_page("https://new.example/", "New tab")   # 先不放进用户的 context
    fresh.context = proxy._contexts["default"]

    async def _title_and_open():
        proxy._contexts["default"].pages.insert(0, fresh)      # 读标题的同时，用户开了一页
        return "Notifications"

    _user_tabs(proxy)[1].title = _title_and_open
    out = run(asyncio.wait_for(proxy.list_user_tabs(), 5))
    assert [t["index"] for t in out["tabs"]] == [0, 1, 2, 3]
    assert [t["url"] for t in out["tabs"]][0] == "https://new.example/" and out["tabs"][0]["title"] == ""
    assert _adopt(proxy, index=3)["ok"], fresh                   # 表里的 index 与真实的页对得上


def ok(report, action):
    step = next(s for s in report["steps"] if s["action"] == action)
    assert step["ok"], step
    return step


def test_a_tab_closed_while_titles_are_being_read_is_left_out(monkeypatch):
    """标题是对 await 之前的那一批页采的：等标题的时候用户关掉一页，不能因此越界。"""
    state, proxy = _attached(monkeypatch)
    closing = _user_tabs(proxy)[1]

    async def _title_then_close():
        await closing.close()                    # 读到标题的同时，这一页被关掉了
        return closing.title_text

    closing.title = _title_then_close
    out = asyncio.run(asyncio.wait_for(proxy.list_user_tabs(), 5))
    assert out["count"] == 2 and [t["index"] for t in out["tabs"]] == [0, 1]
    assert [t["url"] for t in out["tabs"]] == [TABS[0][0], TABS[2][0]]   # 按此刻的列表重新编号
    adopted = _adopt(proxy, index=1)
    assert adopted["ok"] and proxy._page is _user_tabs(proxy)[1]    # 表里的 index 与真实的页对得上
    adopted = _adopt(proxy, url="notifications")
    assert adopted["ok"] is False and "没有地址或标题包含" in adopted["error"]
