"""E2E 编号与语义操作（managed 模式）— 编号指的就是它说的那个元素。

列清单（get_interactive_elements）、标注（get_annotated_dom）、按编号点击（click_by_id）在真页面上
按同一条规则取元素：测试页上故意放着会让「各写一套选择器」错位的元素（禁用的按钮、不带 href 的
链接、role=tab）。find_and_act 的动作落在匹配到的那个元素上，没有 selector 也填得进去；它找的是
整页、认不准就不动手；被遮罩挡住时报得出被谁挡住、页面上的元素一个都没被点中。页面不出帧时
不等 Playwright 的稳定检查，按坐标发真实输入：点得到、填得进，被挡住的照样报得出。

「不出帧」在这里是把主世界的 requestAnimationFrame 换成不触发的实现造出来的：服务的探测读的是
主世界，于是走退路。Playwright 自己的检查跑在另一个世界，不受这个替换影响——这些用例验的是
服务走了退路并且点得到，不是 Playwright 会不会卡。

运行：RUN_E2E=1 pytest tests/test_e2e_element_ids.py -v
不打 RUN_E2E 自动跳过。绝不触碰真实用户数据：HOME 一律临时目录。
"""
import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

pytestmark = pytest.mark.skipif(not os.getenv("RUN_E2E"), reason="需要 RUN_E2E=1（真实浏览器）")

from e2e_helpers import (  # noqa: E402
    Service, cleanup_home, fresh_home, ok_step, run_cli_streams, start_page_server,
)

PAGE_PORT = 18761
SVC_PORT = 18762
OPEN_PAGE, MASKED_PAGE = "/offset?mask=0", "/offset"
SEMANTIC = "/semantic"


@pytest.fixture(scope="module")
def pages():
    srv = start_page_server(PAGE_PORT)
    yield f"http://127.0.0.1:{PAGE_PORT}"
    srv.shutdown()


@pytest.fixture(scope="module")
def home():
    h = fresh_home("ba-e2e-ids-")
    yield h
    cleanup_home(h)


@pytest.fixture(scope="module")
def svc(pages, home):
    s = Service(SVC_PORT, home, extra_args=[f"--url={pages}"])
    s.start()
    yield s
    s.shutdown()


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

# 让页面从此「不出帧」：主世界的 requestAnimationFrame 不再回调（服务的探测读的是它）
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
    """页面自报 hidden：直接走不等稳定的那条路，连 300 毫秒的探测都不等——不出帧的页里定时器也被
    节流，主世界的 requestAnimationFrame 还可能被站点脚本换成别的实现，探测它不可靠。"""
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



# ── 语义匹配：整页里找，认不准就不动手 ───────────────────────────────

def test_the_elements_own_text_inside_a_chinese_description_finds_it(svc, pages):
    """元素叫「登录」，描述写「点击登录」；输入框的占位文字是「请输入手机号」，描述写「手机号输入框」
    ——中文没有空格，按词切是切不出来的。"""
    svc.run([{"action": "navigate", "url": pages + SEMANTIC, "wait_until": "domcontentloaded"}], sid="semantic")
    r = svc.run([{"action": "find_and_act", "description": "手机号输入框", "act": "fill", "value": "138"},
                 {"action": "find_and_act", "description": "点击登录", "act": "click"},
                 {"action": "get_text", "selector": "#log"}], sid="semantic")
    assert r["ok"], r
    assert ok_step(r, 0)["matched_element"]["selector"] == "#phone"
    assert ok_step(r, 1)["matched_element"]["selector"] == "#login" and ok_step(r, 2)["text"] == "phone:138 login"


def test_an_element_beyond_the_first_sixty_is_found(svc, pages):
    """页首 70 个链接把它挤到清单第 73 个：整页都找，不是只看前 60 个。"""
    svc.run([{"action": "navigate", "url": pages + SEMANTIC + "?n=70", "wait_until": "domcontentloaded"}], sid="beyond")
    number = next(e["id"] for e in svc.run([{"action": "get_interactive_elements", "limit": 200}], sid="beyond")
                  ["steps"][0]["data"]["elements"] if e["text"] == "目标按钮")
    assert number == 73
    r = svc.run([{"action": "find_and_act", "description": "目标按钮", "act": "click"},
                 {"action": "get_text", "selector": "#log"}], sid="beyond")
    assert r["ok"] and ok_step(r, 0)["matched_element"]["id"] == number and ok_step(r, 1)["text"] == "target"


def test_equal_matches_are_refused_and_listed(svc, pages):
    """三行各有一个「删除」：不点第一行碰运气——报错、列出同分的三个，页面上什么都没被点。"""
    svc.run([{"action": "navigate", "url": pages + SEMANTIC + "?rows=3", "wait_until": "domcontentloaded"}], sid="tied")
    r = svc.run([{"action": "find_and_act", "description": "删除", "act": "click"},
                 {"action": "get_text", "selector": "#log"}], sid="tied")
    step = r["steps"][0]
    assert r["ok"] is False
    assert step["error"] == "「删除」同分匹配到 3 个元素，不猜是哪一个：#5 删除、#7 删除、#9 删除"
    assert [c["id"] for c in step["data"]["candidates"]] == [5, 7, 9] and ok_step(r, 1)["text"] == ""
    assert step["hint"]["possible_cause"] == step["error"]        # 原因命令自己说了，不再叫「未知错误」


def test_the_command_line_prints_the_same_report_as_the_http_api(svc, pages, home):
    """命令行的 run 与 POST /run 回的是同一份报告：stdout 上只有一份 JSON（成功步骤的数据、失败步骤的
    原因与候选都在）；过程信息在 stderr；失败截图落成文件，报告里只留路径。"""
    batch = [{"action": "navigate", "url": pages + SEMANTIC, "wait_until": "domcontentloaded"},
             {"action": "get_title"}, {"action": "find_and_act", "description": "结算", "act": "click"}]
    code, out, err = run_cli_streams(home, "run", json.dumps(batch, ensure_ascii=False), port=SVC_PORT)
    assert code == 1, (out, err)
    report = json.loads(out)                                       # stdout 上就这一份
    assert report["ok"] is False and [s["ok"] for s in report["steps"]] == [True, True, False]
    assert report["steps"][1]["data"]["title"] == "语义页"
    failed = report["steps"][2]
    assert failed["error"] == "未找到匹配 '结算' 的元素"
    assert [e["text"] for e in failed["data"]["all_elements"]] == ["登录", "", "目标按钮"]
    assert failed["hint"]["possible_cause"] == failed["error"] and "all_elements" in failed["hint"]["suggestion"]
    assert "screenshot_base64" not in out
    shot = Path(failed["hint"]["screenshot_path"])
    assert shot.is_file() and shot.read_bytes().startswith(b"\x89PNG")
    assert "步骤 3 [find_and_act] 失败" in err and "服务已就绪" in err and "失败截图（步骤 3）" in err
