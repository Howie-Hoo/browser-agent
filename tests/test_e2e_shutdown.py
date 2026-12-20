"""E2E 关停与端口 — driver 挂死时 /shutdown 自己走完、不断链 / 端口是实例的身份：被占就不
启动，在跑的实例分毫未动，CLI 对早退的服务即时报原因 / 两个会话同时冷启动复用同一台 /
旧实例还在排水时就重启，等它退出。

绝不触碰真实用户数据：BROWSER_AGENT_HOME 一律指向临时目录。
"""
import json
import os
import subprocess
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

pytestmark = pytest.mark.skipif(not os.getenv("RUN_E2E"), reason="需要 RUN_E2E=1（真实浏览器）")

from e2e_helpers import (Service, fresh_home, cleanup_home, start_page_server,  # noqa: E402
                         run_cli, wait_pid_gone, suspend_process, wait_browser_active,
                         wait_tree_recorded, record_file, log_file, kill_tree_quietly,
                         shutdown_by_http, wait_port_closed, isolated_env, own_config)
from browser_agent import utils as ba_utils  # noqa: E402
from browser_agent.client import SERVICE_READY_SEC  # noqa: E402

PAGE_PORT = 18818
FROZEN_PORT = 18810      # driver 挂死时的优雅关停
BUSY_PORT = 18811        # 端口被占：第二个实例不启动、在跑实例的记录不动
RACE_PORT = 18815        # 两个会话同时冷启动
DRAIN_PORT = 18816       # 旧实例还在排水时就重启

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(scope="module")
def pages():
    srv = start_page_server(PAGE_PORT)
    yield f"http://127.0.0.1:{PAGE_PORT}"
    srv.shutdown()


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
        wait_browser_active(s)
        tree = wait_tree_recorded(home, FROZEN_PORT)
        driver, browser = tree["driver_pid"], tree["browser_pid"]
        suspend_process(driver)          # 冻结 driver：它的 close 永不返回
        time.sleep(0.5)
        st = s.get("/status")
        s.http.post(f"{s.base}/shutdown", json={"instance_id": st["instance_id"]}, timeout=10)
        assert wait_pid_gone(s.proc.pid, ba_utils.SERVICE_EXIT_STUCK_SEC + 10), \
            f"driver 挂死时服务应在 {ba_utils.SERVICE_EXIT_STUCK_SEC}s 内自行退出，而不是卡死"
        for pid, name in ((driver, "driver"), (browser, "浏览器")):
            assert wait_pid_gone(pid, 15), f"退出后 {name}（pid {pid}）仍在——残留无人认领"
        assert not os.path.exists(record_file(home, FROZEN_PORT))
        log = open(log_file(home, FROZEN_PORT), encoding="utf-8").read()
        # 日志链如实：限时放弃 → 按登记回收（启动导航卡住时走「补登记再回收」）→ 收尾完成
        assert "未能正常关闭" in log and "回收" in log and "服务退出清理完成" in log
    finally:
        kill_tree_quietly(s, tree)
        cleanup_home(home)


def test_second_instance_on_a_busy_port_never_touches_the_running_one(pages: str) -> None:
    """端口是实例的身份：被占用就不启动。没拿到端口的实例若也写实例记录，会盖掉在跑实例的
    pid 记录、退出时又把它删掉——那台服务从此对清理工具「隐身」。"""
    home = fresh_home("ba-life-busy-")
    s = Service(BUSY_PORT, home, extra_args=[f"--url={pages}"])
    try:
        s.start()
        wait_browser_active(s)
        wait_tree_recorded(home, BUSY_PORT)
        before = json.load(open(record_file(home, BUSY_PORT), encoding="utf-8"))
        env = isolated_env(home)
        p = subprocess.run(
            [sys.executable, "-m", "browser_agent.server", f"--port={BUSY_PORT}"],
            capture_output=True, encoding="utf-8", errors="replace", timeout=60, check=False,
            env=env, cwd=REPO)
        assert p.returncode == 2, p.stdout + p.stderr
        assert f"端口 {BUSY_PORT} 已被占用" in p.stdout + p.stderr
        assert "Traceback" not in p.stdout + p.stderr
        assert json.load(open(record_file(home, BUSY_PORT), encoding="utf-8")) == before
        assert s.get("/status").get("browser_active") is True          # 在跑的实例分毫未动
        assert "服务启动失败" in open(log_file(home, BUSY_PORT), encoding="utf-8").read()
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
            code, out = run_cli(home, "start", "--headless", port=BUSY_PORT, timeout=90)
            elapsed = time.monotonic() - t0
            assert code == 1, out
            assert f"端口 {BUSY_PORT} 已被占用" in out and "退出码 2" in out, out
            # 走的是「服务进程已退出」那条路（带退出码与原因），不是等满启动窗口报启动超时
            assert "启动超时" not in out, out
            assert elapsed < SERVICE_READY_SEC, f"等满启动窗口（{SERVICE_READY_SEC:.0f}s）才失败（实际 {elapsed:.1f}s）"
        finally:
            cleanup_home(home)


def test_two_sessions_cold_starting_at_once_end_up_sharing_one_service(pages: str) -> None:
    """两个会话同一时刻各自 `client start`：端口归先绑上的那台，后到的服务进程绑定失败、
    在产生任何副作用之前退出；它的 client 等先到的那台一开始应答就直接复用。两边都成功，
    机器上只有一台实例，它的记录是它自己的。"""
    home = fresh_home("ba-life-race-")
    env = isolated_env(home)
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
        with open(record_file(home, RACE_PORT), encoding="utf-8") as f:
            info = json.load(f)
        assert info["pid"] == st["pid"] and info["instance_id"] == st["instance_id"]
    finally:
        shutdown_by_http(RACE_PORT)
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
            mp.setenv("BROWSER_AGENT_CONFIG", own_config(home))    # 它重启拉起的服务也只读这一份配置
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
        wait_port_closed(DRAIN_PORT, timeout=ba_utils.SERVICE_EXIT_STUCK_SEC + 10)
        assert not os.path.exists(record_file(home, DRAIN_PORT))
    finally:
        shutdown_by_http(DRAIN_PORT)
        cleanup_home(home)
