#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""网络记录 — 服务登记过的页的接口调用实时记录，与 analyze_network 命令。

Playwright 的原生 HAR 录制只在 context 关闭时才落盘，attach 模式下也没法给用户已有的
context 加录制；而调用方要在页面还开着的时候就读到接口调用。所以只要配置了
record_har_path，服务就在每个登记的页上监听 response 事件，把接口调用记在内存里——按页键
隔离，页注销时清掉，每个页只留最近的一批。HAR 文件只由服务自己建的 default context 用
Playwright 原生录制（那个 context 关闭时落盘）：多个 context 写同一个文件会互相覆盖。

由 BrowserProxy 通过继承组合使用，不独立实例化：页注册的咽喉（_register_existing_page）
调 _watch_network，页状态清理（_purge_tab_state）调 _forget_network。
"""
from __future__ import annotations

import asyncio
import json
import os
from collections import deque

# 每个页最多留多少条接口调用（旧的先掉）
NETWORK_LOG_SIZE = 500
# 请求体 / 响应体各截多少字符（回给调用方的只是摘要，不是正文全文）
NETWORK_BODY_CHARS = 500


def _looks_like_api(url: str, mime: str) -> bool:
    """一次响应算不算「接口调用」：地址像 API / JSON，或者响应类型是 JSON。"""
    lowered = url.lower()
    return "api" in lowered or "json" in lowered or mime.startswith("application/json")


def _api_entry(url: str, method, status, req_body, res_body) -> dict:
    """一条接口调用摘要。"""
    return {"url": url, "method": method, "status": status,
            "req_body": (req_body or "")[:NETWORK_BODY_CHARS],
            "res_body": (res_body or "")[:NETWORK_BODY_CHARS]}


def _har_api_calls(path: str) -> list:
    """从 HAR 文件里挑出接口调用。文件读不了 / 不是合法的 JSON 时抛异常，由调用方包成失败结果。"""
    with open(path, "r", encoding="utf-8") as f:
        har_data = json.load(f)
    calls = []
    for entry in har_data.get("log", {}).get("entries", []):
        req, res = entry.get("request", {}), entry.get("response", {})
        url = req.get("url", "")
        if _looks_like_api(url, res.get("content", {}).get("mimeType", "")):
            calls.append(_api_entry(url, req.get("method"), res.get("status"),
                                    req.get("postData", {}).get("text", ""),
                                    res.get("content", {}).get("text", "")))
    return calls


class BrowserProxyNetwork:
    """接口调用的实时记录与 analyze_network。

    运行态由 BrowserProxy 提供：record_har_path（配置的 HAR 文件路径，空串 = 不记录）、
    _network（页键 → 这个页记到的接口调用）与 _network_listeners（页键 → 挂在哪个页上的
    哪个监听器）。
    """

    def _watch_network(self, page, key: str) -> None:
        """页注册时调用。没配置 record_har_path 就不监听：不记录时零开销。

        同一个页键再登记（重置会话页、再次收养同一个用户的标签页）之前先撤掉上一次的
        监听：Playwright 的事件监听是追加的，不撤的话同一个页上会越挂越多，一次响应
        记多份——用户的标签页每收养一批就多一个摘不掉的监听。"""
        if not self.record_har_path:
            return
        self._forget_network(key)
        self._network[key] = deque(maxlen=NETWORK_LOG_SIZE)

        def on_response(response) -> None:
            # 先同步过滤非接口响应，避免为每张图片 / 样式 / 脚本创建后台任务
            if key not in self._network:
                return
            try:
                if not _looks_like_api(response.url, response.headers.get("content-type", "")):
                    return
            except Exception:
                return
            # 事件回调是同步的，读响应体却要 await：挪到后台任务里
            asyncio.ensure_future(self._record_response(key, response))

        self._network_listeners[key] = (page, on_response)
        page.on("response", on_response)

    async def _record_response(self, key: str, response) -> None:
        """把一次像接口调用的响应记到页的名下。记不上不算错：不能影响页面上的操作。"""
        record = self._network.get(key)
        if record is None:
            return                              # 页已经注销
        try:
            request = response.request
            url, mime = response.url, response.headers.get("content-type", "")
            if not _looks_like_api(url, mime):
                return
            try:
                res_body = await response.text()
            except Exception:
                res_body = ""                   # 重定向 / 空响应 / 页已关：没有正文可读
            record.append(_api_entry(url, request.method, response.status,
                                     request.post_data, res_body))
        except Exception:
            pass

    def _forget_network(self, key: str) -> None:
        """页注销时调用：撤掉挂在页上的监听，丢掉记下的调用。页已经关了时撤不掉也不
        碍事——监听随页一起没了。"""
        self._network.pop(key, None)
        page, handler = self._network_listeners.pop(key, (None, None))
        if page is not None:
            try:
                page.remove_listener("response", handler)
            except Exception:
                pass

    async def analyze_network(self) -> dict:
        """当前操作目标页记到的接口调用（实时，页面开着就能读）。

        没有操作目标页时退回读 HAR 文件：那是 default context 关闭时落盘的那一份。
        """
        if not self.record_har_path:
            return {"ok": False, "error": "未配置 record_har_path：不记录网络请求",
                    "ai_hint": "在配置文件的 record_har_path 里给出 HAR 文件的路径，重启服务后生效"}
        key = self._tab()
        if key is not None:
            calls = list(self._network.get(key, ()))
            return {"ok": True, "api_calls": calls, "total_apis": len(calls), "source": "live",
                    **({} if calls else {
                        "ai_hint": "这个页还没有记到接口调用（只记地址像 API / JSON、"
                                   "或响应类型是 JSON 的请求）"})}
        if not os.path.exists(self.record_har_path):
            return {"ok": False,
                    "error": "当前没有操作目标页，HAR 文件也还没落盘（default context 关闭时才写）"}
        try:
            calls = _har_api_calls(self.record_har_path)
        except Exception as e:
            return {"ok": False, "error": f"解析 HAR 失败: {e}"}
        return {"ok": True, "api_calls": calls, "total_apis": len(calls), "source": "har"}
