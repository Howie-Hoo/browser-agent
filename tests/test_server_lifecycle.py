"""服务生命周期单测 — 不该拉浏览器的端点、当前生效配置、崩溃日志、断连标志与日志出口。

启动、关停、实例记录生命周期分别在 test_server_startup / test_server_shutdown /
test_instance_records 中覆盖，共用 server_harness 台架。
运行：pytest tests/test_server_lifecycle.py -q
"""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import app_state  # noqa: E402
from browser_agent import executor  # noqa: E402
from browser_agent import logs  # noqa: E402
from browser_agent import routes  # noqa: E402
from browser_agent.proxy import BrowserProxy  # noqa: E402
from server_harness import (  # noqa: E402
    _FakeBrowser,
    _FakeProxy,
    _FakeReq,
    _raises,
    fresh_state,  # noqa: F401
)


# ── 不该拉浏览器的端点 / 当前生效配置 ──────────────────────

def test_auth_profiles_lists_files_without_launching_a_browser(monkeypatch, fresh_state, isolated_home):
    """GET /auth/profiles 不先 ensure_proxy()：先拉浏览器的话，attach 模式下为了列个清单就凭空弹一次授权请求。"""
    profiles = isolated_home / "profiles"
    profiles.mkdir(parents=True)
    (profiles / "demo.json").write_text(
        json.dumps({"name": "demo", "auth": {"check": {"type": "url"}}}), encoding="utf-8")
    resp = asyncio.run(routes.handle_auth_profiles(_FakeReq()))
    assert json.loads(resp.text) == {"ok": True, "profiles": [
        {"name": "demo", "has_auth": True, "origin": None, "updated_at": None}], "count": 1}
    assert fresh_state.proxy is None


def test_status_reports_the_config_of_the_running_browser(monkeypatch, fresh_state):
    fresh_state.proxy = _FakeProxy()
    fresh_state.browser_config = {**fresh_state.config, "base_url": "http://launched.example", "headless": True}
    monkeypatch.setattr(fresh_state.proxy, "sandbox_info", lambda: {"state": "on", "reason": ""}, raising=False)
    out = json.loads(asyncio.run(routes.handle_status(_FakeReq())).text)
    assert out["browser_active"] is True
    assert out["base_url"] == "http://launched.example" and out["headless"] is True
    fresh_state.proxy = None                                   # 浏览器回收后：报服务级配置
    fresh_state.browser_config = None
    out = json.loads(asyncio.run(routes.handle_status(_FakeReq())).text)
    assert out["base_url"] == fresh_state.config["base_url"]


def test_macro_run_crash_is_logged_and_reported(monkeypatch, fresh_state):
    fresh_state.proxy = _FakeProxy()
    fresh_state._register_session("default", context_mode="user")
    app_state.STATE.macros["m"] = [{"action": "get_title"}]
    monkeypatch.setattr(executor, "execute_commands", _raises(KeyError("surprise")))
    resp = asyncio.run(routes.handle_macro_run(_FakeReq({"name": "m"})))
    out = json.loads(resp.text)
    assert out["ok"] is False and "宏执行崩溃" in out["error"] and "KeyError" in out["error"]
    assert resp.status == 200                                  # 业务端点恒 200


def test_an_unexpected_disconnect_is_flagged_but_our_own_stop_is_not(monkeypatch, capsys) -> None:
    """浏览器意外断开（用户关了浏览器、崩溃）→ 告警；stop() 主动关闭时 disconnected 是
    预期内的 → 不告警，只留 stop() 自己记的那一行结果。"""
    proxy = BrowserProxy(mode="managed")
    proxy._browser = _FakeBrowser()
    proxy._watch_disconnect()
    proxy._browser.handlers["disconnected"](proxy._browser)        # 意外断开
    assert capsys.readouterr().out.count("浏览器连接断开") == 1

    async def _close_all():                   # 真实的 close() 同样会触发 disconnected
        await proxy._browser.close()

    monkeypatch.setattr(proxy, "_close_all", _close_all)
    assert asyncio.run(proxy.stop()) is True
    out = capsys.readouterr().out
    assert "浏览器连接断开" not in out and out.count("浏览器已关闭") == 1


def test_service_log_survives_a_broken_stdout(monkeypatch, isolated_home, capsys):
    """stdout 只是给人看的副本：管道断了不该让日志函数抛异常砸穿调用方（关停收尾里到处在调）。"""
    # 两个全局量用完还原：这个用例会把「stdout 已坏」的标志置位，留在外面的话，之后所有
    # 用例的 logs.service 都不再往 stdout 打
    monkeypatch.setattr(logs, "_LOGGER", None)
    monkeypatch.setattr(logs, "_STDOUT_BROKEN", False)
    path = logs.activate(7788)

    class _Broken:
        def write(self, *a):
            raise BrokenPipeError()

        def flush(self):
            raise BrokenPipeError()
    real_stdout, sys.stdout = sys.stdout, _Broken()
    try:
        logs.service("第一条：stdout 在这一条上坏掉")
        logs.service("第二条：只写文件")
    finally:
        sys.stdout = real_stdout
    for h in logs._LOGGER.handlers:
        h.flush()
    content = open(path, encoding="utf-8").read()
    assert "第一条" in content and "第二条" in content and "stdout 不可写" in content
    assert logs._STDOUT_BROKEN is True                  # 坏了之后的日志只写文件
    for handler in logs._LOGGER.handlers:
        handler.close()
