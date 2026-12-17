#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""截图（BrowserProxy 的 mixin）— 整页 / 元素截图与元素区域截图。

落盘规则都在这里：落盘产物的路径一律是绝对路径；显式给的相对 path 按服务进程 cwd 写入；
clip_screenshot 缺省落报告目录（认 BROWSER_AGENT_REPORT_DIR）。

由 BrowserProxy 通过继承组合使用，不独立实例化。
"""
from __future__ import annotations

import base64
import os
import time
from typing import Optional

from .utils import emit, log, report_dir


def _screenshot_kwargs(image_type: str, quality: int) -> dict:
    """type/quality 规则单点构造（元素与页面两条分支共用）。"""
    kwargs = {"type": image_type}
    if image_type == "jpeg":
        kwargs["quality"] = quality
    return kwargs


def _file_base64(path: str) -> str:
    with open(path, "rb") as f:
        return base64.b64encode(f.read()).decode()


# 每种格式认的后缀：path 的后缀已经是这种格式的写法就原样保留，对不上才改写
_IMAGE_SUFFIXES = {"png": (".png",), "jpeg": (".jpg", ".jpeg")}


def _resolve_screenshot_target(path, image_type):
    """校验 image_type，把 path 定成绝对路径；后缀与实际格式对不上时才改写后缀。

    返回 (给调用方的失败结果或 None, 最终的 path, 最终的 image_type)。image_type 缺省时
    按 path 后缀推断（.jpg / .jpeg → jpeg，其余 png）；显式指定的格式与后缀不符时改写后缀。
    """
    if image_type not in (None, "png", "jpeg"):
        return {"ok": False, "error": "image_type 仅支持 png | jpeg"}, path, image_type
    if path:
        # 相对路径按服务进程 cwd 写入；返回绝对路径（落盘产物路径一律绝对路径）
        path = os.path.abspath(path)
    ext = os.path.splitext(path or "")[1].lower()
    if image_type is None:
        image_type = "jpeg" if ext in _IMAGE_SUFFIXES["jpeg"] else "png"
    if path:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        if ext not in _IMAGE_SUFFIXES[image_type]:
            stem = path.rsplit('.', 1)[0] if '.' in os.path.basename(path) else path
            path = f"{stem}.{image_type}"
    return None, path, image_type


class BrowserProxyCapture:
    """整页 / 元素截图（screenshot）与元素区域截图（clip_screenshot）。"""

    async def screenshot(
        self,
        path: Optional[str] = None,
        full_page: bool = True,
        selector: Optional[str] = None,
        clip: Optional[dict] = None,
        return_base64: bool = False,
        image_type: Optional[str] = None,
        quality: int = 80,
        scale: Optional[str] = None,
    ) -> dict:
        """截图。省 token 优先级：clip/selector（元素）> viewport > full_page；
        内容型页面 image_type="jpeg"（quality 默认 80）通常比 PNG 小 3~5 倍；
        scale="css" 按页面 CSS 像素出图（devicePixelRatio>1 的机器上更小）。

        image_type 缺省时按 path 后缀推断（.jpg / .jpeg → jpeg，其余 png）；
        显式指定的格式与后缀对不上时改写后缀（返回的 path 是最终路径）。
        """
        problem, path, image_type = _resolve_screenshot_target(path, image_type)
        if problem:
            return problem
        if selector:
            return await self._screenshot_element(selector, path, image_type, quality,
                                                  scale, return_base64)
        return await self._screenshot_page(path, full_page, clip, scale, return_base64,
                                           image_type, quality)

    async def _screenshot_element(self, selector: str, path, image_type: str, quality: int,
                                  scale: Optional[str] = None, return_base64: bool = False) -> dict:
        """只截一个元素。给了 path 落盘（return_base64 同时带图），否则返回 base64。"""
        el = await self._page.wait_for_selector(selector)
        kwargs = _screenshot_kwargs(image_type, quality)
        if scale in ("css", "device"):
            kwargs["scale"] = scale
        if path:
            await el.screenshot(path=path, **kwargs)
            if return_base64:
                b64 = _file_base64(path)
                emit({"type": "screenshot", "path": path, "base64": b64, "selector": selector})
                return {"path": path, "base64": b64}
            emit({"type": "screenshot", "path": path, "selector": selector})
            return {"path": path}
        data = await el.screenshot(**kwargs)
        b64 = base64.b64encode(data).decode()
        emit({"type": "screenshot", "base64": b64, "selector": selector})
        return {"base64": b64}

    async def _screenshot_page(self, path, full_page: bool, clip, scale, return_base64: bool,
                               image_type: str, quality: int) -> dict:
        """截当前页：给了 clip 就截那一块，否则整页或视口。"""
        kwargs = _screenshot_kwargs(image_type, quality)
        if clip:
            kwargs["clip"] = clip
        else:
            kwargs["full_page"] = full_page
        if scale in ("css", "device"):
            kwargs["scale"] = scale
        if path:
            await self._page.screenshot(path=path, **kwargs)
            log(f"截图: {path}")
            if return_base64:
                b64 = _file_base64(path)
                emit({"type": "screenshot", "path": path, "base64": b64})
                return {"path": path, "base64": b64}
            emit({"type": "screenshot", "path": path})
            return {"path": path}

        data = await self._page.screenshot(**kwargs)
        b64 = base64.b64encode(data).decode()
        emit({"type": "screenshot", "base64": b64})
        return {"base64": b64}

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
            b64 = _file_base64(path)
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
