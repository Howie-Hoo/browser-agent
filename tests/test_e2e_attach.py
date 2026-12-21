"""E2E — attach 模式真机验证（CDP 附着真实 Chrome）。

运行：
    RUN_E2E=1 pytest tests/test_e2e_attach.py -v

方案：用真实 Chrome 二进制 + 临时 user-data-dir + --remote-debugging-port=0
（Chrome 自动分配端口并把 DevToolsActivePort 写进该目录——正是 attach 解析
所读的机制），完整走「发现 → 偏好 → 连接 → user/isolated 会话 → 守卫 →
断开不杀浏览器 → 重连」。不触碰用户日常 Chrome 的真实 profile。
"""
import json
import os
import sys
import time

import httpx
import pytest
import re

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

pytestmark = pytest.mark.skipif(not os.getenv("RUN_E2E"), reason="需要 RUN_E2E=1（真实浏览器）")

from e2e_helpers import (Service, fresh_home, cleanup_home, start_page_server,  # noqa: E402
                         ok_step, run_cli, wait_active_batches, find_chrome, spawn_chrome, stop_chrome,
                         log_tail)

@pytest.fixture(scope="module")
def pages():
    srv = start_page_server(18711)
    yield "http://127.0.0.1:18711"
    srv.shutdown()


@pytest.fixture(scope="module")
def chrome():
    """临时 profile 的真实 Chrome（自管端口，DevToolsActivePort 落在 profile 目录）。"""
    if not find_chrome():
        pytest.skip("本机无可用 Chromium 系浏览器")
    c = spawn_chrome("ba-attach-profile-")
    yield c
    stop_chrome(c)


# 并发那支用例里导航的 timeout（毫秒）。等待上限不是断言：慢无妨，起不来才失败。重负载的
# runner（macOS runner 只有 3 核，跑 E2E 时负载均值到两位数）上，浏览器起新进程与页面里的
# 求值都以十秒计——两个会话同时开页时后开的一页要等浏览器新起渲染进程，缺省 30 秒的导航
# 超时会偶发不够。按命令放宽，这一套服务的配置不动（其余用例用的就是缺省值）
SLOW_RUNNER_NAVIGATE_TIMEOUT_MS = 90000
# 并发批的客户端超时：要盖过「开页（没有步骤时限）+ 一步导航的时限（上面的超时 + 8 秒）」
CONCURRENT_BATCH_CLIENT_TIMEOUT_SEC = SLOW_RUNNER_NAVIGATE_TIMEOUT_MS / 1000 + 30


@pytest.fixture(scope="module")
def svc(chrome, pages):
    home = fresh_home("ba-attach-home-")
    s = Service(18712, home,
                extra_args=["--attach", f"--attach-dir={chrome['dir']}", f"--url={pages}"])
    s.start()
    yield s
    s.shutdown()
    cleanup_home(home)


# ── 连接与状态 ────────────────────────────────────────────

def _devtools(chrome: dict, method: str, path: str) -> list:
    """测试自己的观测 / 造景手段：直接走 Chrome 的 DevTools HTTP 接口，不经服务。"""
    c = httpx.Client(timeout=10, proxy=None)
    try:
        return getattr(c, method)(f"http://127.0.0.1:{chrome['port']}{path}").json()
    finally:
        c.close()


def _browser_tabs(chrome: dict) -> list:
    """这台浏览器里此刻开着的全部标签页（DevTools 的 /json/list，各个 context 的都算，
    只要 page 类目标）——「有没有多开出一页」以它为准。"""
    return [t for t in _devtools(chrome, "get", "/json/list") if t.get("type") == "page"]


def _open_user_tab(chrome: dict, pages: str, name: str) -> str:
    """在用户浏览器里开一个标题独一无二的标签页，返回它的地址。它是「用户自己打开的
    页」——不经服务，也不在服务注册；用例自己开自己要的页，不依赖同模块别的用例留下
    过什么。等它的标题出来再返回（按标题指认要读得到标题）。"""
    url = f"{pages}/second?title={name}"
    _devtools(chrome, "put", f"/json/new?{url}")
    deadline = time.time() + 20
    while time.time() < deadline:
        if [t for t in _browser_tabs(chrome) if t.get("url") == url and t.get("title") == name]:
            return url
        time.sleep(0.2)
    raise AssertionError(f"标签页 {url} 未在 20s 内带上标题")


def _cold_attach_sec() -> float:
    """服务端做一次冷连接（CDP 附着，含等用户点授权）最长等多久：读的与服务端是同一个
    环境变量 BROWSER_AGENT_CONNECT_TIMEOUT_MS，默认 120 秒。"""
    try:
        return int(os.getenv("BROWSER_AGENT_CONNECT_TIMEOUT_MS", "120000")) / 1000.0
    except ValueError:
        return 120.0


def _browser_connected(s: Service) -> bool:
    """/status 说浏览器已经连上；问不到按没连上算（预算只会多给，不会少给）。"""
    try:
        return s.get("/status", timeout=5).get("browser_active") is True
    except Exception:
        return False


def _wait_for_title(s: Service, title: str, timeout: float = 30.0) -> None:
    """等服务这边同步到这一页、并且读得到它的标题，再往下走。测试自己开的页在 DevTools
    那边有标题，不代表服务这边已经读得到——刚开出来就按标题指认，偶发认不到。list_user_tabs
    只读，不开页。

    服务还没连上浏览器时（attach 惰性连接），第一个请求先做冷连接，服务端最长等
    BROWSER_AGENT_CONNECT_TIMEOUT_MS。这一下的客户端超时要盖过它：短了的话，慢 runner 上
    看到的只是测试自己的 ReadTimeout，而不是服务端的结论（连上了，或连不上、为什么）。
    已经连上了就不加这段预算，真读不到标题时 30 秒就暴露。读不到标题时带上服务日志末尾
    ——冷连接卡在哪一步，日志里分得清。"""
    budget = timeout + (0.0 if _browser_connected(s) else _cold_attach_sec())
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        try:
            listed = ok_step(s.run([{"action": "list_user_tabs"}], sid="title-probe",
                                   timeout=max(1.0, deadline - time.monotonic())), 0)
        except httpx.TimeoutException as e:        # 整个预算等完还没有回应
            raise AssertionError(f"服务在 {budget:.0f}s 内没有回应 list_user_tabs：{e!r}\n"
                                 + log_tail(s.home, s.port, 60)) from e
        if any(t.get("title") == title for t in listed["tabs"]):
            return
        time.sleep(0.3)
    raise AssertionError(f"服务在 {budget:.0f}s 内读不到标题 {title!r}\n" + log_tail(s.home, s.port, 60))


# ── 连接与状态 ────────────────────────────────────────────

def test_connecting_leaves_the_users_tabs_untouched(svc, chrome):
    """attach：连接（= browser-agent-client start 做的事）只多出一条 CDP 连接，不在
    用户的浏览器里开标签页。本用例必须排在本模块所有会开页的用例之前。"""
    before = _browser_tabs(chrome)
    assert svc.get("/status")["browser_active"] is False          # 惰性连接：还没连
    assert svc.post("/session/start", {"session_id": "default", "context": "user"})["ok"]
    st = svc.get("/status")
    assert st["browser_active"] is True and st["current_url"] is None
    r = svc.run([{"action": "list_user_tabs"}])                    # 不用页的命令批
    assert r["ok"] and len(_browser_tabs(chrome)) == len(before)
    tabs = _step_by_action(r, "list_user_tabs")["data"]["tabs"]
    assert len(tabs) == len(before) and not any(t["managed"] for t in tabs)


def test_attach_mode_status(svc, chrome, pages):
    # attach 惰性连接：首个请求才真正连浏览器
    assert svc.run([{"action": "get_title"}], sid="att-boot")["ok"]
    st = svc.get("/status")
    assert st["browser_mode"] == "attach"
    assert st["browser_active"] is True
    att = st.get("attach") or {}
    assert att.get("browser_dir") == chrome["dir"]
    assert str(chrome["port"]) in (att.get("endpoint") or "")


# ── user 会话：真实 profile 上下文 + 登录态共享语义 ────────

def test_user_session_shares_context_like_login_state(svc, pages):
    # 会话 A 在 user context 写 cookie（context=user → 共享 default context）
    r = svc.run([
        {"action": "navigate", "url": pages},
        {"action": "eval_js",
         "script": "document.cookie='attach_e2e=yes;path=/'"},
    ], sid="att-a", context="user")
    assert r["ok"], [s.get("error") for s in r["steps"] if not s["ok"]]
    # 会话 B（另一 user 会话）在同一 default context → 能读到（= 登录态免费的本质）
    r2 = svc.run([
        {"action": "navigate", "url": pages},
        {"action": "eval_js", "script": "document.cookie"},
    ], sid="att-b", context="user")
    assert r2["ok"]
    assert "attach_e2e=yes" in ok_step(r2, 1)["value"]
    # isolated 会话（incognito）读不到 → 隔离双向成立
    svc.post("/session/start", {"session_id": "att-iso", "context": "isolated"})
    r3 = svc.run([
        {"action": "navigate", "url": pages},
        {"action": "eval_js", "script": "document.cookie"},
    ], sid="att-iso")
    assert r3["ok"]
    assert "attach_e2e" not in ok_step(r3, 1)["value"]


def test_user_session_full_flow(svc, pages):
    r = svc.run([
        {"action": "navigate", "url": pages},
        {"action": "get_page_summary"},
        {"action": "find_and_act", "description": "计数", "act": "click"},
        {"action": "get_text", "selector": "#count"},
        {"action": "new_tab", "name": "t1"},
        {"action": "navigate", "url": pages + "/second"},
        {"action": "switch_tab", "name": "t1"},
        {"action": "close_tab", "name": "t1"},
    ], sid="att-flow")
    assert r["ok"], [s.get("error") for s in r["steps"] if not s["ok"]]
    assert ok_step(r, 3)["text"] == "1"
    svc.post("/session/stop", {"session_id": "att-flow"})


def test_a_page_that_stops_producing_frames_is_still_clickable(svc, pages):
    """页面不出帧时真实点击不等 Playwright 的稳定检查（它靠动画帧），按坐标发鼠标事件——点得到，
    也说明走了这条路。（attach 模式下后台标签页其实照常出帧：Playwright 连着时每个标签页都自报
    可见；不出帧是少见的事，这里把主世界的 requestAnimationFrame 换掉来造。）"""
    r = svc.run([
        {"action": "navigate", "url": pages},
        {"action": "eval_js", "script": "window.requestAnimationFrame = () => 0; 1"},
        {"action": "find_and_act", "description": "计数", "act": "click", "timeout": 10000},
        {"action": "get_text", "selector": "#count"},
    ], sid="att-frames")
    assert r["ok"], [s.get("error") for s in r["steps"] if not s["ok"]]
    assert ok_step(r, 2)["action_result"]["note"].startswith("页面当前不出帧") and ok_step(r, 3)["text"] == "1"


# ── 守卫：用户上下文拒绝清除 ───────────────────────────────

def test_guards_in_user_context(svc, pages):
    svc.post("/session/start", {"session_id": "att-g", "context": "user"})
    svc.run([{"action": "navigate", "url": pages}], sid="att-g")
    ref = svc.post("/session/refresh", {"session_id": "att-g"})
    assert ref["ok"] is False and ("用户" in ref.get("error", "") or "attach" in ref.get("error", ""))
    r = svc.run([{"action": "clear_storage"}], sid="att-g")
    assert r["ok"] is False
    svc.post("/session/stop", {"session_id": "att-g"})


# ── 并行：共享 default context 的两会话并发 ──────────────

def _concurrent_failure_report(svc, chrome: dict, results: dict) -> str:
    """并发用例失败时的现场：两批各自的步骤与耗时、那一刻的 /status 与浏览器里的页、服务日志
    末尾——分得出「建页慢」「导航发出后卡」「多出了页」。临时 HOME 随夹具收尾就删，
    所以在这里带出来。现场取不到就如实写取不到，不让它盖住真正的失败。"""
    def _safely(label, read):
        try:
            return f"{label}：{read()}"
        except Exception as e:                                   # noqa: BLE001
            return f"{label}：（取不到：{e}）"
    batches = {sid: [(s["action"], s.get("duration_ms"), s.get("ok")) for s in r.get("steps", [])]
               for sid, r in results.items()}
    return "\n".join([
        f"两批的步骤（动作, 毫秒, 是否成功）：{batches}",
        _safely("/status", lambda: {k: v for k, v in svc.get("/status").items()
                                    if k in ("browser_active", "active_batches", "attach")}),
        _safely("浏览器里的页", lambda: [(t.get("type"), t.get("url")) for t in _browser_tabs(chrome)]),
        "--- 服务日志末尾 ---\n" + log_tail(svc.home, svc.port, 80),
    ])


def test_concurrent_user_sessions_share_context(svc, chrome, pages):
    """attach 下两个 user 会话（同一真实 profile context）并发执行——
    并行以 active_batches ≥ 2 为确定性判据；登录态共享（cookie 互通）。

    两批的第一条命令各自开页，两个标签页是同时建的。读 cookie 放在两批都写完之后：
    并发批里边写边读的话，读到的是不是双方的取决于当时的调度——机器一慢就是偶发失败。"""
    import threading
    results = {}

    def _write(sid, marker):
        results[sid] = svc.run([
            {"action": "navigate", "url": pages, "timeout": SLOW_RUNNER_NAVIGATE_TIMEOUT_MS},
            {"action": "eval_js", "script": f"document.cookie='c_{marker}=1;path=/'"},
            {"action": "wait_ms", "ms": 1200},         # 等待期间另一会话在跑
        ], sid=sid, context="user", timeout=CONCURRENT_BATCH_CLIENT_TIMEOUT_SEC)

    observed = {}
    obs = threading.Thread(target=lambda: observed.update(n=wait_active_batches(lambda: svc.get("/status"), n=2)),
                           daemon=True)
    obs.start()
    t1 = threading.Thread(target=_write, args=("cu-a", "a"))
    t2 = threading.Thread(target=_write, args=("cu-b", "b"))
    t1.start(); t2.start(); t1.join(); t2.join()
    obs.join(timeout=8)
    assert observed.get("n", 0) >= 2, "未观测到两会话批同时执行（退化为串行）"
    if not all(r["ok"] for r in results.values()):
        pytest.fail("并发批没过：" + _concurrent_failure_report(svc, chrome, results))
    for sid in ("cu-a", "cu-b"):
        # 共享 context：各自页面上都读得到双方写的 cookie（会话已存在，context 参数不再生效）
        r = svc.run([{"action": "eval_js", "script": "document.cookie"}], sid=sid)
        vals = str(ok_step(r, 0)["value"])
        assert "c_a=1" in vals and "c_b=1" in vals, f"{sid} 未看到双方 cookie（共享登录态失效）"
        svc.post("/session/stop", {"session_id": sid})


# ── 用户标签页收养（明确要求时的例外通道）────────────────

def _step_by_action(report, action):
    return next(s for s in report["steps"] if s["action"] == action)


def test_adopt_user_tab_flow(svc, chrome, pages):
    r = svc.run([{"action": "list_user_tabs"}])
    assert r["ok"]
    tabs = _step_by_action(r, "list_user_tabs")["data"]["tabs"]
    assert tabs, "Chrome 初始 about:blank 页应可见"
    # 收养一个非服务自建的页（Chrome 自启的 about:blank）
    idx = next(i for i, t in enumerate(tabs) if not t["managed"])
    r2 = svc.run([
        {"action": "adopt_tab", "index": idx, "name": "my-tab"},
        {"action": "eval_js", "script": "1+1"},
        {"action": "get_url"},
    ], sid="adopt-e2e")
    assert r2["ok"], [s.get("error") for s in r2["steps"] if not s["ok"]]
    assert _step_by_action(r2, "eval_js")["data"]["value"] == 2
    # 会话关闭 → 收养页只注销、绝不关闭（Chrome 进程与该页都健在）
    svc.post("/session/stop", {"session_id": "adopt-e2e"})
    assert chrome["proc"].poll() is None
    r3 = svc.run([{"action": "list_user_tabs"}])
    assert r3["ok"]
    urls = [t["url"] for t in _step_by_action(r3, "list_user_tabs")["data"]["tabs"]]
    assert any(u.startswith("about:blank") for u in urls), "用户标签页不应被关闭"


def test_adopting_an_existing_tab_opens_nothing_and_navigates_nowhere(svc, chrome, pages):
    """用户已经打开目标页：按地址 / 标题关键词指认后直接在它上面干活——不开新标签页，
    也不替它导航。收养只管这一批：批一结束那一页就与会话脱钩，同一会话下一个批没有
    再指认时另开自己的一页（不落在用户的那一页上），再指认一次才回到它上面。"""
    second = _open_user_tab(chrome, pages, "adopt-me")
    _wait_for_title(svc, "adopt-me")
    before = len(_browser_tabs(chrome))
    commands = [{"action": "adopt_tab", "title": "adopt-me"}, {"action": "get_url"}, {"action": "get_title"}]
    r = svc.run(commands, sid="adopt-keyword")
    # 失败时带上服务当时看到的标签页清单：分得清是「这一页还没进服务的页面列表」还是「进了、标题是空的」
    assert r["ok"], [s.get("error") for s in r["steps"] if not s["ok"]] + [r["steps"][0].get("data", {}).get("tabs")]
    assert [s["action"] for s in r["steps"]] == ["adopt_tab", "get_url", "get_title"]   # 没有自动导航
    assert ok_step(r, 1)["url"] == second and ok_step(r, 2)["title"] == "adopt-me"
    assert len(_browser_tabs(chrome)) == before                            # 一个新标签页都没开

    r2 = svc.run([{"action": "get_url"}], sid="adopt-keyword")           # 下一个批：没有再指认
    assert r2["ok"] and _step_by_action(r2, "get_url")["data"]["url"] != second, r2
    assert len(_browser_tabs(chrome)) == before + 1                       # 会话自己开了一页
    assert any(t["url"] == second for t in _browser_tabs(chrome))        # 用户的那一页原样留着

    r3 = svc.run(commands, sid="adopt-keyword")                          # 再指认一次：回到它上面，不多开
    assert r3["ok"] and _step_by_action(r3, "get_url")["data"]["url"] == second
    assert len(_browser_tabs(chrome)) == before + 1


def test_adopt_by_url_and_by_index(svc, chrome, pages):
    target = _open_user_tab(chrome, pages, "by-url")
    r = svc.run([{"action": "adopt_tab", "url": "?title=by-url"}, {"action": "get_url"}], sid="adopt-url")
    assert r["ok"], [s.get("error") for s in r["steps"] if not s["ok"]]
    assert ok_step(r, 1)["url"] == target
    listed = ok_step(svc.run([{"action": "list_user_tabs"}]), 0)["tabs"]
    idx = next(t["index"] for t in listed if t["url"] == target)
    r2 = svc.run([{"action": "adopt_tab", "index": idx}, {"action": "get_title"}], sid="adopt-index")
    assert r2["ok"] and ok_step(r2, 1)["title"] == "by-url"


def test_a_keyword_matching_several_tabs_is_refused_with_the_candidates(svc, chrome, pages):
    """匹配到多个不猜：失败报文点名有几个、是哪几个，让调用方换 index 或更具体的关键词。
    没指认到时后面的命令不另开标签页——开出来的不是用户要的那一页。"""
    _open_user_tab(chrome, pages, "multi-1")
    _open_user_tab(chrome, pages, "multi-2")
    before = len(_browser_tabs(chrome))
    r = svc.run([{"action": "adopt_tab", "url": "?title=multi-"}, {"action": "get_url"}], sid="adopt-many")
    step = _step_by_action(r, "adopt_tab")
    assert not step["ok"] and "不猜" in step["error"]
    assert len(step["data"]["candidates"]) >= 2                   # 候选清单随失败报文一起回去
    assert "index" in step["hint"]["suggestion"]                  # 建议用的是命令自己给的那句
    assert "无可用页面" in _step_by_action(r, "get_url")["error"]
    assert r["ok"] is False and len(_browser_tabs(chrome)) == before  # 一个标签页都没开


def test_the_tab_in_front_is_adopted_with_active(pages):
    """active=true：用户正在看的那个标签页。Playwright 连着浏览器时每个标签页都自报在前台（有头、
    无头都一样），所以它只在浏览器里只有一个标签页时认得出——这里就用一台只有一个标签页的浏览器；
    认不出时列候选由单测覆盖。"""
    if not find_chrome():
        pytest.skip("本机无可用 Chromium 系浏览器")
    chrome = spawn_chrome("ba-attach-active-")
    home = fresh_home("ba-attach-active-home-")
    s = Service(18718, home,
                extra_args=["--attach", f"--attach-dir={chrome['dir']}", f"--url={pages}"])
    try:
        s.start()
        r = s.run([{"action": "adopt_tab", "active": True}, {"action": "get_url"}], sid="adopt-front")
        assert r["ok"], [x.get("error") for x in r["steps"] if not x["ok"]]
        assert ok_step(r, 1)["url"] == "about:blank"                   # Chrome 自己的初始页，原样
        assert len(_browser_tabs(chrome)) == 1                            # 没有开新标签页
    finally:
        s.shutdown()
        cleanup_home(home)
        stop_chrome(chrome)


HAR_ATTACH_PORT = 18742
# 收养页上的接口调用是异步记的（响应事件到了之后另起任务读响应体）：一批里隔一会儿读一次
# analyze_network，读满这些间隔为止（合计约 4 秒，越往后间隔越长）。记录要过一会儿才落得到，
# 重负载的 runner 上尤其如此——只等一小会儿就读，读到的是空的
NETWORK_POLL_WAITS_MS = (300, 300, 600, 1200, 1600)


def _pings(step) -> int:
    """一次 analyze_network 读到的 /api/ping 调用条数。"""
    return sum(1 for c in step["data"]["api_calls"] if "/api/ping" in c["url"])


def test_re_adopting_a_user_tab_does_not_stack_network_listeners(pages):
    """attach + 配置了网络记录：同一个用户标签页以同一个名字被收养两批，每批记到的接口
    调用不叠加——监听器随批注销。不注销的话第二批挂着两个监听，往同一个页键上记，
    同一个响应记两份。"""
    if not find_chrome():
        pytest.skip("本机无可用 Chromium 系浏览器")
    chrome = spawn_chrome("ba-attach-net-")
    home = fresh_home("ba-attach-net-home-")
    har = os.path.join(home, "rec", "net.har")
    os.makedirs(os.path.dirname(har), exist_ok=True)
    with open(os.path.join(home, "browser_agent.yaml"), "w", encoding="utf-8") as f:
        f.write("browser:\n  record_har_path: " + json.dumps(har) + "\n")
    s = Service(HAR_ATTACH_PORT, home,
                extra_args=["--attach", f"--attach-dir={chrome['dir']}", f"--url={pages}"])
    try:
        s.start()
        _open_user_tab(chrome, pages, "net-probe")
        _wait_for_title(s, "net-probe")
        polling = [step for ms in NETWORK_POLL_WAITS_MS
                   for step in ({"action": "wait_ms", "ms": ms}, {"action": "analyze_network"})]
        readings = []
        for n in range(2):
            r = s.run([{"action": "adopt_tab", "title": "net-probe", "name": "probe"},
                       {"action": "eval_js", "script": f"fetch('/api/ping?n={n}').then(r => r.status)"},
                       *polling], sid="net")
            assert r["ok"], [x.get("error") for x in r["steps"] if not x["ok"]]
            readings.append([_pings(step) for step in r["steps"] if step["action"] == "analyze_network"])
        assert all(max(seen) <= 1 for seen in readings), readings      # 同一个响应不记两份
        # 每批都记到了它自己那一次调用。没记到时带上服务日志末尾：临时 HOME 随夹具收尾就删
        assert [seen[-1] for seen in readings] == [1, 1], f"{readings}\n" + log_tail(s.home, s.port, 40)
    finally:
        s.shutdown()
        cleanup_home(home)
        stop_chrome(chrome)


# ── 断开连接不杀用户浏览器 + 自动重连 ─────────────────────

def test_disconnect_keeps_browser_and_reconnects(svc, chrome, pages):
    # 清掉现有会话 → 最后一个会话关闭 → 断开 CDP
    st = svc.get("/status")
    for s in st.get("sessions", []):
        svc.post("/session/stop", {"session_id": s["session_id"]})
    assert chrome["proc"].poll() is None, "attach 断开不得杀死用户浏览器"
    assert svc.get("/status")["browser_active"] is False
    # 下一个请求自动重连（端口文件可能因浏览器重启变化，重读解析）
    r = svc.run([{"action": "navigate", "url": pages}, {"action": "get_title"}])
    assert r["ok"], [s.get("error") for s in r["steps"] if not s["ok"]]
    assert svc.get("/status")["browser_active"] is True


def test_shutdown_service_keeps_browser(svc, chrome):
    svc.post("/shutdown", {"instance_id": svc.get("/status")["instance_id"]})
    time.sleep(1.5)
    assert chrome["proc"].poll() is None, "服务退出不得杀死用户浏览器"


# ── 错误路径（无需真实可连浏览器）────────────────────────

def test_attach_dir_without_debug_port_hard_errors(pages, tmp_path):
    """有 Local State、无 DevToolsActivePort → 首个会话请求硬错并给出处理步骤。"""
    home = fresh_home("ba-attach-nodbg-")
    fake = tmp_path / "browser"               # pytest 管它的清理：自己 mkdtemp 的目录用例结束后会留在系统临时目录里
    fake.mkdir()
    (fake / "Local State").write_text("{}")
    s = Service(18713, home, extra_args=["--attach", f"--attach-dir={fake}"])
    s.start()  # attach 惰性连接：HTTP 服务应正常就绪
    try:
        r = s.post("/session/start", {"session_id": "x"})
        assert r["ok"] is False
        assert "DevToolsActivePort" in r.get("error", "") or "远程调试" in r.get("error", "")
    finally:
        s.shutdown()
        cleanup_home(home)


def test_attach_dead_port_fails_with_clear_error(pages, tmp_path):
    """端口文件存在但无人监听 → 连接失败信息可读（连接拒绝，快速失败）。"""
    home = fresh_home("ba-attach-dead-")
    fake = tmp_path / "browser"
    fake.mkdir()
    (fake / "Local State").write_text("{}")
    # 端口 9：特权端口几乎必然无人监听
    (fake / "DevToolsActivePort").write_text("9\n/devtools/browser/x\n")
    s = Service(18714, home, extra_args=["--attach", f"--attach-dir={fake}"])
    s.start()
    try:
        r = s.post("/session/start", {"session_id": "x"})
        assert r["ok"] is False
        err = r.get("error", "")
        # offline 分类：端口文件在但不在监听，错误点名成因
        assert "未在监听" in err, err
        # remedy 先让 agent 代开浏览器，再升级到用户开调试开关
        assert "代开" in err and "chrome://inspect" in err
    finally:
        s.shutdown()
        cleanup_home(home)


def test_cli_attach_rejects_non_browser_dir():
    """CLI 对非浏览器目录立即拒绝（不启动服务）。"""
    home = fresh_home("ba-attach-cli-reject-")
    try:
        # CLI 启动契约（UTF-8 解码 / 隔离 HOME / PYTHONPATH）走共享实现 run_cli
        code, out = run_cli(home, "attach", "/tmp", port=18715, timeout=30)
        assert code != 0, f"exit=0x{code & 0xFFFFFFFF:08X} out={out!r}"
        assert "Local State" in out, f"exit=0x{code & 0xFFFFFFFF:08X} out={out!r}"
    finally:
        cleanup_home(home)


# ── CLI attach 成功全链路（真实可连浏览器 → 就绪等待 → 真实操作 → 退出码 0）──

CLI_ATTACH_PORT = 18716


def _cli(home, *args, timeout=90):
    """attach 套件薄封装：固定 CLI_ATTACH_PORT（共享实现在 e2e_helpers.run_cli）。"""
    from e2e_helpers import run_cli
    return run_cli(home, *args, port=CLI_ATTACH_PORT, timeout=timeout)


def test_cli_attach_success_full_chain(chrome, pages):
    """attach 就绪等待的成功路径：`browser-agent-client attach <目录>` →
    保存偏好 → 服务以 attach 启动 → 等浏览器真连上（退出码 0）→ 真实操作。"""
    if not find_chrome():
        pytest.skip("本机无可用 Chromium 系浏览器")
    home = fresh_home("ba-attach-cli-ok-")
    tabs_before = len(_browser_tabs(chrome))
    try:
        # 1) attach 命令：保存偏好 + 启动 + 等就绪
        code, out = _cli(home, "attach", chrome["dir"], timeout=120)
        assert code == 0, f"期望退出码 0，实际 {code}: {out}"
        assert "浏览器已附着 ✓" in out, out
        # 偏好已落盘
        pref = open(os.path.join(home, "attach.env"), encoding="utf-8").read()
        assert chrome["dir"] in pref

        # 2) 状态：attach 且浏览器在连
        import httpx
        c = httpx.Client(timeout=5, proxy=None)
        st = c.get(f"http://127.0.0.1:{CLI_ATTACH_PORT}/status").json()
        assert st["browser_mode"] == "attach" and st["browser_active"] is True
        assert (st.get("attach") or {}).get("browser_dir") == chrome["dir"]
        c.close()
        # attach 做的只有连接：用户的浏览器里没有多出任何标签页
        assert len(_browser_tabs(chrome)) == tabs_before

        # 3) CLI 真实操作（附着浏览器上导航本地页）：为目标地址开一个标签页，只开一个
        code, out = _cli(home, "run", json.dumps([
            {"action": "navigate", "url": pages},
            {"action": "get_title"},
        ]), timeout=120)
        assert code == 0 and "执行了 2 步" in out, out
        assert len(_browser_tabs(chrome)) == tabs_before + 1

        # 3b) 用已打开的标签页：批首用 adopt_tab 指认（按地址关键词），不再开新标签页
        _open_user_tab(chrome, pages, "cli-adopt")
        code, out = _cli(home, "run", json.dumps([
            {"action": "adopt_tab", "url": "?title=cli-adopt"},
            {"action": "get_title"},
        ]), timeout=120)
        assert code == 0 and "执行了 2 步，2 步成功" in out, out
        assert len(_browser_tabs(chrome)) == tabs_before + 2      # 只有第 3b 步用户自己开的那一页
        # 收养只管那一个批：CLI 的会话已与用户那一页脱钩。在同一会话里不指认读到的不是
        # 它的标题（另开自己的一页）；批首先再指认一次才落在它上面，不多开标签页
        sid = re.search(r"report_(cli-[0-9a-f]+)_", out).group(1)
        c = httpx.Client(timeout=30, proxy=None)
        try:
            def post(commands):
                return c.post(f"http://127.0.0.1:{CLI_ATTACH_PORT}/run",
                              json={"commands": commands, "report": False, "session_id": sid}).json()
            r = post([{"action": "get_title"}])
            assert r["ok"] and r["steps"][-1]["data"]["title"] != "cli-adopt", r
            r = post([{"action": "adopt_tab", "url": "?title=cli-adopt"}, {"action": "get_title"}])
        finally:
            c.close()
        assert r["ok"] and r["steps"][-1]["data"]["title"] == "cli-adopt", r
        assert len(_browser_tabs(chrome)) == tabs_before + 3      # 用户自己开的两页 + 会话自己的一页

        # 4) shutdown（实例门）→ 退出码 0；Chrome 不受影响
        code, out = _cli(home, "shutdown")
        assert code == 0, out
        assert chrome["proc"].poll() is None, "关服务不得杀用户浏览器"
    finally:
        # 兜底：测试中途失败也要关掉残留服务（Chrome 由 fixture 管）
        import httpx
        try:
            c = httpx.Client(timeout=5, proxy=None)
            st = c.get(f"http://127.0.0.1:{CLI_ATTACH_PORT}/status").json()
            c.post(f"http://127.0.0.1:{CLI_ATTACH_PORT}/shutdown",
                   json={"instance_id": st.get("instance_id", "")})
            c.close()
        except Exception:
            pass
        cleanup_home(home)


def test_attach_connect_timeout_against_stalling_endpoint(pages, monkeypatch):
    """连接等待超时可调且被遵守：假端点收下 TCP 但永不说 WebSocket →
    connect_over_cdp 挂到 BROWSER_AGENT_CONNECT_TIMEOUT_MS 超时硬错（不静默降级）。
    （授权弹框路径需真人点击，见手工清单；这里固化的是等待/超时机制本身。）"""
    import socket
    import threading
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]
    held = []

    def _stall():
        while True:
            try:
                conn, _ = srv.accept()
                held.append(conn)
            except OSError:
                return

    threading.Thread(target=_stall, daemon=True).start()
    monkeypatch.setenv("BROWSER_AGENT_CONNECT_TIMEOUT_MS", "3000")
    home = fresh_home("ba-attach-stall-")
    s = Service(18717, home, extra_args=[
        "--attach", f"--cdp-endpoint=ws://127.0.0.1:{port}/devtools/browser/x"])
    s.start()
    try:
        t0 = time.monotonic()
        r = s.post("/session/start", {"session_id": "stall"})
        elapsed = time.monotonic() - t0
        assert r["ok"] is False, "挂死端点不得连上"
        assert "Timeout" in r.get("error", "") or "超时" in r.get("error", ""), r
        assert elapsed < 20, f"连接超时未生效（应 ~3s 失败而非默认 120s）: {elapsed:.1f}s"
    finally:
        s.shutdown()
        cleanup_home(home)
        for c in held:
            try:
                c.close()
            except Exception:
                pass
        srv.close()
