"""收养用户标签页的生命周期 — 没指认到后批内不执行、降级链边界、批结束放开收养页与标志复位。

运行：pytest tests/test_adopted_tab_lifecycle.py -q
"""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import app_state  # noqa: E402  运行态
from browser_agent import executor  # noqa: E402  命令批执行
from browser_agent import proxy_tabs  # noqa: E402  标签页命令（收养 / 存储清除）
from browser_agent import routes  # noqa: E402  HTTP 处理函数
from browser_agent.proxy import BrowserProxy  # noqa: E402  浏览器操作核心（底下是假栈）
from browser_harness import (  # noqa: E402
    BASE,
    actions as _actions,
    attached_with_user_tabs as _attached_with_user_tabs,
    post as _post,
    run,
    run_batch as _run,
    wired as _wired,
)
import fake_browser  # noqa: E402
from fake_browser import open_tabs  # noqa: E402


# ── 指定了已有标签页：用它，一个新页都不开 ───────────────────────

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


# ── 降级链与「收养没成功」的边界 ────────────────────────────────

def test_a_failed_adoption_with_a_fallback_continues_on_the_fallbacks_terms(monkeypatch):
    """收养没指认到、命令自带 if_error_then：降级链就是调用方为这个失败准备的另一条路。"""
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")
    report = _run([{"action": "adopt_tab", "url": "nope.example",
                    "if_error_then": [{"action": "navigate", "url": "http://target.example/"}]},
                   {"action": "get_url"}])
    assert report["ok"], report
    assert report["steps"][-1]["data"]["url"] == "http://target.example/"
    assert inbox.goto_calls == [] and len(open_tabs(proxy)) == 2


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


def test_a_refused_command_with_a_malformed_timeout_does_not_read_the_adopted_tab_either(monkeypatch):
    """同上，命令还带着写坏的 timeout：算时限时它会抛，但「不执行、不碰任何页」先于算时限
    判定——失败提示照样只有命令自己给的那句。"""
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")
    hinted = []
    original = executor._build_error_hint

    async def spy(proxy_, action, err_msg, selector=None):
        hinted.append(err_msg)
        return await original(proxy_, action, err_msg, selector)

    monkeypatch.setattr(executor, "_build_error_hint", spy)
    report = _run([{"action": "adopt_tab", "url": "mail.example"},
                   {"action": "adopt_tab", "url": "nope.example"},
                   {"action": "get_url", "timeout": "5000"},
                   {"action": "get_url", "timeout": 0}])
    assert _actions(report) == ["adopt_tab", "adopt_tab", "get_url", "get_url"]
    for step in report["steps"][2:]:
        assert "adopt_tab 没有指认到" in step["error"] and set(step["hint"]) == {"suggestion"}, step
    assert not any("timeout 需为正数" in err for err in hinted)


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
    assert state._batch_own_tab == {}               # 「最近停过的自建页」的记录也不留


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


def test_a_fallback_returns_to_the_page_the_batch_was_working_on_before_adopting(monkeypatch):
    """批入口有 home 页，批里自己开了工作页、之后收养了用户的页、再一次收养没成功：降级
    命令回到工作页——这一批最近停过的自建页，不是批入口的 home 页（落在 home 上读到的
    是另一页的数据，而且不报错）。"""
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")
    _run([{"action": "get_url"}])                               # 会话有了 home 页
    report = _run([{"action": "new_tab", "name": "work"},
                   {"action": "navigate", "url": "http://work.example/"},
                   {"action": "adopt_tab", "url": "mail.example"},
                   {"action": "adopt_tab", "url": "nope.example",
                    "if_error_then": [{"action": "get_url"}]}])
    assert report["ok"], report
    assert report["steps"][-1]["data"]["url"] == "http://work.example/"
    assert proxy._pages["s"].url == BASE                         # home 页没被碰
    assert state.sessions["s"].active_tab == "s::work"            # 批结束也回到工作页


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
