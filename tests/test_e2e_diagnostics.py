"""E2E 失败报文（managed 模式）— 失败得说得出原因；这些只有真浏览器能验。

覆盖：点击超时的 error 带 Playwright 的原因（被谁挡住 / 不可见 / 还在等哪个元素）——步骤
时限比转给 Playwright 的 timeout 长，它到点自己报的超时才轮得到；单测里替身页的报错是即时
抛出的，看不出两个计时器谁先到。另有未知命令的相近命令、截图按 path 后缀定格式与元素截图
的参数透传。

运行：RUN_E2E=1 pytest tests/test_e2e_diagnostics.py -v
不打 RUN_E2E 自动跳过。绝不触碰真实用户数据：HOME 一律临时目录。
"""
import ast
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

pytestmark = pytest.mark.skipif(not os.getenv("RUN_E2E"), reason="需要 RUN_E2E=1（真实浏览器）")

from e2e_helpers import Service, fresh_home, cleanup_home, start_page_server, ok_step  # noqa: E402

PAGE_PORT = 18751
SVC_PORT = 18752


@pytest.fixture(scope="module")
def pages():
    srv = start_page_server(PAGE_PORT)
    yield f"http://127.0.0.1:{PAGE_PORT}"
    srv.shutdown()


@pytest.fixture(scope="module")
def svc(pages):
    home = fresh_home("ba-e2e-diag-")
    s = Service(SVC_PORT, home, extra_args=[f"--url={pages}"])
    s.start()
    yield s
    s.shutdown()
    cleanup_home(home)


def test_a_timed_out_click_says_what_went_wrong(svc, pages):
    """点击超时的报文带 Playwright 的诊断线索，不是一句空的「操作超时」；失败提示的原因
    跟着线索走。timeout 确实转给了 Playwright：报的是它到点的那个时长。"""
    svc.run([{"action": "navigate", "url": f"{pages}/overlay", "wait_until": "domcontentloaded"}],
            sid="diagnosis")
    r = svc.run([{"action": "click", "selector": "#under", "timeout": 1500},
                 {"action": "click", "selector": "#hidden", "timeout": 1200},
                 {"action": "click", "selector": "#nope", "timeout": 1200}], sid="diagnosis")
    clicks = [step for step in r["steps"] if step["action"] == "click"]
    errors = [step["error"] for step in clicks]
    assert r["ok"] is False and len(errors) == 3, r
    assert errors[0].startswith("Page.click: Timeout 1500ms exceeded. — ") \
        and errors[0].endswith('<div id="mask"></div> intercepts pointer events'), errors
    assert errors[1].startswith("Page.click: Timeout 1200ms exceeded. — ") \
        and errors[1].endswith("element is not visible"), errors
    assert errors[2].endswith('waiting for locator("#nope")'), errors
    causes = [step["hint"]["possible_cause"] for step in clicks]
    assert causes == ["目标元素被另一个元素挡住（error 里是挡住它的元素）", "元素在页面上，但不可见",
                      "选择器失效或页面尚未完成加载"], causes


def test_a_malformed_timeout_fails_fast_in_one_line(svc, pages):
    """timeout 写成了字符串：那条命令不执行，报同一句话，后面的命令照常跑。"""
    svc.run([{"action": "navigate", "url": pages, "wait_until": "domcontentloaded"}], sid="bad-timeout")
    r = svc.run([{"action": "click", "selector": "#counter", "timeout": "1500"},
                 {"action": "get_title"}], sid="bad-timeout")
    assert r["ok"] is False and [s["ok"] for s in r["steps"]] == [False, True], r
    assert r["steps"][0]["error"] == "timeout 需为正数（毫秒）"
    assert r["steps"][0]["hint"]["possible_cause"] == "timeout 参数写得不对"


def test_a_wait_that_times_out_says_what_it_waited_for(svc, pages):
    """等待类命令同理：内部等待的 timeout 到点由 Playwright 报，报文说得出在等什么。"""
    svc.run([{"action": "navigate", "url": pages, "wait_until": "domcontentloaded"}], sid="wait")
    r = svc.run([{"action": "wait_for_text", "text": "页面上没有的文字", "timeout": 1500}], sid="wait")
    step = r["steps"][0]
    assert r["ok"] is False and "操作超时" not in step["error"]
    assert step["error"].endswith('waiting for locator("text=页面上没有的文字") to be visible'), step["error"]


def test_an_unknown_command_suggests_close_ones(svc, pages):
    """命令名拼错：报文保留完整的支持名单，并给出相近的命令名。"""
    svc.run([{"action": "navigate", "url": pages}], sid="typo")
    r = svc.run([{"action": "wait_for_visible"}], sid="typo")
    step = r["steps"][0]
    assert r["ok"] is False and "未知命令" in step["error"] and "支持: [" in step["error"]
    close = set(ast.literal_eval(step["data"]["ai_hint"].split("：", 1)[1]))
    assert "wait_for" in close and "wait_for_visible" not in close      # 真的建议名单里有它，不是子串撞上的


def test_screenshot_suffix_and_element_screenshot(svc, pages, tmp_path):
    """path 以 .jpg 结尾就出 JPEG，路径原样沿用；元素截图（screenshot + selector）同样认
    return_base64。"""
    svc.run([{"action": "navigate", "url": pages}], sid="shots")
    jpg, png = str(tmp_path / "shot.jpg"), str(tmp_path / "shot.png")
    r = svc.run([{"action": "screenshot", "path": jpg, "full_page": False},
                 {"action": "screenshot", "path": png, "full_page": False},
                 {"action": "screenshot", "selector": "#signup", "path": str(tmp_path / "form.jpeg"),
                  "return_base64": True}], sid="shots")
    assert r["ok"], r
    assert ok_step(r, 0)["path"] == jpg and ok_step(r, 1)["path"] == png
    with open(jpg, "rb") as f:
        assert f.read(3) == b"\xff\xd8\xff"                # JPEG
    with open(png, "rb") as f:
        assert f.read(8) == b"\x89PNG\r\n\x1a\n"          # PNG
    form = ok_step(r, 2)
    assert form["path"].endswith("form.jpeg") and len(form["base64"]) > 100
