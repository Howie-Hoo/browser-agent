#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
BrowserProxyDOM — 页面结构文本化读取与会话状态快照 Mixin
由 BrowserProxy 通过继承组合使用，不独立实例化。

可交互元素的清单与标注在这里，取元素的规则（INTERACTIVE_SEL）也是：按编号点击
（proxy_act.click_by_id）从这里取同一条规则，编号在三处才是同一个元素。
"""

from __future__ import annotations

import os
import time
from typing import Optional

from .utils import emit, report_dir


# ── 可交互元素怎么取 ───────────────────────────────────────────────
# 编号是「当前渲染出来的可交互元素」这份清单里的位置。清单（get_interactive_elements）、标注
# （get_annotated_dom）与按编号点击（click_by_id）必须按同一份规则取元素：哪一处自己另写一套
# 选择器，编号就指到别的元素上——目标前面多一个禁用的控件、一个不带 href 的链接，编号就错位。
INTERACTIVE_SEL = ('a[href], button:not([disabled]), input:not([type=hidden]):not([disabled]), '
                   'select:not([disabled]), textarea:not([disabled]), [role="button"]:not([disabled]), '
                   '[role="link"], [role="tab"], [role="menuitem"]')

# 取当前渲染出来的可交互元素（文档顺序）：有尺寸、没有隐藏。各脚本经 __COLLECT__ 嵌入这一段
_COLLECT_JS = """[...document.querySelectorAll('__SEL__')].filter(el => {
                const r = el.getBoundingClientRect();
                const s = window.getComputedStyle(el);
                return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
            })""".replace("__SEL__", INTERACTIVE_SEL)


# 元素关联的 label（for=id，其次包着它的 label）：清单与按编号取到的元素的描述（ELEMENT_DESC_JS）
# 同一套取法——click_by_id 的 text 对得上清单里的哪一段，就得对得上页面上那个元素的哪一段
_LABEL_JS = """(() => {
                    try {
                        if (el.id) {
                            const labelEl = document.querySelector('label[for="' + el.id + '"]');
                            if (labelEl) return (labelEl.innerText || '').trim().slice(0, 60);
                        }
                        const closestLabel = el.closest('label');
                        if (closestLabel && closestLabel !== el) return (closestLabel.innerText || '').trim().slice(0, 60);
                    } catch(e) {}
                    return null;
                })()"""


def _with_rule(script: str) -> str:
    return script.replace("__COLLECT__", _COLLECT_JS).replace("__LABEL__", _LABEL_JS)


# 清单：前 limit 个元素的编号、类型、文字与匹配源字段（id 是它在整份清单里的位置，从 1 数）
INTERACTIVE_ELEMENTS_JS = _with_rule("""
        (limit) => {
            const els = (__COLLECT__).slice(0, limit);
            return els.map((el, i) => {
                let selector = null;
                if (el.id) selector = '#' + CSS.escape(el.id);
                else if (el.getAttribute('data-testid')) selector = '[data-testid="' + el.getAttribute('data-testid') + '"]';
                else if (el.getAttribute('name')) selector = '[name="' + el.getAttribute('name') + '"]';
                else if (el.getAttribute('aria-label')) selector = '[aria-label="' + el.getAttribute('aria-label') + '"]';
                const type = el.tagName.toLowerCase() + (el.type ? '[' + el.type + ']' : '');
                // 主文本：优先 innerText，其次 value（不合并 placeholder/aria-label/title）
                const text = (el.innerText || el.value || '').trim().slice(0, 80);
                // 独立匹配源字段
                const placeholder = el.placeholder || null;
                const ariaLabel = el.getAttribute('aria-label') || null;
                const title = el.getAttribute('title') || null;
                // 关联 label：__LABEL_JS__
                const label = __LABEL__;
                return { id: i+1, type, text, placeholder, ariaLabel, title, label, selector, href: el.href || null };
            });
        }
        """)

# 标注：给清单里的每个元素画框、写上它的编号（与清单同一个编号）
ANNOTATED_DOM_JS = _with_rule("""
        () => {
            const elements = (__COLLECT__);
            let result = [];
            let id = 1;
            for (let el of elements) {
                let rect = el.getBoundingClientRect();

                let box = document.createElement('div');
                box.className = '__ai_anno_box';
                box.style.position = 'absolute';
                box.style.left = (window.scrollX + rect.left) + 'px';
                box.style.top = (window.scrollY + rect.top) + 'px';
                box.style.width = rect.width + 'px';
                box.style.height = rect.height + 'px';
                box.style.backgroundColor = 'rgba(255, 0, 0, 0.1)';
                box.style.border = '2px solid red';
                box.style.zIndex = '2147483647';
                box.style.pointerEvents = 'none';

                let label = document.createElement('div');
                label.innerText = '[' + id + ']';
                label.style.position = 'absolute';
                label.style.top = '-14px';
                label.style.left = '-2px';
                label.style.backgroundColor = 'red';
                label.style.color = 'white';
                label.style.fontSize = '12px';
                label.style.fontWeight = 'bold';
                label.style.padding = '0 2px';
                box.appendChild(label);

                document.body.appendChild(box);

                result.push({
                    id: id,
                    tag: el.tagName.toLowerCase(),
                    text: el.innerText ? el.innerText.trim().slice(0, 50) : (el.value || ''),
                    bbox: [Math.floor(rect.left), Math.floor(rect.top), Math.floor(rect.width), Math.floor(rect.height)]
                });
                id++;
            }
            return result;
        }
        """)

# 按编号取元素：清单里第 index 个元素此刻在页面上的那一个；没有就 null（经 evaluate_handle 取回句柄）
ELEMENT_AT_JS = _with_rule("""
        (index) => {
            const els = (__COLLECT__);
            return els[index - 1] || null;
        }
        """)

# 元素的描述（点之前读，回给调用方；也用来核对它还是清单里的那一项）。不是元素（null）时也是 null。
# 名字段与清单同一套取法：click_by_id 的 text 对得上其中任何一个，就算还是清单里的那一项
ELEMENT_DESC_JS = _with_rule("""el => el ? ({
            tag: el.tagName.toLowerCase(),
            text: (el.innerText || el.value || '').trim().slice(0, 80),
            id_attr: el.id || null,
            classes: typeof el.className === 'string' ? el.className : null,
            type: el.type || null,
            placeholder: el.placeholder || null,
            ariaLabel: el.getAttribute('aria-label') || null,
            title: el.getAttribute('title') || null,
            label: __LABEL__,
        }) : null
        """)

_ELEMENTS_HINT = ("编号就是 get_annotated_dom 截图上同一个元素的标注号：有 selector 的元素直接 "
                  "click / fill；没有 selector 的用 click_by_id 按编号操作，或用 find_and_act 按描述定位")


def _flatten_a11y_tree(node, depth: int = 0, result: list | None = None) -> list:
    """递归展平无障碍树节点。"""
    if result is None:
        result = []
    if not node:
        return result
    role = node.get("role", "")
    name = node.get("name", "")
    if role and name:
        result.append({
            "depth": depth,
            "role": role,
            "name": name[:120],
            "value": (node.get("value") or "")[:120] or None,
            "checked": node.get("checked"),
            "disabled": node.get("disabled"),
            "expanded": node.get("expanded"),
        })
    for child in node.get("children", []):
        _flatten_a11y_tree(child, depth + 1, result)
    return result


def _format_a11y_readable(flat_nodes: list) -> str:
    """将展平后的无障碍树节点拼装为面向 AI 的可读文本。"""
    return "".join(
        "  " * n["depth"] + f"[{n['role']}] {n['name']}" +
        (f" = {n['value']}" if n.get("value") else "") +
        (" (disabled)" if n.get("disabled") else "")
        for n in flat_nodes
    )


class BrowserProxyDOM:
    """页面结构文本化读取、DOM 快照差异、无障碍树、页面健康与会话状态快照。"""

    # ── AI DOM 标注抽取 ─────────────────────────────────────────
    async def get_annotated_dom(self) -> dict:
        annotations = await self._page.evaluate(ANNOTATED_DOM_JS)

        save_path = os.path.join(report_dir(), f"annotated_{int(time.time()*1000)}.png")
        await self._page.screenshot(path=save_path)

        await self._page.evaluate("() => { document.querySelectorAll('.__ai_anno_box').forEach(e => e.remove()); }")

        emit({"type": "get_annotated_dom", "count": len(annotations), "path": save_path})
        return {"ok": True, "elements": annotations, "screenshot_path": save_path}

    # ── AI 友好高层方法 ─────────────────────────────────

    async def get_page_summary(self) -> dict:
        """返回面向 AI 的页面语义摘要，无需截图即可让 AI 理解当前页面。"""
        script = """
        () => {
            const title = document.title;
            const url = location.href;
            const h1 = document.querySelector('h1')?.innerText?.trim() || '';
            // 提取页面所有可见文字（前 800 字）
            const bodyText = document.body?.innerText?.replace(/\\s+/g,' ').trim().slice(0, 800) || '';
            // 检测表单
            const forms = [...document.querySelectorAll('form')].map(f => ({
                id: f.id || f.name || '(form)',
                fields: [...f.querySelectorAll('input,textarea,select')]
                    .filter(el => el.type !== 'hidden' && el.type !== 'submit')
                    .map(el => ({
                        type: el.type || el.tagName.toLowerCase(),
                        name: el.name || el.id || el.placeholder || '',
                        required: el.required
                    }))
            }));
            // 检测弹窗/提示
            const alerts = [
                ...document.querySelectorAll('[role="alert"],[class*="error"],[class*="toast"],[class*="notice"],[class*="banner"]')
            ].map(e => e.innerText?.trim()).filter(Boolean).slice(0, 5);
            // 检测 loading 状态
            const hasLoading = !!document.querySelector(
                '[class*="loading"],[class*="spinner"],[class*="skeleton"],[aria-busy="true"]'
            );
            // 检测可交互元素数量
            const interactiveCount = document.querySelectorAll(
                'a, button, input:not([type=hidden]), textarea, select, [role="button"]'
            ).length;
            return { title, url, h1, body_text: bodyText, forms, alerts, has_loading: hasLoading, interactive_count: interactiveCount };
        }
        """
        summary = await self._page.evaluate(script)
        emit({"type": "get_page_summary", "title": summary.get("title"), "ok": True})
        return {"ok": True, **summary}

    async def _snapshot_dom(self) -> dict:
        """拍摄当前 DOM 快照（内部使用，用于 dom_diff 比较）。"""
        script = """
        () => {
            const result = {};
            // 只记录可见文本内容及可交互元素状态
            document.querySelectorAll('[id],[class],[name],h1,h2,h3,p,span,div,button,a,input,textarea').forEach(el => {
                const key = (el.id || el.className || el.tagName).toString().slice(0, 60);
                const text = el.innerText?.trim().slice(0, 100) || el.value || '';
                if (text) result[key] = text;
            });
            return result;
        }
        """
        snap = await self._page.evaluate(script)
        self._last_snapshot = snap
        emit({"type": "snapshot_dom", "ok": True})
        return snap

    async def get_dom_diff(self, snapshot: dict = None) -> dict:
        """与上一次快照对比，返回页面的变化摘要（按 ID/class 比对文本）。"""
        snapshot = snapshot or getattr(self, "_last_snapshot", {})
        if not snapshot:
            return {"success": False, "error": "缺少参考快照，请先调用 snapshot_dom。"}
        current = await self._snapshot_dom()
        appeared, disappeared, changed = [], [], []
        old_keys = set(snapshot.keys())
        new_keys = set(current.keys())
        for k in new_keys - old_keys:
            appeared.append({"element": k, "text": current[k]})
        for k in old_keys - new_keys:
            disappeared.append({"element": k, "text": snapshot[k]})
        for k in old_keys & new_keys:
            if snapshot[k] != current[k]:
                changed.append({"element": k, "from": snapshot[k], "to": current[k]})
        has_change = bool(appeared or disappeared or changed)
        emit({"type": "get_dom_diff", "has_change": has_change})
        return {
            "ok": True, "has_change": has_change,
            "appeared": appeared, "disappeared": disappeared, "changed": changed
        }

    async def get_session_context(self) -> dict:
        """返回当前会话的完整状态快照，帮助 AI 在任务中途或恢复时重建上下文。"""
        page = self._page
        cookies = await page.context.cookies() if page else []
        return {
            "ok": True,
            "current_url": page.url if page else "",
            "page_title": await page.title() if page else "",
            "active_tab": self._tab(),
            "open_tabs": list(self._pages.keys()),
            "contexts": list(self._contexts.keys()),
            "cookies_count": len(cookies),
            "viewport": self.viewport,
            "base_url": self.base_url,
            "downloads_pending": list(self._downloads.keys()),
            "proxy_configured": bool(self.proxy_server),
        }

    async def get_interactive_elements(self, limit: int = 50, _use_cache: bool = True) -> dict:
        """以纯文本清单返回当前页面渲染出来的可交互元素（无截图），附带最可靠的 selector 推荐
        （优先 id > data-testid > name > aria-label）。

        每一项的 id 是它在清单里的位置：与 get_annotated_dom 截图上的标注号、click_by_id 的编号
        是同一个——三处按同一份规则取元素（INTERACTIVE_SEL）。编号只对列出清单那一刻的页面有效。
        """
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            return {"ok": False, "error": "limit 需为正整数（最多列出多少个元素）"}
        elements = self._cached_elements() if _use_cache else None
        cached = elements is not None
        if cached:
            elements = elements[:limit]        # 缓存里那份可能列得比这次要的多（find_and_act 列的是整页）
        else:
            elements = await self._page.evaluate(INTERACTIVE_ELEMENTS_JS, limit)
            # 元素缓存 — 同页面 2 秒内复用（按标签页隔离，并发批各用各的）
            self._element_caches[self._tab()] = {"url": self._page.url, "time": time.monotonic(),
                                                 "data": elements}
        emit({"type": "get_interactive_elements", "count": len(elements), **({"cached": True} if cached else {})})
        return {"ok": True, "elements": elements, "total": len(elements), "ai_hint": _ELEMENTS_HINT,
                **({"cached": True} if cached else {})}

    def _cached_elements(self) -> Optional[list]:
        """两秒内同一页面上列过的清单；没有就 None。"""
        cache = self._element_caches.get(self._tab())
        if cache and cache.get("url") == self._page.url and (time.monotonic() - cache.get("time", 0)) < 2.0:
            return cache["data"]
        return None

    # ── 高级感知与控制 ──────────────────────────────────────

    async def get_a11y_tree(self, root_selector: str = None, interesting_only: bool = True) -> dict:
        """
        获取页面无障碍语义树 (Accessibility Tree)。
        比 DOM/innerHTML 更语义化，对 React/Vue/Angular SPA 尤其有效。
        内置兜底：若语义树为空则自动降级到 get_interactive_elements。
        返回 nodes 数组 + ai_readable 文本 + 兜底建议。
        """
        try:
            kwargs = {"interesting_only": interesting_only}
            if root_selector:
                root_el = await self._main_page.query_selector(root_selector)
                if root_el:
                    kwargs["root"] = root_el
            snapshot = await self._main_page.accessibility.snapshot(**kwargs)
            flat_nodes = _flatten_a11y_tree(snapshot) if snapshot else []
            ai_readable = _format_a11y_readable(flat_nodes)

            # 兜底验证：树为空则自动降级
            if not flat_nodes:
                fallback = await self.get_interactive_elements(50)
                emit({"type": "get_a11y_tree", "nodes": 0, "fallback": True})
                return {
                    "ok": True, "nodes": [], "ai_readable": "", "total": 0,
                    "data_quality": "empty", "fallback_used": True, "fallback_result": fallback,
                    "ai_hint": "无障碍树为空（页面可能屏蔽了 ARIA 或使用了非标准框架）。已自动降级执行 get_interactive_elements 作为兜底，结果在 fallback_result 字段中。"
                }

            emit({"type": "get_a11y_tree", "nodes": len(flat_nodes), "ok": True})
            return {
                "ok": True, "nodes": flat_nodes, "ai_readable": ai_readable,
                "total": len(flat_nodes), "data_quality": "good"
            }
        except Exception as e:
            # 异常时降级
            try:
                fallback = await self.get_interactive_elements(50)
            except Exception:
                fallback = None
            return {
                "ok": True, "nodes": [], "ai_readable": "", "total": 0,
                "data_quality": "error", "error": str(e).split(chr(10))[0],
                "fallback_result": fallback,
                "ai_hint": f"get_a11y_tree 执行失败: {str(e).split(chr(10))[0]}。已降级执行 get_interactive_elements，结果在 fallback_result 中。"
            }

    async def get_page_health(self) -> dict:
        """
        返回页面运行时健康状态：JS 控制台错误、资源加载失败、关键性能指标。
        数据来自持续监听的事件流（自服务启动后持续累积）。
        告知 AI 潜在的页面异常情况。
        """
        try:
            perf = await self._main_page.evaluate("""
            () => {
                try {
                    const nav = performance.getEntriesByType('navigation')[0] || {};
                    const paints = Object.fromEntries(
                        performance.getEntriesByType('paint').map(e => [e.name, Math.round(e.startTime)])
                    );
                    return {
                        dom_ready_ms: Math.round(nav.domContentLoadedEventEnd || 0),
                        load_complete_ms: Math.round(nav.loadEventEnd || 0),
                        first_paint_ms: paints['first-paint'] || null,
                        first_contentful_paint_ms: paints['first-contentful-paint'] || null,
                        resources_count: performance.getEntriesByType('resource').length
                    };
                } catch(e) { return {error: e.message}; }
            }
            """)
        except Exception as e:
            perf = {"error": str(e).split(chr(10))[0]}

        recent_errors = self._console_errors.get(self._tab(), [])[-20:]
        recent_failures = self._failed_requests.get(self._tab(), [])[-20:]
        is_healthy = len(recent_errors) == 0 and len(recent_failures) == 0

        emit({"type": "get_page_health", "healthy": is_healthy, "errors": len(recent_errors), "failures": len(recent_failures)})
        return {
            "ok": True,
            "healthy": is_healthy,
            "console_errors": recent_errors,
            "failed_requests": recent_failures,
            "performance": perf,
            "ai_hint": (
                None if is_healthy else
                f"页面存在 {len(recent_errors)} 个控制台错误、{len(recent_failures)} 个资源加载失败。"
                f"这可能导致页面功能不完整或交互异常。建议：检查 console_errors 中的 JS 报错后决定是否继续操作，"
                f"或先尝试 navigate 刷新页面后重试。"
            )
        }
