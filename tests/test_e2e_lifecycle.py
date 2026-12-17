"""E2E 生命周期闭环 — CLI 全链路（启动 / 执行 / 站点经验 / 关停 / 日志链）/ 配置里的地址与端口
经 client 启动生效 / attach 就绪窗口走完后的退出码 / 共享一台服务的页面行为（go_back、JPEG
截图、多文件上传、list_frames、隔离求值、经验前置闭环）。

进程清理见 test_e2e_cleanup.py，关停与端口占用见 test_e2e_shutdown.py：三套的端口互不重叠，
CI 里分给不同的 worker 并行。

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
                         ok_step, run_cli, log_file, wait_port_closed)

PAGE_PORT = 18801
SVC_PORT = 18802
CLI_PORT = 18803
ATTACH_CLI_PORT = 18804
CFG_PORT = 18808          # 配置文件里的 browser.base_url 经 client 启动生效
CFG_PORT_ONLY = 18809     # 配置文件里的 server.port 经 client 启动生效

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


def test_cli_full_lifecycle(pages):
    home = fresh_home("ba-cli-life-")
    try:
        code, out = run_cli(home, "start", f"--url={pages}", port=CLI_PORT)
        assert code == 0, out

        code, out = run_cli(home, "status", port=CLI_PORT)
        assert code == 0 and '"service": "browser_agent"' in out, out
        assert '"log_file"' in out  # 日志路径对 agent 可见
        for field in ('"browser_error"', '"config_file"', '"headless_auto"', '"sandbox"'):
            assert field in out, f"/status 缺字段 {field}: {out}"
        assert '"browser_error": null' in out            # 浏览器正常：没有失败原因挂着
        assert '"state": "on"' in out or '"state": "degraded"' in out   # 沙箱默认开启；环境不支持时如实降级
        assert '"current_url": null' in out              # start 只把浏览器备好：没有开任何标签页

        code, out = run_cli(home, "run",
                         json.dumps([
                             {"action": "navigate", "url": pages},
                             {"action": "get_title"},
                         ]), port=CLI_PORT)
        assert code == 0 and "执行了 2 步" in out, out

        # 站点经验闭环：写入带别名 → CLI 读回（自由文本入参）
        code, out = run_cli(home, "run", json.dumps([
            {"action": "write_site", "domain": "127.0.0.1",
             "aliases": ["本地标的"], "patterns": ["入口固定为主页"]},
        ]), port=CLI_PORT)
        assert code == 0, out
        code, out = run_cli(home, "sites", "去本地标的看看", port=CLI_PORT)
        assert code == 0 and "127.0.0.1" in out and "入口固定为主页" in out, out

        code, out = run_cli(home, "stop-session", port=CLI_PORT)
        assert code == 0, out
        code, out = run_cli(home, "shutdown", port=CLI_PORT)
        assert code == 0, out

        # 日志链完整：启动 → 批起止 → 关停受理 → 退出清理
        # （shutdown 响应先于排水返回，最后一条事件稍后落盘 → 轮询等待）
        log_path = log_file(home, CLI_PORT)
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
        code, out = run_cli(home, "start", "--headless", port=CFG_PORT)
        assert code == 0, out
        assert _title_on(CFG_PORT) == "cfg-base-url-ok"

        code, out = run_cli(home, "shutdown", port=CFG_PORT)
        assert code == 0, out
        wait_port_closed(CFG_PORT)

        code, out = run_cli(home, "start", "--headless",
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
        wait_port_closed(CFG_PORT_ONLY)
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
        code, out = run_cli(home, "start", port=ATTACH_CLI_PORT, timeout=120)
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
