"""命令名单与分发器兜底 — PAGE_ACTIONS / PAGELESS_ACTIONS、command_needs_page、无页与未知命令。

运行：pytest tests/test_command_lists.py -q
"""
import ast
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent.proxy import BrowserProxy  # noqa: E402  浏览器操作核心（底下是假栈）
from browser_agent.utils import (BATCH_MACROS, PAGE_ACTIONS, PAGELESS_ACTIONS,  # noqa: E402
                        command_needs_page)
from browser_harness import (  # noqa: E402
    actions as _actions,
    run_batch as _run,
    wired as _wired,
)
from fake_browser import Context, Page, open_tabs  # noqa: E402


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
