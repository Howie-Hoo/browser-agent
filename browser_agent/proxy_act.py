#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
BrowserProxyAct — 语义动作与高级交互动作 Mixin
由 BrowserProxy 通过继承组合使用，不独立实例化。
"""

from __future__ import annotations

import asyncio
import re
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
# Playwright 点击前要等元素「稳定」，这一步靠页面的动画帧：帧不来就一路等到超时。页面不出帧是
# 少见的事（机器过载时见过；站点脚本把主世界的 requestAnimationFrame 换成不触发的实现也算）——
# attach 模式下服务连着的浏览器里，后台标签页照常出帧。所以先探一下出不出帧：出帧就照常交给
# Playwright（可操作性检查与它的诊断最全）；不出帧就不等它——自己看得到点不到，按坐标发真实鼠标
# 事件 / 键盘输入，到点还做不了照样报得出原因。页面自己报 hidden 时直接按不出帧，不看动画帧：
# 隐藏的页里定时器也被节流，而主世界的 requestAnimationFrame 还可能被站点脚本换成别的实现，单看
# 它会说「出帧」
_FRAMES_RUNNING_JS = """() => document.visibilityState === 'hidden'
    ? false
    : new Promise(resolve => {
        const timer = setTimeout(() => resolve(false), 300);
        requestAnimationFrame(() => { clearTimeout(timer); resolve(true); });
    })
"""
_FRAMES_PROBE_SEC = 1.5              # 探测本身的时限：页面不应答时同样按「不出帧」处理
_RETRY_SEC = 0.05                    # 不出帧时两次可操作检查之间的间隔
_NO_FRAMES_NOTE = ("页面当前不出帧：没有等 Playwright 的可操作性检查，按元素位置与命中检查直接发了"
                   "真实输入事件")

# 不出帧时的可操作检查与点击点：有尺寸、没隐藏、没禁用；滚进视口；从元素所在的文档一路往外，
# 每一层看这个点上点得到的是不是它（或它的后代 / 它所在的框架）。返回主视口坐标，或一句原因
# （措辞与 Playwright 的一致：失败提示按同一张线索表读）。
# 有意的取舍：命中检查与发鼠标事件是两次调用、不是原子的——中间页面变了会点到旧坐标；点完也
# 不复核（勾选状态、填进去的值）。Playwright 那一层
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
# find_and_act 在多大的范围里找、认不准时怎么办
_FIND_LIMIT = 5000              # 在整页的可交互元素里找（get_interactive_elements 缺省只列前 50 个）；
                                # 实测 1500 个元素的页面列一次清单不到 100 毫秒
_SHOW_LIMIT = 60                # 对不上时回给调用方的清单最多列这么多项
_MIN_SCORE = 30                 # 最高的分不到它（只是单个词碰巧对上）就不动手
_CANDIDATE_LIMIT = 5            # 认不准时列出的候选上限
_WORD_CHAR = r"[A-Za-z0-9_]"    # 带拉丁字母或数字的文字按整词对（no 不算对上 Note）
_MIN_OVERLAP = 0.5              # 其余文字（中文没有词边界）看最长的一段公共子串：不短于两边较短一方的一半
_OVERLAP_TEXT_LIMIT = 40        # 超过这么长的文字不这样比（是一句话，不是元素的名字）
# 元素文字恰好是「这些词 + 描述」时不算对上：「退出登录」对「登录」、「取消收藏」对「收藏」——对上的是
# 反面，在 attach 模式下点掉的是用户真实的登录态 / 关注。只认这一种形状，表外的（「加载更多」对
# 「更多」、「查看详情」对「详情」）照常；表外的反义词也照常，所以表只收最常见的那些
_NEGATIONS = ("退出", "注销", "登出", "取消", "移除", "删除", "禁用", "停用", "关闭", "隐藏", "收起",
              "cancel ", "remove ", "delete ", "disable ", "hide ", "close ", "unfollow ", "unsubscribe ", "un")


def _element_number(element_id) -> tuple:
    """(编号, 一句原因)：编号写得不对时编号是 None。整值的浮点（2.0）当成整数。"""
    if isinstance(element_id, float) and element_id.is_integer():
        element_id = int(element_id)
    if isinstance(element_id, bool) or not isinstance(element_id, int) or element_id < 1:
        return None, "id 需为正整数（get_interactive_elements / get_annotated_dom 给出的序号，从 1 数）"
    return element_id, None


# 元素的名字：自己的文字、占位文字、aria-label、title、关联的 label（清单里的匹配源；占位文字这类
# 输入框自己没有文字的元素，名字只在别处）
_ELEMENT_NAMES = ("text", "placeholder", "ariaLabel", "title", "label")


def _is_listed_element(desc: dict, listed: dict) -> bool:
    """页面上的这个元素（desc）是不是清单里的那一项：清单那一项的文字是它的名字之一——输入框自己的
    文字是空的，对上它的可能是占位文字，所以名字的每一处都算；那一项带了类型时类型也要对得上
    （click_by_id 只拿得到调用方给的 text）。同一页面上名字与类型都相同的元素之间不区分——编号是
    位置，不是身份。"""
    given = listed.get("text")
    if not isinstance(given, str) or given not in tuple(desc.get(name) for name in _ELEMENT_NAMES):
        return False
    if "type" not in listed:
        return True
    listed_tag, _, listed_type = str(listed["type"]).partition("[")
    return desc["tag"] == listed_tag and (desc["type"] or None) == (listed_type.rstrip("]") or None)


def _found_result(best_el: dict, best_score: float, best_source: str, action_result: dict) -> dict:
    """find_and_act 的结果：动作没做成时，原因放在顶层——调用方只读 error 也拿得到它。"""
    ok = action_result.get("ok", True)
    result = {"ok": ok, "matched_element": best_el, "match_score": best_score,
              "match_source": best_source, "action_result": action_result}
    hint = ""
    if not ok:
        result["error"] = action_result.get("error") or "动作没有做成"
        hint = action_result.get("ai_hint") or action_result.get("suggestion") or ""
    result["ai_hint"] = hint or None
    return result


def _norm(text) -> str:
    """匹配前统一写法：小写，首尾与中间的多余空白压成一个空格。"""
    return " ".join(str(text or "").lower().split())


def _longest_common_run(a: str, b: str) -> str:
    """两段文字最长的一段公共子串（一样长的取 a 里先出现的那段）；没有公共部分是空串。"""
    row = [0] * (len(b) + 1)
    best_end, best_len = 0, 0
    for i, left in enumerate(a, 1):
        diagonal = 0
        for j, right in enumerate(b, 1):
            above = row[j]
            row[j] = diagonal + 1 if left == right else 0
            if row[j] > best_len:
                best_end, best_len = i, row[j]
            diagonal = above
    return a[best_end - best_len:best_end]


def _overlap(source_text: str, description: str) -> float:
    """元素这一段文字（已统一写法）与描述共有的程度，0 = 没有公共部分。带拉丁字母或数字的文字按整词比：
    整段文字作为完整的词出现在描述里才算（否则 no 会算对上 Note）。其余文字（中文没有词边界）看最长
    的一段公共子串占两边较短一方的比例：「登录」对「登录按钮」是 1，「请输入手机号」对「手机号输入框」是 0.5。
    只对上一部分时还要求描述开头的两个字在公共段里：中文的控件名动词 / 主体在前（「手机号输入框」），
    共有的偏偏不是开头那两个字（「删除好友」对「添加好友」），多半是动作相反的两个按钮。"""
    if re.search(_WORD_CHAR, source_text):
        whole = rf"(?<!{_WORD_CHAR}){re.escape(source_text)}(?!{_WORD_CHAR})"
        return 1.0 if re.search(whole, description) else 0
    if (len(source_text) > _OVERLAP_TEXT_LIMIT or len(description) > _OVERLAP_TEXT_LIMIT * 4
            or not set(source_text) & set(description)):
        return 0
    common = _longest_common_run(source_text, description)
    if len(common) < len(source_text) and description[:2] not in common:
        return 0            # 只对上一部分时，描述开头的两个字得在公共段里：「删除好友」与「添加好友」共有的只是宾语
    return len(common) / min(len(source_text), len(description))


def _candidate(score: float, el: dict, source: str) -> dict:
    """认不准时回给调用方的一个候选：text 是对得上的那段文字（元素自己的文字，或占位 / 标签这类
    名字）——原样给 click_by_id 的 text 就核对得过；带 selector 的还能直接 click。"""
    return {"id": el["id"], "text": el.get(source) or el.get("text"), "type": el.get("type"),
            "selector": el.get("selector"), "score": score, "source": source}


def _undecided(group: list, low: bool) -> dict:
    """认不准就不动手的结果：说清为什么，列出候选（最多 _CANDIDATE_LIMIT 个），告诉调用方怎么指认。
    error 那句以「只按…」「同分…」开头，描述由调用方放在句首。"""
    shown = [_candidate(*c) for c in group[:_CANDIDATE_LIMIT]]
    if low:
        error = f"只按单个词对上了「{shown[0]['text']}」（得分 {shown[0]['score']:g}），不执行"
        hint = ("把描述写成元素上能看到的文字（如「登录」「登录按钮」），不要写成一句话；"
                "或先 get_interactive_elements 看清单")
    else:
        names = "、".join(f"#{c['id']} {c['text']}" for c in shown) + ("…" if len(group) > len(shown) else "")
        error = f"同分匹配到 {len(group)} 个元素，不猜是哪一个：{names}"
        hint = ("换一个能把它们区分开的描述（带上各自的文字），或从 candidates 里挑一个："
                "click_by_id 带 id 与 text（text 原样用候选的 text），或 click 带 selector")
    return {"ok": False, "error": error, "candidates": shown, "ai_hint": hint}


def _pick_one(ranked: list) -> tuple:
    """从按得分从高到低排好的候选里定下要动的那个：(候选, None)；认不准时是 (None, 不动手的结果)
    ——同分的有好几个，说不清是哪一个；或最高的分也不够，只是单个词碰巧对上。"""
    best_score = ranked[0][0]
    if best_score >= _MIN_SCORE and all(c[0] < best_score for c in ranked[1:]):
        return ranked[0], None
    low = best_score < _MIN_SCORE
    group = ranked if low else [c for c in ranked if c[0] == best_score]
    return None, _undecided(group, low)


def _not_found(description: str, items: list) -> dict:
    """整页的可交互元素都对不上：把清单的前几项回给调用方，让它从里面指认。"""
    return {
        "ok": False,
        "error": f"未找到匹配 '{description}' 的元素",
        "all_elements": items[:_SHOW_LIMIT],
        "ai_hint": (f"描述 '{description}' 与页面上 {len(items)} 个可交互元素都对不上。all_elements "
                    f"列出前 {min(len(items), _SHOW_LIMIT)} 个：从里面用 click_by_id（带 text）或 "
                    f"click / fill（带 selector）指认；元素更多时用 get_interactive_elements 带 limit 取"),
    }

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

    # 匹配源与权重：元素自己的文字最可信，其次是关联的 label、aria-label、占位文字、title
    _MATCH_SOURCES = [
        ("text", 1.0),
        ("label", 0.9),
        ("ariaLabel", 0.85),
        ("placeholder", 0.8),
        ("title", 0.75),
    ]

    @staticmethod
    def _score_match(description: str, source_text, weight: float) -> float:
        """一个匹配源对得上多少分（0 = 对不上），乘以该源的权重，取到小数点后 6 位（同分比较不被浮点
        误差搅了）。description 已统一写法。从高到低：与描述完全相同；描述是这段文字的一部分（占得
        越多越高，在文字开头的再加一点）；两者有一段不小的公共文字（共有得越多、这段文字越长越
        具体越高，封顶 99——比不过一个完全相同的）；只有描述里的某个词出现在这段文字里。"""
        text = _norm(source_text)
        if not text:
            return 0
        if text == description:
            base = 100
        elif any(text == word + description for word in _NEGATIONS):
            return 0                                    # 「退出登录」不是「登录」：见 _NEGATIONS
        elif description in text:
            # 描述在文字开头的更可信（「登录/注册」），前面还挂着别的字的差一截（「微信登录」）
            base = min(99, 50 + int(len(description) / len(text) * 50) + (10 if text.startswith(description) else 0))
        else:
            overlap = _overlap(text, description)
            if overlap >= _MIN_OVERLAP and overlap * min(len(text), len(description)) >= 2:
                base = 40 + 40 * overlap + min(len(text), 19)
            else:
                base = 20 if any(word in text for word in description.split() if len(word) > 1) else 0
        return round(base * weight, 6)

    def _rank_candidates(self, items: list, description: str) -> list:
        """页面上对得上的可交互元素，按得分从高到低（同分保持清单顺序）：[(得分, 元素, 来源)]。"""
        candidates = []
        for el in items:
            score, source = max(((self._score_match(description, el.get(name), weight), name)
                                 for name, weight in self._MATCH_SOURCES), key=lambda pair: pair[0])
            if score > 0:
                candidates.append((score, el, source))
        return sorted(candidates, key=lambda c: -c[0])

    async def find_and_act(self, description: str, act: str = "click", value=None,
                           timeout: Optional[int] = None) -> dict:
        """语义搜索元素并立即执行动作（一步到位，减少 AI 往返次数）。
        description: 元素的文字，如 "登录"、"登录按钮"、"手机号输入框"——元素上能看到的文字出现在
        描述里就对得上
        act: click | fill | check | get_text
        匹配源：text / label / ariaLabel / placeholder / title（多源评分取最高），在整页的可交互元素里找

        动作落在匹配到的那个元素上——真实输入事件，经 Playwright 的可操作性检查（timeout 转给
        它）；页面不出帧时不等它，按元素位置与命中检查直接发，结果里带 note。不看它有没有 selector。
        认不准就不动手：
          - 整页都对不上 → 清单的前几项 + 从里面指认的建议
          - 同分匹配到多个、或只是单个词碰巧对上 → ok=false，error 说为什么，candidates 列出候选
          - 动作没做成 → ok=false，error 是原因（被谁挡住、不可见……），action_result 是细节
        """
        if not isinstance(description, str) or not description.strip():
            return {"ok": False, "error": _DESCRIPTION_PROBLEM}     # 空描述会「匹配」到第一个有文字的元素
        description = description.strip()
        # 不读缓存：编号是清单里的位置，清单必须是此刻的——上一步刚改过页面时，两秒内的缓存
        # 已经不对了
        items = (await self.get_interactive_elements(limit=_FIND_LIMIT, _use_cache=False)).get("elements", [])
        # 评分是纯计算，放到线程里：大页面 / 病态页面上它要算一两秒，别把服务的事件循环（别的会话的
        # 命令）一起卡住
        ranked = await asyncio.to_thread(self._rank_candidates, items, _norm(description))
        emit({"type": "find_and_act", "description": description, "found": bool(ranked)})
        if not ranked:
            return _not_found(description, items)
        best, doubt = _pick_one(ranked)
        if best is None:
            emit({"type": "find_and_act", "description": description, "ok": False, "undecided": doubt["error"]})
            return {**doubt, "error": f"「{description}」{doubt['error']}"}
        best_score, best_el, best_source = best
        action_result = await self._exec_found_action(best_el, act, value, timeout)
        emit({"type": "find_and_act", "description": description, "matched": best_el.get("text"),
              "score": best_score, "source": best_source, "ok": action_result.get("ok", True)})
        return _found_result(best_el, best_score, best_source, action_result)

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
