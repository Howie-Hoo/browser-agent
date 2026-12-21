"""按编号 / 语义操作 — 编号在三处指同一个元素，动作落在匹配到的那个元素上，失败原因在顶层；
语义匹配在整页里找、元素自己的文字出现在描述里就算对上、认不准就不动手；页面不出帧时不等
Playwright 的稳定检查，按坐标发真实输入。

真实 BrowserProxy，底下是假浏览器（tests/fake_browser.py：页面带一份可交互元素清单）。列清单、
标注、按编号取元素这三段脚本在真页面上是不是同一条规则，只有真浏览器验得了：
tests/test_e2e_element_ids.py。
运行：pytest tests/test_element_ids.py -q
"""
import asyncio
import os
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import proxy_act, proxy_dom  # noqa: E402
from browser_agent.proxy import BrowserProxy  # noqa: E402
from browser_agent.utils import no_page_result  # noqa: E402
from browser_agent import timeouts  # noqa: E402
from browser_agent.proxy_dom import (ANNOTATED_DOM_JS, ELEMENT_AT_JS, INTERACTIVE_ELEMENTS_JS,  # noqa: E402
                                     INTERACTIVE_SEL)
from browser_harness import (  # noqa: E402
    run_batch as _run,
    wired as _wired,
)
from fake_browser import Context  # noqa: E402

EDIT = {"tag": "button", "text": "编辑", "id": "edit"}
DELETE = {"tag": "button", "text": "删除", "id": "del"}
PHONE = {"tag": "input", "type": "text", "placeholder": "手机号"}
AGREE = {"tag": "input", "type": "checkbox", "id": "agree", "label": "同意"}

# 真实 Playwright 报错的原文（ElementHandle.click 被遮罩挡住；Call log 只留与断言有关的部分）
_COVERED_CLICK = (
    "ElementHandle.click: Timeout 800ms exceeded.\n"
    "Call log:\n"
    "    - attempting click action\n"
    "      - waiting for element to be visible, enabled and stable\n"
    "        - element is visible, enabled and stable\n"
    "        - <div id=\"mask\"></div> intercepts pointer events\n"
    "      - retrying click action\n"
)
COVERED_ERROR = 'ElementHandle.click: Timeout 800ms exceeded. — <div id="mask"></div> intercepts pointer events'
COVERED_CAUSE = "目标元素被另一个元素挡住（error 里是挡住它的元素）"


def _proxy(*elements):
    proxy = BrowserProxy(base_url="http://base.example", stealth_enabled=False)
    page = Context("default").add_page()
    page.set_elements(*elements)
    proxy._pages["default"] = page
    return proxy, page


def _dispatch(proxy, command: dict) -> dict:
    return asyncio.run(proxy._dispatch(command))


def _touched(page) -> list:
    """页面上被动过的元素与动作：[(id 或 None, 动作名, 位置参数, 关键字参数)]。"""
    return [(el.desc["id_attr"], name, args, kw) for el, name, args, kw in page.actions]


# ── 一条规则：清单、标注、按编号取元素 ───────────────────────────────

def test_the_listing_the_annotation_and_the_numbered_element_come_from_one_rule():
    """三段脚本嵌的是同一份选择器。名单在这里写死：少一类元素，按编号点到的就是别的元素。"""
    assert [part.strip() for part in INTERACTIVE_SEL.split(",")] == [
        "a[href]", "button:not([disabled])", "input:not([type=hidden]):not([disabled])",
        "select:not([disabled])", "textarea:not([disabled])", '[role="button"]:not([disabled])',
        '[role="link"]', '[role="tab"]', '[role="menuitem"]',
    ]
    for script in (INTERACTIVE_ELEMENTS_JS, ANNOTATED_DOM_JS, ELEMENT_AT_JS):
        assert INTERACTIVE_SEL in script, script[:60]
    assert "limit" in INTERACTIVE_ELEMENTS_JS and "index - 1" in ELEMENT_AT_JS


def test_the_annotation_numbers_the_elements_the_listing_numbers(monkeypatch, tmp_path):
    monkeypatch.setattr(proxy_dom, "report_dir", lambda: str(tmp_path))   # 标注截图落临时目录，不落仓库的 temp/
    proxy, _ = _proxy(EDIT, DELETE)
    listed = _dispatch(proxy, {"action": "get_interactive_elements"})["elements"]
    annotated = _dispatch(proxy, {"action": "get_annotated_dom"})["elements"]
    assert [(e["id"], e["text"]) for e in listed] == [(e["id"], e["text"]) for e in annotated] == [
        (1, "编辑"), (2, "删除")]


# ── click_by_id ───────────────────────────────────────────────────

def test_click_by_id_acts_on_the_numbered_element_and_says_which():
    proxy, page = _proxy(EDIT, DELETE)
    res = _dispatch(proxy, {"action": "click_by_id", "id": 2})
    assert res["ok"] and res["clicked"] == {"tag": "button", "text": "删除", "id_attr": "del", "classes": "",
                                            "type": None, "ariaLabel": None, "placeholder": None,
                                            "title": None, "label": None}
    assert _touched(page) == [("del", "click", (), {})]
    assert page.actions[0][0].disposed                  # 句柄用完即放


def test_the_number_to_click_is_taken_from_the_listing_of_the_same_page():
    proxy, page = _proxy(EDIT, DELETE)
    target = next(e for e in _dispatch(proxy, {"action": "get_interactive_elements"})["elements"]
                  if e["text"] == "删除")
    assert _dispatch(proxy, {"action": "click_by_id", "id": target["id"]})["ok"]
    assert _touched(page) == [("del", "click", (), {})]


@pytest.mark.parametrize("number", [0, -1, "2", True, 2.5, None, [1]])
def test_a_number_that_is_not_a_positive_integer_is_refused_without_touching_the_page(number):
    proxy, page = _proxy(EDIT, DELETE)
    res = _dispatch(proxy, {"action": "click_by_id", "id": number})
    assert res["ok"] is False and res["error"].startswith("id 需为正整数") and "重新获取" in res["ai_hint"]
    assert page.actions == [] and page.listings == 0


def test_a_whole_number_written_as_a_float_is_a_valid_number():
    proxy, page = _proxy(EDIT, DELETE)
    assert _dispatch(proxy, {"action": "click_by_id", "id": 2.0})["ok"]
    assert _touched(page) == [("del", "click", (), {})]


def test_a_number_beyond_the_listing_says_so():
    proxy, page = _proxy(EDIT, DELETE)
    res = _dispatch(proxy, {"action": "click_by_id", "id": 3})
    assert res["ok"] is False
    assert res["error"] == "编号 [3] 不存在：页面上没有这个序号的可交互元素"
    assert "重新获取" in res["ai_hint"] and page.actions == [] and page.handles[0].disposed


def test_click_by_id_checks_the_text_the_caller_got_from_the_listing():
    """编号是清单里的位置：调用方把清单里那一项的文字一起带来时先核对——清单之后页面变了、
    编号挪了位，对不上就不动它。"""
    proxy, page = _proxy(EDIT, DELETE)
    ok = _dispatch(proxy, {"action": "click_by_id", "id": 2, "text": "删除"})
    assert ok["ok"] and _touched(page) == [("del", "click", (), {})]
    moved = _dispatch(proxy, {"action": "click_by_id", "id": 1, "text": "删除"})
    assert moved["ok"] is False
    assert moved["error"] == "编号 [1] 现在是另一个元素（「编辑」）：页面在列出清单之后变了"
    assert moved["ai_hint"].startswith("页面变了：重新取一份清单")
    assert _touched(page) == [("del", "click", (), {})] and page.handles[-1].disposed


@pytest.mark.parametrize("text", [123, "", "   ", ["编辑"]])
def test_a_click_by_id_text_that_is_not_a_non_empty_string_is_refused(text):
    """text 写得不像清单里的文字（数字、空白、数组）：说清要什么，不把它当成「永远对不上」。"""
    proxy, page = _proxy(EDIT, DELETE)
    res = _dispatch(proxy, {"action": "click_by_id", "id": 2, "text": text})
    assert res["ok"] is False and res["error"] == "text 需为清单里那一项的文字（非空字符串）"
    assert page.actions == [] and page.handles == []


def test_click_by_id_without_a_number_says_what_it_needs():
    proxy, page = _proxy(EDIT, DELETE)
    res = _dispatch(proxy, {"action": "click_by_id"})
    assert res["ok"] is False and res["error"].startswith("id 需为正整数") and page.actions == []


@pytest.mark.parametrize("source, element, name", [
    ("placeholder", {"tag": "input", "type": "text", "placeholder": "手机号", "id": "a"}, "手机号"),
    ("ariaLabel", {"tag": "button", "id": "a", "ariaLabel": "关闭"}, "关闭"),
    ("label", {"tag": "input", "type": "checkbox", "id": "a", "label": "同意"}, "同意"),
    ("title", {"tag": "a", "id": "a", "href": "#", "title": "返回上一页"}, "返回上一页"),
])
def test_a_candidate_names_its_element_however_the_element_is_named(source, element, name):
    """输入框自己的文字是空的、图标按钮的名字在 aria-label 上：候选的 text 是对得上的那段名字，
    原样给 click_by_id 的 text 就核对得过——不是报「页面变了」。"""
    proxy, page = _proxy(element, {**element, "id": "b"})
    res = _dispatch(proxy, {"action": "find_and_act", "description": name})
    assert res["ok"] is False and res["error"] == f"「{name}」同分匹配到 2 个元素，不猜是哪一个：#1 {name}、#2 {name}"
    first = res["candidates"][0]
    assert (first["text"], first["source"], first["selector"]) == (name, source, "#a")
    assert _dispatch(proxy, {"action": "click_by_id", "id": first["id"], "text": first["text"]})["ok"]
    assert _touched(page) == [("a", "click", (), {})]
    # 清单之后页面上换了别的元素：名字对不上照样不动
    page.set_elements({"tag": "button", "text": "别的", "id": "c"}, {"tag": "button", "text": "别的", "id": "d"})
    moved = _dispatch(proxy, {"action": "click_by_id", "id": 1, "text": first["text"]})
    assert moved["ok"] is False and moved["error"].startswith("编号 [1] 现在是另一个元素（「别的」）")


def test_click_by_id_text_may_be_any_of_the_elements_names():
    """click_by_id 的 text 是清单里那一项的文字：输入框没有自己的文字时那是它的占位文字。"""
    proxy, page = _proxy({"tag": "input", "type": "text", "placeholder": "请输入手机号", "id": "phone",
                          "ariaLabel": "手机", "title": "电话", "label": "联系方式"})
    for name in ("请输入手机号", "手机", "电话", "联系方式"):
        assert _dispatch(proxy, {"action": "click_by_id", "id": 1, "text": name})["ok"], name
    assert _dispatch(proxy, {"action": "click_by_id", "id": 1, "text": "邮箱"})["ok"] is False
    assert len(_touched(page)) == 4


def test_the_listing_and_the_element_description_read_a_label_the_same_way():
    assert proxy_dom._LABEL_JS in proxy_dom.ELEMENT_DESC_JS and proxy_dom._LABEL_JS in proxy_dom.INTERACTIVE_ELEMENTS_JS


def test_find_and_act_without_a_description_key_says_what_it_needs():
    """连 description 键都没给：与给了空的同一句话，不是一句 KeyError。"""
    proxy, page = _proxy(EDIT, DELETE)
    res = _dispatch(proxy, {"action": "find_and_act"})
    assert res["ok"] is False
    assert res["error"] == "description 不能为空：用文字描述要操作的元素（如「登录按钮」）"
    assert page.listings == 0 and page.actions == []


def test_a_blocked_click_reports_who_blocks_it_and_releases_the_element():
    proxy, page = _proxy({**DELETE, "error": RuntimeError(_COVERED_CLICK)})
    res = _dispatch(proxy, {"action": "click_by_id", "id": 1, "timeout": 800})
    assert res["success"] is False and res["error"] == COVERED_ERROR
    assert _touched(page) == [("del", "click", (), {"timeout": 800})] and page.actions[0][0].disposed


# ── find_and_act ──────────────────────────────────────────────────

def test_find_and_act_fills_the_matched_element_even_without_a_selector():
    """没有 id / name / aria-label 的输入框也有 selector 可用不了：动作直接落在匹配到的那个元素上。"""
    proxy, page = _proxy(PHONE)
    res = _dispatch(proxy, {"action": "find_and_act", "description": "手机号", "act": "fill", "value": "13800138000"})
    assert res["ok"] and res["match_source"] == "placeholder" and "error" not in res
    assert _touched(page) == [(None, "fill", ("13800138000",), {})]
    assert res["action_result"]["element"]["tag"] == "input" and res["ai_hint"] is None


def test_find_and_act_clicks_and_checks_the_matched_element():
    proxy, page = _proxy(DELETE, AGREE)
    clicked = _dispatch(proxy, {"action": "find_and_act", "description": "删除", "timeout": 2500})
    checked = _dispatch(proxy, {"action": "find_and_act", "description": "同意", "act": "check"})
    assert clicked["ok"] and checked["ok"] and checked["match_source"] == "label"
    assert _touched(page) == [("del", "click", (), {"timeout": 2500}), ("agree", "check", (), {})]


def test_a_failed_action_puts_its_cause_at_the_top_level():
    """动作没做成：ok=false 之外，error 就是原因——调用方只读 error 也拿得到它，不用去
    action_result 里翻。"""
    proxy, page = _proxy({**DELETE, "error": RuntimeError(_COVERED_CLICK)})
    res = _dispatch(proxy, {"action": "find_and_act", "description": "删除", "timeout": 800})
    assert res["ok"] is False and res["error"] == COVERED_ERROR
    assert res["matched_element"]["text"] == "删除" and res["action_result"]["error"] == COVERED_ERROR
    assert page.actions[0][0].disposed


def test_find_and_act_does_not_touch_another_element_than_the_one_it_matched():
    """列出清单之后页面变了、这个编号上换成了别的元素：不动它，说清楚，句柄照放。"""
    proxy, page = _proxy(EDIT, DELETE)
    page.listing_override = [{"id": 2, "type": "button", "text": "删除", "selector": "#del"}]
    page.set_elements(EDIT, {"tag": "button", "text": "发布", "id": "publish"})
    res = _dispatch(proxy, {"action": "find_and_act", "description": "删除"})
    assert res["ok"] is False
    assert res["error"] == "编号 [2] 现在是另一个元素（「发布」）：页面在列出清单之后变了"
    assert res["ai_hint"].startswith("页面变了：重新取一份清单") and page.actions == []
    assert len(page.handles) == 1 and page.handles[0].disposed


def test_an_element_of_another_type_at_the_same_spot_is_left_alone_too():
    """标签、文字都对、类型变了（文本框换成了密码框）：也不是清单里的那一项。"""
    proxy, page = _proxy({"tag": "input", "type": "password", "text": ""})
    page.listing_override = [{"id": 1, "type": "input[text]", "text": "", "placeholder": "手机号"}]
    res = _dispatch(proxy, {"action": "find_and_act", "description": "手机号", "act": "fill", "value": "x"})
    assert res["ok"] is False and res["error"].startswith("编号 [1] 现在是另一个元素")
    assert page.actions == [] and page.handles[0].disposed


@pytest.mark.parametrize("description", [None, "", "   ", 123, ["删除"]])
def test_find_and_act_with_nothing_to_look_for_touches_nothing(description):
    """描述为空（或不是文字）：空串「匹配」得到任何有文字的元素——不拦下来就会真点第一个。"""
    proxy, page = _proxy(EDIT, DELETE)
    res = _dispatch(proxy, {"action": "find_and_act", "description": description})
    assert res["ok"] is False
    assert res["error"] == "description 不能为空：用文字描述要操作的元素（如「登录按钮」）"
    assert page.listings == 0 and page.actions == []


def test_find_and_act_lists_the_page_afresh_instead_of_reading_the_cache():
    """编号是清单里的位置：清单必须是此刻的。两秒内的缓存在页面变了之后已经不对了。"""
    proxy, page = _proxy(EDIT)
    first = _dispatch(proxy, {"action": "get_interactive_elements"})
    again = _dispatch(proxy, {"action": "get_interactive_elements"})
    assert "cached" not in first and again["cached"] is True and page.listings == 1
    page.set_elements(EDIT, DELETE)                     # 页面变了，地址没变
    res = _dispatch(proxy, {"action": "find_and_act", "description": "删除"})
    assert res["ok"] and page.listings == 2 and _touched(page) == [("del", "click", (), {})]


def test_find_and_act_says_no_to_what_it_cannot_do():
    proxy, page = _proxy(DELETE, PHONE)
    unsupported = _dispatch(proxy, {"action": "find_and_act", "description": "删除", "act": "hover"})
    assert unsupported["ok"] is False and unsupported["error"] == "不支持的 act: hover，可用: click/fill/check/get_text"
    no_value = _dispatch(proxy, {"action": "find_and_act", "description": "手机号", "act": "fill"})
    assert no_value["ok"] is False and no_value["error"] == "fill 需要参数 value（要填进去的内容）"
    text = _dispatch(proxy, {"action": "find_and_act", "description": "删除", "act": "get_text"})
    assert text["ok"] and text["action_result"] == {"ok": True, "text": "删除"}
    assert page.actions == []                           # 三次都没有动页面上任何元素


def test_no_match_lists_the_page_for_the_caller():
    proxy, _ = _proxy(EDIT, DELETE)
    res = _dispatch(proxy, {"action": "find_and_act", "description": "结算"})
    assert res["ok"] is False and res["error"] == "未找到匹配 '结算' 的元素"
    assert [e["text"] for e in res["all_elements"]] == ["编辑", "删除"] and "all_elements" in res["ai_hint"]


def test_a_match_on_a_single_word_is_not_acted_on():
    """描述里只有「删除」这个词出现在一个长按钮上：只是碰巧，不是找到了——不动手，把对上一点点的
    那个列出来，让调用方决定。"""
    proxy, page = _proxy({"tag": "button", "text": "确认删除所选订单吗", "id": "confirm"})
    res = _dispatch(proxy, {"action": "find_and_act", "description": "删除 全部"})
    assert res["ok"] is False
    assert res["error"] == "「删除 全部」只按单个词对上了「确认删除所选订单吗」（得分 20），不执行"
    assert res["candidates"] == [{"id": 1, "text": "确认删除所选订单吗", "type": "button", "selector": "#confirm",
                                  "score": 20.0, "source": "text"}]
    assert "元素上能看到的文字" in res["ai_hint"] and page.actions == []


@pytest.mark.parametrize("description, element, source", [
    ("登录按钮", {"tag": "button", "text": "登录", "id": "login"}, "text"),
    ("点击登录", {"tag": "button", "text": "登录", "id": "login"}, "text"),
    ("注册链接", {"tag": "a", "text": "注册", "id": "reg", "href": "#"}, "text"),
    ("手机号输入框", {"tag": "input", "type": "text", "placeholder": "请输入手机号", "id": "phone"}, "placeholder"),
    ("Sign in button", {"tag": "button", "text": "Sign in", "id": "signin"}, "text"),
    ("  sign   IN   button ", {"tag": "button", "text": "Sign in", "id": "signin"}, "text"),
    ("please GO to the next page", {"tag": "button", "text": "Go", "id": "go"}, "text"),
])
def test_the_elements_own_text_inside_the_description_matches(description, element, source):
    """中文没有空格，「登录按钮」切不出「登录」；英文的多词描述同理，按词切完也不剩什么。元素自己的
    文字整个出现在描述里就算对上，按对得上的那个源记。"""
    proxy, page = _proxy(element)
    res = _dispatch(proxy, {"action": "find_and_act", "description": description})
    assert res["ok"] and res["match_source"] == source and res["matched_element"]["id"] == 1
    assert "low_confidence" not in res and res["ai_hint"] is None
    assert _touched(page) == [(element["id"], "click", (), {})]


def test_a_label_that_shares_its_core_with_the_description_matches():
    """占位文字「请输入手机号码」与描述「手机号输入框」谁也不包含谁，共有的「手机号」占了一半：算对上。"""
    proxy, page = _proxy({"tag": "input", "type": "text", "placeholder": "请输入手机号码", "id": "phone"})
    res = _dispatch(proxy, {"action": "find_and_act", "description": "手机号输入框", "act": "fill", "value": "138"})
    assert res["ok"] and res["match_source"] == "placeholder" and _touched(page) == [("phone", "fill", ("138",), {})]


def test_a_label_that_shares_only_its_core_loses_to_one_that_is_fully_in_the_description():
    proxy, page = _proxy({"tag": "button", "text": "登录", "id": "login"},
                         {"tag": "a", "text": "第三方登录", "id": "third", "href": "#"})
    res = _dispatch(proxy, {"action": "find_and_act", "description": "登录按钮"})
    assert res["ok"] and res["matched_element"]["id"] == 1 and _touched(page) == [("login", "click", (), {})]


@pytest.mark.parametrize("text, description", [
    ("添加好友", "删除好友"), ("提交订单", "取消订单"), ("加入购物车", "移除购物车"),
    ("删除好友", "添加好友"), ("启用通知", "关闭通知"),
])
def test_a_button_that_shares_only_the_object_of_the_description_is_not_a_match(text, description):
    """只对上一部分、而描述开头的两个字（动作）不在公共段里：「删除好友」对上「添加好友」就点反了。
    这样算没找到。"""
    proxy, page = _proxy({"tag": "button", "text": text, "id": "x"})
    res = _dispatch(proxy, {"action": "find_and_act", "description": description})
    assert res["ok"] is False and res["error"] == f"未找到匹配 '{description}' 的元素" and page.actions == []


@pytest.mark.parametrize("text, description", [("请选择收货城市", "收货城市下拉框"), ("查看订单", "订单列表"),
                                               ("更多精彩内容", "精彩内容专区")])
def test_a_label_that_shares_its_head_with_the_description_matches(text, description):
    """描述开头的两个字在公共段里：对的是同一个东西。"""
    proxy, page = _proxy({"tag": "button", "text": text, "id": "x"})
    assert _dispatch(proxy, {"action": "find_and_act", "description": description})["ok"]
    assert _touched(page) == [("x", "click", (), {})]


@pytest.mark.parametrize("text, description", [
    ("退出登录", "登录"), ("取消关注", "关注"), ("移除收藏", "收藏"), ("取消订阅", "订阅"), ("禁用通知", "通知"),
    ("删除订单", "订单"), ("关闭广告", "广告"), ("注销账号", "账号"),
    ("Cancel order", "order"), ("Remove friend", "friend"), ("Unsubscribe", "subscribe"), ("Hide reply", "reply"),
])
def test_a_label_that_is_a_negation_plus_the_description_is_not_a_match(text, description):
    """「退出登录」不是「登录」、「取消收藏」不是「收藏」：文字恰好是反义动词加描述时，对上的是反面——
    attach 模式下点掉的是用户真实的登录态 / 关注。描述照原文写才是要它。"""
    proxy, page = _proxy({"tag": "button", "text": text, "id": "x"})
    assert _dispatch(proxy, {"action": "find_and_act", "description": description})["ok"] is False
    assert page.actions == []
    assert _dispatch(proxy, {"action": "find_and_act", "description": text})["ok"]       # 照原文写就要得到
    assert _touched(page) == [("x", "click", (), {})]


@pytest.mark.parametrize("text, description", [("加载更多", "更多"), ("查看详情", "详情"), ("展开全部", "全部"),
                                               ("返回首页", "首页"), ("Load more", "more")])
def test_a_verb_plus_the_description_still_matches_when_the_verb_is_not_a_negation(text, description):
    proxy, page = _proxy({"tag": "button", "text": text, "id": "x"})
    assert _dispatch(proxy, {"action": "find_and_act", "description": description})["ok"]
    assert _touched(page) == [("x", "click", (), {})]


def test_a_label_that_starts_with_the_description_outranks_one_that_ends_with_it():
    """描述「登录」：「登录/注册」与「微信登录」里都有它——在文字开头的更可信。「退出登录」根本不算。"""
    proxy, page = _proxy({"tag": "a", "text": "微信登录", "id": "wx", "href": "#"},
                         {"tag": "a", "text": "登录/注册", "id": "in", "href": "#"},
                         {"tag": "button", "text": "退出登录", "id": "out"})
    res = _dispatch(proxy, {"action": "find_and_act", "description": "登录"})
    assert res["ok"] and res["match_score"] == 80 and _touched(page) == [("in", "click", (), {})]
    proxy, page = _proxy({"tag": "button", "text": "登录", "id": "exact"}, {"tag": "a", "text": "登录 >", "id": "arrow", "href": "#"})
    assert _dispatch(proxy, {"action": "find_and_act", "description": "登录"})["matched_element"]["id"] == 1   # 完全相同的仍然最高


def test_a_candidate_shows_the_text_that_matched_not_the_controls_own_value():
    """复选框自己的文字回落成 value（「on」）：候选给对得上的 label，读得出谁是谁。"""
    proxy, _ = _proxy({"tag": "input", "type": "checkbox", "text": "on", "label": "同意协议", "id": "a"},
                      {"tag": "input", "type": "checkbox", "text": "on", "label": "同意协议", "id": "b"})
    res = _dispatch(proxy, {"action": "find_and_act", "description": "同意协议"})
    assert res["ok"] is False
    assert [c["text"] for c in res["candidates"]] == ["同意协议", "同意协议"] and "on" not in res["error"]


def test_an_exact_match_outranks_a_longer_one_that_contains_the_description():
    proxy, page = _proxy({"tag": "button", "text": "Submit the order and pay now", "id": "exact"},
                         {"tag": "button", "text": "Submit the order and pay", "id": "longer"})
    res = _dispatch(proxy, {"action": "find_and_act", "description": "Submit the order and pay now"})
    assert res["ok"] and res["match_score"] == 100 and _touched(page) == [("exact", "click", (), {})]


def test_scores_are_compared_free_of_floating_point_noise():
    """84 × 0.9 在浮点里是 75.60000000000001：同分比较前取到小数点后 6 位。"""
    score = proxy_act.BrowserProxyAct._score_match("提交订单并付款", "提交订单", 0.9)
    assert score == 75.6


def test_the_more_specific_of_two_named_elements_wins():
    proxy, page = _proxy({"tag": "button", "text": "登录", "id": "login"}, {"tag": "button", "text": "微信登录", "id": "wx"})
    res = _dispatch(proxy, {"action": "find_and_act", "description": "用微信登录"})
    assert res["ok"] and res["matched_element"]["id"] == 2 and _touched(page) == [("wx", "click", (), {})]


@pytest.mark.parametrize("text, description", [
    ("是", "确认是否继续"), ("×", "关闭 ×"), ("No", "Note: open settings"), ("OK", "booking confirmed"),
    ("确定", "确认删除"), ("请输入手机号", "邮箱输入框"), ("请输入验证码", "手机号输入框"),
])
def test_a_single_character_or_part_of_a_longer_word_is_not_the_elements_name(text, description):
    """一个字的文字、拉丁文字里更长单词的一部分、只沾到一两个字的，都不算对上。"""
    proxy, page = _proxy({"tag": "input", "type": "text", "text": text, "id": "x", "placeholder": text})
    res = _dispatch(proxy, {"action": "find_and_act", "description": description})
    assert res["ok"] is False and res["error"] == f"未找到匹配 '{description}' 的元素"
    assert page.actions == []


def test_equal_best_matches_are_listed_not_guessed():
    """三行各有一个「删除」：说不清是哪一行的——不点第一行碰运气，把同分的都列出来。"""
    rows = [{"tag": "button", "text": text, "id": f"{name}{i}"} for i in (1, 2, 3) for name, text in
            (("edit", "编辑"), ("del", "删除"))]
    proxy, page = _proxy(*rows)
    res = _dispatch(proxy, {"action": "find_and_act", "description": "删除"})
    assert res["ok"] is False
    assert res["error"] == "「删除」同分匹配到 3 个元素，不猜是哪一个：#2 删除、#4 删除、#6 删除"
    assert [(c["id"], c["selector"], c["score"]) for c in res["candidates"]] == [
        (2, "#del1", 100.0), (4, "#del2", 100.0), (6, "#del3", 100.0)]
    assert "click_by_id 带 id 与 text" in res["ai_hint"] and page.actions == []


def test_no_more_than_five_candidates_are_listed():
    proxy, page = _proxy(*[{"tag": "button", "text": "回复", "id": f"r{i}"} for i in range(7)])
    res = _dispatch(proxy, {"action": "find_and_act", "description": "回复"})
    assert res["ok"] is False and len(res["candidates"]) == 5 and page.actions == []
    assert res["error"] == ("「回复」同分匹配到 7 个元素，不猜是哪一个："
                            "#1 回复、#2 回复、#3 回复、#4 回复、#5 回复…")


def test_a_clear_best_match_wins_though_others_score_lower():
    proxy, page = _proxy({"tag": "button", "text": "删除", "id": "del"},
                         {"tag": "button", "text": "删除全部", "id": "del-all"})
    res = _dispatch(proxy, {"action": "find_and_act", "description": "删除"})
    assert res["ok"] and res["match_score"] == 100 and _touched(page) == [("del", "click", (), {})]


def _filler(count):
    return [{"tag": "a", "text": f"导航链接{i}", "id": f"n{i}", "href": "#"} for i in range(count)]


def test_scoring_runs_off_the_service_event_loop(monkeypatch):
    """大页面 / 病态页面上评分要算一两秒：放到线程里算，不把服务的事件循环（别的会话的命令）卡住。"""
    seen = []
    original = proxy_act.BrowserProxyAct._rank_candidates

    def spy(self, items, description):
        seen.append(threading.current_thread() is threading.main_thread())
        return original(self, items, description)

    monkeypatch.setattr(proxy_act.BrowserProxyAct, "_rank_candidates", spy)
    proxy, page = _proxy(EDIT)
    assert _dispatch(proxy, {"action": "find_and_act", "description": "编辑"})["ok"]
    assert seen == [False] and _touched(page) == [("edit", "click", (), {})]


def test_the_whole_page_is_searched_not_only_its_first_sixty_elements():
    proxy, page = _proxy(*_filler(70), {"tag": "button", "text": "目标按钮", "id": "target"})
    res = _dispatch(proxy, {"action": "find_and_act", "description": "目标按钮"})
    assert res["ok"] and _touched(page) == [("target", "click", (), {})]
    assert page.limits == [proxy_act._FIND_LIMIT]


def test_a_page_without_the_element_lists_only_its_first_sixty_elements():
    proxy, _ = _proxy(*_filler(70))
    res = _dispatch(proxy, {"action": "find_and_act", "description": "结算"})
    assert res["ok"] is False and len(res["all_elements"]) == 60
    assert "与页面上 70 个可交互元素都对不上" in res["ai_hint"] and "get_interactive_elements 带 limit" in res["ai_hint"]


def test_a_cached_listing_is_cut_to_the_limit_asked_for():
    """两秒内同一页面再列清单走缓存：缓存里那份可能列得比这次要的多，拿到的也该按这次的 limit 截。"""
    proxy, _ = _proxy(*_filler(70))
    assert _dispatch(proxy, {"action": "get_interactive_elements", "limit": 70})["total"] == 70
    again = _dispatch(proxy, {"action": "get_interactive_elements"})
    assert again["cached"] is True and len(again["elements"]) == 50 and again["total"] == 50
    assert _dispatch(proxy, {"action": "get_interactive_elements", "limit": 65})["total"] == 65


# ── 清单本身 ──────────────────────────────────────────────────────

def test_the_listing_cuts_at_the_limit_and_keeps_the_positions():
    proxy, _ = _proxy(EDIT, DELETE)
    res = _dispatch(proxy, {"action": "get_interactive_elements", "limit": 1})
    assert [e["id"] for e in res["elements"]] == [1] and res["total"] == 1
    assert "click_by_id" in res["ai_hint"] and "find_and_act" in res["ai_hint"]


@pytest.mark.parametrize("limit", [0, -1, "20", True, 2.5])
def test_a_limit_that_is_not_a_positive_integer_is_refused(limit):
    proxy, page = _proxy(EDIT)
    res = _dispatch(proxy, {"action": "get_interactive_elements", "limit": limit})
    assert res["ok"] is False and res["error"] == "limit 需为正整数（最多列出多少个元素）"
    assert page.listings == 0


# ── 经命令批：步骤的报文与提示 ─────────────────────────────────────

def test_a_find_and_act_step_that_is_blocked_carries_the_cause(monkeypatch):
    state, proxy = _wired(monkeypatch)
    _run([{"action": "navigate", "url": "http://target.example/"}])
    proxy._pages["s"].set_elements({"tag": "button", "text": "删除", "id": "del", "error": RuntimeError(_COVERED_CLICK)})
    report = _run([{"action": "find_and_act", "description": "删除", "act": "click", "timeout": 800}])
    step = report["steps"][0]
    assert report["ok"] is False and step["error"] == COVERED_ERROR
    assert step["hint"]["possible_cause"] == COVERED_CAUSE and "eval_js" in step["hint"]["suggestion"]
    assert step["data"]["matched_element"]["text"] == "删除" and report["errors"][0]["error"] == COVERED_ERROR


def test_a_refusal_the_command_itself_reported_is_not_called_an_unknown_error(monkeypatch):
    """没找到 / 认不准是命令自己报的：possible_cause 就是那句 error，不标「未知错误」；候选与建议照带。"""
    state, proxy = _wired(monkeypatch)
    _run([{"action": "navigate", "url": "http://target.example/"}])
    proxy._pages["s"].set_elements({"tag": "button", "text": "删除", "id": "del-1"},
                                   {"tag": "button", "text": "删除", "id": "del-2"})
    step = _run([{"action": "find_and_act", "description": "删除"}])["steps"][0]
    assert step["error"] == "「删除」同分匹配到 2 个元素，不猜是哪一个：#1 删除、#2 删除"
    assert step["hint"]["possible_cause"] == step["error"]
    assert step["hint"]["suggestion"] == step["data"]["ai_hint"] and "click_by_id" in step["hint"]["suggestion"]
    assert [c["selector"] for c in step["data"]["candidates"]] == ["#del-1", "#del-2"]
    proxy._pages["s"].set_elements(EDIT)
    step = _run([{"action": "find_and_act", "description": "结算"}])["steps"][0]
    assert step["hint"]["possible_cause"] == "未找到匹配 '结算' 的元素"
    assert proxy._pages["s"].actions == []                    # 两次都没动页面上任何元素


@pytest.mark.parametrize("description", ["Timeout settings", "Security 选项", "连接 Connection 的设置",
                                    "not found 按钮在哪"])
def test_the_cause_of_a_reported_failure_is_its_sentence_even_if_the_description_has_a_keyword(
        monkeypatch, description):
    """描述被原样引在 error 里：不能因为里面有 timeout / security / connection / not found 就按关键词
    归类成「选择器失效」「跨域安全限制」——命令自己报的失败，原因就是它那句话。"""
    state, proxy = _wired(monkeypatch)
    _run([{"action": "navigate", "url": "http://target.example/"}])
    proxy._pages["s"].set_elements(EDIT)
    step = _run([{"action": "find_and_act", "description": description}])["steps"][0]
    assert step["hint"]["possible_cause"] == f"未找到匹配 '{description}' 的元素"


def test_a_reported_failure_that_passes_on_a_browser_clue_keeps_the_clue(monkeypatch):
    """命令透传的浏览器报错带着线索（被谁挡住）：原因与对策跟着线索走。"""
    state, proxy = _wired(monkeypatch)
    _run([{"action": "navigate", "url": "http://target.example/"}])
    proxy._pages["s"].set_elements({**DELETE, "error": RuntimeError(_COVERED_CLICK)})
    step = _run([{"action": "find_and_act", "description": "删除", "timeout": 800}])["steps"][0]
    assert step["hint"]["possible_cause"] == COVERED_CAUSE and "eval_js" in step["hint"]["suggestion"]


def test_a_step_without_a_page_is_not_called_an_unknown_error(monkeypatch):
    """「无可用页面」是服务端自己报的、最常见的失败：原因就是那句话。"""
    state, proxy = _wired(monkeypatch)

    async def no_page():                                      # 分发器在没有页面时回的就是这个形状
        return no_page_result()
    proxy.get_title = no_page
    step = _run([{"action": "get_title"}])["steps"][-1]
    assert step["error"].startswith("无可用页面"), step
    assert step["hint"]["possible_cause"] == step["error"]
    assert step["hint"]["suggestion"] == step["data"]["ai_hint"]        # 对策还是命令自己给的那句


@pytest.mark.parametrize("message", [
    '#nope: Locator.wait_for: Timeout 800ms exceeded. — waiting for locator("#nope").first',
    "#a: Locator.fill: Timeout 800ms exceeded. — <div></div> intercepts pointer events; #b: Locator.fill: "
    "Timeout 800ms exceeded. — element is not editable",
    "登录命令第 1 条（click）失败: Page.click: Timeout 30000ms exceeded. — <div id=\"mask\"></div> intercepts "
    "pointer events",
    "Element click: Timeout 1500ms exceeded. — <div id=\"mask\"> intercepts pointer events",
    "Page.hover: Timeout 3000ms exceeded.",
    "登录命令第 2 条（fill_form）失败: #user: Locator.fill: Timeout 800ms exceeded. — <div></div> intercepts "
    "pointer events",
    "打不开 profile 的 origin https://x.example 判不了登录态：Page.goto: Timeout 30000ms exceeded. — "
    "navigating to \"https://x.example/\", waiting until \"load\"",
    "导航失败: net::ERR_CONNECTION_REFUSED at http://x.example/",
])
def test_a_browser_error_passed_through_by_a_command_is_still_read_by_its_clue(message):
    """命令透传的浏览器报错（形状是「<api>: Timeout …」「<api>: Error: …」，或带网络错误码）照旧按线索表
    读——那不是命令自己写的一句话。"""
    assert timeouts.reported_cause(message) is None


def test_an_unknown_command_keeps_its_short_cause_and_the_close_names(monkeypatch):
    state, proxy = _wired(monkeypatch)
    step = _run([{"action": "click_by_idx"}])["steps"][-1]
    assert step["error"].startswith("未知命令: 'click_by_idx'。支持: [")
    assert step["hint"]["possible_cause"] == "使用了不存在的命令名称"      # 不是把整份名单当原因
    assert step["hint"]["suggestion"].startswith("相近命令：") and "click_by_id" in step["hint"]["suggestion"]


def test_an_exception_nobody_can_classify_reports_its_own_message(monkeypatch):
    state, proxy = _wired(monkeypatch)
    _run([{"action": "navigate", "url": "http://target.example/"}])
    async def boom():
        raise RuntimeError("Target page, context or browser has been closed")
    proxy.get_title = boom                                   # 命令自己抛的异常：分发器把它包成失败结果
    step = _run([{"action": "get_title"}])["steps"][0]
    assert step["error"] == "Target page, context or browser has been closed"
    assert step["hint"]["possible_cause"] == step["error"]


def test_a_click_by_id_step_that_cannot_find_its_number_carries_the_reason(monkeypatch):
    state, proxy = _wired(monkeypatch)
    _run([{"action": "navigate", "url": "http://target.example/"}])
    proxy._pages["s"].set_elements({"tag": "button", "text": "编辑", "id": "edit"})
    report = _run([{"action": "click_by_id", "id": 7}])
    assert report["ok"] is False
    assert report["steps"][0]["error"] == "编号 [7] 不存在：页面上没有这个序号的可交互元素"
    assert report["steps"][0]["hint"]["suggestion"] == "编号是 get_interactive_elements 的清单 / get_annotated_dom 的截图上那个元素的序号，只对那一刻的页面有效：页面变化后重新获取"


# ── 页面不出帧 ─────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def brisk_polling(monkeypatch):
    """不出帧时两次检查之间的间隔缩到用例里的值。"""
    monkeypatch.setattr(proxy_act, "_RETRY_SEC", 0.005)


def test_in_a_page_that_stops_producing_frames_the_click_is_sent_by_coordinates(monkeypatch):
    """Playwright 的点击要等元素「稳定」，这一步靠页面的动画帧；不出帧就不等它——看得见、可用、
    点得到，就按主视口坐标发真实鼠标事件，结果里说明走了这条路。"""
    proxy, page = _proxy(EDIT, DELETE)
    page.frames_running = False
    res = _dispatch(proxy, {"action": "click_by_id", "id": 2, "timeout": 5000})
    assert res["ok"] and res["clicked"]["id_attr"] == "del"
    assert res["note"] == ("页面当前不出帧：没有等 Playwright 的可操作性检查，按元素位置与命中检查"
                           "直接发了真实输入事件")
    assert page.mouse_clicks == [(10.0, 20.0)] and page.actions == []      # 没有去等 Playwright 的稳定检查
    assert page.handles[0].disposed


def test_a_blocked_element_is_still_reported_when_the_page_stops_producing_frames(monkeypatch):
    """不出帧时被遮罩挡住：逐层看那个点上点得到的是不是它，到点报得出被谁挡住（措辞与 Playwright
    的一致），不发鼠标事件。"""
    proxy, page = _proxy({**DELETE, "point": {"problem": '<div id="mask"> intercepts pointer events'}})
    page.frames_running = False
    res = _dispatch(proxy, {"action": "find_and_act", "description": "删除", "timeout": 60})
    assert res["ok"] is False
    assert res["error"] == 'Element click: Timeout 60ms exceeded. — <div id="mask"> intercepts pointer events'
    assert page.mouse_clicks == [] and page.handles[0].checks >= 3        # 到点之前一直在重试
    assert page.handles[0].disposed


@pytest.mark.parametrize("problem, cause", [
    ("element is not visible", "元素在页面上，但不可见"),
    ("element is not enabled", "元素在页面上，但处于禁用状态"),
    ("element is outside of the viewport", "元素在视口之外，滚动不到可操作的位置"),
])
def test_an_element_that_became_unclickable_after_the_listing_is_reported_without_frames(
        monkeypatch, problem, cause):
    """列出清单之后元素变得不可见 / 被禁用 / 滚不进视口：不出帧的那条路也认得出来，报得出原因。"""
    state, proxy = _wired(monkeypatch)
    _run([{"action": "navigate", "url": "http://target.example/"}])
    proxy._pages["s"].set_elements({"tag": "button", "text": "删除", "id": "del", "point": {"problem": problem}})
    proxy._pages["s"].frames_running = False
    step = _run([{"action": "click_by_id", "id": 1, "timeout": 60}])["steps"][0]
    assert step["ok"] is False and step["error"] == f"Element click: Timeout 60ms exceeded. — {problem}"
    assert step["hint"]["possible_cause"] == cause and proxy._pages["s"].mouse_clicks == []


def test_fill_check_and_their_failures_without_frames(monkeypatch):
    proxy, page = _proxy(PHONE, AGREE)
    page.frames_running = False
    filled = _dispatch(proxy, {"action": "find_and_act", "description": "手机号", "act": "fill", "value": "138"})
    assert filled["ok"] and page.typed == ["138"] and "不出帧" in filled["action_result"]["note"]
    checked = _dispatch(proxy, {"action": "find_and_act", "description": "同意", "act": "check"})
    assert checked["ok"] and page.mouse_clicks == [(10.0, 20.0)]           # 没勾过：点它一下
    page.set_elements({**PHONE, "fill_prep": {"problem": "element is not editable"}},
                      {**AGREE, "checked": True}, {"tag": "button", "text": "按钮", "id": "b", "checkable": False})
    assert page.typed == ["138"]                                             # 已勾过的不再点
    not_editable = _dispatch(proxy, {"action": "find_and_act", "description": "手机号", "act": "fill",
                                     "value": "x", "timeout": 60})
    assert not_editable["error"] == "Element fill: Timeout 60ms exceeded. — element is not editable"
    assert _dispatch(proxy, {"action": "find_and_act", "description": "同意", "act": "check"})["ok"]
    not_a_box = _dispatch(proxy, {"action": "find_and_act", "description": "按钮", "act": "check"})
    assert not_a_box["error"] == "Element check: Error: Not a checkbox or radio button"
    assert len(page.mouse_clicks) == 1 and all(h.disposed for h in page.handles)


def test_without_a_timeout_the_no_frames_path_waits_for_the_configured_default(monkeypatch):
    """不带 timeout：等多久取 Playwright 的缺省超时（配置项 timeout）；配置成不限时（0）按 30 秒算。"""
    proxy, page = _proxy({**DELETE, "point": {"problem": "element is not visible"}})
    page.frames_running = False
    proxy.default_timeout = 120
    t0 = time.monotonic()
    res = _dispatch(proxy, {"action": "click_by_id", "id": 1})
    assert res["error"] == "Element click: Timeout 120ms exceeded. — element is not visible"
    assert 0.1 <= time.monotonic() - t0 < 2.0
    proxy.default_timeout = 0                                    # 不限时：这条路上按 30 秒等，不会马上回来
    async def give_up_early():
        return await asyncio.wait_for(proxy._dispatch({"action": "click_by_id", "id": 1}), 0.3)

    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(give_up_early())


def test_a_probe_that_cannot_be_answered_counts_as_no_frames(monkeypatch):
    """探测本身卡住（页面不应答）或出错：都按不出帧处理——那条路不靠页面的帧。"""
    proxy, page = _proxy(DELETE)

    async def evaluate(script, *args):
        if script == proxy_act._FRAMES_RUNNING_JS:
            raise RuntimeError("Execution context was destroyed")
        raise AssertionError("不该在页面上执行别的脚本")

    page.evaluate = evaluate
    res = _dispatch(proxy, {"action": "click_by_id", "id": 1, "timeout": 5000})
    assert res["ok"] and page.mouse_clicks == [(10.0, 20.0)]


def test_a_no_frames_click_that_is_blocked_carries_the_cause_through_the_batch(monkeypatch):
    state, proxy = _wired(monkeypatch)
    _run([{"action": "navigate", "url": "http://target.example/"}])
    proxy._pages["s"].set_elements({"tag": "button", "text": "删除", "id": "del",
                                    "point": {"problem": '<div id="mask"> intercepts pointer events'}})
    proxy._pages["s"].frames_running = False
    step = _run([{"action": "find_and_act", "description": "删除", "timeout": 60}])["steps"][0]
    assert step["ok"] is False
    assert step["error"] == ('Element click: Timeout 60ms exceeded. — <div id="mask"> intercepts pointer events')
    assert step["hint"]["possible_cause"] == COVERED_CAUSE and "eval_js" in step["hint"]["suggestion"]

