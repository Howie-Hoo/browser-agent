"""E2E 编号与语义操作（managed 模式）— 编号指的就是它说的那个元素。

列清单（get_interactive_elements）、标注（get_annotated_dom）、按编号点击（click_by_id）在真页面上
按同一条规则取元素：测试页上故意放着会让「各写一套选择器」错位的元素（禁用的按钮、不带 href 的
链接、role=tab）。find_and_act 的动作落在匹配到的那个元素上，没有 selector 也填得进去；被遮罩
挡住时报得出被谁挡住、页面上的元素一个都没被点中。页面不出帧时（后台标签页就是
这样）不等 Playwright 的稳定检查，按坐标发真实输入：点得到、填得进，被挡住的照样报得出。

运行：RUN_E2E=1 pytest tests/test_e2e_element_ids.py -v
不打 RUN_E2E 自动跳过。绝不触碰真实用户数据：HOME 一律临时目录。
"""
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

pytestmark = pytest.mark.skipif(not os.getenv("RUN_E2E"), reason="需要 RUN_E2E=1（真实浏览器）")

from e2e_helpers import Service, fresh_home, cleanup_home, start_page_server, ok_step  # noqa: E402

PAGE_PORT = 18761
SVC_PORT = 18762
OPEN_PAGE, MASKED_PAGE = "/offset?mask=0", "/offset"


@pytest.fixture(scope="module")
def pages():
    srv = start_page_server(PAGE_PORT)
    yield f"http://127.0.0.1:{PAGE_PORT}"
    srv.shutdown()


@pytest.fixture(scope="module")
def svc(pages):
    home = fresh_home("ba-e2e-ids-")
    s = Service(SVC_PORT, home, extra_args=[f"--url={pages}"])
    s.start()
    yield s
    s.shutdown()
    cleanup_home(home)


def _log(svc, sid):
    """测试页记下的「谁被点到了」。"""
    return svc.run([{"action": "get_text", "selector": "#log"}], sid=sid)["steps"][0]["data"]["text"]


def test_the_listing_the_annotation_and_the_numbered_click_agree_on_every_number(svc, pages):
    """清单里的编号、截图上的标注号、click_by_id 点到的元素是同一个。禁用的按钮与不带 href 的
    链接不在清单里，也不会把后面的编号顶偏。"""
    svc.run([{"action": "navigate", "url": pages + OPEN_PAGE}], sid="ids")
    r = svc.run([{"action": "get_interactive_elements"}, {"action": "get_annotated_dom"}], sid="ids")
    listed = [(e["id"], e["text"]) for e in ok_step(r, 0)["elements"]]
    annotated = [(e["id"], e["text"]) for e in ok_step(r, 1)["elements"]]
    assert listed == annotated == [(1, "详情"), (2, "编辑"), (3, "删除"), (4, ""), (5, "on"), (6, "被遮住的按钮")]

    for number, text in listed[:3]:
        r = svc.run([{"action": "click_by_id", "id": number, "timeout": 5000}], sid="ids")
        assert ok_step(r, 0)["clicked"]["text"] == text, r["steps"][0]
    assert _log(svc, "ids") == "tab edit delete"

    r = svc.run([{"action": "click_by_id", "id": 99}], sid="ids")
    assert r["ok"] is False and r["steps"][0]["error"] == "编号 [99] 不存在：页面上没有这个序号的可交互元素"


def test_find_and_act_lands_on_the_element_it_matched(svc, pages):
    """语义点击点的是匹配到的那个（前面有 role=tab 也不偏）；没有 id / name / aria-label 的输入框
    照样填得进去。"""
    svc.run([{"action": "navigate", "url": pages + OPEN_PAGE}], sid="act")
    r = svc.run([
        {"action": "find_and_act", "description": "删除", "act": "click"},
        {"action": "find_and_act", "description": "详情", "act": "click"},
        {"action": "find_and_act", "description": "手机号", "act": "fill", "value": "13800138000"},
        {"action": "get_value", "selector": "#phone"},
        {"action": "get_text", "selector": "#log"},
    ], sid="act")
    assert r["ok"], r
    assert ok_step(r, 0)["action_result"]["element"]["id_attr"] == "del"
    assert ok_step(r, 1)["action_result"]["element"]["id_attr"] == "tab"
    assert ok_step(r, 3)["value"] == "13800138000" and ok_step(r, 4)["text"] == "delete tab"


def test_a_semantic_click_that_is_blocked_says_who_blocks_it(svc, pages):
    """元素在遮罩底下：真实点击被挡住，报文带 Playwright 的线索，页面上的元素一个都没被点中
    ——不是悄悄派发一次页面脚本能识破的合成点击再报成功。"""
    svc.run([{"action": "navigate", "url": pages + MASKED_PAGE}], sid="blocked")
    r = svc.run([{"action": "find_and_act", "description": "删除", "act": "click", "timeout": 1500},
                 {"action": "get_text", "selector": "#log"}], sid="blocked")
    step = r["steps"][0]
    assert r["ok"] is False
    assert "Timeout 1500ms exceeded" in step["error"] and step["error"].endswith('intercepts pointer events'), step
    assert step["hint"]["possible_cause"] == "目标元素被另一个元素挡住（error 里是挡住它的元素）"
    assert step["data"]["matched_element"]["text"] == "删除" and ok_step(r, 1)["text"] == ""


# ── 页面不出帧 ──────────────────────────────────────────────────────

# 让页面从此不出帧：主世界的 requestAnimationFrame 不再回调（后台标签页里它本来就不触发）
NO_FRAMES = "window.requestAnimationFrame = () => 0"


def test_clicks_still_land_when_the_page_stops_producing_frames(svc, pages):
    """Playwright 点击前要等元素「稳定」，这一步靠页面的动画帧，不出帧就等到超时。所以不出帧时
    不等它：看得见、可用、点得到，就按坐标发真实鼠标事件（填写、勾选同理）；结果里说明走了这条路，
    也没有白等。iframe 里的元素要把点击点换算到主视口。"""
    svc.run([{"action": "navigate", "url": pages + OPEN_PAGE, "wait_until": "domcontentloaded"},
             {"action": "eval_js", "script": NO_FRAMES + "; 1"}], sid="frames")
    t0 = time.monotonic()
    r = svc.run([{"action": "find_and_act", "description": "删除", "act": "click"},
                 {"action": "find_and_act", "description": "手机号", "act": "fill", "value": "13800138000"},
                 {"action": "find_and_act", "description": "同意", "act": "check"},
                 {"action": "click_by_id", "id": 1},
                 {"action": "get_value", "selector": "#phone"},
                 {"action": "is_checked", "selector": "#agree"},
                 {"action": "get_text", "selector": "#log"}], sid="frames")
    assert r["ok"], r
    note = ok_step(r, 0)["action_result"]["note"]
    assert "不出帧" in note and ok_step(r, 1)["action_result"]["note"] == note
    assert ok_step(r, 2)["action_result"]["note"] == note and ok_step(r, 3)["note"] == note
    assert ok_step(r, 4)["value"] == "13800138000" and ok_step(r, 5)["checked"] is True
    assert ok_step(r, 6)["text"] == "delete agree tab"
    assert time.monotonic() - t0 < 10                                   # 没有去等 Playwright 的缺省超时

    r = svc.run([{"action": "navigate", "url": pages, "wait_until": "domcontentloaded"},      # 这一页里有 iframe
                 {"action": "eval_js", "script": "document.getElementById('embed').contentWindow."
                                                 "requestAnimationFrame = () => 0; 1"},
                 {"action": "switch_frame", "selector": "iframe#embed"},
                 {"action": "find_and_act", "description": "iframe 按钮", "act": "click", "timeout": 5000},
                 {"action": "find_and_act", "description": "框架里的输入框", "act": "fill", "value": "框架里填",
                  "timeout": 5000},
                 {"action": "get_text", "selector": "#if-btn"},               # 还在 iframe 里读
                 {"action": "get_value", "selector": "#if-input"},
                 {"action": "switch_to_main_frame"}], sid="frames")
    assert r["ok"], r
    assert "不出帧" in ok_step(r, 3)["action_result"]["note"] and ok_step(r, 5)["text"] == "iframe 已点"
    assert "不出帧" in ok_step(r, 4)["action_result"]["note"] and ok_step(r, 6)["value"] == "框架里填"


def test_a_page_that_reports_itself_hidden_never_waits_for_frames(svc, pages):
    """页面自己报 hidden（后台标签页）：直接走不等稳定的那条路，不看动画帧——隐藏的页里定时器也被
    节流，主世界的 requestAnimationFrame 还可能被站点脚本换成别的实现。"""
    svc.run([{"action": "navigate", "url": pages + OPEN_PAGE, "wait_until": "domcontentloaded"},
             {"action": "eval_js", "script": "Object.defineProperty(document, 'visibilityState', "
                                           "{get: () => 'hidden'}); 1"}], sid="frames-hidden")
    t0 = time.monotonic()
    r = svc.run([{"action": "find_and_act", "description": "删除", "act": "click", "timeout": 5000},
                 {"action": "get_text", "selector": "#log"}], sid="frames-hidden")
    assert r["ok"], r
    assert "不出帧" in ok_step(r, 0)["action_result"]["note"] and ok_step(r, 1)["text"] == "delete"
    assert time.monotonic() - t0 < 2                                          # 连 300 毫秒的探测都没等


def test_a_blocked_element_is_still_reported_when_the_page_stops_producing_frames(svc, pages):
    """不出帧、元素又在遮罩底下：不出帧的那条路自己看那个点上点得到的是不是它——报得出被谁挡住，
    不点穿，不发鼠标事件。"""
    svc.run([{"action": "navigate", "url": pages + MASKED_PAGE, "wait_until": "domcontentloaded"},
             {"action": "eval_js", "script": NO_FRAMES + "; 1"}], sid="frames-masked")
    r = svc.run([{"action": "find_and_act", "description": "删除", "act": "click", "timeout": 1500},
                 {"action": "get_text", "selector": "#log"}], sid="frames-masked")
    step = r["steps"][0]
    assert r["ok"] is False
    assert step["error"] == 'Element click: Timeout 1500ms exceeded. — <div id="mask"> intercepts pointer events'
    assert step["hint"]["possible_cause"] == "目标元素被另一个元素挡住（error 里是挡住它的元素）"
    assert ok_step(r, 1)["text"] == ""


def test_filling_something_that_cannot_be_filled_is_reported_without_frames(svc, pages):
    """不出帧、要对一个不能填的元素（role=tab 的那一块）填写：报得出「不可编辑」，不发输入。"""
    svc.run([{"action": "navigate", "url": pages + OPEN_PAGE, "wait_until": "domcontentloaded"},
             {"action": "eval_js", "script": NO_FRAMES + "; 1"}], sid="frames-fill")
    r = svc.run([{"action": "find_and_act", "description": "详情", "act": "fill", "value": "x", "timeout": 1000},
                 {"action": "get_text", "selector": "#log"}], sid="frames-fill")
    assert [st["ok"] for st in r["steps"]] == [False, True], r
    assert r["steps"][0]["error"] == "Element fill: Timeout 1000ms exceeded. — element is not editable"
    assert r["steps"][0]["hint"]["possible_cause"] == "元素不可编辑（只读，或不是输入框 / 文本域 / 可编辑区域）"
    assert ok_step(r, 1)["text"] == ""


def test_click_by_id_with_the_listed_text_leaves_a_moved_number_alone(svc, pages):
    """编号是清单里的位置：调用方拿到清单之后页面变了（排在前面的元素没了），同一个编号就是别的
    元素。把清单里那一项的文字一起带上，click_by_id 先核对——对不上不动，对得上才点。"""
    svc.run([{"action": "navigate", "url": pages + OPEN_PAGE, "wait_until": "domcontentloaded"}], sid="moved")
    listed = {e["text"]: e["id"] for e in svc.run([{"action": "get_interactive_elements"}], sid="moved")
              ["steps"][0]["data"]["elements"]}
    assert listed["编辑"] == 2 and listed["删除"] == 3
    svc.run([{"action": "eval_js", "script": "document.getElementById('tab').remove(); 1"}], sid="moved")
    r = svc.run([{"action": "click_by_id", "id": listed["编辑"], "text": "编辑"},       # 2 号现在是「删除」
                 {"action": "click_by_id", "id": listed["编辑"] - 1, "text": "编辑"},  # 它挪到了 1 号
                 {"action": "get_text", "selector": "#log"}], sid="moved")
    assert [st["ok"] for st in r["steps"]] == [False, True, True], r
    assert r["steps"][0]["error"] == "编号 [2] 现在是另一个元素（「删除」）：页面在列出清单之后变了"
    assert ok_step(r, 2)["text"] == "edit"                                   # 没点到「删除」
