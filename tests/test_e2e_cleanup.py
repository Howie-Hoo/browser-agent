"""E2E 进程清理 — 真实 Chromium 进程树上的几条路径：优雅关停整树退出 / 服务挂死时强杀 /
服务被硬杀后按登记回收孤儿 / 新实例回收前任留下的孤儿；外加 --orphans-only 不动在跑的
服务、多实例下只动点名的那台。三平台同一套用例，平台差异（挂起 / 进程表 / 存活探测）收在
e2e_helpers。

绝不触碰真实用户数据：BROWSER_AGENT_HOME 一律指向临时目录。
"""
import os
import subprocess
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

pytestmark = pytest.mark.skipif(not os.getenv("RUN_E2E"), reason="需要 RUN_E2E=1（真实浏览器）")

from e2e_helpers import (Service, fresh_home, cleanup_home, start_page_server,  # noqa: E402
                         run_cli, descendant_pids, wait_pid_gone, suspend_process, resume_process,
                         pid_alive, wait_browser_active, wait_tree_recorded, record_file,
                         kill_tree_quietly, shutdown_by_http, wait_tree_gone)

PAGE_PORT = 18817
CLEAN_PORT = 18805
FORCE_PORT = 18806
ORPHAN_PORT = 18807
PRED_PORT = 18812        # 前任实例硬杀留下的孤儿：新实例启动时回收
MULTI_A = 18813          # 多实例：清理只动目标实例
MULTI_B = 18814

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(scope="module")
def pages():
    srv = start_page_server(PAGE_PORT)
    yield f"http://127.0.0.1:{PAGE_PORT}"
    srv.shutdown()


def _assert_graceful_exit(stdout: str) -> None:
    """清理走完的是优雅路径：请求关停之后就是「已退出 ✓」，没有升级。
    只认「优雅关停」四个字不够——「已请求优雅关停」那一行也含它，等到干等满窗口再
    强杀时同样能满足。"""
    assert "已请求优雅关停" in stdout and "已退出 ✓" in stdout, stdout
    assert "升级为" not in stdout and "强制终止" not in stdout, stdout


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
        wait_browser_active(s)
        wait_tree_recorded(home, ORPHAN_PORT)
        r = _run_cleanup(home, "--orphans-only")
        assert r.returncode == 0, r.stdout + r.stderr
        assert "归它自己管" in r.stdout and "回收" not in r.stdout, r.stdout
        assert s.get("/status").get("browser_active") is True       # 服务与浏览器分毫未动
        assert os.path.exists(record_file(home, ORPHAN_PORT))        # 实例记录也原样保留
    finally:
        s.shutdown()
        cleanup_home(home)


def test_cleanup_graceful_reaps_whole_tree(pages: str) -> None:
    """优雅路径：真实 Chromium 进程树（server→driver→Chrome）随服务一并退出。"""
    home = fresh_home("ba-clean-gr-")
    s = Service(CLEAN_PORT, home, extra_args=[f"--url={pages}"])
    s.start()
    try:
        wait_browser_active(s)
        chrome_kids = descendant_pids(s.proc.pid)
        assert chrome_kids, "应有 playwright/Chromium 子进程树"
        server_pid = s.proc.pid
        r = _run_cleanup(home, "--port", str(CLEAN_PORT), timeout=60)
        assert r.returncode == 0, r.stdout + r.stderr
        _assert_graceful_exit(r.stdout)
        assert wait_pid_gone(server_pid), "服务进程应退出"
        for p in chrome_kids:
            assert wait_pid_gone(p, 10), f"子进程 {p} 未随进程树退出（孤儿残留）"
        assert not os.path.exists(record_file(home, CLEAN_PORT))    # 实例记录随实例退场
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
        wait_browser_active(s)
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
        wait_browser_active(s)
        tree = wait_tree_recorded(home, ORPHAN_PORT)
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
        # 主进程退了，子进程（渲染进程、GPU、crashpad）还要一会儿才跟着退：等整棵树都不在
        leftovers = wait_tree_gone(tree, 30)
        if leftovers is None:
            pytest.fail("回收后进程表读不到，无法确认整棵树已退出")
        assert leftovers == [], f"回收后树里还有残留：{[p.pid for p in leftovers]}"
        assert not os.path.exists(record_file(home, ORPHAN_PORT))
    finally:
        s.proc = None
        s.http.close()
        cleanup_home(home)


def test_a_new_instance_reaps_what_its_hard_killed_predecessor_left(pages: str) -> None:
    """前任实例被硬杀、driver 挂死留下的孤儿：同端口的新实例启动时顺手回收——不必等谁
    来跑清理工具。"""
    home = fresh_home("ba-life-pred-")
    s = Service(PRED_PORT, home, extra_args=[f"--url={pages}"])
    tree = {}
    try:
        s.start()
        wait_browser_active(s)
        tree = wait_tree_recorded(home, PRED_PORT)
        driver_pid, browser_pid = tree["driver_pid"], tree["browser_pid"]
        suspend_process(driver_pid)
        s.proc.kill()
        s.proc.wait(timeout=15)
        s.proc = None
        time.sleep(1.5)
        assert pid_alive(driver_pid) and pid_alive(browser_pid), "孤儿应仍在（这正是要回收的）"

        code, out = run_cli(home, "start", "--headless", f"--url={pages}", port=PRED_PORT, timeout=120)
        assert code == 0, out                                     # 新实例就绪
        assert wait_pid_gone(driver_pid, 30) and wait_pid_gone(browser_pid, 30), "前任的孤儿未被回收"
        new_tree = wait_tree_recorded(home, PRED_PORT)
        assert new_tree["driver_pid"] != driver_pid and new_tree["browser_pid"] != browser_pid
    finally:
        if s.proc is not None:
            s.shutdown()
        else:
            shutdown_by_http(PRED_PORT)
        kill_tree_quietly(s, tree)
        cleanup_home(home)


def test_cleanup_only_stops_the_named_instance(pages: str) -> None:
    """同一份用户数据目录上跑着两台实例：清理只动明确指定的那一台——另一台别的会话
    可能正在用。不点名时谁都不关，只如实列出。"""
    home = fresh_home("ba-life-multi-")
    a = Service(MULTI_A, home, extra_args=[f"--url={pages}"])
    b = Service(MULTI_B, home, extra_args=[f"--url={pages}"])
    try:
        a.start()
        b.start()
        wait_browser_active(a)
        wait_browser_active(b)
        assert os.path.exists(record_file(home, MULTI_A)) and os.path.exists(record_file(home, MULTI_B))

        r = _run_cleanup(home)                                   # 不点名：目标 = 配置端口（7788），谁都不是
        assert r.returncode == 0 and "不动它" in r.stdout, r.stdout
        assert a.get("/status")["browser_active"] and b.get("/status")["browser_active"]

        r = _run_cleanup(home, "--port", str(MULTI_A))
        assert r.returncode == 0, r.stdout + r.stderr
        _assert_graceful_exit(r.stdout)
        assert wait_pid_gone(a.proc.pid), "被点名的实例应退出"
        a.proc = None
        assert not os.path.exists(record_file(home, MULTI_A))
        assert os.path.exists(record_file(home, MULTI_B))
        assert b.get("/status")["browser_active"] is True        # 另一台分毫未动
    finally:
        if a.proc is not None:
            a.shutdown()
        a.http.close()
        b.shutdown()
        cleanup_home(home)
