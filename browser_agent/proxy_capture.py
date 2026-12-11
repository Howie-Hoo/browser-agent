#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

"""
BrowserProxyCapture — 元素截图捕获 Mixin
由 BrowserProxyAI（及 BrowserProxy）通过多继承组合使用，不独立实例化。
"""
import base64
import os
import time

from .utils import emit, report_dir


class BrowserProxyCapture:
    """元素区域截图捕获方法。"""

    async def clip_screenshot(self, selector: str, path: str = None) -> dict:
        """
        只截取指定元素区域的截图（非全页），大幅减少 Token 消耗（通常 5~15% 全页大小）。
        适用：只需看某个错误消息框、图表、Modal 的具体内容时。
        path 缺省时落报告目录（report_dir：与执行报告同一出口，认
        BROWSER_AGENT_REPORT_DIR，返回绝对路径）。
        兜底：
          - 元素不存在 → 返回错误 + 建议用 get_page_summary 定位
          - 截图失败 → 降级到全页截图并告知 AI
        """
        try:
            loc = self._page.locator(selector)
            cnt = await loc.count()
            if cnt == 0:
                return {
                    "ok": False, "error": f"元素 '{selector}' 不存在",
                    "ai_hint": "选择器无效或元素未加载。建议：wait_for_stable 后重试，或用 get_page_summary 确认元素是否存在"
                }
            if not path:
                # 旧版写相对路径 temp/——落点取决于服务进程的启动目录，既不认
                # BROWSER_AGENT_REPORT_DIR，跨目录使用时元素截图还会散落在无关目录
                path = os.path.join(report_dir(), f"clip_{int(time.time()*1000)}.png")
            else:
                # 调用方给的相对路径按服务进程 cwd 写入；返回绝对路径，别让另一个
                # 目录里的 agent 按自己的 cwd 去找
                path = os.path.abspath(path)
            os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
            await loc.first.screenshot(path=path)
            with open(path, "rb") as f:
                b64 = base64.b64encode(f.read()).decode()
            file_size_kb = os.path.getsize(path) // 1024
            emit({"type": "clip_screenshot", "selector": selector, "size_kb": file_size_kb, "ok": True})
            return {
                "ok": True, "selector": selector, "path": path,
                "screenshot_base64": b64, "size_kb": file_size_kb,
                "ai_hint": f"元素 '{selector}' 截图完成（{file_size_kb}KB）。可直接将 screenshot_base64 发送给视觉模型分析。"
            }
        except Exception as e:
            # 兜底：全页截图
            fallback_b64 = None
            try:
                shot = await self._page.screenshot(type="jpeg", quality=70)
                fallback_b64 = base64.b64encode(shot).decode()
            except Exception:
                pass
            return {
                "ok": False, "error": str(e).split(chr(10))[0],
                "fallback_screenshot_base64": fallback_b64,
                "ai_hint": f"元素截图失败，已提供全页截图作为兜底（fallback_screenshot_base64）。原因：{str(e).split(chr(10))[0]}"
            }
