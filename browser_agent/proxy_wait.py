#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

"""
BrowserProxyWait — 页面等待与变化观察 Mixin
由 BrowserProxyAI（及 BrowserProxy）通过多继承组合使用，不独立实例化。
"""
import asyncio

from .utils import emit


_DOM_STABLE_JS = """
                () => new Promise(resolve => {
                    let stable;
                    const obs = new MutationObserver(() => {
                        clearTimeout(stable);
                        stable = setTimeout(() => { obs.disconnect(); resolve(); }, 300);
                    });
                    stable = setTimeout(() => { obs.disconnect(); resolve(); }, 600);
                    obs.observe(document.body, {childList: true, subtree: true, attributes: true, characterData: true});
                })
                """


def _scroll_bottom_result(selector: str, scrolls_needed: int) -> dict:
    """构造滚动至页面底部仍未找到目标时的返回报文。"""
    return {
        "ok": True, "found": False, "scrolls_needed": scrolls_needed,
        "reason": "已滚动至页面底部仍未找到目标元素",
        "ai_hint": (
            f"选择器 '{selector}' 在本页不存在（已到底部）。"
            f"建议：1) 检查选择器是否正确；2) 用 get_page_summary 确认当前页面；"
            f"3) 页面可能需要分页操作（下一页按钮）而非无限滚动"
        )
    }


class BrowserProxyWait:
    """等待页面稳定、滚动查找、条件轮询与精细单条件等待。"""

    async def _wait_auto_stable(self, timeout: int) -> None:
        """执行 auto 策略的三阶段等待：networkidle → loading 消失 → DOM 稳定 300ms。"""
        # 1. 等待网络静默（最多 timeout/2）
        try:
            await self._page.wait_for_load_state("networkidle", timeout=timeout // 2)
        except Exception:
            pass
        # 2. 等待 loading/spinner 消失
        try:
            await self._page.wait_for_function(
                """() => !document.querySelector(
                            '[class*="loading"],[class*="spinner"],[class*="skeleton"],[aria-busy="true"]'
                        )""",
                timeout=timeout // 2
            )
        except Exception:
            pass
        # 3. 等待 DOM 停止变动（连续 300ms 无变化）
        await self._page.evaluate(_DOM_STABLE_JS)

    async def wait_for_stable(self, timeout: int = 10000, strategy: str = "auto") -> dict:
        """
        智能等待页面稳定。
        strategy:
          "auto"     — 原有三阶段（networkidle → loading gone → DOM stable 300ms）
          "network"  — 仅等 networkidle
          "dom"      — 仅等 DOM stable（300ms 无变化）
          "instant"  — 仅等 100ms（已知页面已就绪时使用）
        """
        try:
            if strategy == "instant":
                await asyncio.sleep(0.1)
                emit({"type": "wait_for_stable", "ok": True, "strategy": "instant"})
                return {"ok": True, "stable": True, "strategy": "instant"}
            elif strategy == "network":
                try:
                    await self._page.wait_for_load_state("networkidle", timeout=timeout)
                except Exception:
                    pass
                emit({"type": "wait_for_stable", "ok": True, "strategy": "network"})
                return {"ok": True, "stable": True, "strategy": "network"}
            elif strategy == "dom":
                await self._page.evaluate(_DOM_STABLE_JS)
                emit({"type": "wait_for_stable", "ok": True, "strategy": "dom"})
                return {"ok": True, "stable": True, "strategy": "dom"}
            else:  # "auto" — 原有三阶段
                await self._wait_auto_stable(timeout)
                emit({"type": "wait_for_stable", "ok": True, "strategy": "auto"})
                return {"ok": True, "stable": True, "strategy": "auto"}
        except Exception as e:
            return {"ok": True, "stable": False, "strategy": strategy, "note": str(e).split("\n")[0]}

    async def scroll_until_found(
        self, selector: str, max_scrolls: int = 10,
        scroll_step: int = 800, timeout_per_scroll: int = 1000
    ) -> dict:
        """
        持续向下滚动直到目标选择器出现，适用于懒加载/无限滚动页面。
        兜底机制：
          - 到达页面底部 → 告知 AI 并建议换筛选条件
          - 达到 max_scrolls → 告知 AI 并建议增加 max_scrolls
          - 始终返回当前已加载的内容数量
        """
        for i in range(max_scrolls):
            count = await self._page.locator(selector).count()
            if count > 0:
                try:
                    await self._page.locator(selector).first.scroll_into_view_if_needed()
                except Exception:
                    pass
                emit({"type": "scroll_until_found", "found": True, "scrolls": i})
                return {"ok": True, "found": True, "scrolls_needed": i, "elements_found": count}

            prev_h = await self._page.evaluate("document.body.scrollHeight")
            await self._page.evaluate(f"window.scrollBy(0, {scroll_step})")
            await self._page.wait_for_timeout(timeout_per_scroll)
            new_h = await self._page.evaluate("document.body.scrollHeight")

            if new_h == prev_h and i > 0:
                emit({"type": "scroll_until_found", "found": False, "reason": "page_bottom"})
                return _scroll_bottom_result(selector, i + 1)

        # 达到最大滚动次数
        final_count = await self._page.locator(selector).count()
        emit({"type": "scroll_until_found", "found": final_count > 0, "reason": "max_scrolls"})
        return {
            "ok": True, "found": final_count > 0,
            "scrolls_needed": max_scrolls,
            "elements_found": final_count,
            "reason": f"已达到最大滚动次数 ({max_scrolls})" + (" 且已找到元素" if final_count > 0 else "，未找到元素"),
            "ai_hint": (
                None if final_count > 0 else
                f"在 {max_scrolls} 次滚动后仍未找到 '{selector}'。"
                f"建议：增加 max_scrolls 参数（如 20）；或先调用 get_page_summary 确认页面结构"
            )
        }

    async def _check_watch_condition(self, cond: dict, init_url: str, init_title: str) -> bool:
        """评估单条 watch_for_change 条件是否满足。"""
        ctype = cond.get("type", "")
        val = cond.get("value", "")
        sel = cond.get("selector", val)
        if ctype == "text_appears":
            body = await self._page.evaluate("document.body.innerText")
            return val.lower() in body.lower()
        elif ctype == "text_disappears":
            body = await self._page.evaluate("document.body.innerText")
            return val.lower() not in body.lower()
        elif ctype == "url_contains":
            return val in self._page.url
        elif ctype == "url_changes":
            return self._page.url != init_url
        elif ctype == "element_visible":
            return bool(await self._page.locator(sel).count()) and await self._page.locator(sel).is_visible()
        elif ctype == "element_hidden":
            c = await self._page.locator(sel).count()
            return c == 0 or not await self._page.locator(sel).is_visible()
        elif ctype == "title_changes":
            return (await self._page.title()) != init_title
        return False

    async def watch_for_change(self, conditions: list, timeout: int = 10000, poll_interval: int = 500) -> dict:
        """
        服务端等待指定条件满足（消除 AI 反复轮询的往返开销）。
        条件类型（conditions 数组，满足任意一个即返回）：
          - {type: "text_appears",    value: "成功"}
          - {type: "text_disappears", value: "加载中"}
          - {type: "url_contains",    value: "/console"}
          - {type: "url_changes"}       （无需 value）
          - {type: "element_visible",  selector: ".toast"}
          - {type: "element_hidden",   selector: ".spinner"}
          - {type: "title_changes"}     （无需 value）
        兜底：超时时返回当前页面摘要 + ai_hint，AI 自行判断下一步。
        """
        import time as _time, asyncio as _asyncio
        t0 = _time.monotonic()
        deadline = t0 + timeout / 1000.0
        init_url = self._page.url
        init_title = await self._page.title()

        while _time.monotonic() < deadline:
            for cond in conditions:
                ctype = cond.get("type", "")
                try:
                    if await self._check_watch_condition(cond, init_url, init_title):
                        waited = int((_time.monotonic() - t0) * 1000)
                        summary = await self.get_page_summary()
                        emit({"type": "watch_for_change", "matched": ctype, "ok": True})
                        return {
                            "ok": True, "matched": True, "matched_condition": cond,
                            "waited_ms": waited, "current_url": self._page.url,
                            "page_summary": summary,
                        }
                except Exception:
                    pass
            await _asyncio.sleep(poll_interval / 1000.0)

        # 超时兜底
        summary = await self.get_page_summary()
        cond_names = [f"{c.get('type')}({c.get('value','')[:20]})" for c in conditions]
        emit({"type": "watch_for_change", "matched": False})
        return {
            "ok": True, "matched": False, "waited_ms": timeout,
            "conditions_checked": cond_names, "current_url": self._page.url,
            "page_summary": summary,
            "ai_hint": (
                f"等待 {timeout}ms 后，{len(conditions)} 个条件均未满足：{cond_names}。"
                f"当前页面摘要在 page_summary 字段。建议：1) 检查条件值是否正确（大小写/空格）；"
                f"2) 增加 timeout 参数；3) 查看 page_summary 手动判断页面状态"
            )
        }

    async def _await_smart_condition(self, condition: str, value: str, timeout: int, init_url: str) -> bool:
        """按条件名执行单次等待；未知条件返回 False。"""
        if condition == "url_is":
            await self._page.wait_for_url(value, timeout=timeout)
        elif condition == "url_contains":
            await self._page.wait_for_function(
                f"() => window.location.href.includes('{value}')", timeout=timeout)
        elif condition == "url_changes":
            await self._page.wait_for_function(
                f"() => window.location.href !== '{init_url}'", timeout=timeout)
        elif condition == "text_appears":
            await self._page.wait_for_function(
                f"() => document.body.innerText.toLowerCase().includes('{value.lower()}')", timeout=timeout)
        elif condition == "text_disappears":
            await self._page.wait_for_function(
                f"() => !document.body.innerText.toLowerCase().includes('{value.lower()}')", timeout=timeout)
        elif condition == "selector_visible":
            await self._page.wait_for_selector(value, state="visible", timeout=timeout)
        elif condition == "selector_hidden":
            await self._page.wait_for_selector(value, state="hidden", timeout=timeout)
        elif condition == "selector_count_gte":
            count_str, sel = value.split("|", 1)
            await self._page.wait_for_function(
                f"() => document.querySelectorAll('{sel}').length >= {int(count_str)}", timeout=timeout)
        elif condition == "network_idle":
            await self._page.wait_for_load_state("networkidle", timeout=timeout)
        elif condition == "dom_stable":
            await self.wait_for_stable(timeout)
        else:
            return False
        return True

    async def smart_wait(self, condition: str, value: str = None, timeout: int = 10000) -> dict:
        """
        精细单条件等待。比 wait_for_stable 更精准，支持：
          url_is / url_contains / url_changes
          text_appears / text_disappears
          selector_visible / selector_hidden / selector_count_gte（格式: "5|.item"）
          network_idle / dom_stable
        兜底：超时时返回当前 URL + 页面摘要，AI 自行判断下一步。
        """
        import time as _time
        t0 = _time.monotonic()
        init_url = self._page.url
        try:
            if not await self._await_smart_condition(condition, value, timeout, init_url):
                return {
                    "ok": False, "error": f"未知条件: {condition}",
                    "ai_hint": ("支持条件：url_is / url_contains / url_changes / "
                                "text_appears / text_disappears / selector_visible / "
                                "selector_hidden / selector_count_gte / network_idle / dom_stable")
                }
            waited = int((_time.monotonic() - t0) * 1000)
            emit({"type": "smart_wait", "condition": condition, "ok": True})
            return {"ok": True, "condition": condition, "value": value, "waited_ms": waited, "current_url": self._page.url}
        except Exception as e:
            summary = None
            try:
                summary = await self.get_page_summary()
            except Exception:
                pass
            return {
                "ok": False, "error": str(e).split(chr(10))[0],
                "condition": condition, "value": value, "current_url": self._page.url,
                "page_summary": summary,
                "ai_hint": (
                    f"等待条件 '{condition}={value}' 在 {timeout}ms 内未满足。"
                    "当前页面摘要在 page_summary 字段。建议："
                    "1) 增大 timeout；2) 用 get_page_summary 确认页面状态；"
                    "3) 改用 watch_for_change 同时监听多个条件"
                )
            }
