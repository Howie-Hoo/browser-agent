"""E2E 失败报文（managed 模式）— 失败得说得出原因；这些只有真浏览器能验。

覆盖：点击超时的 error 带 Playwright 的原因（被谁挡住 / 不可见 / 还在等哪个元素）——步骤
时限比转给 Playwright 的 timeout 长，它到点自己报的超时才轮得到；单测里替身页的报错是即时
抛出的，看不出两个计时器谁先到。navigate 的 timeout 同样转给 Playwright：到点的报文是它
真写的，点名在等哪个加载阶段；不带 timeout 时沿用的是配置项 timeout；超时之后页面里那次
导航还在继续（紧挨着重试同一地址会被中止，wait_for 等得到它落地，隔一个批的重试从头加载），
页面迟迟不来时失败不等提示里的那张截图；页面自己跳走顶替了一次没完成的导航时报的是
net::ERR_ABORTED。navigate 打不开目标时提示按 Chromium 的错误码说原因（连接被拒 / 被另一次
导航顶替 / 目标是个文件），让人检查的是报文点名的目标地址，不是页面当前停着的上一页。另有
未知命令的相近命令、截图按 path 后缀定格式与元素截图的参数透传。profile 与登录链路
（ensure_auth / check_auth / load_profile）失败时说得出是哪一条登录命令没做成、origin 为什么
打不开、手写的 profile 哪里不对；fill_form 有字段填不上时说得出是哪个字段、为什么。

运行：RUN_E2E=1 pytest tests/test_e2e_diagnostics.py -v
不打 RUN_E2E 自动跳过。绝不触碰真实用户数据：HOME 一律临时目录。
"""
import ast
import json
import os
import socket
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

pytestmark = pytest.mark.skipif(not os.getenv("RUN_E2E"), reason="需要 RUN_E2E=1（真实浏览器）")

from e2e_helpers import (SLOW_PAGE_SEC, Service, fresh_home, cleanup_home,  # noqa: E402
                         ok_step, start_page_server)

PAGE_PORT = 18751
SVC_PORT = 18752
SHORT_DEFAULT_PORT = 18753
# 迟迟不来的页：正文 SLOW_SEC 秒后才到，比失败提示里截图的上限（5 秒）长得多，这期间页面一直
# 卡在导航里。SLOW_RETRY 同样比截图的上限长：重试赶在页面落地之前。/slow 不带 ?sec 时是
# e2e_helpers.SLOW_PAGE_SEC（3 秒）
SLOW, SLOW_SEC = "/slow?sec=10", 10.0
SLOW_RETRY = "/slow?sec=6"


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


@pytest.fixture(scope="module")
def short_default(pages):
    """Playwright 的缺省超时只有 1 秒的一台服务（配置项 browser.timeout；缺省 30 秒）——navigate
    不带 timeout 时沿用的就是它。"""
    home = fresh_home("ba-e2e-diag-short-")
    with open(os.path.join(home, "browser_agent.yaml"), "w", encoding="utf-8") as f:
        f.write("browser:\n  timeout: 1000\n")
    s = Service(SHORT_DEFAULT_PORT, home, extra_args=[f"--url={pages}"])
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


def test_a_navigation_timeout_on_a_stuck_page_comes_back_without_waiting_for_the_screenshot(svc, pages):
    """navigate 带短 timeout、页面迟迟不来：步骤到点就失败，报文点名在等哪个加载阶段（单测里
    替身页的报错是照着格式演的，这里是 Playwright 真写的）；失败提示里的截图最多等
    FAILURE_SHOT_TIMEOUT_MS（5 秒）——不设上限的话截图要等页面稳定，一路等到 Playwright 的
    缺省超时，调用方 30 秒后才拿到这个「0.3 秒就失败」的结论。

    调用方拿到失败后马上重试同一地址也不会被中止（紧挨着重试被中止见下一个用例）：那个窗口
    只有 3 秒左右，截图这一等让重试落在它外面，被当成一次新的导航、从头加载。截图哪天不再等
    页面，这支用例会先红。"""
    slow = pages + SLOW
    svc.run([{"action": "navigate", "url": pages}], sid="nav-stuck")
    t0 = time.monotonic()
    r = svc.run([{"action": "navigate", "url": slow, "wait_until": "load", "timeout": 300}], sid="nav-stuck")
    elapsed = time.monotonic() - t0
    step = r["steps"][0]
    assert r["ok"] is False
    assert step["error"] == f'Page.goto: Timeout 300ms exceeded. — navigating to "{slow}", waiting until "load"'
    assert step["duration_ms"] < SLOW_SEC * 1000                      # 页面还没到，失败已经回来了
    assert elapsed < SLOW_SEC, f"失败该在页面落地之前回来，却用了 {elapsed:.1f}s"
    assert "screenshot_base64" not in step["hint"]                    # 页面卡着，截图到自己的上限就放弃
    assert step["hint"]["possible_cause"] == "目标页面在时限内没等到 wait_until 指定的加载阶段"
    assert "timeout" in step["hint"]["suggestion"]                    # 对策里有「给 navigate 更长的 timeout」

    r = svc.run([{"action": "navigate", "url": slow, "wait_until": "load", "timeout": 20000}], sid="nav-stuck")
    step = r["steps"][0]
    assert r["ok"], r                                                 # 没有被中止
    assert step["duration_ms"] >= SLOW_SEC * 1000 - 500               # 从头加载：没接上先前已经等的那几秒


def test_a_navigation_keeps_loading_after_its_timeout_and_a_retry_right_behind_it_is_aborted(svc, pages):
    """navigate 超时只是不再等：页面里那次导航还在继续，wait_for 等页面上的内容等得到它落地。
    紧挨着再 navigate 同一地址，被浏览器立刻中止（net::ERR_ABORTED）——失败提示的对策照这个给
    （先等，别急着重试）。宏指令的子命令之间是紧挨着的（没有记失败那一步的提示）；主循环里
    隔着提示里的截图，见上一个用例。"""
    slow = pages + SLOW_RETRY
    svc.run([{"action": "navigate", "url": pages}], sid="nav-retry")
    r = svc.run([{"action": "loop", "selector": "html", "commands": [
        {"action": "navigate", "url": slow, "wait_until": "load", "timeout": 300},
        {"action": "navigate", "url": slow, "wait_until": "load", "timeout": 20000},     # 紧挨着重试同一地址
        {"action": "wait_for", "selector": "#second-title", "timeout": 20000},
    ]}], sid="nav-retry")
    subs = r["steps"][0]["data"]["results"][0]["steps"]
    assert r["ok"] is False and [s["ok"] for s in subs] == [False, False, True], r
    assert subs[0]["data"]["error"] == f'Page.goto: Timeout 300ms exceeded. — navigating to "{slow}", waiting until "load"'
    assert subs[1]["data"]["error"] == f"Page.goto: net::ERR_ABORTED at {slow}"


def test_a_slow_page_times_out_at_the_configured_default_unless_the_command_brings_its_own_timeout(
        short_default, pages):
    """navigate 不带 timeout：等到的是 Playwright 的缺省超时——这台服务把它配置成 1 秒，报文里
    的时长就是它。命令自己带 timeout 时以命令为准：慢页面的导航按命令放宽，不必动服务的
    配置。"""
    slow = f"{pages}/slow"
    assert short_default.run([{"action": "navigate", "url": pages, "timeout": 60000}], sid="nav-default")["ok"]
    r = short_default.run([{"action": "navigate", "url": slow, "wait_until": "load"}], sid="nav-default")
    assert r["ok"] is False
    assert r["steps"][0]["error"] == f'Page.goto: Timeout 1000ms exceeded. — navigating to "{slow}", waiting until "load"'

    short_default.run([{"action": "navigate", "url": pages}], sid="nav-default")       # 离开还没落地的那一页
    r = short_default.run([{"action": "navigate", "url": slow, "wait_until": "load", "timeout": 15000}],
                          sid="nav-default")
    assert r["ok"] and r["steps"][0]["duration_ms"] >= SLOW_PAGE_SEC * 1000, r


def test_a_malformed_timeout_fails_fast_in_one_line(svc, pages):
    """timeout 写成了字符串：那条命令不执行，报同一句话，后面的命令照常跑。"""
    svc.run([{"action": "navigate", "url": pages, "wait_until": "domcontentloaded"}], sid="bad-timeout")
    r = svc.run([{"action": "click", "selector": "#counter", "timeout": "1500"},
                 {"action": "navigate", "url": f"{pages}/second", "timeout": "1500"},     # navigate 同样
                 {"action": "get_title"}], sid="bad-timeout")
    assert r["ok"] is False and [s["ok"] for s in r["steps"]] == [False, False, True], r
    assert [s["error"] for s in r["steps"][:2]] == ["timeout 需为正数（毫秒）"] * 2
    assert [s["hint"]["possible_cause"] for s in r["steps"][:2]] == ["timeout 参数写得不对"] * 2
    assert ok_step(r, 2)["title"] == "E2E 标的页"             # 那次导航没有执行：页面还停在标的页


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


# ── navigate 打不开目标 ────────────────────────────────────────────

def _dead_port() -> int:
    """此刻没人监听的一个回环端口：绑一下 0 号端口再放开。"""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_a_target_that_refuses_the_connection_names_the_target_and_why(svc, pages):
    """连接被拒：原因说的是「目标端口上没有服务在听」；对策里让人检查的是报文点名的目标
    地址——页面当前停着的是上一页，它不该出现在对策里。"""
    dead = f"http://127.0.0.1:{_dead_port()}/"
    svc.run([{"action": "navigate", "url": f"{pages}/second", "wait_until": "domcontentloaded"}], sid="net")
    step = svc.run([{"action": "navigate", "url": dead}], sid="net")["steps"][0]
    assert step["error"] == f"Page.goto: net::ERR_CONNECTION_REFUSED at {dead}"
    assert step["hint"]["possible_cause"] == "目标端口上没有服务在听：服务没启动，或端口 / 协议头写错了（https 的地址写成了 http）"
    assert step["hint"]["suggestion"] == f"确认 {dead} 的服务已经启动、端口与协议头没写错"
    assert pages not in step["hint"]["suggestion"]


def test_a_navigation_cut_short_by_the_page_itself_says_it_was_replaced(svc, pages):
    """页面自己跳走，顶替了一次还没完成的导航：报文是 net::ERR_ABORTED，提示说的是「被另一次
    导航顶替」而不是网络断了；页面停在它自己跳去的那一页。两条导航放在同一个批里：定时跳转
    从上一条导航落地起 2 秒，而下一条紧跟着发出，一定赶在跳转之前开始。"""
    slow = f"{pages}/slow?sec=8"
    r = svc.run([{"action": "navigate", "url": f"{pages}/timer", "wait_until": "domcontentloaded"},
                 {"action": "navigate", "url": slow, "wait_until": "load", "timeout": 20000},
                 {"action": "get_url"}], sid="net")
    step = r["steps"][1]
    assert r["ok"] is False and step["error"] == f"Page.goto: net::ERR_ABORTED at {slow}", r
    assert step["hint"]["possible_cause"].startswith("这次导航被中止：它被另一次导航顶替了")
    assert "get_url" in step["hint"]["suggestion"] and ok_step(r, 2)["url"] == f"{pages}/second"


def test_a_navigation_to_a_file_says_it_is_a_download_and_the_file_lands(svc, pages):
    """目标返回的是文件：navigate 打不开它（Playwright 报 Download is starting），提示说清这是
    下载、去哪儿取；文件确实落进用户数据目录，页面还停在原来那一页。"""
    svc.run([{"action": "navigate", "url": pages, "wait_until": "domcontentloaded"}], sid="net")
    r = svc.run([{"action": "navigate", "url": f"{pages}/attach"},
                 {"action": "get_url"},
                 {"action": "wait_for_download", "filename": "report.bin"}], sid="net")
    step = r["steps"][0]
    assert step["error"] == "Page.goto: Download is starting"
    assert step["hint"]["possible_cause"].startswith("目标地址返回的是文件")
    assert "wait_for_download" in step["hint"]["suggestion"]
    assert ok_step(r, 1)["url"] == f"{pages}/" and ok_step(r, 2)["path"].endswith("report.bin")


# ── profile / 登录链路的失败报文 ───────────────────────────────────

def _profile(svc, name: str, origin: str, check: dict, cookies: list = None) -> None:
    """在测试自己的 HOME 里写一个 profile。"""
    root = os.path.join(svc.home, "profiles")
    os.makedirs(root, exist_ok=True)
    with open(os.path.join(root, f"{name}.json"), "w", encoding="utf-8") as f:
        json.dump({"name": name, "auth": {"origin": origin, "check": check},
                   "storage_state": {"cookies": cookies or [], "origins": []}}, f)


def test_a_login_flow_that_breaks_says_which_step_broke(svc, pages):
    """/auth/ensure：登录命令没做成时停在那一 条——error 说是第几条、为什么（Playwright 自己报的
    原因），steps 是每条登录命令的成败。改对之后重新来：这一次走通、profile 重新落盘。"""
    _profile(svc, "shop", pages, {"type": "url_pattern", "pattern": "/second"})
    r = svc.post("/auth/ensure", {"profile": "shop", "session_id": "auth", "login_commands": [
        {"action": "click", "selector": "#nope", "timeout": 800},
        {"action": "navigate", "url": f"{pages}/second"}]})
    reason = 'Page.click: Timeout 800ms exceeded. — waiting for locator("#nope")'
    assert r["ok"] is False and r["result"] == "login_failed", r
    assert r["error"] == f"登录命令第 1 条（click）失败: {reason}"
    assert r["steps"] == [{"index": 1, "action": "click", "ok": False, "error": reason}]
    assert "后面的登录命令没有执行" in r["ai_hint"]

    r = svc.post("/auth/ensure", {"profile": "shop", "session_id": "auth", "login_commands": [
        {"action": "navigate", "url": f"{pages}/second"}]})
    assert r["ok"] is True and r["result"] == "fresh", r        # 上一次的第二条没执行过：这次才登进去
    assert r["steps"] == [{"index": 1, "action": "navigate", "ok": True}]
    with open(os.path.join(svc.home, "profiles", "shop.json"), encoding="utf-8") as f:
        saved = json.load(f)
    assert saved["updated_at"] and saved["auth"]["check"]["pattern"] == "/second"


def test_the_site_being_down_is_not_reported_as_logged_out(svc, pages):
    """profile 的站点打不开：check_auth 说的是「打不开 origin，判不了」，不是在错误页上判一个
    「未登录」；ensure_auth 不拿登录命令去动一个不是 origin 的页；load_profile 说清登录态
    注入了、origin 没打开。"""
    dead = f"http://127.0.0.1:{_dead_port()}/"
    refused = f"Page.goto: net::ERR_CONNECTION_REFUSED at {dead}"
    _profile(svc, "down", dead, {"type": "url_pattern", "pattern": "/dashboard"})
    step = svc.run([{"action": "check_auth", "name": "down"}], sid="auth-down")["steps"][0]
    assert step["ok"] is False and step["error"] == f"打不开 profile 的 origin {dead}，判不了登录态：{refused}"
    assert step["data"]["authenticated"] is None and "这不是登录态失效" in step["hint"]["suggestion"]

    r = svc.post("/auth/ensure", {"profile": "down", "session_id": "auth-down",
                                  "login_commands": [{"action": "navigate", "url": pages}]})
    assert r["ok"] is False and r["result"] == "check_failed" and "steps" not in r, r

    _profile(svc, "down2", dead, {"type": "url_pattern", "pattern": "/dashboard"})
    step = svc.run([{"action": "load_profile", "name": "down2"}], sid="auth-down2")["steps"][0]
    assert step["ok"] is True and step["data"]["navigated"] is False
    assert step["data"]["navigation_error"] == refused and "登录态已注入" in step["data"]["ai_hint"]


def test_a_handwritten_profile_with_a_bad_cookie_says_what_is_wrong(svc):
    """手写的 profile 里 cookie 少了字段：Playwright 的原因在报错的第二行，要带上。"""
    _profile(svc, "handwritten", "http://shop.example/", {"type": "url_pattern", "pattern": "/"},
             cookies=[{"name": "sid", "value": "x", "domain": "shop.example"}])
    step = svc.run([{"action": "load_profile", "name": "handwritten"}], sid="auth-hand")["steps"][0]
    assert step["ok"] is False
    assert step["error"] == ("创建 context 失败: Browser.new_context: Error setting storage state: "
                             "Cookie should have a url or a domain/path pair")


# ── fill_form：有字段填不上 ─────────────────────────────────────────

def test_fill_form_names_the_field_it_cannot_fill(svc, pages):
    """带了 timeout：每个字段各等这么久，填不上的那一个由 Playwright 报原因，步骤的 error 说是
    哪个字段；能填的照填。整批在 timeout 过后不久就回来，不是等到步骤时限变成一句「操作超时」。"""
    svc.run([{"action": "navigate", "url": pages, "wait_until": "domcontentloaded"}], sid="form")
    t0 = time.monotonic()
    r = svc.run([{"action": "fill_form", "timeout": 800, "fields": {"#phone": "13800138000", "#nope": "x"}},
                 {"action": "get_value", "selector": "#phone"}], sid="form")
    step = r["steps"][0]
    reason = 'Locator.wait_for: Timeout 800ms exceeded. — waiting for locator("#nope").first'
    assert r["ok"] is False and step["error"] == f"#nope: {reason}"
    assert step["hint"]["possible_cause"] == "选择器失效或页面尚未完成加载"
    assert step["hint"]["suggestion"].startswith("有字段没填上")
    assert step["data"]["results"] == [{"selector": "#phone", "ok": True},
                                       {"selector": "#nope", "ok": False, "error": reason}]
    assert ok_step(r, 1)["value"] == "13800138000" and time.monotonic() - t0 < 5
