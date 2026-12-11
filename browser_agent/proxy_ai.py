#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

"""
BrowserProxyAI — AI 高级感知与操作聚合 Mixin
由 BrowserProxy 通过多继承组合使用，聚合 DOM / 等待 / 抽取 / 动作 / 截图五个子 Mixin。
"""

from .proxy_act import BrowserProxyAct
from .proxy_capture import BrowserProxyCapture
from .proxy_dom import BrowserProxyDOM
from .proxy_extract import BrowserProxyExtract
from .proxy_wait import BrowserProxyWait


class BrowserProxyAI(
    BrowserProxyDOM,
    BrowserProxyWait,
    BrowserProxyExtract,
    BrowserProxyAct,
    BrowserProxyCapture,
):
    """感知与智能操作的聚合：汇总 DOM、等待、抽取、语义动作与元素截图五个 Mixin。"""
