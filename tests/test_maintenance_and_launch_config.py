"""关停维护态、意外崩溃报文、/session/start 实例级配置与浏览器启动参数单测。"""
import asyncio
import json
import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import app_state  # noqa: E402
from browser_agent import executor  # noqa: E402
from browser_agent import instance  # noqa: E402
from browser_agent import logs  # noqa: E402
from browser_agent import proc_tree  # noqa: E402
from browser_agent import records  # noqa: E402
from browser_agent import routes  # noqa: E402
from browser_agent import shutdown  # noqa: E402
from browser_agent.app_state import AppState  # noqa: E402
from session_harness import (  # noqa: E402
    FakeContext,
    FakeProxy,
    _Abort,
    _AttachedProxy,
    _FakeReq,
    _LaunchedProxy,
    _launch_with,
    _make_state,
    _no_registered_tree,  # noqa: F401
    _post_session_start,
)


# ── 关停维护态（排水拒绝新批）──────────────────────────────

def test_shutdown_requires_matching_instance_id(monkeypatch):
    """实例身份门：不带/带错 instance_id → 409 拒绝且不进维护态。"""
    s = AppState()
    monkeypatch.setattr(app_state, "STATE", s)
    resp = asyncio.run(shutdown.handle_shutdown(_FakeReq({})))
    body = json.loads(resp.text)
    assert body["ok"] is False and resp.status == 409
    assert body["instance_id"] == instance.INSTANCE_ID
    assert s.maintenance is False


def test_shutdown_sets_maintenance_flag(monkeypatch):
    s = AppState()
    monkeypatch.setattr(app_state, "STATE", s)
    resp = asyncio.run(shutdown.handle_shutdown(
        _FakeReq({"instance_id": instance.INSTANCE_ID})))
    body = json.loads(resp.text)
    assert body["ok"] is True
    assert s.maintenance is True


def test_run_refused_while_maintaining(monkeypatch):
    """维护拒绝由中间件统一实施——经中间件调用 handler 验证。"""
    s = AppState()
    s.maintenance = True
    monkeypatch.setattr(app_state, "STATE", s)
    resp = asyncio.run(routes.maintenance_middleware(
        _FakeReq(), routes.handle_run))
    body = json.loads(resp.text)
    assert body["ok"] is False and body["maintenance"] is True
    assert "关停" in body["error"]


def test_maintenance_open_routes_still_served(monkeypatch):
    """白名单路由（/status /sites 等）在维护期照常应答。"""
    s = AppState()
    s.maintenance = True
    monkeypatch.setattr(app_state, "STATE", s)
    for path in ("/status", "/sites", "/macro/list", "/attach/discover"):
        req = _FakeReq()
        req.path = path
        served = {}

        async def _handler(request):
            served["hit"] = True
            return routes.json_response({"ok": True})

        asyncio.run(routes.maintenance_middleware(req, _handler))
        assert served.get("hit") is True, path


# ── 意外崩溃：完整 traceback 落日志，调用方拿到一行可读原因 ──────

@pytest.mark.parametrize("path,handler,crash", [
    ("POST /run", "handle_run", "命令批崩溃"),
    ("POST /check", "handle_check", "检验崩溃"),
])
def test_crash_is_logged_in_full_and_reported_concisely(monkeypatch, path, handler, crash):
    """只把 traceback 的倒数第二行回给调用方、服务日志里什么都没有的话——
    出错了却查不到在哪错的。"""
    logged = []
    monkeypatch.setattr(logs, "log", lambda msg, level="info": logged.append((level, msg)))
    state = _make_state()
    state.proxy.current_url = "http://page.example/"     # 页面有内容：不在导航处提前出错

    async def _boom(*args, **kwargs):
        raise RuntimeError("something broke inside")

    monkeypatch.setattr(app_state, "STATE", state)
    monkeypatch.setattr(executor, "execute_commands", _boom)
    monkeypatch.setattr(executor, "execute_check", _boom)
    req = _FakeReq({"commands": [{"action": "get_title"}], "type": "dom"})
    resp = asyncio.run(getattr(routes, handler)(req))
    body = json.loads(resp.text)
    assert resp.status == 200 and body["ok"] is False            # 业务失败仍是 200
    assert body["error"] == f"{crash}: RuntimeError: something broke inside"
    assert logged and logged[-1][0] == "error"
    assert "Traceback (most recent call last)" in logged[-1][1] and "something broke inside" in logged[-1][1]


def test_maintenance_refuses_refresh_stop_and_auth_profiles(monkeypatch):
    """维护中间件覆盖会话变更类入口：refresh（防排水中清库+auto_save 落盘空态）、
    stop（防与关停并发 stop）、auth/profiles（防排水期拉起浏览器）。"""
    s = AppState()
    s.maintenance = True
    monkeypatch.setattr(app_state, "STATE", s)
    for handler in (routes.handle_session_refresh,
                    routes.handle_session_stop,
                    routes.handle_auth_profiles):
        resp = asyncio.run(routes.maintenance_middleware(
            _FakeReq(), handler))
        body = json.loads(resp.text)
        assert body["ok"] is False and body["maintenance"] is True, handler


# ── /session/start：实例级配置只在冷启动生效 ─────────────────

def test_session_start_ignores_instance_config_while_browser_is_running(monkeypatch):
    """浏览器已在运行：请求体里的实例级配置不生效、不落盘，并如实列出被忽略的键。"""
    state = _make_state()
    monkeypatch.setattr(app_state, "STATE", state)
    before = dict(state.config)
    body = {"session_id": "late", "base_url": "http://changed.example", "slow_mo": 77}
    resp = _post_session_start(body)
    out = json.loads(resp.text)
    assert out["ok"] is True and out["ignored"] == ["base_url", "slow_mo"]
    assert "未生效" in out["warning"] and "shutdown" in out["warning"]
    assert state.config == before            # 全局配置分毫未动
    assert "late" in state.sessions          # 会话本身照常建立


def test_session_start_without_instance_config_raises_no_warning(monkeypatch):
    """什么都没传的普通新会话：不会收到「实例级配置未生效」的警告。"""
    state = _make_state()
    monkeypatch.setattr(app_state, "STATE", state)
    out = json.loads(_post_session_start({"session_id": "plain"}).text)
    assert out["ok"] is True and "warning" not in out and "ignored" not in out


def test_session_start_same_values_are_not_reported_as_ignored(monkeypatch):
    state = _make_state()
    monkeypatch.setattr(app_state, "STATE", state)
    body = {"session_id": "same", "base_url": state.config["base_url"], "headless": state.config["headless"]}
    out = json.loads(_post_session_start(body).text)
    assert out["ok"] is True and "ignored" not in out


def test_session_start_passes_instance_config_only_to_the_cold_start(monkeypatch):
    """浏览器未运行（冷启动）：请求带入的实例级配置交给这次拉起——且只交给它。
    服务级配置分毫不动（写进全局配置的话：浏览器空闲回收后，下一个会话的冷启动
    就沿用了别人请求里的地址）。"""
    state = AppState()
    monkeypatch.setattr(app_state, "STATE", state)
    seen = {}
    real_ensure = state.ensure_proxy

    async def _ensure_proxy(launch=None):
        seen["launch"] = launch
        return await real_ensure(launch)
    monkeypatch.setattr(state, "ensure_proxy", _ensure_proxy)
    monkeypatch.setattr(app_state, "BrowserProxy", _LaunchedProxy)
    before = dict(state.config)
    out = json.loads(_post_session_start(
        {"session_id": "cold", "base_url": "http://cold.example", "headless": True, "slow_mo": 9}).text)
    assert out["ok"] is True and "ignored" not in out and "warning" not in out
    assert seen["launch"] == {"base_url": "http://cold.example", "headless": True, "slow_mo": 9}
    assert state.config == before                                # 服务级配置没被请求改写
    assert state.browser_config["base_url"] == "http://cold.example"   # 当前浏览器的实际配置
    assert out["base_url"] == "http://cold.example" and out["headless"] is True


def test_running_browser_config_is_what_later_requests_are_compared_against(monkeypatch):
    """浏览器已在运行：请求带的值与**正在运行的那个浏览器**比。值本来就一致就不算被忽略。"""
    state = _make_state()
    state.browser_config = {**state.config, "base_url": "http://launched.example", "headless": True}
    monkeypatch.setattr(app_state, "STATE", state)
    same = json.loads(_post_session_start({"session_id": "a", "base_url": "http://launched.example",
                                           "headless": True}).text)
    assert same["ok"] and "ignored" not in same
    other = json.loads(_post_session_start({"session_id": "b", "base_url": "http://other.example",
                                            "headless": False}).text)
    assert other["ignored"] == ["base_url", "headless"] and "未生效" in other["warning"]


# ── 配置 → 浏览器启动参数 ─────────────────────────────────

def test_ensure_proxy_forwards_the_whole_config_to_the_browser(monkeypatch, isolated_home):
    """Config 里的每一项都真的传到 BrowserProxy：超时、代理认证、沙箱开关、凭证加载。"""
    import browser_agent.utils as bau

    state = AppState()
    state.config.update({"timeout_ms": 4321, "proxy_server": "http://proxy:8080",
                         "proxy_username": "u", "proxy_password": "p", "no_sandbox": True,
                         "auto_load_state": False, "ignore_https_errors": True,
                         "record_video_dir": "/tmp/v", "record_har_path": "/tmp/v/a.har",
                         "stealth_enabled": False, "base_url": "http://app.example/",
                         "viewport_w": 800, "viewport_h": 600, "slow_mo": 3, "headless": True})
    seen = {}

    class _Recorder:
        def __init__(self, **kwargs):
            seen.update(kwargs)
            raise _Abort()

    monkeypatch.setattr(app_state, "STATE", state)
    monkeypatch.setattr(app_state, "BrowserProxy", _Recorder)
    monkeypatch.setattr(bau, "check_system_resources", lambda: (True, ""))
    with pytest.raises(_Abort):
        asyncio.run(state.ensure_proxy())
    assert seen == {"base_url": "http://app.example/", "headless": True, "slow_mo": 3,
                    "viewport_w": 800, "viewport_h": 600, "timeout": 4321,
                    "proxy_server": "http://proxy:8080", "proxy_username": "u", "proxy_password": "p",
                    "record_video_dir": "/tmp/v", "record_har_path": "/tmp/v/a.har",
                    "no_storage": True, "no_sandbox": True, "ignore_https_errors": True,
                    "mode": "managed", "attach_dir": "", "cdp_endpoint": "",
                    "stealth_enabled": False, "storage_guard": state.shared_context_refusal,
                    "context_resolver": state.session_context}
    assert state.browser_error and "browser_error" not in seen   # 失败原因留在运行态
    assert state.browser_starting is False                        # 失败也要复位「启动中」


def test_browser_error_is_cleared_after_a_successful_launch(monkeypatch):
    """上一次启动失败的原因不能一直挂着：下一次成功后清掉，client 才不会误报。"""
    state = AppState()
    state.browser_error = "上次的失败"

    class _Working(FakeProxy):
        def __init__(self, **kwargs):
            super().__init__()
            self._contexts["default"] = FakeContext("default")   # 与真实 proxy 一致：启动后只有 context，没有页

        async def start(self):
            pass

    monkeypatch.setattr(app_state, "STATE", state)
    monkeypatch.setattr(app_state, "BrowserProxy", _Working)
    asyncio.run(state.ensure_proxy())
    assert state.proxy is not None and state.browser_error is None
    assert state.has_session("default") and not state.has_live_page("default")   # 启动本身不开页


def test_attach_launch_records_only_the_driver_and_survives_an_empty_snapshot(monkeypatch):
    """attach 模式连的是用户日常浏览器：只有 driver 是本服务拉起的，登记里不该出现浏览器。
    这一步若在浏览器连上之后对空记录取键，抛的是 KeyError：浏览器已连上，请求却报失败——
    认不出进程树时登记为空树即可，绝不能把一次成功的启动变成失败。"""
    state = _launch_with(monkeypatch, _AttachedProxy, {})      # 完全认不出：空 dict
    assert state.proxy is not None and state.browser_error is None
    assert records.current_tree() == records.empty_tree()

    state = _launch_with(monkeypatch, _AttachedProxy, {"driver_pid": 11, "browser_pid": 0, "profile_dir": ""})
    assert records.current_tree() == {**proc_tree.empty_tree(), "driver_pid": 11}
    with open(records.path_for(state.config["port"]), encoding="utf-8") as f:
        info = json.load(f)
    assert info["pid"] == os.getpid() and info["instance_id"] == instance.INSTANCE_ID
    assert info["tree"] == {**proc_tree.empty_tree(), "driver_pid": 11}


def test_managed_launch_records_the_tree_in_the_instance_record(monkeypatch):
    seen = {}
    monkeypatch.setattr(proc_tree, "reap_tree",
                        lambda tree: seen.update(reaped=dict(tree)) or [])
    monkeypatch.setattr(records, "_tree", {"driver_pid": 1, "browser_pid": 2, "profile_dir": "/old"})
    state = _launch_with(monkeypatch, _LaunchedProxy, {
        "driver_pid": 11, "browser_pid": 12,
        "profile_dir": os.path.join(tempfile.gettempdir(), "playwright_chromiumdev_profile-t")})
    assert seen["reaped"] == {"driver_pid": 1, "browser_pid": 2, "profile_dir": "/old"}  # 上一次的登记先被核一遍
    assert records.current_tree() == {**proc_tree.empty_tree(), "driver_pid": 11, "browser_pid": 12,
                                      "profile_dir": os.path.join(tempfile.gettempdir(),
                                                                  "playwright_chromiumdev_profile-t")}
    with open(records.path_for(state.config["port"]), encoding="utf-8") as f:
        assert json.load(f)["tree"] == records.current_tree()


def test_status_exposes_browser_error_and_config_sources(monkeypatch):
    state = _make_state()
    state.browser_error = "Executable doesn't exist"
    state.config.update({"config_file": "/x/browser_agent.yaml", "headless_auto": True})
    monkeypatch.setattr(app_state, "STATE", state)
    monkeypatch.setattr(state.proxy, "current_url", None, raising=False)
    monkeypatch.setattr(state.proxy, "sandbox_info", lambda: None, raising=False)
    out = json.loads(asyncio.run(routes.handle_status(_FakeReq())).text)
    assert out["browser_error"] == "Executable doesn't exist"
    assert out["config_file"] == "/x/browser_agent.yaml" and out["headless_auto"] is True
