#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

"""
BrowserProxyAct — 语义查找与高级交互动作 Mixin
由 BrowserProxyAI（及 BrowserProxy）通过多继承组合使用，不独立实例化。
"""
from .utils import emit


_HOVER_APPEARED_MENUS_JS = """
            () => {
                const sels = ['[class*="dropdown"]','[class*="submenu"]','[class*="menu-list"]',
                              '[class*="nav-dropdown"]','[role="menu"]'];
                const texts = [];
                sels.forEach(s => {
                    document.querySelectorAll(s).forEach(el => {
                        if (el.offsetParent) texts.push(el.innerText.trim().substring(0,120));
                    });
                });
                return [...new Set(texts)].filter(t => t.length > 0).slice(0, 20);
            }
            """


class BrowserProxyAct:
    """按编号点击、语义查找并执行、悬停子菜单与拖拽动作。"""

    # ── V5 AI 视角升级方法 ─────────────────────────────────

    async def click_by_id(self, element_id: int) -> dict:
        """按 get_annotated_dom 返回的序号 ID 直接点击元素，无需写 selector。"""
        script = f"""
        () => {{
            const els = document.querySelectorAll(
                'a, button, input, textarea, select, [role="button"], [role="link"], [role="menuitem"]'
            );
            const visible = [...els].filter(el => {{
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0 &&
                       window.getComputedStyle(el).visibility !== 'hidden' &&
                       window.getComputedStyle(el).display !== 'none';
            }});
            const target = visible[{element_id - 1}];
            if (!target) return null;
            target.dispatchEvent(new MouseEvent('mousedown', {{bubbles: true}}));
            target.dispatchEvent(new MouseEvent('mouseup', {{bubbles: true}}));
            target.click();
            return {{
                tag: target.tagName.toLowerCase(),
                text: (target.innerText || target.value || target.getAttribute('aria-label') || '').trim().slice(0, 80),
                id_attr: target.id || null,
                classes: target.className || null
            }};
        }}
        """
        result = await self._page.evaluate(script)
        if not result:
            return {
                "ok": False,
                "error": f"ID [{element_id}] 不存在，请重新调用 get_annotated_dom 获取最新编号",
                "suggestion": "序号在每次 get_annotated_dom 后会重建，页面变化后请重新获取"
            }
        emit({"type": "click_by_id", "id": element_id, "element": result, "ok": True})
        return {"ok": True, "clicked": result}

    # 匹配源优先级权重（O1: 扩展匹配源）
    _MATCH_SOURCES = [
        ("text", 1.0),
        ("label", 0.9),
        ("ariaLabel", 0.85),
        ("placeholder", 0.8),
        ("title", 0.75),
    ]

    @staticmethod
    def _score_match(desc_lower: str, source_text: str, weight: float) -> float:
        """对单个匹配源计算分数，乘以权重"""
        text = (source_text or "").lower()
        if not text:
            return 0
        if text == desc_lower:
            return 100 * weight
        elif desc_lower in text:
            return (50 + int((len(desc_lower) / max(len(text), 1)) * 50)) * weight
        elif any(w in text for w in desc_lower.split() if len(w) > 1):
            return 20 * weight
        return 0

    def _rank_candidates(self, items: list, desc_lower: str) -> list:
        """对可交互元素列表按多源匹配评分，返回 (score, el, source) 候选列表。"""
        candidates = []
        for el in items:
            best_score_for_el = 0
            best_source = None
            for source_name, weight in self._MATCH_SOURCES:
                score = self._score_match(desc_lower, el.get(source_name), weight)
                if score > best_score_for_el:
                    best_score_for_el = score
                    best_source = source_name
            if best_score_for_el > 0:
                candidates.append((best_score_for_el, el, best_source))
        return candidates

    async def _exec_found_action(self, best_el: dict, action: str, value: str = None) -> dict:
        """对匹配到的元素执行指定动作并捕获异常返回结果字典。"""
        try:
            if action == "click":
                return await self.click_by_id(best_el["id"])
            elif action == "fill" and value is not None:
                sel = best_el.get("selector")
                if sel:
                    return await self.fill(sel, value)
                else:
                    return await self.click_by_id(best_el["id"])
            elif action == "check":
                sel = best_el.get("selector")
                if sel:
                    return await self.check(sel)
                else:
                    return {"ok": False, "error": "无法获取 selector 执行 check"}
            elif action == "get_text":
                return {"ok": True, "text": best_el.get("text")}
            else:
                return {"ok": False, "error": f"不支持的 action: {action}，可用: click/fill/check/get_text"}
        except Exception as e:
            return {"ok": False, "error": str(e).split(chr(10))[0]}

    async def find_and_act(self, description: str, action: str = "click", value: str = None) -> dict:
        """
        语义搜索元素并立即执行动作（一步到位，减少 AI 往返次数）。
        description: 自然语言描述，如 "登录按钮"、"手机号输入框"
        action: click | fill | check | get_text
        匹配源：text / label / ariaLabel / placeholder / title（多源评分取最高）
        兜底机制：
          - 未匹配到 → 返回全部元素清单 + 建议改用 get_interactive_elements 手动定位
          - 低置信度匹配（相似度 < 30%）→ 标注警告，AI 自行决定是否继续
        """
        elements_result = await self.get_interactive_elements(limit=60)
        items = elements_result.get("elements", [])

        desc_lower = description.lower().strip()
        candidates = self._rank_candidates(items, desc_lower)

        if not candidates:
            emit({"type": "find_and_act", "found": False})
            return {
                "ok": False,
                "error": f"未找到匹配 '{description}' 的元素",
                "all_elements": items,
                "ai_hint": (
                    f"描述 '{description}' 未匹配到任何可交互元素。"
                    f"可用元素清单已在 all_elements 中返回。"
                    f"建议：查看 all_elements 后用 click_by_id 或 click/fill 直接操作"
                )
            }

        best_score, best_el, best_source = sorted(candidates, key=lambda x: -x[0])[0]
        low_confidence = best_score < 30

        # 执行动作
        action_result = await self._exec_found_action(best_el, action, value)

        emit({"type": "find_and_act", "description": description, "matched": best_el.get("text"), "score": best_score, "source": best_source, "ok": action_result.get("ok", True)})
        return {
            "ok": action_result.get("ok", True),
            "matched_element": best_el,
            "match_score": best_score,
            "match_source": best_source,
            "low_confidence": low_confidence,
            "action_result": action_result,
            "ai_hint": (
                f"低置信度匹配（得分 {best_score}/100，来源 {best_source}），匹配到 '{best_el.get(best_source) or best_el.get('text')}'，请确认是否为目标元素。"
                f"如有误，请查看 all_elements（调用 get_interactive_elements）后手动指定"
                if low_confidence else None
            )
        }

    # ── V7 高级交互 ──────────────────────────────────────────────

    async def _click_submenu_target(self, hover_selector: str, click_selector: str, appeared: list) -> dict:
        """等待悬停后出现的子菜单目标可见并点击。"""
        try:
            await self._page.wait_for_selector(click_selector, state="visible", timeout=2000)
            await self._page.click(click_selector)
            emit({"type": "hover_submenu", "hovered": hover_selector, "clicked": click_selector, "ok": True})
            return {"ok": True, "hovered": hover_selector, "clicked": click_selector, "appeared_menus": appeared}
        except Exception:
            return {
                "ok": False, "hovered": True, "error": f"click_selector '{click_selector}' 不可见",
                "appeared_menus": appeared,
                "ai_hint": (
                    f"悬停成功但目标 '{click_selector}' 不可见。"
                    f"已出现的菜单文本在 appeared_menus 字段，请重新确认目标选择器后用 click 命令直接点击。"
                )
            }

    async def hover_submenu(self, hover_selector: str, click_selector: str = None, wait_after_hover: int = 600) -> dict:
        """
        悬停元素触发 CSS :hover 下拉菜单，然后可选点击子菜单项。
        适用于导航菜单、下拉选择器等 hover 触发的 UI 组件。
        兜底机制：
          - hover 后若 click_selector 不可见，返回已出现的菜单文本清单供 AI 重新选择
          - 若 hover 本身失败，建议改用 eval_js 触发 mouseover 事件
        """
        try:
            await self._page.hover(hover_selector)
            await self._page.wait_for_timeout(wait_after_hover)
        except Exception as e:
            return {
                "ok": False, "error": str(e).split(chr(10))[0],
                "ai_hint": (
                    f"hover '{hover_selector}' 失败。备选方案："
                    f"1) eval_js 触发：document.querySelector('{hover_selector}').dispatchEvent(new MouseEvent('mouseover', {{bubbles:true}}))；"
                    "2) 检查选择器是否正确（get_interactive_elements）"
                )
            }

        # 扫描悬停后出现的菜单内容
        appeared = []
        try:
            appeared = await self._page.evaluate(_HOVER_APPEARED_MENUS_JS)
        except Exception:
            pass

        if click_selector:
            return await self._click_submenu_target(hover_selector, click_selector, appeared)

        emit({"type": "hover_submenu", "hovered": hover_selector, "ok": True})
        return {
            "ok": True, "hovered": hover_selector, "clicked": None,
            "appeared_menus": appeared,
            "ai_hint": f"悬停完成，出现了 {len(appeared)} 个菜单区块。请从 appeared_menus 中确认目标后，指定 click_selector 参数重新调用，或直接用 click 点击目标元素。" if appeared else None
        }

    async def _resolve_drag_source(self, source_selector: str) -> tuple[tuple[float, float] | None, dict | None]:
        """解析拖拽源元素中心点坐标；失败时返回错误字典。"""
        try:
            src_loc = self._page.locator(source_selector)
            if not await src_loc.count():
                return None, {"ok": False, "error": f"源元素 '{source_selector}' 不存在",
                              "ai_hint": "源选择器无效，请先用 get_interactive_elements 确认元素存在"}
            src_box = await src_loc.bounding_box()
            if not src_box:
                return None, {"ok": False, "error": f"源元素 '{source_selector}' 不可见（无 BBox）",
                              "ai_hint": "元素存在但不可见，请先 scroll_until_found 或 wait_for_stable 等待渲染"}
            return (src_box["x"] + src_box["width"] / 2, src_box["y"] + src_box["height"] / 2), None
        except Exception as e:
            return None, {"ok": False, "error": str(e).split(chr(10))[0],
                          "ai_hint": "获取源元素失败，请检查选择器是否正确"}

    async def _resolve_drag_target(
        self, target_selector: str = None, target_x: float = None, target_y: float = None
    ) -> tuple[tuple[float, float] | None, dict | None]:
        """解析拖拽目标中心点坐标；失败时返回错误字典。"""
        if target_selector:
            try:
                tgt_loc = self._page.locator(target_selector)
                tgt_box = await tgt_loc.bounding_box()
                if not tgt_box:
                    return None, {"ok": False, "error": f"目标元素 '{target_selector}' 不可见",
                                  "ai_hint": "目标元素不可见，可能需要先滚动到目标位置（scroll_until_found）"}
                return (tgt_box["x"] + tgt_box["width"] / 2, tgt_box["y"] + tgt_box["height"] / 2), None
            except Exception as e:
                return None, {"ok": False, "error": str(e).split(chr(10))[0]}
        elif target_x is not None and target_y is not None:
            return (float(target_x), float(target_y)), None
        else:
            return None, {"ok": False, "error": "必须提供 target_selector 或 target_x+target_y",
                          "ai_hint": "drag_drop 需要目标位置：target_selector（CSS选择器）或 target_x/target_y（页面坐标）"}

    async def drag_drop(self, source_selector: str, target_selector: str = None,
                         target_x: float = None, target_y: float = None, steps: int = 15) -> dict:
        """
        模拟人工拖拽操作（mouse.down + move steps + mouse.up）。
        支持：source元素 → target元素，或 source元素 → 坐标(x,y)。
        适用：看板拖拽、排序列表、文件拖拽上传区域（注意：file input 用 set_input_files 更直接）。
        兜底：元素不可见时返回 bbox 建议 + 截图 + 备选方案说明。
        """
        src_pos, err = await self._resolve_drag_source(source_selector)
        if err:
            return err
        sx, sy = src_pos

        tgt_pos, err = await self._resolve_drag_target(target_selector, target_x, target_y)
        if err:
            return err
        tx, ty = tgt_pos

        try:
            mouse = self._page.mouse
            await mouse.move(sx, sy)
            await mouse.down()
            import asyncio as _asyncio
            for step in range(1, steps + 1):
                nx = sx + (tx - sx) * step / steps
                ny = sy + (ty - sy) * step / steps
                await mouse.move(nx, ny)
                await _asyncio.sleep(0.008)
            await mouse.up()
            emit({"type": "drag_drop", "from": source_selector, "ok": True})
            return {
                "ok": True,
                "from": {"selector": source_selector, "x": round(sx), "y": round(sy)},
                "to": {"selector": target_selector, "x": round(tx), "y": round(ty)},
            }
        except Exception as e:
            return {
                "ok": False, "error": str(e).split(chr(10))[0],
                "ai_hint": (
                    "拖拽执行失败。备选方案：1) 若为文件上传，改用 set_input_files 命令；"
                    "2) 尝试 eval_js 触发 dragstart/drop 事件；3) 检查页面是否有拖拽权限限制"
                )
            }
