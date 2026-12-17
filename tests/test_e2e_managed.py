"""E2E 回归标的（managed 模式）— 覆盖文档化命令面的真实浏览器全链路。

运行（需要浏览器环境）：
    RUN_E2E=1 pytest tests/test_e2e_managed.py -v
不打 RUN_E2E 时自动跳过（CI / 无浏览器环境不炸）。
覆盖面对照 docs/command-reference.md：导航/点击/表单/等待/DOM/感知/截图/
标签页/iframe/持久化/profile/断言/宏/check 套件/会话与守卫/站点经验/排队。
"""
import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

pytestmark = pytest.mark.skipif(not os.getenv("RUN_E2E"), reason="需要 RUN_E2E=1（真实浏览器）")

from e2e_helpers import (Service, fresh_home, cleanup_home, start_page_server,  # noqa: E402
                         ok_step, wait_active_batches, launched_service)

PAGE_PORT = 18701
SVC_PORT = 18702


@pytest.fixture(scope="module")
def pages():
    srv = start_page_server(PAGE_PORT)
    yield f"http://127.0.0.1:{PAGE_PORT}"
    srv.shutdown()


@pytest.fixture(scope="module")
def svc():
    home = fresh_home()
    s = Service(SVC_PORT, home, extra_args=[f"--url=http://127.0.0.1:{PAGE_PORT}"])
    s.start()
    yield s
    s.shutdown()
    cleanup_home(home)


# ── 导航与页面 ────────────────────────────────────────────

def test_navigate_attaches_summary(svc, pages):
    r = svc.run([{"action": "navigate", "url": pages}])
    d = ok_step(r, 0)
    assert "E2E 标的页" in d.get("title", "") or d.get("title") == "E2E 标的页"
    assert "page_summary" in d
    r2 = svc.run([{"action": "get_title"}, {"action": "get_url"}, {"action": "reload"}])
    assert r2["ok"]


# ── 点击（精确 → 语义）与自愈 ─────────────────────────────

def test_click_flavors_and_counter(svc, pages):
    svc.run([{"action": "navigate", "url": pages}])
    r = svc.run([
        {"action": "click", "selector": "#counter"},
        {"action": "click", "selector": "#counter"},
        {"action": "get_text", "selector": "#count"},
        {"action": "click_text", "text": "语义目标按钮"},
        {"action": "find_and_act", "description": "语义目标按钮", "act": "click"},
        # 选择器失效触发文字自愈（css 用 has-text 包装）
        {"action": "click", "selector": "button:has-text('计数')"},
    ])
    assert r["ok"], [s.get("error") for s in r["steps"] if not s["ok"]]
    assert ok_step(r, 2)["text"] == "2"


# ── 输入与表单 ────────────────────────────────────────────

def test_form_analyze_fill_select_check(svc, pages):
    svc.run([{"action": "navigate", "url": pages}])
    r = svc.run([
        {"action": "form_analyze", "form_selector": "#signup"},
        {"action": "fill_form", "fields": {"#phone": "13800138000", "#pwd": "s3cret"}},
        {"action": "type", "selector": "#phone", "text": "13900139000", "clear_first": True},
        {"action": "select", "selector": "#city", "value": "bj"},
        {"action": "check", "selector": "#agree"},
        {"action": "get_value", "selector": "#phone"},
        {"action": "is_checked", "selector": "#agree"},
    ])
    assert r["ok"], [s.get("error") for s in r["steps"] if not s["ok"]]
    fa = ok_step(r, 0)
    assert fa.get("fill_guide") or fa.get("fields") or fa.get("form")
    assert ok_step(r, 5)["value"] == "13900139000"
    assert ok_step(r, 6)["checked"] is True


# ── 等待家族 ──────────────────────────────────────────────

def test_wait_family(svc, pages):
    svc.run([{"action": "navigate", "url": pages}])
    r = svc.run([
        {"action": "wait_for", "selector": "#lazy", "state": "attached"},
        {"action": "smart_wait", "condition": "text_appears", "value": "异步内容出现", "timeout": 5000},
        {"action": "wait_for_text", "text": "异步内容出现"},
        {"action": "get_text", "selector": "#lazy"},
        {"action": "wait_ms", "ms": 50},
    ])
    assert r["ok"], [s.get("error") for s in r["steps"] if not s["ok"]]
    assert ok_step(r, 3)["text"] == "异步内容出现"


def test_watch_for_change_on_navigation(svc, pages):
    svc.run([{"action": "navigate", "url": pages}])
    r = svc.run([
        {"action": "click", "selector": "#next"},
        {"action": "watch_for_change", "timeout": 8000,
         "conditions": [{"type": "url_contains", "value": "/second"}]},
        {"action": "assert_url", "expected": "/second"},
    ])
    assert r["ok"], [s.get("error") for s in r["steps"] if not s["ok"]]


# ── DOM 读取 ──────────────────────────────────────────────

def test_dom_reads(svc, pages):
    svc.run([{"action": "navigate", "url": pages}])
    r = svc.run([
        {"action": "get_count", "selector": "#items li"},
        {"action": "get_attr", "selector": "#next", "attr": "href"},
        {"action": "get_html", "selector": "#count"},
        {"action": "is_visible", "selector": "#counter"},
        {"action": "is_enabled", "selector": "#counter"},
    ])
    assert r["ok"]
    assert ok_step(r, 0)["count"] == 5
    assert ok_step(r, 1)["value"].endswith("/second")


# ── 高级感知 ──────────────────────────────────────────────

def test_perception_layer(svc, pages):
    svc.run([{"action": "navigate", "url": pages}])
    r = svc.run([
        {"action": "get_a11y_tree"},
        {"action": "get_interactive_elements", "limit": 20},
        {"action": "get_page_summary"},
        {"action": "snapshot_dom"},
        {"action": "get_dom_diff"},
        {"action": "extract", "schema": {"title": "#main-title", "count": "#count"}},
    ])
    assert r["ok"], [s.get("error") for s in r["steps"] if not s["ok"]]
    a11y = ok_step(r, 0)
    assert a11y.get("tree") or a11y.get("nodes") or a11y
    ex = ok_step(r, 5)
    data = ex.get("data") or ex
    assert "标的" in str(data.get("title", ""))


# ── 截图 ──────────────────────────────────────────────────

def test_screenshots(svc, pages, tmp_path):
    svc.run([{"action": "navigate", "url": pages}])
    p1 = str(tmp_path / "full.png")
    p2 = str(tmp_path / "clip.png")
    r = svc.run([
        {"action": "screenshot", "path": p1, "full_page": True},
        {"action": "clip_screenshot", "selector": "#signup", "path": p2},
        {"action": "screenshot", "selector": "#counter"},
    ])
    assert r["ok"]
    assert os.path.isfile(p1) and os.path.getsize(p1) > 1000
    assert os.path.isfile(p2)


def test_clip_screenshot_default_path_is_report_dir(svc, pages):
    """clip_screenshot 不传 path：落报告目录（与执行报告同目录）并返回绝对路径——
    不写服务进程启动目录下的相对 temp/。"""
    svc.run([{"action": "navigate", "url": pages}])
    r = svc.run([{"action": "clip_screenshot", "selector": "#signup"}])
    clip = ok_step(r, 0)["path"]
    assert os.path.isabs(clip) and os.path.isfile(clip) and os.path.getsize(clip) > 100
    assert os.path.dirname(clip) == os.path.dirname(r["report_file"]), (clip, r["report_file"])
    assert os.path.basename(clip).startswith("clip_")


# ── 多标签页（多会话同名不撞键）──────────────────────────

def test_tabs_across_sessions(svc, pages):
    for sid in ("e2e-a", "e2e-b"):
        r = svc.run([
            {"action": "new_tab", "name": "work"},
            {"action": "navigate", "url": pages},
            {"action": "switch_tab", "name": "work"},
            {"action": "close_tab", "name": "work"},
        ], sid=sid)
        assert r["ok"], (sid, [s.get("error") for s in r["steps"] if not s["ok"]])
    svc.post("/session/stop", {"session_id": "e2e-a"})
    svc.post("/session/stop", {"session_id": "e2e-b"})


# ── iframe ────────────────────────────────────────────────

def test_iframe_switch(svc, pages):
    svc.run([{"action": "navigate", "url": pages}])
    r = svc.run([
        {"action": "switch_frame", "selector": "iframe#embed"},
        {"action": "get_text", "selector": "#iframe-title"},
        {"action": "click", "selector": "#if-btn"},
        {"action": "get_text", "selector": "#if-btn"},
        {"action": "switch_to_main_frame"},
        {"action": "get_text", "selector": "#main-title"},
    ])
    assert r["ok"], [s.get("error") for s in r["steps"] if not s["ok"]]
    assert "iframe 内部标题" in ok_step(r, 1)["text"]
    assert "已点" in ok_step(r, 3)["text"]
    assert "标的" in ok_step(r, 5)["text"]


# ── 状态持久化（落用户数据目录）──────────────────────────

def test_storage_persistence_to_user_home(svc, pages):
    svc.run([{"action": "navigate", "url": pages}])
    r = svc.run([
        {"action": "save_cookies"},
        {"action": "load_cookies"},
        {"action": "save_storage"},
    ])
    assert r["ok"], [s.get("error") for s in r["steps"] if not s["ok"]]
    home = svc.get("/status")["user_data_dir"]
    assert os.path.isfile(os.path.join(home, "cookies.json"))
    assert os.path.isfile(os.path.join(home, "state.json"))


def test_clear_storage_allowed_in_isolated_session(svc, pages):
    r = svc.post("/session/start", {"session_id": "iso-1"})
    assert r["ok"]
    svc.run([{"action": "navigate", "url": pages}], sid="iso-1")
    r2 = svc.run([{"action": "clear_storage"}], sid="iso-1")
    assert r2["ok"], r2["steps"][0]
    svc.post("/session/stop", {"session_id": "iso-1"})


# ── 认证 profile 全链路 ──────────────────────────────────

def test_profile_roundtrip(svc, pages):
    r = svc.run([
        {"action": "navigate", "url": pages},
        {"action": "save_profile", "name": "e2e-prof"},
        {"action": "has_profile", "name": "e2e-prof"},
        {"action": "list_profiles"},
        {"action": "load_profile", "name": "e2e-prof", "into": "new", "navigate": False},
        {"action": "delete_profile", "name": "e2e-prof"},
        {"action": "list_profiles"},
    ], sid="prof-e2e")
    assert r["ok"], [s.get("error") for s in r["steps"] if not s["ok"]]
    assert ok_step(r, 2)["exists"] is True
    assert ok_step(r, 3)["count"] >= 1
    assert ok_step(r, 6)["count"] == 0
    svc.post("/session/stop", {"session_id": "prof-e2e"})

    # 默认路径（into="new" + navigate）要真的导航到 profile 的 origin：这一步若用了一个
    # 不存在的名字，NameError 被吞进日志——默认路径没导航，响应却报成功
    prof_dir = os.path.join(svc.home, "profiles")
    os.makedirs(prof_dir, exist_ok=True)
    with open(os.path.join(prof_dir, "e2e-nav.json"), "w", encoding="utf-8") as f:
        json.dump({"name": "e2e-nav", "auth": {"origin": f"{pages}/second"},
                   "storage_state": {"cookies": [], "origins": []}}, f)
    r2 = svc.run([
        {"action": "load_profile", "name": "e2e-nav"},       # 默认：建隔离 context 并导航到 origin
        {"action": "get_url"},
        {"action": "delete_profile", "name": "e2e-nav"},
    ], sid="prof-e2e-nav")
    assert r2["ok"], [s.get("error") for s in r2["steps"] if not s["ok"]]
    # get_url 读的是 load_profile 刚开的那个页（它已经导航到 origin，不是空白页，不触发自动导航）
    assert [st["action"] for st in r2["steps"]] == ["load_profile", "get_url", "delete_profile"]
    assert ok_step(r2, 1)["url"].rstrip("/") == f"{pages}/second"
    svc.post("/session/stop", {"session_id": "prof-e2e-nav"})


# ── 站点经验闭环 ──────────────────────────────────────────

def test_site_patterns_closed_loop(svc, pages):
    host = "127.0.0.1"
    r = svc.run([
        {"action": "write_site", "domain": host, "patterns": ["测试页 /second 可直达"]},
        {"action": "read_site", "domain": pages},
        {"action": "navigate", "url": pages},
        {"action": "list_sites"},
    ])
    assert r["ok"], [s.get("error") for s in r["steps"] if not s["ok"]]
    assert ok_step(r, 1)["matched"] is True
    nav = r["steps"][2]["data"]
    assert nav.get("site_experience", {}).get("domain") == host
    assert any(p["domain"] == host for p in ok_step(r, 3)["patterns"])
    # 清理：该域经验删除
    r2 = svc.run([{"action": "delete_site", "domain": host}])
    assert r2["ok"]


# ── 断言 ──────────────────────────────────────────────────

def test_assertions(svc, pages):
    svc.run([{"action": "navigate", "url": pages}])
    r = svc.run([
        {"action": "assert_text", "selector": "#main-title", "expected": "标的"},
        {"action": "assert_url", "expected": "127.0.0.1"},
        {"action": "assert_visible", "selector": "#counter"},
        {"action": "fill", "selector": "#phone", "value": "13800000000"},
        {"action": "assert_value", "selector": "#phone", "expected": "13800000000"},
    ])
    assert r["ok"], [s.get("error") for s in r["steps"] if not s["ok"]]


# ── 宏 ────────────────────────────────────────────────────

def test_if_error_then_runs_after_a_failed_command(svc, pages):
    """命令自己报失败（这里是切到不存在的标签页）也走降级链：降级命令全部成功时批 ok。"""
    r = svc.run([{"action": "switch_tab", "name": "no-such-tab",
                  "if_error_then": [{"action": "navigate", "url": f"{pages}/second"}]},
                 {"action": "get_url"}], sid="fallback")
    assert r["ok"], r
    assert [s["action"] for s in r["steps"]] == ["switch_tab", "navigate", "get_url"]
    assert r["steps"][0]["ok"] is False and r["steps"][1]["comment"].startswith("[降级]")
    assert ok_step(r, 2)["url"].rstrip("/") == f"{pages}/second"


def test_macros(svc, pages):
    assert svc.post("/macro/save", {"name": "e2e-macro", "commands": [
        {"action": "navigate", "url": pages},
        {"action": "get_title"},
    ]})["ok"]
    r = svc.post("/macro/run", {"name": "e2e-macro"})
    assert r["ok"], r.get("summary")


# ── check 套件 ────────────────────────────────────────────

def test_check_suites(svc, pages):
    svc.run([{"action": "navigate", "url": pages}])
    for t in ("dom", "a11y"):
        r = svc.post("/check", {"type": t})
        assert r["ok"], (t, r.get("summary"))


# ── 会话模型与守卫 ────────────────────────────────────────

def test_user_session_and_guards(svc, pages):
    r = svc.post("/session/start", {"session_id": "shared-e2e", "context": "user"})
    assert r["ok"] and r["context_mode"] == "user"
    svc.run([{"action": "navigate", "url": pages}], sid="shared-e2e")
    # default 会话 + shared-e2e 共享 default context → 清除类操作被拒
    refusal = svc.post("/session/refresh", {"session_id": "shared-e2e"})
    assert refusal["ok"] is False and "共享" in refusal.get("error", "")
    r2 = svc.run([{"action": "clear_storage"}], sid="shared-e2e")
    assert r2["ok"] is False
    # isolated 会话不受影响
    svc.post("/session/start", {"session_id": "iso-guard", "context": "isolated"})
    r3 = svc.run([{"action": "get_title"}], sid="iso-guard")
    assert r3["ok"]
    # 关闭只影响自己
    stop = svc.post("/session/stop", {"session_id": "shared-e2e"})
    assert stop["ok"] and "browser_shutdown" not in stop
    svc.post("/session/stop", {"session_id": "iso-guard"})


def test_status_fields(svc):
    st = svc.get("/status")
    for key in ("browser_mode", "site_patterns", "user_data_dir", "sessions",
                "queue_timeout_sec", "idle_shutdown_sec", "version"):
        assert key in st, key
    assert st["browser_mode"] == "managed"


# ── 并行模型：跨会话真并行 / 同会话串行 ─────────────────

def test_parallel_batches_across_sessions(svc, pages):
    """两会话的长批并发执行：飞行中 active_batches ≥ 2（结构性并行证明），
    各自命令落在各自的页；墙钟兜住「登记了却在锁上排队」那一种倒退。"""
    import threading, time as _time
    wait_sec = 4.0
    results = {}

    def _batch(sid, page_url):
        results[sid] = svc.run([
            {"action": "navigate", "url": page_url},
            {"action": "wait_ms", "ms": int(wait_sec * 1000)},
            # 关键：等待期间另一会话在跑——之后读取的仍是本会话的页
            {"action": "get_text", "selector": "h1"},
        ], sid=sid)

    t0 = _time.monotonic()
    observed = {}
    obs = threading.Thread(target=lambda: observed.update(n=wait_active_batches(lambda: svc.get("/status"), n=2)),
                           daemon=True)
    obs.start()
    t1 = threading.Thread(target=_batch, args=("par-a", pages))
    t2 = threading.Thread(target=_batch, args=("par-b", pages + "/second"))
    t1.start(); t2.start(); t1.join(); t2.join()
    elapsed = _time.monotonic() - t0
    assert results["par-a"]["ok"] and results["par-b"]["ok"], \
        [ (k, [s.get("error") for s in v.get("steps", []) if not s.get("ok")]) for k, v in results.items() ]
    # 命中各自页面（隔离：等待后没被另一会话切走）
    text_a = next(s for s in results["par-a"]["steps"] if s["action"] == "get_text")["data"]["text"]
    text_b = next(s for s in results["par-b"]["steps"] if s["action"] == "get_text")["data"]["text"]
    assert "标的" in text_a and "第二页" in text_b
    # 确定性判据：飞行中同时存在 ≥2 个批（真并行）。墙钟的上下限之间要留够：两批各等
    # 4 秒，排队的话至少 8 秒、并行约 4 秒——上限取正中，两边各留 2 秒给机器负载
    obs.join(timeout=8)
    assert observed.get("n", 0) >= 2, "未观测到两批同时执行（退化为串行）"
    assert elapsed < wait_sec * 1.5, f"两批并发耗时 {elapsed:.2f}s——登记了却在排队，没有并行执行"
    svc.post("/session/stop", {"session_id": "par-a"})
    svc.post("/session/stop", {"session_id": "par-b"})


def test_same_session_batches_serialize(svc, pages):
    """同一会话的两个批串行：后批等待前批（页面状态有序变更）。"""
    import threading
    results = {}
    order = []

    def _batch(tag):
        results[tag] = svc.run([
            {"action": "navigate", "url": pages},
            {"action": "wait_ms", "ms": 600},
            {"action": "eval_js", "script": f"({tag!r})"},
        ], sid="serial-1")
        order.append(tag)

    t1 = threading.Thread(target=_batch, args=("first",))
    t2 = threading.Thread(target=_batch, args=("second",))
    t1.start()
    # 等 first 确实在执行再发 second：到达顺序靠观测，不靠睡一小会儿
    assert wait_active_batches(lambda: svc.get("/status"), 1, timeout=10) >= 1, "first 迟迟没有进入执行"
    t2.start(); t1.join(); t2.join()
    assert results["first"]["ok"] and results["second"]["ok"]
    assert order == ["first", "second"], "同会话批必须按到达顺序串行"
    svc.post("/session/stop", {"session_id": "serial-1"})


def test_tab_isolation_between_concurrent_sessions(svc, pages):
    """会话 A 切换/新建标签页，不影响会话 B 正在操作的页。"""
    import threading
    results = {}

    def _a():
        results["a"] = svc.run([
            {"action": "new_tab", "name": "extra"},
            {"action": "navigate", "url": pages + "/second"},
            {"action": "switch_tab", "name": "extra"},
            {"action": "get_text", "selector": "h1"},
        ], sid="iso-a")

    def _b():
        results["b"] = svc.run([
            {"action": "navigate", "url": pages},
            {"action": "wait_ms", "ms": 300},
            {"action": "get_text", "selector": "h1"},
        ], sid="iso-b")

    t1 = threading.Thread(target=_a); t2 = threading.Thread(target=_b)
    t1.start(); t2.start(); t1.join(); t2.join()
    assert results["a"]["ok"] and results["b"]["ok"], \
        [(k, [s.get("error") for s in v.get("steps", []) if not s.get("ok")]) for k, v in results.items()]
    text_b = next(s for s in results["b"]["steps"] if s["action"] == "get_text")["data"]["text"]
    assert "标的" in text_b, "会话 B 的页面被会话 A 的切页操作污染"
    svc.post("/session/stop", {"session_id": "iso-a"})
    svc.post("/session/stop", {"session_id": "iso-b"})


# ── eval_js / 媒体模式 ────────────────────────────────────

def test_eval_js_and_dom_hidden_content(svc, pages):
    svc.run([{"action": "navigate", "url": pages}])
    r = svc.run([
        {"action": "eval_js", "script": "document.querySelectorAll('#items li').length"},
        {"action": "eval_js", "script": "() => document.title", "selector": None},
        {"action": "eval_js", "script": "el => el.tagName", "selector": "#count"},
    ])
    assert r["ok"], [s.get("error") for s in r["steps"] if not s["ok"]]
    assert ok_step(r, 0)["value"] == 5
    assert ok_step(r, 2)["value"].lower() == "span"


# ── 并发专项：全局单锁 / 全局 active_tab 模型下会出事的场景 ──────

def test_concurrent_watch_survives_churn(svc, pages):
    """杀手场景：会话 A 点击后 watch 页面变化，期间会话 B 高频导航/切页——
    A 的 watch 与后续读取必须仍落在 A 自己的页上。"""
    import threading
    results = {}

    def _a():
        results["a"] = svc.run([
            {"action": "navigate", "url": pages},
            {"action": "click", "selector": "#next"},
            {"action": "watch_for_change", "timeout": 6000,
             "conditions": [{"type": "url_contains", "value": "/second"}]},
            {"action": "get_url"},
            {"action": "get_text", "selector": "#second-title"},
        ], sid="watch-a")

    def _b():
        for _ in range(4):
            svc.run([
                {"action": "navigate", "url": pages + "/second"},
                {"action": "new_tab", "name": "churn"},
                {"action": "switch_tab", "name": "churn"},
                {"action": "close_tab", "name": "churn"},
            ], sid="churn-b")
        results["b"] = {"done": True}

    t1 = threading.Thread(target=_a); t2 = threading.Thread(target=_b)
    t1.start(); t2.start(); t1.join(); t2.join()
    a = results["a"]
    assert a["ok"], [s.get("error") for s in a["steps"] if not s["ok"]]
    url = next(s for s in a["steps"] if s["action"] == "get_url")["data"]["url"]
    text = next(s for s in a["steps"] if s["action"] == "get_text")["data"]["text"]
    assert "/second" in url, f"A 的 watch/读取被 B 的并发操作污染: {url}"
    assert "第二页" in text
    svc.post("/session/stop", {"session_id": "watch-a"})
    svc.post("/session/stop", {"session_id": "churn-b"})


def test_concurrent_perception_cache_isolation(svc, pages):
    """两会话并发调用 get_interactive_elements：各自命中各自的缓存与数量。"""
    import threading
    results = {}

    def _hit(sid, url):
        r = svc.run([
            {"action": "navigate", "url": url},
            {"action": "get_interactive_elements"},
            {"action": "get_interactive_elements"},  # 第二次应命中本页缓存
        ], sid=sid)
        results[sid] = r

    t1 = threading.Thread(target=_hit, args=("pc-a", pages))
    t2 = threading.Thread(target=_hit, args=("pc-b", pages + "/second"))
    t1.start(); t2.start(); t1.join(); t2.join()
    for sid, expect_gt in (("pc-a", 4), ("pc-b", -1)):
        r = results[sid]
        assert r["ok"], (sid, [s.get("error") for s in r["steps"] if not s["ok"]])
        steps = [s for s in r["steps"] if s["action"] == "get_interactive_elements"]
        first, second = steps[0]["data"], steps[1]["data"]
        assert second.get("cached") is True, f"{sid} 第二次读取未命中缓存"
        assert first["total"] == second["total"]
        if expect_gt > 0:
            assert first["total"] >= expect_gt
    # 主页元素多于第二页——数量确实来自各自的页
    a_total = [s for s in results["pc-a"]["steps"] if s["action"] == "get_interactive_elements"][0]["data"]["total"]
    b_total = [s for s in results["pc-b"]["steps"] if s["action"] == "get_interactive_elements"][0]["data"]["total"]
    assert a_total > b_total
    svc.post("/session/stop", {"session_id": "pc-a"})
    svc.post("/session/stop", {"session_id": "pc-b"})


def test_concurrent_iframe_isolation(svc, pages):
    """A 进 iframe 操作，B 并发读主页——各自的帧上下文互不串。"""
    import threading
    results = {}

    def _a():
        results["a"] = svc.run([
            {"action": "navigate", "url": pages},
            {"action": "switch_frame", "selector": "iframe#embed"},
            {"action": "wait_ms", "ms": 400},
            {"action": "get_text", "selector": "#iframe-title"},
            {"action": "switch_to_main_frame"},
        ], sid="fr-a")

    def _b():
        results["b"] = svc.run([
            {"action": "navigate", "url": pages},
            {"action": "wait_ms", "ms": 200},
            {"action": "get_text", "selector": "#main-title"},
        ], sid="fr-b")

    t1 = threading.Thread(target=_a); t2 = threading.Thread(target=_b)
    t1.start(); t2.start(); t1.join(); t2.join()
    assert results["a"]["ok"] and results["b"]["ok"], \
        [(k, [s.get("error") for s in v.get("steps", []) if not s.get("ok")]) for k, v in results.items()]
    text_a = next(s for s in results["a"]["steps"] if s["action"] == "get_text")["data"]["text"]
    text_b = next(s for s in results["b"]["steps"] if s["action"] == "get_text")["data"]["text"]
    assert "iframe 内部标题" in text_a, "A 的帧上下文被 B 污染"
    assert "标的" in text_b
    svc.post("/session/stop", {"session_id": "fr-a"})
    svc.post("/session/stop", {"session_id": "fr-b"})


def test_control_op_serializes_with_batch(svc, pages):
    """控制操作与会话批的正确互斥：不插队（等批完成或忙时拒绝）、绝不破坏在途批。

    4s 批 < 10s 控制时限 → stop 等待后成功（本测试验证此路径 + 批完好）；
    忙时拒绝路径由单元测试覆盖（锁超时语义）。
    """
    import threading, time as _t
    done = {}

    def _long():
        done["batch"] = svc.run([
            {"action": "navigate", "url": pages},
            {"action": "wait_ms", "ms": 4000},
        ], sid="busy-1")

    t = threading.Thread(target=_long); t.start()
    # 等批确实在执行再发控制操作：靠观测，不靠睡一小会儿
    assert wait_active_batches(lambda: svc.get("/status"), 1, timeout=10) >= 1, "批迟迟没有进入执行"
    t0 = _t.monotonic()
    stop = svc.post("/session/stop", {"session_id": "busy-1"})
    stop_elapsed = _t.monotonic() - t0
    t.join()
    # 批完好——控制操作绝不腰斩在途批
    assert done["batch"]["ok"], "在途批被控制操作破坏"
    # stop 要么等批结束后成功（不插队），要么忙时拒绝；二者必居其一且都不许是"立即插队成功"
    if stop["ok"]:
        assert stop_elapsed >= 2.0, f"stop 在 {stop_elapsed:.2f}s 内完成——插队了（应在批结束后才拿到锁）"
    else:
        assert "忙" in stop.get("error", ""), stop
        svc.post("/session/stop", {"session_id": "busy-1"})
    assert svc.get("/status")["active_batches"] == 0


def test_active_tab_sync_across_batches(svc, pages):
    """批 1 里 new_tab 后不切回——该会话下个批从新页继续；空白页触发 auto-navigate。"""
    svc.post("/session/start", {"session_id": "sync-1"})
    r1 = svc.run([
        {"action": "navigate", "url": pages},
        {"action": "new_tab", "name": "leftover"},   # 新页成为会话落点（about:blank）
    ], sid="sync-1")
    assert r1["ok"]
    # 批 2 不带 navigate：auto-navigate 应作用于**新页**（锁内重钉的验证）
    r2 = svc.run([{"action": "get_url"}], sid="sync-1")
    assert r2["ok"], r2["steps"][0]
    assert r2["steps"][0]["data"]["url"].startswith("http"), \
        f"新页未被 auto-navigate（读到 {r2['steps'][0]['data'].get('url')}）"
    svc.post("/session/stop", {"session_id": "sync-1"})


def test_concurrent_site_writes(svc, pages):
    """并发 20 个 write_site 同域名：全部成功、无损坏、条目数正确（写锁验证）。"""
    import threading
    outs = []

    def _w(i):
        outs.append(svc.post("/site", {"domain": "parallel.test",
                                      "patterns": [f"并发条目 {i}"]}))

    threads = [threading.Thread(target=_w, args=(i,)) for i in range(20)]
    for t in threads: t.start()
    for t in threads: t.join()
    assert all(o["ok"] for o in outs), [o for o in outs if not o["ok"]][:2]
    r = svc.run([{"action": "read_site", "domain": "parallel.test"}])
    content = next(s for s in r["steps"] if s["action"] == "read_site")["data"]["content"]
    assert content.count("并发条目") == 20, f"条目数 {content.count('并发条目')} ≠ 20（写入丢失/损坏）"
    assert svc.run([{"action": "delete_site", "domain": "parallel.test"}])["ok"]


# ── 惰性建页：启动不开标签页，第一条用到页面的命令才开 ──────────────

LAZY_SVC_PORT = 18703


def _wait_browser_active(s: Service, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        st = s.get("/status")
        if st.get("browser_active"):
            return st
        time.sleep(0.2)
    raise AssertionError(f"浏览器未在 {timeout:.0f}s 内就绪：{st}")


def _open_tabs(s: Service, sid: str) -> list:
    """服务此刻注册着的全部页面键（经不用页的 get_session_context 读，它自己不会开页）。"""
    return ok_step(s.run([{"action": "get_session_context"}], sid=sid), 0)["open_tabs"]


def test_starting_the_service_opens_no_tab(pages):
    """managed 启动：浏览器起来了，但一个标签页都没有。只用得到文件的命令批照样不开。"""
    with launched_service(LAZY_SVC_PORT, pages, prefix="ba-lazy-start-") as s:
        st = _wait_browser_active(s)
        assert st["current_url"] is None                     # 浏览器在跑，没有任何页面
        assert s.run([{"action": "list_sites"}], sid="lazy-quiet")["ok"]
        assert _open_tabs(s, "lazy-quiet") == []
        listed = ok_step(s.run([{"action": "list_user_tabs"}]), 0)
        assert listed["count"] == 0 and listed["tabs"] == []  # default context 里没有页


def test_the_first_page_command_opens_exactly_one_tab(pages):
    with launched_service(LAZY_SVC_PORT, pages, prefix="ba-lazy-first-") as s:
        r = s.run([{"action": "get_title"}, {"action": "get_url"}], sid="lazy-work")
        assert r["ok"], [st.get("error") for st in r["steps"] if not st["ok"]]
        # 第一步是空白页的自动导航；整个浏览器里只有这一页
        assert [st["action"] for st in r["steps"]] == ["navigate", "get_title", "get_url"]
        assert ok_step(r, 2)["url"].rstrip("/") == pages
        assert _open_tabs(s, "lazy-work") == ["lazy-work"]
        # 同一会话的下一个批：接着用这一页，不再导航
        again = s.run([{"action": "get_url"}], sid="lazy-work")
        assert [st["action"] for st in again["steps"]] == ["get_url"]
        assert ok_step(again, 0)["url"].rstrip("/") == pages
        assert _open_tabs(s, "lazy-work") == ["lazy-work"]


def test_new_tab_as_the_first_command_opens_that_tab_only(pages):
    """批里自己开页的命令排在最前面时，会话不再另开「自己那一页」。"""
    with launched_service(LAZY_SVC_PORT, pages, prefix="ba-lazy-tab-") as s:
        r = s.run([{"action": "new_tab", "name": "work"},
                   {"action": "navigate", "url": pages}], sid="lazy-tab")
        assert r["ok"], [st.get("error") for st in r["steps"] if not st["ok"]]
        assert _open_tabs(s, "lazy-tab") == ["lazy-tab::work"]


# ── 网络记录：接口调用实时可读；HAR 文件只由 default context 写 ──────────

HAR_SVC_PORT = 18741


def test_network_calls_are_readable_live_and_the_default_context_writes_the_har(pages):
    """配置 record_har_path 之后：页面开着时 analyze_network 就能读到接口调用（default context
    里的页也一样）；服务关闭、default context 关掉时 HAR 文件落盘。"""
    home = fresh_home("ba-har-home-")
    har = os.path.join(home, "rec", "net.har")
    with open(os.path.join(home, "browser_agent.yaml"), "w", encoding="utf-8") as f:
        f.write("browser:\n  record_har_path: " + json.dumps(har) + "\n")
    s = Service(HAR_SVC_PORT, home, extra_args=[f"--url={pages}"])
    try:
        s.start()
        r = s.run([{"action": "navigate", "url": pages},
                   {"action": "eval_js", "script": "fetch('/api/ping').then(r => r.status)"},
                   {"action": "wait_ms", "ms": 300},
                   {"action": "analyze_network"}], sid="default")
        assert r["ok"], [st.get("error") for st in r["steps"] if not st["ok"]]
        assert ok_step(r, 1)["value"] == 200
        live = ok_step(r, 3)
        assert live["source"] == "live" and any(c["url"].endswith("/api/ping") for c in live["api_calls"]), live
        assert not os.path.exists(har)                         # context 还开着：文件还没落盘
    finally:
        s.shutdown()
    try:
        with open(har, "r", encoding="utf-8") as f:
            urls = [e["request"]["url"] for e in json.load(f)["log"]["entries"]]
        assert any(url.endswith("/api/ping") for url in urls), urls
    finally:
        cleanup_home(home)


def test_shutdown_drains_inflight_batch(pages):
    """关停排水：批执行中收到 shutdown → 批先完成（响应正常返回），服务随后退出。"""
    from e2e_helpers import Service, fresh_home, cleanup_home
    home = fresh_home("ba-drain-")
    s = Service(18771, home, extra_args=[f"--url={pages}"])
    s.start()
    import threading
    result = {}
    def _batch():
        result["r"] = s.run([
            {"action": "navigate", "url": pages},
            {"action": "wait_ms", "ms": 2000},
            {"action": "get_title"},
        ], sid="drain-1")
    t = threading.Thread(target=_batch); t.start()
    import time as _t; _t.sleep(0.8)
    s.post("/shutdown", {"instance_id": s.get("/status")["instance_id"]})
    t.join(timeout=30)
    assert result.get("r", {}).get("ok") is True, f"在途批被关停腰斩: {result}"
    try:
        s.proc.wait(timeout=10)
        exited = True
    except Exception:
        exited = False
        s.proc.kill()
    assert exited, "关停后进程未退出"
    cleanup_home(home)
