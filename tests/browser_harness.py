#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""假浏览器集成测试台架 — 真实 BrowserProxy + 真实运行态 + 真实执行器跑在假浏览器上。

供 tests/test_lazy_pages.py、test_adopted_tab_lifecycle.py、test_fallback_chain.py、
test_auth_ensure.py、test_command_lists.py、test_session_storage.py、test_network_log.py 共享：
经 HTTP 处理函数驱动真实执行链路，底下是假浏览器（tests/fake_browser.py），
断言「浏览器里实际多出了几个标签页、开在哪个 context」。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import app_state  # noqa: E402  运行态
from browser_agent import browser_attach  # noqa: E402  attach 的端点解析（stub_attach_endpoint 用）
from browser_agent import routes  # noqa: E402  HTTP 处理函数
from browser_agent.proxy import BrowserProxy  # noqa: E402  浏览器操作核心（底下是假栈）
import fake_browser  # noqa: E402
from fake_browser import Browser, Context, open_tabs  # noqa: E402

BASE = "http://base.example"


def stub_attach_endpoint(monkeypatch) -> None:
    """让 attach 模式的 start() 不做真实的浏览器发现：端点解析、身份核对、进程级 pin
    换成固定的答案（Playwright 那层由 fake_browser.patch_playwright 打桩）。不打桩的话
    start() 会去读本机真实的浏览器数据目录、探测它们的调试端口。"""
    monkeypatch.setattr(browser_attach, "resolve_endpoint", lambda attach_dir, cdp_endpoint: {
        "ok": True, "endpoint": "http://127.0.0.1:9/devtools/browser/x",
        "browser_dir": "/users/chrome", "source": "dir"})
    monkeypatch.setattr(browser_attach, "attach_identity", lambda info: "identity")
    monkeypatch.setattr(browser_attach, "pin_mismatch_error", lambda identity: "")
    monkeypatch.setattr(browser_attach, "set_pinned_dir", lambda identity: None)


class Req:
    path, method = "/run", "POST"

    def __init__(self, body):
        self._raw = json.dumps(body).encode("utf-8")

    async def read(self):
        return self._raw


def wired(monkeypatch, mode="managed"):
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


def attached_with_user_tabs(monkeypatch, *urls):
    state, proxy = wired(monkeypatch, mode="attach")
    return state, proxy, [proxy._contexts["default"].add_page(url) for url in urls]


def post(handler, body: dict) -> dict:
    return json.loads(asyncio.run(handler(Req(body))).text)


def run_batch(commands, sid="s", **extra) -> dict:
    return post(routes.handle_run, {"commands": commands, "report": False, "session_id": sid, **extra})


def actions(report) -> list:
    return [s["action"] for s in report["steps"]]


def tab_urls(proxy) -> list:
    return [page.url for page in open_tabs(proxy)]


def unreachable(monkeypatch, url):
    """让某个地址打不开（base_url 没起服务的场景）。"""
    original = fake_browser.Page.goto

    async def goto(self, target, wait_until=None, timeout=None):
        if target == url:
            raise RuntimeError(f"net::ERR_CONNECTION_REFUSED at {url}")
        return await original(self, target, wait_until, timeout)

    monkeypatch.setattr(fake_browser.Page, "goto", goto)


def blackhole(monkeypatch, url, mute=False):
    """让某个地址变成不通的主机：连接既不被拒也不应答。像 Playwright 一样，命令给了 timeout
    就到点报导航超时（带 Call log，说得出在等哪个加载阶段）；没给就一直挂着，到点的是步骤
    时限。mute=True：给了 timeout 也不报，一直挂着——底层抛不出错误、只能靠步骤时限兜住的
    情景。"""
    original = fake_browser.Page.goto

    async def goto(self, target, wait_until=None, timeout=None):
        if target != url:
            return await original(self, target, wait_until, timeout)
        if mute or timeout is None:
            await asyncio.sleep(3600)
        await asyncio.sleep(timeout / 1000)
        raise RuntimeError(f"Page.goto: Timeout {timeout}ms exceeded.\nCall log:\n"
                           f"  - navigating to \"{target}\", waiting until \"{wait_until}\"\n")

    monkeypatch.setattr(fake_browser.Page, "goto", goto)


def run(coro):
    return asyncio.run(coro)
