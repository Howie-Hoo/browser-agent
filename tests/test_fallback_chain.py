"""宏指令成败、if_error_then 降级链、stop_on_error 与空白页自动导航的口径。

运行：pytest tests/test_fallback_chain.py -q
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import client  # noqa: E402  客户端（命令行输出的那一句）
from browser_agent import executor  # noqa: E402  命令批执行
from browser_agent import routes  # noqa: E402  HTTP 处理函数
from browser_agent import timeouts  # noqa: E402  步骤时限的规则
from browser_harness import (  # noqa: E402
    BASE,
    actions as _actions,
    blackhole as _blackhole,
    post as _post,
    run_batch as _run,
    tab_urls as _tab_urls,
    unreachable as _unreachable,
    wired as _wired,
)
import fake_browser  # noqa: E402
from fake_browser import open_tabs  # noqa: E402


# ── 宏指令：绕过分发器，兜底与成败判定要自己做 ───────────────────

def test_macros_without_a_page_report_no_page_instead_of_crashing(monkeypatch):
    state, proxy = _wired(monkeypatch)
    _run([{"action": "wait_ms", "ms": 1}])
    proxy._browser.connected = False                   # 会话登记了，浏览器却不在了
    report = _run([{"action": "wait_ms", "ms": 1},
                   {"action": "loop", "selector": "li", "commands": [{"action": "get_url"}]},
                   {"action": "multi_page_batch", "urls": ["http://a.example/"]}])
    assert _actions(report) == ["wait_ms", "loop", "multi_page_batch"]
    for step in report["steps"][1:]:
        assert step["ok"] is False and step["error"].startswith("无可用页面"), step
    assert [e["action"] for e in report["errors"]] == ["loop", "multi_page_batch"]


def test_loop_macro_renders_templates_per_iteration(monkeypatch):
    state, proxy = _wired(monkeypatch)
    _run([{"action": "navigate", "url": "http://target.example/"}])
    proxy._page.match_count = 2
    report = _run([{"action": "loop", "selector": "li", "commands": [
        {"action": "eval_js", "script": "ping: item {{index}} of {{count}} (#{{index_1based}})"}]}])
    assert report["ok"], report
    data = report["steps"][0]["data"]
    assert data["iterations"] == 2 and data["error_count"] == 0
    assert [it["steps"][0]["data"]["value"] for it in data["results"]] == [
        "ping: item 0 of 2 (#1)", "ping: item 1 of 2 (#2)"]


def test_multi_page_batch_counts_failed_navigations_as_failures(monkeypatch):
    """分发器把命令失败包成结果返回、不抛：不看着结果判，导航失败的 URL 也被记成成功。"""
    state, proxy = _wired(monkeypatch)
    _run([{"action": "navigate", "url": "http://target.example/"}])
    proxy._page.unreachable = ("http://down.example/",)
    report = _run([{"action": "multi_page_batch", "delay_ms": 0, "urls": [
        "http://up.example/", "http://down.example/"]}])
    step = report["steps"][0]
    assert step["ok"] is False
    assert [(r["url"], r["ok"]) for r in step["data"]["results"]] == [
        ("http://up.example/", True), ("http://down.example/", False)]
    assert "ERR_CONNECTION_REFUSED" in step["data"]["results"][1]["error"]


def test_a_failed_macro_is_a_failed_step_and_can_stop_the_batch(monkeypatch):
    """宏指令的子命令 / 某个 URL 失败：这一步就是失败的一步——批的 ok 跟着变 false，
    stop_on_error 照常生效（步骤标着失败，批不能照样报 ok）。"""
    state, proxy = _wired(monkeypatch)
    _run([{"action": "navigate", "url": "http://target.example/"}])
    proxy._page.unreachable = ("http://down.example/",)
    report = _run([{"action": "multi_page_batch", "delay_ms": 0, "urls": ["http://down.example/"],
                    "stop_on_error": True},
                   {"action": "get_url"}])
    assert _actions(report) == ["multi_page_batch"] and report["ok"] is False
    assert report["errors"][0]["step"] == 1 and "1 个失败" in report["errors"][0]["error"]
    assert proxy._page.url == "http://target.example/"          # 后面的命令没有执行
    proxy._page.match_count = 1
    report = _run([{"action": "loop", "selector": "li",
                    "commands": [{"action": "switch_tab", "name": "nope"}]}])
    assert report["ok"] is False and report["steps"][0]["ok"] is False


# ── 一步失败之后：if_error_then 与 stop_on_error ─────────────────

def test_a_fallback_command_gets_a_page_when_the_original_command_needed_none(monkeypatch):
    """降级链只在原命令抛错 / 超时时才走：这里用一条超时的不用页的命令把它触发出来。"""
    state, proxy = _wired(monkeypatch)
    report = _run([{"action": "wait_ms", "ms": 5000, "timeout": 100,
                    "if_error_then": [{"action": "navigate", "url": "http://target.example/"}]}])
    assert report["ok"] and _tab_urls(proxy) == ["http://target.example/"]


def test_if_error_then_runs_when_the_command_reports_failure(monkeypatch):
    """命令自己报失败（选择器找不到、断言不过、收养没匹配到）也走降级链。分发器把命令
    内部的异常都包成结果字典：只在步骤超时那条路上接住的话，「失败时的备用命令链」
    对普通的命令失败并不成立。"""
    state, proxy = _wired(monkeypatch)
    report = _run([{"action": "switch_tab", "name": "nope",
                    "if_error_then": [{"action": "navigate", "url": "http://target.example/"}]},
                   {"action": "get_url"}])
    assert report["ok"], report
    assert _actions(report) == ["switch_tab", "navigate", "get_url"]
    assert report["steps"][0]["ok"] is False and report["steps"][1]["comment"].startswith("[降级]")
    assert report["steps"][2]["data"]["url"] == "http://target.example/" and report["errors"] == []


def test_a_partly_failed_fallback_still_fails_the_batch(monkeypatch):
    state, proxy = _wired(monkeypatch)
    report = _run([{"action": "switch_tab", "name": "nope",
                    "if_error_then": [{"action": "switch_tab", "name": "also-nope"}]},
                   {"action": "wait_ms", "ms": 1}])
    assert _actions(report) == ["switch_tab", "switch_tab", "wait_ms"]    # 降级没全成，后面的命令照常
    assert report["ok"] is False and len(report["errors"]) == 1
    assert report["errors"][0]["step"] == 1 and "降级未完全成功" in report["errors"][0]["error"]


def test_stop_on_error_stops_right_after_a_failed_command(monkeypatch):
    state, proxy = _wired(monkeypatch)
    report = _run([{"action": "switch_tab", "name": "nope", "stop_on_error": True},
                   {"action": "get_url"}])
    assert _actions(report) == ["switch_tab"] and report["ok"] is False


def test_stop_on_error_still_stops_when_the_fallback_chain_fails(monkeypatch):
    state, proxy = _wired(monkeypatch)
    report = _run([{"action": "switch_tab", "name": "nope", "stop_on_error": True,
                    "if_error_then": [{"action": "switch_tab", "name": "also-nope"}]},
                   {"action": "wait_ms", "ms": 1}])
    assert _actions(report) == ["switch_tab", "switch_tab"] and report["ok"] is False


# ── 降级链的记账（选定页、截图、宏指令、换页同步）────────────────

def test_a_tab_opened_by_a_fallback_command_is_left_to_the_next_commands(monkeypatch):
    """降级命令 new_tab 开出的页，与批里的 new_tab 一样算选定的页：下一条命令不替它
    自动导航到 base_url。"""
    state, proxy = _wired(monkeypatch)
    report = _run([{"action": "wait_ms", "ms": 5000, "timeout": 100,
                    "if_error_then": [{"action": "new_tab", "name": "fb"}]},
                   {"action": "get_url"}])
    assert _actions(report) == ["wait_ms", "new_tab", "get_url"] and report["ok"], report
    assert report["steps"][2]["data"]["url"] == "about:blank" and _tab_urls(proxy) == ["about:blank"]


def test_a_screenshot_taken_by_a_fallback_command_is_listed_with_the_others(monkeypatch, tmp_path):
    """降级链里的 screenshot 记进批的截图清单——报告与返回值据它列图。"""
    state, proxy = _wired(monkeypatch)
    shot = str(tmp_path / "on-error.png")
    report = _run([{"action": "switch_tab", "name": "nope",
                    "if_error_then": [{"action": "screenshot", "path": shot}]}])
    assert report["ok"] and report["screenshots"] == [shot], report


def test_a_macro_inside_a_fallback_chain_fails_cleanly_and_opens_no_page(monkeypatch):
    """宏指令只在批的主循环里执行：降级链里的宏指令由分发器报「未知命令」，不为它
    开标签页。"""
    state, proxy = _wired(monkeypatch)
    report = _run([{"action": "switch_tab", "name": "nope",
                    "if_error_then": [{"action": "loop", "selector": "li", "commands": []}]}])
    assert _actions(report) == ["switch_tab", "loop"] and report["ok"] is False
    assert "未知命令" in report["steps"][1]["data"]["error"]
    assert "降级未完全成功" in report["errors"][0]["error"] and open_tabs(proxy) == []


def test_a_tab_switched_to_by_a_macro_sub_command_sticks_with_the_session(monkeypatch):
    """宏指令的子命令换了操作目标页：与普通命令一样同步回会话，下一个批从那里继续。"""
    state, proxy = _wired(monkeypatch)
    _run([{"action": "new_tab", "name": "a"}, {"action": "navigate", "url": "http://a.example/"},
          {"action": "new_tab", "name": "b"}, {"action": "navigate", "url": "http://b.example/"}])
    proxy._pages["s::b"].match_count = 1                       # loop 跑一轮
    report = _run([{"action": "loop", "selector": "li",
                    "commands": [{"action": "switch_tab", "name": "a"}]}])
    assert report["ok"], report
    report = _run([{"action": "get_url"}])
    assert report["steps"][0]["data"]["url"] == "http://a.example/"


def test_non_navigating_fallback_commands_still_get_the_blank_page_navigated(monkeypatch):
    """降级命令里只有 navigate 与 load_profile 自带去向；其余的与普通命令一样，空白页先
    导航到 base_url。"""
    state, proxy = _wired(monkeypatch, mode="attach")
    report = _run([{"action": "clear_storage",                      # attach 的 default 会话：被守卫拒
                    "if_error_then": [{"action": "get_title"}]},
                   {"action": "get_url"}], sid="default")
    assert _actions(report) == ["clear_storage", "navigate", "get_title", "get_url"]
    assert report["steps"][1]["comment"].startswith("[降级]") and report["steps"][3]["data"]["url"] == BASE


# ── 服务插入的空白页自动导航：失败不计入批的成败与口径 ───────────

def test_a_failed_auto_navigation_to_base_url_does_not_fail_the_batch(monkeypatch):
    """空白页先导航到 base_url 是服务自己插的一步：base_url 打不开（默认的 localhost:3000
    多半没有东西在听）时页面停在空白页，这一步不计入批的 errors——批的 ok 只看调用方的
    命令。启动导航失败只记一行日志，这里不该反过来把调用方的命令判失败。"""
    state, proxy = _wired(monkeypatch)
    _unreachable(monkeypatch, BASE)
    report = _run([{"action": "get_title"}, {"action": "get_url"}])
    assert _actions(report) == ["navigate", "get_title", "get_url"] and report["ok"], report
    assert report["errors"] == [] and report["steps"][0]["ok"] is False
    assert report["steps"][0]["auto"] is True and "ERR_CONNECTION_REFUSED" in report["steps"][0]["error"]
    assert "没打开 base_url" in report["summary"]
    compact = _run([{"action": "get_title"}], compact=True)
    assert compact["ok"] and compact["steps"][0] == {"step": 1, "action": "navigate", "ok": False,
                                                     "duration_ms": compact["steps"][0]["duration_ms"], "auto": True}


def test_a_failed_auto_navigation_inside_a_fallback_chain_does_not_fail_the_chain(monkeypatch):
    """降级链里插入的自动导航失败同理：调用方写的降级命令全部成功就是全部成功，
    带 stop_on_error 也不中止后面的命令。"""
    state, proxy = _wired(monkeypatch)
    _unreachable(monkeypatch, BASE)
    report = _run([{"action": "wait_ms", "ms": 5000, "timeout": 100, "stop_on_error": True,
                    "if_error_then": [{"action": "get_title"}]},
                   {"action": "wait_ms", "ms": 1}])
    assert _actions(report) == ["wait_ms", "navigate", "get_title", "wait_ms"] and report["ok"], report
    assert report["steps"][1]["auto"] is True and report["steps"][1]["ok"] is False


_AUTO_NAV_ERROR = ('Page.goto: Timeout {ms}ms exceeded. — '
                   'navigating to "http://base.example", waiting until "load"')


def test_the_auto_navigation_step_waits_no_longer_than_its_cap(monkeypatch):
    """自动导航只是给后面的命令垫个底：base_url 是个不通的主机时最多等 AUTO_NAV_TIMEOUT_MS
    ——不让每个新会话都白等一个完整的导航超时；到点照样不计入批的 errors。上限转给了
    Playwright、由它到点报超时：报文说得出在等哪个加载阶段，不是一句空的「操作超时」。"""
    state, proxy = _wired(monkeypatch)
    _blackhole(monkeypatch, BASE)
    monkeypatch.setattr(executor, "AUTO_NAV_TIMEOUT_MS", 300)      # 缩短等待：用例不必真等
    report = _run([{"action": "get_title"}])
    assert report["ok"] and _actions(report) == ["navigate", "get_title"], report
    auto = report["steps"][0]
    assert auto["auto"] is True and auto["error"] == _AUTO_NAV_ERROR.format(ms=300), auto
    assert auto["hint"]["possible_cause"] == "目标页面在时限内没等到 wait_until 指定的加载阶段"
    assert "timeout" in auto["hint"]["suggestion"]                 # 对策里有「给 navigate 更长的 timeout」


def test_check_on_a_fresh_page_survives_an_unreachable_base_url(monkeypatch, tmp_path):
    """/check 在刚开出来的空白页上：base_url 打不开就在空白页上检验，不报「检验崩溃」。"""
    state, proxy = _wired(monkeypatch)
    monkeypatch.setattr(routes, "report_dir", lambda: str(tmp_path))
    _unreachable(monkeypatch, BASE)
    out = _post(routes.handle_check, {"type": "dom", "session_id": "s"})
    assert out["ok"] and _tab_urls(proxy) == ["about:blank"]

    _blackhole(monkeypatch, BASE)                                   # 不通的主机：到点就在空白页上检验
    monkeypatch.setattr(routes, "AUTO_NAV_TIMEOUT_MS", 300)
    out = _post(routes.handle_check, {"type": "dom", "session_id": "fresh"})
    assert out["ok"] and _tab_urls(proxy) == ["about:blank", "about:blank"], out


def test_the_auto_navigation_hands_its_cap_to_playwright_and_waits_only_for_the_load_event(monkeypatch):
    """自动导航把两样都转给了 Playwright：上限（timeout 就是 AUTO_NAV_TIMEOUT_MS）与
    wait_until=load——持续轮询的页面永远等不到 networkidle，垫个底不该被它拖满上限；load 时
    样式、脚本、图片已就位，紧跟着的读取命令不容易读到骨架屏。"""
    state, proxy = _wired(monkeypatch)
    seen = []
    original = fake_browser.Page.goto

    async def goto(self, url, wait_until=None, timeout=None):
        seen.append((wait_until, timeout))
        return await original(self, url, wait_until, timeout)

    monkeypatch.setattr(fake_browser.Page, "goto", goto)
    report = _run([{"action": "get_title"}])
    assert report["ok"] and seen == [("load", executor.AUTO_NAV_TIMEOUT_MS)]


def test_the_auto_navigation_inside_a_fallback_chain_is_capped_too(monkeypatch):
    """降级链里插入的自动导航与主循环同一个上限、同一种报文；不计入链的成败。"""
    state, proxy = _wired(monkeypatch)
    _blackhole(monkeypatch, BASE)
    monkeypatch.setattr(executor, "AUTO_NAV_TIMEOUT_MS", 200)
    report = _run([{"action": "wait_ms", "ms": 5000, "timeout": 100,
                    "if_error_then": [{"action": "get_title"}]}])
    assert _actions(report) == ["wait_ms", "navigate", "get_title"] and report["ok"], report
    assert report["steps"][1]["auto"] is True
    assert report["steps"][1]["data"]["error"] == _AUTO_NAV_ERROR.format(ms=200)   # 降级命令的失败记在 data 里


def test_the_step_limit_sits_above_the_auto_navigation_cap_in_both_paths(monkeypatch):
    """底层抛不出错误（连到点报超时都不会）时才轮到步骤时限：它是自动导航的上限加缓冲，主循环
    与降级链里同一条规则——降级链里不套降级命令 30 秒的下限，垫个底的一步不该把调用方拖上
    那么久。"""
    monkeypatch.setattr(timeouts, "STEP_BUFFER_MS", 100)
    monkeypatch.setattr(executor, "AUTO_NAV_TIMEOUT_MS", 200)
    monkeypatch.setattr(executor, "_FALLBACK_FLOOR_S", 5.0)         # 套了下限的话报的是 5000ms
    state, proxy = _wired(monkeypatch)
    _blackhole(monkeypatch, BASE, mute=True)
    report = _run([{"action": "get_title"}])
    assert report["ok"] and report["steps"][0]["error"] == "操作超时 (>300ms)", report
    report = _run([{"action": "switch_tab", "name": "nope",
                    "if_error_then": [{"action": "get_title"}]}])
    assert report["ok"] and _actions(report) == ["switch_tab", "navigate", "get_title"], report
    assert report["steps"][1]["auto"] is True and report["steps"][1]["error"] == "操作超时 (>300ms)", report


def test_a_fallback_command_still_gets_the_floor_an_auto_navigation_does_not(monkeypatch):
    """降级命令的时限不低于 _FALLBACK_FLOOR_S（这里缩到 0.5 秒）：命令自己的超时比它短，也等满
    下限——不套下限的只有服务插入的自动导航。"""
    monkeypatch.setattr(executor, "_FALLBACK_FLOOR_S", 0.5)
    state, proxy = _wired(monkeypatch)
    report = _run([{"action": "wait_ms", "ms": 5000, "timeout": 100,
                    "if_error_then": [{"action": "wait_ms", "ms": 5000, "timeout": 100}]}])
    assert _actions(report) == ["wait_ms", "wait_ms"] and report["ok"] is False
    assert report["steps"][1]["comment"].startswith("[降级]")
    assert report["steps"][1]["error"] == "操作超时 (>500ms)"      # 到步骤时限的失败记在 error 里


def test_the_cli_does_not_report_a_failed_auto_step_as_an_error(monkeypatch, capsys):
    """命令行：服务插入的自动导航失败不算调用方的失败——退出码是 0，stderr 也不该有
    「步骤失败」（summary 里已经说明了这一步没打开 base_url）。"""
    client.BrowserAgentClient._report_outcome({
        "ok": True, "summary": "执行了 2 步，1 步成功。 其中 1 步是服务插入的空白页自动导航…",
        "steps": [{"step": 1, "action": "navigate", "ok": False, "auto": True, "error": "net::ERR_CONNECTION_REFUSED"},
                  {"step": 2, "action": "get_title", "ok": True}]})
    err = capsys.readouterr().err
    assert "步骤" not in err and "失败" not in err
    client.BrowserAgentClient._report_outcome({
        "ok": False, "summary": "执行了 1 步，0 步成功。",
        "steps": [{"step": 1, "action": "get_title", "ok": False, "error": "boom"}]})
    assert "步骤 1 [get_title] 失败: boom" in capsys.readouterr().err
