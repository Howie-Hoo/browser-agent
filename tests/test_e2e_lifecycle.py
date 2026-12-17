"""E2E 生命周期闭环 — CLI 全链路 / attach 就绪等待与退出码 / 精确清理真机（优雅+强杀）/
关停不断链（driver 挂死）/ 多实例互不覆盖 / 经验前置闭环 / 新命令面实战
（go_back、JPEG 截图、多文件上传、list_frames、隔离求值）。

RUN_E2E=1 运行（需要真实浏览器与本机端口）；不打 RUN_E2E 自动跳过。
绝不触碰真实用户数据：BROWSER_AGENT_HOME 一律指向临时目录。
"""
import json
import os
import subprocess
import sys
import tempfile
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

pytestmark = pytest.mark.skipif(not os.getenv("RUN_E2E"), reason="需要 RUN_E2E=1（真实浏览器）")

from e2e_helpers import (Service, fresh_home, cleanup_home, start_page_server,  # noqa: E402
                         ok_step, run_cli, descendant_pids, wait_pid_gone,
                         suspend_process, resume_process, pid_alive)
from browser_agent import records  # noqa: E402
from browser_agent import utils as ba_utils  # noqa: E402
from browser_agent.client import SERVICE_READY_SEC  # noqa: E402

PAGE_PORT = 18801
SVC_PORT = 18802
CLI_PORT = 18803
ATTACH_CLI_PORT = 18804
CLEAN_PORT = 18805
FORCE_PORT = 18806
ORPHAN_PORT = 18807
CFG_PORT = 18808
CFG_PORT_ONLY = 18809
FROZEN_PORT = 18810      # driver 挂死时的优雅关停
BUSY_PORT = 18811        # 端口被占：第二个实例不启动、在跑实例的记录不动
PRED_PORT = 18812        # 前任实例硬杀留下的孤儿：新实例启动时回收
MULTI_A = 18813          # 多实例：清理只动目标实例
MULTI_B = 18814
RACE_PORT = 18815        # 两个会话同时冷启动
DRAIN_PORT = 18816       # 旧实例还在排水时就重启

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(scope="module")
def pages():
    srv = start_page_server(PAGE_PORT)
    yield f"http://127.0.0.1:{PAGE_PORT}"
    srv.shutdown()


@pytest.fixture(scope="module")
def svc(pages):
    home = fresh_home("ba-life-")
    s = Service(SVC_PORT, home, extra_args=[f"--url={pages}"])
    s.start()
    yield s
    s.shutdown()
    cleanup_home(home)


def _cli(home, *args, port=CLI_PORT, timeout=90):
    """lifecycle 套件薄封装（CLI 启动契约的共享实现在 e2e_helpers.run_cli）。
    注意：端口经 port= 传，不要混在 args 里——run_cli 会追加默认端口，后写覆盖。"""
    return run_cli(home, *args, port=port, timeout=timeout)


# ── CLI 全链路（agent 实际用法：start → run → sites → stop-session → shutdown）──

def test_cli_full_lifecycle(pages):
    home = fresh_home("ba-cli-life-")
    try:
        code, out = _cli(home, "start", f"--url={pages}", f"--port={CLI_PORT}")
        assert code == 0, out

        code, out = _cli(home, "status", f"--port={CLI_PORT}")
        assert code == 0 and '"service": "browser_agent"' in out, out
        assert '"log_file"' in out  # 日志路径对 agent 可见
        for field in ('"browser_error"', '"config_file"', '"headless_auto"', '"sandbox"'):
            assert field in out, f"/status 缺字段 {field}: {out}"
        assert '"browser_error": null' in out            # 浏览器正常：没有失败原因挂着
        assert '"state": "on"' in out or '"state": "degraded"' in out   # 沙箱默认开启；环境不支持时如实降级
        assert '"current_url": null' in out              # start 只把浏览器备好：没有开任何标签页

        code, out = _cli(home, "run",
                         json.dumps([
                             {"action": "navigate", "url": pages},
                             {"action": "get_title"},
                         ]), f"--port={CLI_PORT}")
        assert code == 0 and "执行了 2 步" in out, out

        # 站点经验闭环：写入带别名 → CLI 读回（自由文本入参）
        code, out = _cli(home, "run", json.dumps([
            {"action": "write_site", "domain": "127.0.0.1",
             "aliases": ["本地标的"], "patterns": ["入口固定为主页"]},
        ]), f"--port={CLI_PORT}")
        assert code == 0, out
        code, out = _cli(home, "sites", "去本地标的看看", f"--port={CLI_PORT}")
        assert code == 0 and "127.0.0.1" in out and "入口固定为主页" in out, out

        code, out = _cli(home, "stop-session", f"--port={CLI_PORT}")
        assert code == 0, out
        code, out = _cli(home, "shutdown", f"--port={CLI_PORT}")
        assert code == 0, out

        # 日志链完整：启动 → 批起止 → 关停受理 → 退出清理
        # （shutdown 响应先于排水返回，最后一条事件稍后落盘 → 轮询等待）
        log_path = _log_file(home, CLI_PORT)
        deadline = time.time() + 15
        log = ""
        while time.time() < deadline:
            log = open(log_path, encoding="utf-8").read()
            if "服务退出清理完成" in log:
                break
            time.sleep(0.3)
        for marker in ("服务启动", "命令批开始", "命令批结束",
                       "关停请求受理", "服务退出清理完成"):
            assert marker in log, f"日志缺生命周期事件: {marker}"
        assert "站点经验已更新" in log
    finally:
        cleanup_home(home)


def _wait_port_closed(port: int, timeout: float = 25.0) -> None:
    """等服务真正退出（关停响应先于排水返回，期间 /status 仍应答）。"""
    import httpx
    c = httpx.Client(timeout=2, proxy=None)
    try:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                c.get(f"http://127.0.0.1:{port}/status")
            except Exception:
                return
            time.sleep(0.3)
        raise AssertionError(f"端口 {port} 的服务未在 {timeout}s 内退出")
    finally:
        c.close()


def _title_on(port: int) -> str:
    import httpx
    c = httpx.Client(timeout=60, proxy=None)
    try:
        return ok_step(c.post(f"http://127.0.0.1:{port}/run",
                              json={"commands": [{"action": "get_title"}]}).json(), 0)["title"]
    finally:
        c.close()


def test_cli_start_honors_base_url_from_config_file():
    """不传 --url：服务端配置里的 browser.base_url 生效。client 若总把自己的默认
    地址当 --url 下发，而命令行参数优先——配置里的地址经 client 启动永远不生效。
    显式传 --url 时仍然命令行优先。"""
    import httpx
    home = fresh_home("ba-cli-cfg-")
    os.makedirs(home, exist_ok=True)
    with open(os.path.join(home, "browser_agent.yaml"), "w", encoding="utf-8") as f:
        f.write('browser:\n  base_url: "data:text/html,<title>cfg-base-url-ok</title>"\n')
    c = httpx.Client(timeout=5, proxy=None)
    try:
        # 端口经 port= 传：混在 args 里会被 run_cli 追加的默认端口覆盖（后写优先）
        code, out = _cli(home, "start", "--headless", port=CFG_PORT)
        assert code == 0, out
        assert _title_on(CFG_PORT) == "cfg-base-url-ok"

        code, out = _cli(home, "shutdown", port=CFG_PORT)
        assert code == 0, out
        _wait_port_closed(CFG_PORT)

        code, out = _cli(home, "start", "--headless",
                         "--url=data:text/html,<title>cli-wins</title>", port=CFG_PORT)
        assert code == 0, out
        assert _title_on(CFG_PORT) == "cli-wins"
    finally:
        try:
            st = c.get(f"http://127.0.0.1:{CFG_PORT}/status").json()
            c.post(f"http://127.0.0.1:{CFG_PORT}/shutdown", json={"instance_id": st["instance_id"]})
        except Exception:
            pass
        c.close()
        cleanup_home(home)


def test_cli_reads_the_port_from_the_config_file():
    """client 没显式给端口时按配置文件解析——client 若下发自己的端口默认值，配置里的
    server.port 经 client 启动就不生效。"""
    import subprocess
    home = fresh_home("ba-cli-port-")
    os.makedirs(home, exist_ok=True)
    with open(os.path.join(home, "browser_agent.yaml"), "w", encoding="utf-8") as f:
        f.write(f"server: {{port: {CFG_PORT_ONLY}}}\n")

    def _cli(*args):
        # 不带 --port：端口完全由配置文件决定。只用只读的 status / 受控的 start、shutdown
        r = subprocess.run(
            [sys.executable, "-m", "browser_agent.client", *args],
            capture_output=True, encoding="utf-8", timeout=90, check=False, cwd=REPO,
            env=dict(os.environ, BROWSER_AGENT_HOME=home, PYTHONPATH=REPO,
                     BROWSER_AGENT_REPORT_DIR=os.path.join(home, "reports")))
        return r.returncode, r.stdout + r.stderr

    try:
        code, out = _cli("start", "--headless", "--url=data:text/html,<title>from-cfg-port</title>")
        assert code == 0, out
        assert f"启动服务 → :{CFG_PORT_ONLY}" in out, out
        code, out = _cli("status")
        assert code == 0 and f'"port": {CFG_PORT_ONLY}' in out, out
        assert _title_on(CFG_PORT_ONLY) == "from-cfg-port"
        code, out = _cli("shutdown")
        assert code == 0, out
    finally:
        _wait_port_closed(CFG_PORT_ONLY)
        cleanup_home(home)


def _assert_graceful_exit(stdout: str) -> None:
    """清理走完的是优雅路径：请求关停之后就是「已退出 ✓」，没有升级。
    只认「优雅关停」四个字不够——「已请求优雅关停」那一行也含它，等到干等满窗口再
    强杀时同样能满足。"""
    assert "已请求优雅关停" in stdout and "已退出 ✓" in stdout, stdout
    assert "升级为" not in stdout and "强制终止" not in stdout, stdout


def _log_file(home: str, port: int) -> str:
    """用例自己的临时 HOME 下、该端口实例的日志文件（每个实例一份：server-<端口>.log）。"""
    return os.path.join(home, "logs", f"server-{port}.log")


def _record(home: str, port: int) -> str:
    """用例自己的临时 HOME 下的实例记录路径（records.path_for 解析的是 pytest 进程的
    BROWSER_AGENT_HOME——那里可能是用户的真实目录，绝不能拿它去读写）。"""
    return os.path.join(home, records.DIR_NAME, f"{port}.json")


def _run_cleanup(home: str, *args: str, timeout: float = 120.0) -> subprocess.CompletedProcess:
    """真实子进程跑清理工具（会话收尾 hook 的调用方式）。"""
    env = dict(os.environ, BROWSER_AGENT_HOME=home, PYTHONPATH=REPO)
    return subprocess.run([sys.executable, "-m", "browser_agent.cleanup", *args],
                          capture_output=True, encoding="utf-8", timeout=timeout,
                          env=env, cwd=REPO, check=False)


def test_orphans_only_hook_never_touches_a_live_service(pages):
    """会话收尾 hook 的兜底模式：服务在跑就什么都不动（它是机器级多会话共享的单例）。"""
    home = fresh_home("ba-orphans-only-")
    s = Service(ORPHAN_PORT, home, extra_args=[f"--url={pages}"])
    try:
        s.start()
        _wait_browser_active(s)
        _wait_tree_recorded(home, ORPHAN_PORT)
        r = _run_cleanup(home, "--orphans-only")
        assert r.returncode == 0, r.stdout + r.stderr
        assert "归它自己管" in r.stdout and "回收" not in r.stdout, r.stdout
        assert s.get("/status").get("browser_active") is True       # 服务与浏览器分毫未动
        assert os.path.exists(_record(home, ORPHAN_PORT))        # 实例记录也原样保留
    finally:
        s.shutdown()
        cleanup_home(home)


def test_cli_attach_unreachable_target_exits_2(monkeypatch):
    """attach 目标端口不在监听（offline 分类）→ CLI 退出码 2（需要用户动作）。"""
    import httpx
    # 就绪窗口默认 20 秒，是留给用户点「允许」的；这里只验窗口走完后的出路，不必真等
    monkeypatch.setenv("BROWSER_AGENT_ATTACH_READY_SEC", "2")
    home = fresh_home("ba-cli-att-")
    fake = tempfile.mkdtemp(prefix="ba-fake-offline-")
    open(os.path.join(fake, "Local State"), "w").write("{}")
    open(os.path.join(fake, "DevToolsActivePort"), "w").write("1\n")  # 端口 1 不会有监听
    try:
        os.makedirs(home, exist_ok=True)
        with open(os.path.join(home, "attach.env"), "w") as f:
            f.write(f"BROWSER_AGENT_ATTACH_DIR={fake}\n")
        code, out = _cli(home, "start", port=ATTACH_CLI_PORT, timeout=120)
        assert code == 2, f"期望退出码 2（需要用户动作），实际 {code}: {out}"
        assert "未连上" in out or "授权" in out
        # 服务保持运行（不是被杀掉）——用户处理完，下一个请求自动重试
        c = httpx.Client(timeout=5, proxy=None)
        st = c.get(f"http://127.0.0.1:{ATTACH_CLI_PORT}/status").json()
        assert st["service"] == "browser_agent" and st["browser_mode"] == "attach"
        assert st["browser_active"] is False
        c.post(f"http://127.0.0.1:{ATTACH_CLI_PORT}/shutdown",
               json={"instance_id": st["instance_id"]})
        c.close()
    finally:
        import shutil
        shutil.rmtree(fake, ignore_errors=True)
        cleanup_home(home)


# ── 新命令面实战（真实 Chromium）──────────────────────────

def test_go_back_and_jpeg_screenshot(svc, pages):
    svc.run([{"action": "navigate", "url": pages},
             {"action": "navigate", "url": f"{pages}/second"}])
    r = svc.run([{"action": "go_back"}, {"action": "get_url"}])
    d = ok_step(r, 1)
    assert "/second" not in d["url"], d["url"]

    # JPEG vs PNG 的体积对比要在照片型内容上做（噪点页）：纯色 / 文字页上 PNG
    # 可能反而更小——Windows runner 上的纯文本页就出现过 PNG 22KB < JPEG 25KB
    svc.run([{"action": "navigate", "url": f"{pages}/noise"}])
    tmp = tempfile.mkdtemp(prefix="ba-shot-")
    png = os.path.join(tmp, "s.png")
    jpg = os.path.join(tmp, "s.jpeg")
    svc.run([{"action": "screenshot", "path": png, "full_page": False}])
    svc.run([{"action": "screenshot", "path": jpg, "full_page": False,
              "image_type": "jpeg", "quality": 70}])
    assert open(png, "rb").read(8).startswith(b"\x89PNG")
    jpeg = open(jpg, "rb").read()
    assert jpeg[:2] == b"\xff\xd8", "JPEG 魔数校验"
    assert len(jpeg) * 3 < os.path.getsize(png), "照片型内容上 JPEG 应远小于 PNG（省 token）"


def test_upload_file_multi(svc, pages):
    tmp = tempfile.mkdtemp(prefix="ba-up-")
    a = os.path.join(tmp, "a.txt"); open(a, "w").write("A")
    b = os.path.join(tmp, "b.txt"); open(b, "w").write("B")
    svc.run([{"action": "navigate", "url": f"{pages}/upload"}])
    r = svc.run([
        {"action": "upload_file", "selector": "#files", "files": [a, b]},
        {"action": "upload_file", "selector": "#single", "file_path": a},
        {"action": "eval_js",
         "script": "JSON.stringify({m: document.querySelector('#files').files.length,"
                   " s: document.querySelector('#single').files.length})"},
    ])
    data = json.loads(ok_step(r, 2)["value"])
    assert data == {"m": 2, "s": 1}, data


def test_list_frames_switch_and_operate(svc, pages):
    svc.run([{"action": "navigate", "url": pages}])
    r = svc.run([{"action": "list_frames"}])
    d = ok_step(r, 0)
    assert d["count"] == 1 and d["in_frame"] is False
    f = d["frames"][0]
    assert f["id"] == "embed" and "/iframe" in f["url"]
    r2 = svc.run([
        {"action": "switch_frame", "selector": "iframe#embed"},
        {"action": "click", "selector": "#if-btn"},
        {"action": "get_text", "selector": "#if-btn"},
        {"action": "switch_to_main_frame"},
        {"action": "list_frames"},
    ])
    assert "iframe 已点" in ok_step(r2, 2)["text"]
    assert ok_step(r2, 4)["in_frame"] is False


def test_eval_isolated_sees_clean_dom(svc, pages):
    """主世界读到被篡改的 DOM；isolated 求值读到真实 DOM（反自动化页实战）。"""
    svc.run([{"action": "navigate", "url": f"{pages}/tamper"}])
    expr = ("JSON.stringify(Array.from(document.querySelectorAll('#list li'))"
            ".map(e => e.textContent))")
    r = svc.run([
        {"action": "eval_js", "script": expr},
        {"action": "eval_js", "script": expr, "isolated": True},
    ])
    main_world = json.loads(ok_step(r, 0)["value"])
    isolated = json.loads(ok_step(r, 1)["value"])
    assert main_world == ["假条目"], main_world          # 篡改生效
    assert isolated == ["真实条目 A", "真实条目 B"], isolated  # 隔离环境免疫


# ── 站点经验前置闭环（真实服务：写入 → status 带 aliases → 原话命中 → navigate 自动提示）──

def test_site_experience_front_load_loop(svc, pages):
    svc.run([{"action": "write_site", "domain": "127.0.0.1",
              "aliases": ["本地标的"], "patterns": ["入口固定为主页"]}])
    st = svc.get("/status")
    entry = next(p for p in st["site_patterns"] if p["domain"] == "127.0.0.1")
    assert "本地标的" in entry["aliases"]
    # 用户原话自由文本匹配
    hit = svc.get("/site", params={"domain": "去本地标的看看"})
    assert hit["matched"] and hit["match_type"] == "text" and hit["domain"] == "127.0.0.1"
    # navigate 自动附经验提示（兜底层）
    r = svc.run([{"action": "navigate", "url": pages}])
    assert ok_step(r, 0).get("site_experience", {}).get("domain") == "127.0.0.1"
    svc.run([{"action": "delete_site", "domain": "127.0.0.1"}])


# ── 精确进程清理真机（优雅路径 / 挂死强杀路径 / 硬杀后的孤儿回收）──
# 三平台同一套用例：挂起/进程表/存活探测的平台差异收在 e2e_helpers

def _wait_browser_active(s: Service, timeout: float = 30.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:   # managed 启动即拉浏览器
        if s.get("/status").get("browser_active"):
            return
        time.sleep(0.3)
    raise AssertionError("浏览器未在期限内就绪")


def test_cleanup_graceful_reaps_whole_tree(pages: str) -> None:
    """优雅路径：真实 Chromium 进程树（server→driver→Chrome）随服务一并退出。"""
    home = fresh_home("ba-clean-gr-")
    s = Service(CLEAN_PORT, home, extra_args=[f"--url={pages}"])
    s.start()
    try:
        _wait_browser_active(s)
        chrome_kids = descendant_pids(s.proc.pid)
        assert chrome_kids, "应有 playwright/Chromium 子进程树"
        server_pid = s.proc.pid
        r = _run_cleanup(home, "--port", str(CLEAN_PORT), timeout=60)
        assert r.returncode == 0, r.stdout + r.stderr
        _assert_graceful_exit(r.stdout)
        assert wait_pid_gone(server_pid), "服务进程应退出"
        for p in chrome_kids:
            assert wait_pid_gone(p, 10), f"子进程 {p} 未随进程树退出（孤儿残留）"
        assert not os.path.exists(_record(home, CLEAN_PORT))    # 实例记录随实例退场
    finally:
        s.proc = None   # 已由清理收尾，避免 shutdown 再 kill 报噪声
        s.http.close()
        cleanup_home(home)


def test_cleanup_force_kills_unresponsive_server(pages: str) -> None:
    """挂死路径：挂起服务（HTTP 不再应答，优雅关停无效）→ 命令行核对身份 →
    进程树终止无效 → 强杀收尸。身份核对在挂死时只剩命令行一条路——三平台
    都必须拿得到命令行，否则会退化成「pid 活着就杀」。"""
    home = fresh_home("ba-clean-fk-")
    s = Service(FORCE_PORT, home, extra_args=[f"--url={pages}"])
    s.start()
    try:
        _wait_browser_active(s)
        server_pid = s.proc.pid
        suspend_process(server_pid)
        time.sleep(0.5)
        try:
            r = _run_cleanup(home, "--port", str(FORCE_PORT), timeout=150)   # 挂死：探测超时 + 等待窗 + 强杀
        finally:
            try:
                resume_process(server_pid)  # 若已被强杀则忽略（进程已不存在）
            except OSError:
                pass
        assert r.returncode == 0, r.stdout + r.stderr
        assert "进程树终止" in r.stdout, r.stdout
        assert wait_pid_gone(server_pid, 15), "挂死的服务应被强制终止"
    finally:
        s.proc = None
        s.http.close()
        cleanup_home(home)


def _wait_tree_recorded(home: str, port: int, timeout: float = 40.0) -> dict:
    """等服务把浏览器树记进实例记录 run/<端口>.json（拉起浏览器之后在工作线程里记）。"""
    path = _record(home, port)
    deadline = time.time() + timeout
    tree = {}
    while time.time() < deadline:
        try:
            with open(path, encoding="utf-8") as f:
                tree = (json.load(f) or {}).get("tree") or {}
        except (OSError, ValueError):
            tree = {}
        if tree.get("driver_pid") and tree.get("profile_dir"):
            return tree
        time.sleep(0.2)
    raise AssertionError(f"pid 文件里没有浏览器树记录: {tree}")


def test_cleanup_reaps_leftovers_after_hard_kill(pages: str) -> None:
    """服务被硬杀、driver 被冻结（不会自己退出）：清理工具按 pid 文件里记录在案的
    进程树回收残留——driver、浏览器及其子进程一个不漏，也只认这一棵。

    服务被硬杀后 driver 与浏览器通常会自己退出（stdin / 调试管道关闭），
    所以这里先把 driver 冻住再造孤儿，否则用例验证不到回收本身。
    三平台同一套用例：挂起 / 进程探测的平台差异在 e2e_helpers。"""
    from browser_agent import proc_tree

    home = fresh_home("ba-clean-orphan-")
    s = Service(ORPHAN_PORT, home, extra_args=[f"--url={pages}"])
    s.start()
    try:
        _wait_browser_active(s)
        tree = _wait_tree_recorded(home, ORPHAN_PORT)
        driver_pid, browser_pid = tree["driver_pid"], tree["browser_pid"]
        assert pid_alive(driver_pid) and pid_alive(browser_pid)
        assert {p.pid for p in proc_tree.tree_leftovers(tree)} >= {driver_pid, browser_pid}

        suspend_process(driver_pid)      # 冻结 driver：它的管道不会关，浏览器也就不会自己退
        s.proc.kill()                    # 只结束服务本体
        s.proc.wait(timeout=15)
        time.sleep(1.5)
        assert pid_alive(driver_pid) and pid_alive(browser_pid), "孤儿应仍在（这正是要回收的）"

        r = _run_cleanup(home)                     # 不点名：已死实例的残留不管是不是目标都回收
        assert r.returncode == 0, r.stdout + r.stderr
        assert "回收" in r.stdout and str(driver_pid) in r.stdout and str(browser_pid) in r.stdout, r.stdout
        for pid, name in ((driver_pid, "driver"), (browser_pid, "浏览器")):
            assert wait_pid_gone(pid, 30), f"回收后 {name}（pid {pid}）仍在"
        assert proc_tree.tree_leftovers(tree) == []
        assert not os.path.exists(_record(home, ORPHAN_PORT))
    finally:
        s.proc = None
        s.http.close()
        cleanup_home(home)


def test_shutdown_stays_unbroken_when_the_driver_is_frozen(pages: str) -> None:
    """driver 挂死时的 /shutdown：关浏览器若不限时，请求被受理后服务就卡在这一步，永久停在
    维护态、拒绝一切请求。这里关浏览器限时放弃 → 按登记回收残留 → 删记录 → 退出，
    全程自己走完，不必等外部清理工具来强杀。"""
    home = fresh_home("ba-life-frozen-")
    s = Service(FROZEN_PORT, home, extra_args=[f"--url={pages}"])
    driver = browser = 0
    tree = {}
    try:
        s.start()
        _wait_browser_active(s)
        tree = _wait_tree_recorded(home, FROZEN_PORT)
        driver, browser = tree["driver_pid"], tree["browser_pid"]
        suspend_process(driver)          # 冻结 driver：它的 close 永不返回
        time.sleep(0.5)
        st = s.get("/status")
        s.http.post(f"{s.base}/shutdown", json={"instance_id": st["instance_id"]}, timeout=10)
        assert wait_pid_gone(s.proc.pid, ba_utils.SERVICE_EXIT_STUCK_SEC + 10), \
            f"driver 挂死时服务应在 {ba_utils.SERVICE_EXIT_STUCK_SEC}s 内自行退出，而不是卡死"
        for pid, name in ((driver, "driver"), (browser, "浏览器")):
            assert wait_pid_gone(pid, 15), f"退出后 {name}（pid {pid}）仍在——残留无人认领"
        assert not os.path.exists(_record(home, FROZEN_PORT))
        log = open(_log_file(home, FROZEN_PORT), encoding="utf-8").read()
        # 日志链如实：限时放弃 → 按登记回收（启动导航卡住时走「补登记再回收」）→ 收尾完成
        assert "未能正常关闭" in log and "回收" in log and "服务退出清理完成" in log
    finally:
        _kill_tree_quietly(s, tree)
        cleanup_home(home)


def _kill_tree_quietly(s: Service, tree: dict) -> None:
    """用例中途失败时的兜底：只结束本用例起的进程（服务进程组 + 记录在案的那一棵）。"""
    import signal
    import shutil
    if s.proc is not None and s.proc.poll() is None:
        try:
            if os.name != "nt":
                os.killpg(s.proc.pid, signal.SIGKILL)
            else:
                s.proc.kill()
        except OSError:
            pass
    for key in ("driver_pid", "browser_pid"):
        pid = (tree or {}).get(key) or 0
        if pid and pid_alive(pid):
            try:
                resume_process(pid)      # 被冻结的进程先放行，才处理得了信号
            except OSError:
                pass
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    if os.path.isdir(s.home):
        shutil.rmtree(s.home, ignore_errors=True)


def test_second_instance_on_a_busy_port_never_touches_the_running_one(pages: str) -> None:
    """端口是实例的身份：被占用就不启动。没拿到端口的实例若也写实例记录，会盖掉在跑实例的
    pid 记录、退出时又把它删掉——那台服务从此对清理工具「隐身」。"""
    home = fresh_home("ba-life-busy-")
    s = Service(BUSY_PORT, home, extra_args=[f"--url={pages}"])
    try:
        s.start()
        _wait_browser_active(s)
        _wait_tree_recorded(home, BUSY_PORT)
        before = json.load(open(_record(home, BUSY_PORT), encoding="utf-8"))
        env = dict(os.environ, BROWSER_AGENT_HOME=home, PYTHONPATH=REPO)
        p = subprocess.run(
            [sys.executable, "-m", "browser_agent.server", f"--port={BUSY_PORT}"],
            capture_output=True, encoding="utf-8", errors="replace", timeout=60, check=False,
            env=env, cwd=REPO)
        assert p.returncode == 2, p.stdout + p.stderr
        assert f"端口 {BUSY_PORT} 已被占用" in p.stdout + p.stderr
        assert "Traceback" not in p.stdout + p.stderr
        assert json.load(open(_record(home, BUSY_PORT), encoding="utf-8")) == before
        assert s.get("/status").get("browser_active") is True          # 在跑的实例分毫未动
        assert "服务启动失败" in open(_log_file(home, BUSY_PORT), encoding="utf-8").read()
    finally:
        s.shutdown()
        cleanup_home(home)


def test_cli_start_on_an_occupied_port_fails_fast_with_the_reason(pages: str) -> None:
    """端口被别的程序占着（不响应 HTTP）：client 不空等 30s 报一句「启动超时」，
    服务进程一退出就带出退出码与日志末尾的原因。"""
    import socket
    home = fresh_home("ba-life-cli-busy-")
    with socket.socket() as squatter:
        if os.name != "nt":
            # 上一个用例的服务刚优雅退出：它在这些连接上是主动关闭方，本地端口还在
            # TIME_WAIT——不带 SO_REUSEADDR 的 bind 会被自己人挡住
            squatter.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        squatter.bind(("127.0.0.1", BUSY_PORT))
        squatter.listen(1)                       # 只监听不应答：不是本服务，也不报身份
        try:
            t0 = time.monotonic()
            code, out = _cli(home, "start", "--headless", port=BUSY_PORT, timeout=90)
            elapsed = time.monotonic() - t0
            assert code == 1, out
            assert f"端口 {BUSY_PORT} 已被占用" in out and "退出码 2" in out, out
            # 走的是「服务进程已退出」那条路（带退出码与原因），不是等满启动窗口报启动超时
            assert "启动超时" not in out, out
            assert elapsed < SERVICE_READY_SEC, f"等满启动窗口（{SERVICE_READY_SEC:.0f}s）才失败（实际 {elapsed:.1f}s）"
        finally:
            cleanup_home(home)


def test_a_new_instance_reaps_what_its_hard_killed_predecessor_left(pages: str) -> None:
    """前任实例被硬杀、driver 挂死留下的孤儿：同端口的新实例启动时顺手回收——不必等谁
    来跑清理工具。"""
    home = fresh_home("ba-life-pred-")
    s = Service(PRED_PORT, home, extra_args=[f"--url={pages}"])
    tree = {}
    try:
        s.start()
        _wait_browser_active(s)
        tree = _wait_tree_recorded(home, PRED_PORT)
        driver_pid, browser_pid = tree["driver_pid"], tree["browser_pid"]
        suspend_process(driver_pid)
        s.proc.kill()
        s.proc.wait(timeout=15)
        s.proc = None
        time.sleep(1.5)
        assert pid_alive(driver_pid) and pid_alive(browser_pid), "孤儿应仍在（这正是要回收的）"

        code, out = _cli(home, "start", "--headless", f"--url={pages}", port=PRED_PORT, timeout=120)
        assert code == 0, out                                     # 新实例就绪
        assert wait_pid_gone(driver_pid, 30) and wait_pid_gone(browser_pid, 30), "前任的孤儿未被回收"
        new_tree = _wait_tree_recorded(home, PRED_PORT)
        assert new_tree["driver_pid"] != driver_pid and new_tree["browser_pid"] != browser_pid
    finally:
        if s.proc is not None:
            s.shutdown()
        else:
            _shutdown_by_http(PRED_PORT)
        _kill_tree_quietly(s, tree)
        cleanup_home(home)


def _shutdown_by_http(port: int) -> None:
    import httpx
    c = httpx.Client(timeout=15, proxy=None)
    try:
        st = c.get(f"http://127.0.0.1:{port}/status").json()
        c.post(f"http://127.0.0.1:{port}/shutdown", json={"instance_id": st["instance_id"]})
        _wait_port_closed(port, timeout=ba_utils.SERVICE_EXIT_STUCK_SEC + 10)
    except Exception:
        pass
    finally:
        c.close()


def test_cleanup_only_stops_the_named_instance(pages: str) -> None:
    """同一份用户数据目录上跑着两台实例：清理只动明确指定的那一台——另一台别的会话
    可能正在用。不点名时谁都不关，只如实列出。"""
    home = fresh_home("ba-life-multi-")
    a = Service(MULTI_A, home, extra_args=[f"--url={pages}"])
    b = Service(MULTI_B, home, extra_args=[f"--url={pages}"])
    try:
        a.start()
        b.start()
        _wait_browser_active(a)
        _wait_browser_active(b)
        assert os.path.exists(_record(home, MULTI_A)) and os.path.exists(_record(home, MULTI_B))

        r = _run_cleanup(home)                                   # 不点名：目标 = 配置端口（7788），谁都不是
        assert r.returncode == 0 and "不动它" in r.stdout, r.stdout
        assert a.get("/status")["browser_active"] and b.get("/status")["browser_active"]

        r = _run_cleanup(home, "--port", str(MULTI_A))
        assert r.returncode == 0, r.stdout + r.stderr
        _assert_graceful_exit(r.stdout)
        assert wait_pid_gone(a.proc.pid), "被点名的实例应退出"
        a.proc = None
        assert not os.path.exists(_record(home, MULTI_A))
        assert os.path.exists(_record(home, MULTI_B))
        assert b.get("/status")["browser_active"] is True        # 另一台分毫未动
    finally:
        if a.proc is not None:
            a.shutdown()
        a.http.close()
        b.shutdown()
        cleanup_home(home)


def test_two_sessions_cold_starting_at_once_end_up_sharing_one_service(pages: str) -> None:
    """两个会话同一时刻各自 `client start`：端口归先绑上的那台，后到的服务进程绑定失败、
    在产生任何副作用之前退出；它的 client 等先到的那台一开始应答就直接复用。两边都成功，
    机器上只有一台实例，它的记录是它自己的。"""
    home = fresh_home("ba-life-race-")
    env = dict(os.environ, BROWSER_AGENT_HOME=home, PYTHONPATH=REPO)
    cmd = [sys.executable, "-m", "browser_agent.client", "start", "--headless",
           f"--url={pages}", f"--port={RACE_PORT}"]
    try:
        procs = [subprocess.Popen(cmd, env=env, cwd=REPO, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, encoding="utf-8") for _ in range(2)]
        outs = [p.communicate(timeout=120)[0] for p in procs]
        assert [p.returncode for p in procs] == [0, 0], outs       # 没有任何一边吃到假失败
        # 「直接复用」只在后到者的进程先退出、先到者才开始应答的时序下出现（单测里有确定性的
        # 覆盖）；这里只保证至多一方是复用 / 已在运行，即确实只有一台实例被拉起
        reused = sum("直接复用" in o for o in outs)
        already = sum("服务已在运行" in o for o in outs)
        assert reused + already <= 1, outs
        import httpx
        with httpx.Client(timeout=5, proxy=None) as c:
            st = c.get(f"http://127.0.0.1:{RACE_PORT}/status").json()
            assert st["browser_active"] is True
        with open(_record(home, RACE_PORT), encoding="utf-8") as f:
            info = json.load(f)
        assert info["pid"] == st["pid"] and info["instance_id"] == st["instance_id"]
    finally:
        _shutdown_by_http(RACE_PORT)
        cleanup_home(home)


def test_restart_right_after_shutdown_waits_for_the_draining_instance(pages: str) -> None:
    """别的会话刚发了 shutdown、旧实例还在排水时就重启：等它真正退出再起新的。直接报
    「正在关停」失败的话，shutdown 之后紧跟的重启就落空了。"""
    from browser_agent import client as ba_client
    home = fresh_home("ba-life-drain-")
    code, out = run_cli(home, "start", "--headless", f"--url={pages}", port=DRAIN_PORT, timeout=120)
    assert code == 0, out
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("BROWSER_AGENT_HOME", home)                # 进程内的 client 读同一份 HOME
            c = ba_client.BrowserAgentClient(port=DRAIN_PORT)
            try:
                old = c.get_status()["instance_id"]
                assert c.shutdown() is True
                assert c.restart_service() is True                # 旧实例还在排水：等它退出
                assert c.get_status()["instance_id"] != old       # 起来的确实是新实例
                assert c.get_status()["browser_active"] is True
            finally:
                c.shutdown()                                       # 新实例是本进程拉起的：自己收尾
                c._http.close()
        _wait_port_closed(DRAIN_PORT, timeout=ba_utils.SERVICE_EXIT_STUCK_SEC + 10)
        assert not os.path.exists(_record(home, DRAIN_PORT))
    finally:
        _shutdown_by_http(DRAIN_PORT)
        cleanup_home(home)

