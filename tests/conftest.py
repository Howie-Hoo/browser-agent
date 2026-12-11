"""共享测试设施：用户数据目录隔离 + 真实服务流量封锁 + 进程树回收替身。

所有需要触碰 ~/.browser-agent 语义的用例统一从这里拿隔离 HOME，
绝不在测试里读写真实用户数据。"""
import os
import urllib.parse
import urllib.request
from pathlib import Path

import httpx
import pytest

from browser_agent import proc_tree

# 用户真实服务的默认端口。机器上常驻着用户正在用的服务（多半是 attach 模式、
# 连着日常浏览器）——任何测试都不得与它通信。
REAL_SERVICE_PORT = 7788


def _touches_real_service(url) -> bool:
    url = getattr(url, "full_url", None) or getattr(url, "url", None) or str(url)
    try:
        return urllib.parse.urlsplit(str(url)).port == REAL_SERVICE_PORT
    except ValueError:
        return False


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """隔离的 BROWSER_AGENT_HOME 根目录（返回路径；环境变量已指向它）。

    autouse：client 的配置解析、附着偏好读取、清理工具读的实例记录都走这个目录。
    哪怕用例自以为不碰用户数据，隔离也在——漏隔离的代价是读到真实附着偏好后
    走错分支，甚至去关停用户正在用的服务。
    """
    home = tmp_path / "home"
    monkeypatch.setenv("BROWSER_AGENT_HOME", str(home))
    return home


@pytest.fixture(autouse=True)
def never_touch_real_service(monkeypatch):
    """测试纪律的代码保障：进程内任何发往真实服务端口的请求直接报错。

    替身没盖住某条网络路径时，请求会真的打到用户的服务上（client 的就绪等待
    就是这样一条路径）。不靠每个用例自觉：httpx 与 urllib 两个出口都在这里拦。
    E2E 用的是 18xxx 测试端口，不受影响。
    """
    real_send = httpx.Client.send
    real_open = urllib.request.OpenerDirector.open

    def _refuse(what):
        raise AssertionError(
            f"测试试图访问真实服务端口 {REAL_SERVICE_PORT}（{what}）——用户可能正在用；"
            "请打桩网络调用，或改用测试端口")

    def guarded_send(self, request, *args, **kwargs):
        if _touches_real_service(request.url):
            _refuse(f"{request.method} {request.url}")
        return real_send(self, request, *args, **kwargs)

    def guarded_open(self, fullurl, *args, **kwargs):
        if _touches_real_service(fullurl):
            _refuse(str(getattr(fullurl, "full_url", fullurl)))
        return real_open(self, fullurl, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "send", guarded_send)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", guarded_open)
    yield


@pytest.fixture(autouse=True)
def reaper_is_a_stub(request, monkeypatch):
    """进程树的登记与回收在单测里默认是替身：真做会列进程表、发终止信号——单测绝不
    真做（AGENTS.md 测试纪律）。不靠每个测试文件自觉：这里是全局默认。
    - snapshot_tree（拉起浏览器后登记进程树）→ 固定的空树；tree_leftovers 自己列
      进程表时视为没有残留：走到真实拉起 / 关闭 / 退出路径的用例不必各自打桩；
    - reap_tree → []（没回收任何人）；list_processes / terminate_tree → 直接判失败：
      用例不该绕过登记去扫进程表或发信号。
    标了 `real_reaper` 的用例才拿回全部真函数，且只动测试自己起的进程。
    E2E（RUN_E2E=1）经真实子进程跑，不受进程内替身影响，也不套这层。"""
    if os.getenv("RUN_E2E") or request.node.get_closest_marker("real_reaper"):
        return
    monkeypatch.setattr(proc_tree, "snapshot_tree", lambda server_pid: proc_tree.empty_tree())
    monkeypatch.setattr(proc_tree, "reap_tree", lambda tree: [])
    # 按给定的进程表做判定照常（纯函数）；要自己去列进程表的调用一律视为「没有残留」
    real_leftovers = proc_tree.tree_leftovers

    def _leftovers_without_process_table(tree, procs=None):
        return real_leftovers(tree, procs) if procs is not None else []
    monkeypatch.setattr(proc_tree, "tree_leftovers", _leftovers_without_process_table)
    monkeypatch.setattr(proc_tree, "list_processes",
                        lambda: pytest.fail("单测不该列进程表（需要真进程表的用例标 real_reaper）"))
    monkeypatch.setattr(proc_tree, "terminate_tree",
                        lambda pid, force=False: pytest.fail("单测不该终止任何进程"))


@pytest.fixture(autouse=True)
def no_real_browser_discovery(request, monkeypatch):
    """测试纪律的代码保障：单测不做真实的浏览器发现。

    浏览器发现（attach 的端点解析、attach --discover、/attach/discover、本地检索找
    profile）会读本机真实的浏览器数据目录、探测它们的调试端口——那是用户的日常浏览器。
    这里把两份「从哪儿找」的清单默认换成空的：没打桩就走到发现路径的用例得到「没找到
    浏览器」的确定结果，摸不到用户的环境，CI 与开发机的结果一致。需要伪造目录的用例自己
    再 monkeypatch 盖在它之上。E2E 要连真实的浏览器，不套这层。
    """
    if os.getenv("RUN_E2E") or request.node.get_closest_marker("real_browser"):
        return
    from browser_agent import browser_attach, browser_probe

    monkeypatch.setattr(browser_attach, "default_roots", lambda: [])
    monkeypatch.setattr(browser_probe, "app_data_roots", lambda: [])


@pytest.fixture
def repo_root() -> Path:
    """仓库根（文档与示例配置的守卫测试用：AGENTS.md / SKILL.md / config.example.yaml）。"""
    return Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def no_real_browser(request, monkeypatch):
    """单测不起真的 Playwright driver / 浏览器：`async_playwright()` 是所有拉起动作的唯一
    入口，在单测里直接判失败（需要它的用例自己打桩替身，盖在它之上即可）。

    不设这道闸时，走到真实 `ensure_proxy` 而没打桩的用例会在用户桌面上弹出一个有头
    浏览器窗口。E2E 的服务都经真实子进程启动，不受进程内替身影响。"""
    if os.getenv("RUN_E2E") or request.node.get_closest_marker("real_browser"):
        return
    import playwright.async_api

    def _forbidden(*args, **kwargs):
        raise AssertionError("单测不该起真的 Playwright driver / 浏览器（需要时打桩替身，或标 real_browser）")
    monkeypatch.setattr(playwright.async_api, "async_playwright", _forbidden)

