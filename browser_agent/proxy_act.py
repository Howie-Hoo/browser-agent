#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
BrowserProxyAct — 语义动作与高级交互动作 Mixin
由 BrowserProxy 通过继承组合使用，不独立实例化。
"""

from __future__ import annotations

import asyncio
import time
from typing import Optional

from .proxy_dom import ELEMENT_AT_JS, ELEMENT_DESC_JS
from .timeouts import (PLAYWRIGHT_DEFAULT_TIMEOUT_MS, of_proxy, playwright_error, playwright_timeout_kw)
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

_DESCRIPTION_PROBLEM = "description 不能为空：用文字描述要操作的元素（如「登录按钮」）"
# ── 页面不出帧的时候 ───────────────────────────────────────────────
# Playwright 点击前要等元素「稳定」，这一步靠页面的动画帧：帧不来就一路等到超时。后台标签页、
# 被遮住的窗口就是这样（连上的浏览器没有 Playwright 自起浏览器的那几个防后台节流参数）。
# 所以先探一下出不出帧：出帧就照常交给 Playwright（可操作性检查与它的诊断最全）；不出帧就
# 不等它——自己看得到点不到，按坐标发真实鼠标事件 / 键盘输入，到点还做不了照样报得出原因
# 页面自己报 hidden（后台标签页）时直接按不出帧，不看动画帧：隐藏的页里定时器也被节流，而主世界
# 的 requestAnimationFrame 还可能被站点脚本换成 setTimeout 之类的实现，单看它会说「出帧」
_FRAMES_RUNNING_JS = """() => document.visibilityState === 'hidden'
    ? false
    : new Promise(resolve => {
        const timer = setTimeout(() => resolve(false), 300);
        requestAnimationFrame(() => { clearTimeout(timer); resolve(true); });
    })
"""
_FRAMES_PROBE_SEC = 1.5              # 探测本身的时限：页面不应答时同样按「不出帧」处理
_RETRY_SEC = 0.05                    # 不出帧时两次可操作检查之间的间隔
_NO_FRAMES_NOTE = ("页面当前不出帧（多半在后台标签页里）：没有等 Playwright 的可操作性检查，"
                   "按元素位置与命中检查直接发了真实输入事件")

# 不出帧时的可操作检查与点击点：有尺寸、没隐藏、没禁用；滚进视口；从元素所在的文档一路往外，
# 每一层看这个点上点得到的是不是它（或它的后代 / 它所在的框架）。返回主视口坐标，或一句原因
# （措辞与 Playwright 的一致：失败提示按同一张线索表读）。
# 有意的取舍：命中检查与发鼠标事件是两次调用、不是原子的——中间页面变了会点到旧坐标；点完也
# 不复核（勾选状态、填进去的值）。不出帧的页面（后台标签页）上布局很少变，Playwright 那一层
# 「把命中核对随输入事件一起下发」这里拿不到。已知边界：iframe 带 CSS transform 时坐标换算会偏；
# scroll-behavior: smooth 的滚动容器不出帧时滚不到位
_ELEMENT_POINT_JS = """el => {
    const notReady = node => {
        const style = node.ownerDocument.defaultView.getComputedStyle(node);
        const rect = node.getBoundingClientRect();
        if (rect.width === 0 || rect.height === 0 || style.visibility === 'hidden' || style.display === 'none')
            return 'element is not visible';
        if (node.matches(':disabled') || node.closest('[aria-disabled="true"]'))
            return 'element is not enabled';
        return null;
    };
    const problem = notReady(el);
    if (problem) return {problem};
    if (el.scrollIntoViewIfNeeded) el.scrollIntoViewIfNeeded(true); else el.scrollIntoView({block: 'center'});
    const rect = el.getBoundingClientRect();
    let x = rect.left + rect.width / 2, y = rect.top + rect.height / 2, node = el, doc = el.ownerDocument;
    for (;;) {
        const hit = doc.elementFromPoint(x, y);
        if (!hit) return {problem: 'element is outside of the viewport'};
        if (hit !== node && !node.contains(hit))
            return {problem: '<' + hit.tagName.toLowerCase() + (hit.id ? ' id="' + hit.id + '"' : '') + '>'
                            + ' intercepts pointer events'};
        const frame = doc.defaultView.frameElement;
        if (!frame) return {x, y};
        const outer = frame.getBoundingClientRect();
        x += outer.left + frame.clientLeft;
        y += outer.top + frame.clientTop;
        node = frame;
        doc = frame.ownerDocument;
    }
}"""
# 不出帧时填写前的准备：可操作检查同上，还得是能填的元素；滚进视口、聚焦、全选（随后插入的
# 文字替换掉选区）
_FILL_PREP_JS = """el => {
    const style = el.ownerDocument.defaultView.getComputedStyle(el);
    const rect = el.getBoundingClientRect();
    if (rect.width === 0 || rect.height === 0 || style.visibility === 'hidden' || style.display === 'none')
        return {problem: 'element is not visible'};
    if (el.matches(':disabled') || el.closest('[aria-disabled="true"]'))
        return {problem: 'element is not enabled'};
    const tag = el.tagName.toLowerCase();
    const fillable = tag === 'textarea' || el.isContentEditable
        || (tag === 'input' && !['button', 'checkbox', 'radio', 'submit', 'reset', 'file', 'image', 'hidden',
                                 'range', 'color'].includes(el.type));
    if (!fillable || el.readOnly) return {problem: 'element is not editable'};
    if (el.scrollIntoViewIfNeeded) el.scrollIntoViewIfNeeded(true); else el.scrollIntoView({block: 'center'});
    el.focus();
    if (el.select) el.select();
    return {ready: true};
}"""
_CHECKABLE_JS = "el => el.matches('input[type=checkbox], input[type=radio]')"
_CHECKED_JS = "el => !!el.checked"

_ID_HINT = "编号是 get_interactive_elements 的清单 / get_annotated_dom 的截图上那个元素的序号，只对那一刻的页面有效：页面变化后重新获取"
# find_and_act 的 act 能对元素做的动作
_FOUND_ACTIONS = frozenset({"click", "fill", "check"})


def _element_number(element_id) -> tuple:
    """(编号, 一句原因)：编号写得不对时编号是 None。整值的浮点（2.0）当成整数。"""
    if isinstance(element_id, float) and element_id.is_integer():
        element_id = int(element_id)
    if isinstance(element_id, bool) or not isinstance(element_id, int) or element_id < 1:
        return None, "id 需为正整数（get_interactive_elements / get_annotated_dom 给出的序号，从 1 数）"
    return element_id, None


def _is_listed_element(desc: dict, listed: dict) -> bool:
    """页面上的这个元素（desc）是不是清单里的那一项：文字对得上；那一项带了类型时类型也要对得上
    （click_by_id 只拿得到调用方给的 text）。同一页面上这几样都相同的元素之间不区分——编号是
    位置，不是身份。"""
    if desc["text"] != listed.get("text"):
        return False
    if "type" not in listed:
        return True
    listed_tag, _, listed_type = str(listed["type"]).partition("[")
    return desc["tag"] == listed_tag and (desc["type"] or None) == (listed_type.rstrip("]") or None)


def _found_result(best_el: dict, best_score: float, best_source: str, low_confidence: bool,
                  action_result: dict) -> dict:
    """find_and_act 的结果：动作没做成时，原因放在顶层——调用方只读 error 也拿得到它。"""
    ok = action_result.get("ok", True)
    result = {"ok": ok, "matched_element": best_el, "match_score": best_score,
              "match_source": best_source, "low_confidence": low_confidence, "action_result": action_result}
    hints = []
    if not ok:
        result["error"] = action_result.get("error") or "动作没有做成"
        hints.append(action_result.get("ai_hint") or action_result.get("suggestion") or "")
    if low_confidence:
        hints.append(f"低置信度匹配（得分 {best_score}/100，来源 {best_source}），匹配到 "
                     f"'{best_el.get(best_source) or best_el.get('text')}'，请确认是否为目标元素。"
                     f"如有误，请查看 all_elements（调用 get_interactive_elements）后手动指定。")
    result["ai_hint"] = " ".join(hint for hint in hints if hint) or None
    return result


class BrowserProxyAct:
    """按编号操作、语义查找并执行、悬停子菜单与拖拽动作。"""

    # ── 按编号操作 ─────────────────────────────────────────

    async def click_by_id(self, element_id: int, timeout: Optional[int] = None,
                          text: Optional[str] = None) -> dict:
        """按编号点击：编号是 get_interactive_elements 的清单 / get_annotated_dom 的截图上那个元素的
        序号，取元素与那两处同一条规则（proxy_dom.INTERACTIVE_SEL）。编号是清单里的位置：清单之后
        页面变了它就指到别的元素上——text 给了清单里那一项的文字时先核对，对不上不动。
        真实鼠标点击，经 Playwright 的可操作性检查——不可见、被挡住、不可用时到点报原因；
        timeout 原样转给 Playwright。clicked 是实际点中的那个元素。"""
        if text is not None and (not isinstance(text, str) or not text.strip()):
            return {"ok": False, "error": "text 需为清单里那一项的文字（非空字符串）"}
        res = await self._act_on_listed(element_id, "click", timeout=timeout,
                                        expect={"text": text} if text is not None else None)
        if res["ok"]:
            emit({"type": "click_by_id", "id": element_id, "element": res["element"], "ok": True})
            return {"ok": True, "clicked": res["element"], **({"note": res["note"]} if "note" in res else {})}
        emit({"type": "click_by_id", "id": element_id, "ok": False, "error": res["error"]})
        return res

    async def _act_on_listed(self, element_id, act: str, value=None, timeout=None,
                             expect: Optional[dict] = None) -> dict:
        """对清单里编号为 element_id 的那个元素做 click / fill / check（Playwright 的真实输入）。
        取不到、或它已经不是 expect（列出清单时的那一项）时回失败结果，不动页面上任何元素。"""
        kw = playwright_timeout_kw(timeout)           # 写坏了的 timeout：先报一句原因，不碰页面
        handle, desc, failure = await self._listed_element(element_id, expect)
        if handle is None:
            return failure
        try:
            if not await self._frames_running():
                await self._act_without_frames(handle, act, value, timeout)
                return {"ok": True, "element": desc, "note": _NO_FRAMES_NOTE}
            if act == "click":
                await handle.click(**kw)
            elif act == "fill":
                await handle.fill(str(value), **kw)
            else:
                await handle.check(**kw)
            return {"ok": True, "element": desc}
        except Exception as e:                         # 被挡住 / 不可见 / 已从页面上移除……：带线索的原因
            return {"ok": False, "error": playwright_error(e)}
        finally:
            await handle.dispose()

    async def _frames_running(self) -> bool:
        """页面现在出不出帧。探测本身卡住或出错都按「不出帧」处理——两条路都走得通，慢的那条等不起。"""
        try:
            return bool(await asyncio.wait_for(self._page.evaluate(_FRAMES_RUNNING_JS),
                                               timeout=_FRAMES_PROBE_SEC))
        except Exception:
            return False

    async def _act_without_frames(self, handle, act: str, value, timeout) -> None:
        """页面不出帧：轮询可操作检查，过得去就发真实输入；到点还过不去，报一句带线索的原因。"""
        wait_ms = timeout if timeout is not None else (of_proxy(self) or PLAYWRIGHT_DEFAULT_TIMEOUT_MS)
        deadline = time.monotonic() + wait_ms / 1000
        if act == "click":
            await self._click_without_frames(handle, deadline, wait_ms)
        elif act == "fill":
            await self._poll_without_frames(handle, _FILL_PREP_JS, deadline, wait_ms, "Element fill")
            await self._main_page.keyboard.insert_text(str(value))
        elif not await handle.evaluate(_CHECKABLE_JS):
            raise RuntimeError("Element check: Error: Not a checkbox or radio button")
        elif not await handle.evaluate(_CHECKED_JS):
            await self._click_without_frames(handle, deadline, wait_ms)

    async def _click_without_frames(self, handle, deadline: float, wait_ms: float) -> None:
        """点得到（没被挡、看得见、可用）就按主视口坐标发真实鼠标事件。"""
        point = await self._poll_without_frames(handle, _ELEMENT_POINT_JS, deadline, wait_ms, "Element click")
        await self._main_page.mouse.click(point["x"], point["y"])

    async def _poll_without_frames(self, handle, script: str, deadline: float, wait_ms: float, api: str) -> dict:
        """在元素上反复跑一段检查脚本，直到它放行（返回值里没有 problem）；到点仍不放行，按脚本给的
        原因报一句超时——措辞与 Playwright 的一致，失败提示按同一张线索表读。"""
        while True:
            answer = await handle.evaluate(script)
            if "problem" not in answer:
                return answer
            if time.monotonic() >= deadline:
                raise RuntimeError(f"{api}: Timeout {int(wait_ms)}ms exceeded. — {answer['problem']}")
            await asyncio.sleep(_RETRY_SEC)

    async def _listed_element(self, element_id, expect: Optional[dict] = None) -> tuple:
        """清单里编号为 element_id 的元素此刻在页面上的句柄与描述：(句柄, 描述, None)；取不到时
        前两项是 None、第三项是给调用方的失败结果。"""
        number, problem = _element_number(element_id)
        if number is None:
            return None, None, {"ok": False, "error": problem, "ai_hint": _ID_HINT}
        handle = await self._page.evaluate_handle(ELEMENT_AT_JS, number)
        desc = await handle.evaluate(ELEMENT_DESC_JS)       # None：这个编号上没有元素
        if desc is None:
            await handle.dispose()
            return None, None, {"ok": False, "error": f"编号 [{number}] 不存在：页面上没有这个序号的可交互元素",
                                "ai_hint": _ID_HINT}
        if expect is not None and not _is_listed_element(desc, expect):
            await handle.dispose()
            return None, None, {
                "ok": False,
                "error": f"编号 [{number}] 现在是另一个元素（「{desc['text'] or desc['tag']}」）："
                         f"页面在列出清单之后变了",
                "ai_hint": "页面变了：重新取一份清单（get_interactive_elements / get_annotated_dom），按新的"
                           "编号来，或用 find_and_act 按描述定位"}
        return handle, desc, None

    # ── 语义查找与执行 ─────────────────────────────────────

    # 匹配源优先级权重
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

    async def find_and_act(self, description: str, act: str = "click", value=None,
                           timeout: Optional[int] = None) -> dict:
        """语义搜索元素并立即执行动作（一步到位，减少 AI 往返次数）。
        description: 自然语言描述，如 "登录按钮"、"手机号输入框"
        act: click | fill | check | get_text
        匹配源：text / label / ariaLabel / placeholder / title（多源评分取最高）

        动作落在匹配到的那个元素上——真实输入事件，经 Playwright 的可操作性检查（timeout 转给
        它）；页面不出帧时（后台标签页）不等它，按元素位置与命中检查直接发，结果里带 note。
        不看它有没有 selector。兜底机制：
          - 未匹配到 → 返回全部元素清单 + 建议改用 get_interactive_elements 手动定位
          - 低置信度匹配（相似度 < 30%）→ 标注警告，AI 自行决定是否继续
          - 动作没做成 → ok=false，error 是原因（被谁挡住、不可见……），action_result 是细节
        """
        if not isinstance(description, str) or not description.strip():
            return {"ok": False, "error": _DESCRIPTION_PROBLEM}     # 空描述会「匹配」到第一个有文字的元素
        # 不读缓存：编号是清单里的位置，清单必须是此刻的——上一步刚改过页面时，两秒内的缓存
        # 已经不对了
        items = (await self.get_interactive_elements(limit=60, _use_cache=False)).get("elements", [])
        candidates = self._rank_candidates(items, description.strip().lower())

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

        action_result = await self._exec_found_action(best_el, act, value, timeout)
        ok = action_result.get("ok", True)

        emit({"type": "find_and_act", "description": description, "matched": best_el.get("text"), "score": best_score, "source": best_source, "ok": ok})
        return _found_result(best_el, best_score, best_source, low_confidence, action_result)

    async def _exec_found_action(self, best_el: dict, action: str, value=None,
                                 timeout: Optional[int] = None) -> dict:
        """对匹配到的元素执行指定动作，返回动作的结果（失败也是结果字典，不抛）。"""
        if action == "get_text":
            return {"ok": True, "text": best_el.get("text")}
        if action not in _FOUND_ACTIONS:
            return {"ok": False, "error": f"不支持的 act: {action}，可用: click/fill/check/get_text"}
        if action == "fill" and value is None:
            return {"ok": False, "error": "fill 需要参数 value（要填进去的内容）"}
        return await self._act_on_listed(best_el["id"], action, value, timeout, expect=best_el)

    # ── 高级交互 ──────────────────────────────────────────────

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
