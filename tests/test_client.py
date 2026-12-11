"""BrowserAgentClient（Python API）单测 — 启动契约 / 就绪等待 / 关停与重启的身份核对 /
失败原因可见性 / started_by_me。不起服务、不触碰真实浏览器数据（httpx 一律替身）。
命令行界面（参数解析、输出、退出码）在 tests/test_cli.py。
运行：pytest tests/test_client.py -q
"""
import os
import re
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import client as ba_client  # noqa: E402
from browser_agent import logs  # noqa: E402

_ON = {"service": "browser_agent", "browser_active": True}
_FOREIGN = {"service": "other-tool", "browser_active": True}
_CLOSING = {"service": "browser_agent", "maintenance": True, "browser_active": True}
_ATTACH_PENDING = {"service": "browser_agent", "browser_mode": "attach",
                   "browser_active": False, "browser_starting": True}
_ATTACH_FAILED = {"service": "browser_agent", "browser_mode": "attach", "browser_active": False,
                  "browser_error": "浏览器 Chrome 的远程调试端口不可用…"}
_MANAGED_STARTING = {"service": "browser_agent", "browser_mode": "managed",
                     "browser_active": False, "browser_starting": True}
_MANAGED_FAILED = {"service": "browser_agent", "browser_mode": "managed", "browser_active": False,
                   "browser_error": "Executable doesn't exist at …/chrome-headless-shell"}


class _Resp:
    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


class _FakeHttp:
    """httpx.Client 替身：记录每一次请求；GET /status 按脚本依次返回（最后一项持续）。"""

    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.calls = []

    def get(self, url, timeout=None):
        self.calls.append(("GET", url))
        return _Resp(self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0])

    def post(self, url, json=None, timeout=None):
        self.calls.append(("POST", url, json))
        return _Resp({"ok": True})

    def close(self):
        pass


class _FakeProc:
    """Popen 替身：exit_code 为 None = 服务进程还在；否则是它退出时的码。"""

    def __init__(self, exit_code=None):
        self.exit_code = exit_code
        self.returncode = exit_code

    def poll(self):
        return self.exit_code


def _client(monkeypatch, statuses, **kwargs):
    c = ba_client.BrowserAgentClient(auto_start=False, **kwargs)
    http = _FakeHttp(statuses)
    monkeypatch.setattr(c, "_http", http)
    monkeypatch.setattr(ba_client.time, "sleep", lambda s: None)
    return c, http


# ── 实例级配置只在显式给出时才下发给服务端 ─────────────────
# client 的默认值不是用户的意图：默认下发会把服务端配置文件整个盖掉
# （默认下发的话，配置里的 browser.base_url 会经 client 永远不生效）

def test_session_start_sends_only_explicit_instance_config(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = []

    def _client_with_http(**kwargs):
        c = ba_client.BrowserAgentClient(auto_start=False, **kwargs)
        monkeypatch.setattr(c, "ensure_service_running", lambda: True)
        monkeypatch.setattr(c._http, "post",
                            lambda url, json=None, timeout=None: sent.append(json) or _Resp({"ok": True}))
        return c

    plain, explicit = _client_with_http(), _client_with_http(
        base_url="http://b.example/", headless=True, slow_mo=3)
    try:
        plain.session_start()
        plain.session_start(url="http://u.example/")
        explicit.session_start()
    finally:
        plain._http.close()
        explicit._http.close()
    assert set(sent[0]) == {"session_id", "owner"}
    assert sent[1]["base_url"] == "http://u.example" and "slow_mo" not in sent[1]
    assert sent[2] == {"session_id": explicit.session_id, "owner": "",
                       "base_url": "http://b.example", "headless": True, "slow_mo": 3}


# ── 浏览器就绪等待：两种模式一个口径（返回 True 才算 start 成功）──────────

def test_ready_immediately_when_browser_is_active(monkeypatch) -> None:
    c, http = _client(monkeypatch, [_ON])
    assert c._await_browser_ready(_ON) is True
    assert http.calls == []                      # 已就绪：不触发任何会话请求
    assert c._await_browser_ready() is True      # 不传状态时自己读一次 /status


def test_attach_pending_then_connected(monkeypatch, capsys) -> None:
    """等授权期间以 /session/start 触发连接；连上即成功。"""
    monkeypatch.setenv("BROWSER_AGENT_ATTACH_READY_SEC", "20")
    c, http = _client(monkeypatch, [_ATTACH_PENDING, _ATTACH_PENDING, {**_ON, "browser_mode": "attach"}])
    assert c._await_browser_ready(_ATTACH_PENDING) is True
    assert http.calls[0] == ("POST", "http://127.0.0.1:7788/session/start",
                             {"session_id": "default", "context": "user"})
    assert "浏览器已附着 ✓" in capsys.readouterr().out   # 标准措辞：文档与手工验证清单都认它


def test_attach_never_connecting_needs_user_action(monkeypatch, capsys) -> None:
    monkeypatch.setenv("BROWSER_AGENT_ATTACH_READY_SEC", "1")
    c, _ = _client(monkeypatch, [_ATTACH_PENDING])
    assert c._await_browser_ready() is False
    err = capsys.readouterr().err
    assert "授权" in err and "服务保持运行" in err


def test_attach_hard_failure_surfaces_the_reason(monkeypatch, capsys) -> None:
    """attach 的分类失败（开关没开 / 端点死）直接带原因返回，agent 不必去翻服务日志。"""
    monkeypatch.setenv("BROWSER_AGENT_ATTACH_READY_SEC", "1")
    c, _ = _client(monkeypatch, [_ATTACH_FAILED])
    assert c._await_browser_ready() is False
    assert "浏览器 Chrome 的远程调试端口不可用" in capsys.readouterr().err


def test_managed_launch_failure_is_reported_at_start(monkeypatch, capsys) -> None:
    """managed 下 Chromium 起不来：start 就失败并给出原因——服务一应答就返回成功的话，
    问题要等到下一条命令才暴露。"""
    c, http = _client(monkeypatch, [_MANAGED_FAILED])
    assert c._await_browser_ready() is False
    assert "Executable doesn't exist" in capsys.readouterr().err
    assert len(http.calls) == 3                # 读一次状态 + 触发一次拉起 + 再读状态：立即失败，不空等


def test_managed_never_ready_times_out(monkeypatch, capsys) -> None:
    monkeypatch.setattr(ba_client, "MANAGED_READY_SEC", 0.01)
    c, _ = _client(monkeypatch, [_MANAGED_STARTING])
    assert c._await_browser_ready() is False
    assert "未就绪" in capsys.readouterr().err


def test_ready_wait_window_env_tolerates_garbage(monkeypatch) -> None:
    monkeypatch.setenv("BROWSER_AGENT_ATTACH_READY_SEC", "soon")
    assert ba_client.attach_ready_sec() == 20.0
    monkeypatch.setenv("BROWSER_AGENT_ATTACH_READY_SEC", "3")
    assert ba_client.attach_ready_sec() == 3.0


# ── 启动：只下发显式给出的配置；两种模式都以浏览器就绪为准 ─────────────

_LAUNCH_PREFIX = [sys.executable, "-m", "browser_agent.server"]


def _captured_launch(monkeypatch, precheck=(True, ""), launch=None, **kwargs):
    """跑一次 start_service（服务未在跑 → 拉起 → 就绪），返回 (client, 传给 Popen 的命令行)。"""
    c, http = _client(monkeypatch, [None, _ON], **kwargs)
    prechecks = []
    monkeypatch.setattr(ba_client, "check_system_resources", lambda: prechecks.append(1) or precheck)
    launched = []
    monkeypatch.setattr(ba_client.subprocess, "Popen", lambda cmd, **k: launched.append(cmd) or _FakeProc())
    assert c.start_service(launch) is True and len(launched) == 1
    c.prechecks = prechecks
    c.http = http
    return c, launched[0]


def test_launch_does_not_override_server_config_by_default(monkeypatch, isolated_home) -> None:
    """client 的默认值不是用户的意图：没显式给就不下发，服务端按配置文件 / 默认值决定。"""
    c, cmd = _captured_launch(monkeypatch)
    assert cmd == _LAUNCH_PREFIX + ["--port=7788"]     # 端口必须给：client 要靠它通信
    assert c.prechecks == [1]                           # managed 模式：client 侧资源预检
    assert c.started_by_me is True


def test_launch_passes_explicit_instance_config(monkeypatch, isolated_home) -> None:
    _, cmd = _captured_launch(monkeypatch, base_url="http://explicit.example", slow_mo=5, headless=True)
    assert cmd == _LAUNCH_PREFIX + ["--port=7788", "--url=http://explicit.example", "--slow-mo=5", "--headless"]


def test_launch_takes_port_from_config_file(monkeypatch, isolated_home) -> None:
    """没显式给端口：按配置文件解析（client 下发自己的端口默认值的话，配置里的 server.port
    经 client 启动就不生效）。"""
    isolated_home.mkdir(parents=True)
    (isolated_home / "browser_agent.yaml").write_text("server: {port: 7100}", encoding="utf-8")
    c, cmd = _captured_launch(monkeypatch)
    assert cmd == _LAUNCH_PREFIX + ["--port=7100"]
    assert c.port == 7100 and c._base == "http://127.0.0.1:7100"


def test_launch_log_reports_the_resolved_address_and_mode(monkeypatch, isolated_home, capsys) -> None:
    """启动日志报的是解析后的地址与模式（配置成 attach + data 地址也一样）——
    报 client 自己的参数会自相矛盾：日志写着「有头」，服务却按 attach 起了。"""
    isolated_home.mkdir(parents=True)
    (isolated_home / "browser_agent.yaml").write_text(
        'browser: {mode: managed, headless: true, base_url: "data:text/html,<title>x</title>"}', encoding="utf-8")
    _, cmd = _captured_launch(monkeypatch)
    assert cmd == _LAUNCH_PREFIX + ["--port=7788"]        # 什么都不下发
    assert "启动服务 → :7788 | data:text/html,<title>x</title> | 无头" in capsys.readouterr().out


def test_launch_with_saved_attach_preference_skips_precheck_and_passes_no_attach_flags(
        monkeypatch, isolated_home) -> None:
    """上次 attach 记住过目标：client 按 attach 处理（不做资源预检），但不自己拼
    附着参数——模式与目标由服务端用同一套配置规则解析。"""
    isolated_home.mkdir(parents=True)
    (isolated_home / "attach.env").write_text("BROWSER_AGENT_ATTACH_DIR=/saved/dir\n", encoding="utf-8")
    _, cmd = _captured_launch(monkeypatch)
    assert cmd == _LAUNCH_PREFIX + ["--port=7788"]


def test_attach_command_launches_with_explicit_target_and_no_precheck(monkeypatch, isolated_home) -> None:
    _, cmd = _captured_launch(monkeypatch, launch={"mode": "attach", "attach_dir": "/explicit/dir"})
    assert cmd == _LAUNCH_PREFIX + ["--port=7788", "--attach-dir=/explicit/dir"]
    _, cmd = _captured_launch(monkeypatch, launch={"mode": "attach", "cdp_endpoint": "ws://127.0.0.1:9222/x"})
    assert cmd == _LAUNCH_PREFIX + ["--port=7788", "--cdp-endpoint=ws://127.0.0.1:9222/x"]
    c, cmd = _captured_launch(monkeypatch, launch={"mode": "attach"})
    assert cmd == _LAUNCH_PREFIX + ["--port=7788", "--attach"] and c.prechecks == []


def test_env_attach_dir_also_means_attach_mode_for_the_client(monkeypatch, isolated_home) -> None:
    monkeypatch.setenv("BROWSER_AGENT_ATTACH_DIR", "/from/env")
    c, _ = _captured_launch(monkeypatch)
    assert c.prechecks == []


def test_precheck_failure_refuses_to_launch(monkeypatch, isolated_home, capsys) -> None:
    c, _ = _client(monkeypatch, [None])
    launched = []
    monkeypatch.setattr(ba_client, "check_system_resources", lambda: (False, "可用内存 100MB 低于阈值"))
    monkeypatch.setattr(ba_client.subprocess, "Popen", lambda cmd, **k: launched.append(cmd))
    assert c.start_service() is False
    assert launched == [] and c.started_by_me is False
    assert "资源预检未通过：可用内存 100MB" in capsys.readouterr().out


def test_start_on_running_service_still_waits_for_browser(monkeypatch, isolated_home, capsys) -> None:
    """服务已在跑但浏览器没连上（attach 等授权）：不假成功，补就绪等待。"""
    monkeypatch.setenv("BROWSER_AGENT_ATTACH_READY_SEC", "1")
    c, http = _client(monkeypatch, [_ATTACH_PENDING])
    assert c.start_service() is False
    assert c.started_by_me is False
    assert http.calls[:2] == [("GET", "http://127.0.0.1:7788/status"),
                              ("POST", "http://127.0.0.1:7788/session/start",
                               {"session_id": "default", "context": "user"})]
    assert "授权" in capsys.readouterr().out


def test_launch_failure_after_http_ready_fails_the_start(monkeypatch, isolated_home) -> None:
    """服务起来了但浏览器起不来：start 失败并带出服务报告的原因。"""
    c, _ = _client(monkeypatch, [None, _MANAGED_FAILED])
    monkeypatch.setattr(ba_client.subprocess, "Popen", lambda cmd, **k: _FakeProc())
    assert c.start_service() is False and c.started_by_me is True


def test_service_start_timeout_is_reported(monkeypatch, isolated_home) -> None:
    """服务进程迟迟不应答：30s 后带日志路径失败（替身里 sleep 不真等）。"""
    c, _ = _client(monkeypatch, [None])
    sleeps = []
    monkeypatch.setattr(ba_client.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(ba_client.subprocess, "Popen", lambda cmd, **k: _FakeProc())
    assert c.start_service() is False
    assert sum(sleeps) == pytest.approx(ba_client.SERVICE_READY_SEC)   # 等满窗口才报超时


def test_server_process_exiting_early_fails_fast_with_the_log_tail(monkeypatch, isolated_home, capsys) -> None:
    """服务进程启动即退出（端口被占、配置有误、缺依赖）：第一轮探测就失败，不空等 30s，
    并把日志末尾带出来——client 拉起的服务 stderr 是丢弃的，日志文件是原因唯一的去处。"""
    (isolated_home / "logs").mkdir(parents=True)
    (isolated_home / "logs" / "server-7788.log").write_text(
        "服务启动失败：端口 7788 已被占用：本实例不启动\n", encoding="utf-8")
    c, _ = _client(monkeypatch, [None])
    sleeps = []
    monkeypatch.setattr(ba_client.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(ba_client, "CONCURRENT_START_GRACE_SEC", 0)   # 端口上并没有别的本服务在应答
    monkeypatch.setattr(ba_client.subprocess, "Popen", lambda cmd, **k: _FakeProc(exit_code=2))
    assert c.start_service() is False and c.started_by_me is True
    assert len(sleeps) == 1                       # 第一轮就发现进程退出了
    err = capsys.readouterr().err
    assert "退出码 2" in err and "端口 7788 已被占用" in err and str(isolated_home) in err


def test_concurrent_cold_start_reuses_the_instance_that_won_the_port(monkeypatch, isolated_home, capsys) -> None:
    """两个会话同时冷启动：端口归先拿到的那台，我们这台只是绑定失败。那台一开始应答就
    直接复用——服务明明起来了，不该让调用方吃一次「启动失败」。"""
    monkeypatch.setattr(ba_client, "check_system_resources", lambda: (True, ""))
    # 探测端口：没有服务 → 拉起 → 第一轮探测仍没有 → 进程已退出 → 窄窗口里那台应答了
    c, http = _client(monkeypatch, [None, None, _ON])
    monkeypatch.setattr(ba_client.subprocess, "Popen", lambda cmd, **k: _FakeProc(exit_code=2))
    assert c.start_service() is True
    assert c.started_by_me is False               # 在跑的那台不是本进程拉起的：不替别人收尾
    assert "直接复用" in capsys.readouterr().out
    assert http.calls[-1] == ("GET", "http://127.0.0.1:7788/status")


def test_early_exit_with_other_codes_does_not_wait_for_a_sibling(monkeypatch, isolated_home, capsys) -> None:
    """退出码不是 2（比如缺依赖的导入失败）：不存在「被同伴抢了端口」这回事，立刻失败。"""
    c, _ = _client(monkeypatch, [None])
    monkeypatch.setattr(ba_client, "CONCURRENT_START_GRACE_SEC", 60)
    sleeps = []
    monkeypatch.setattr(ba_client.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(ba_client.subprocess, "Popen", lambda cmd, **k: _FakeProc(exit_code=1))
    t0 = time.monotonic()
    assert c.start_service() is False and time.monotonic() - t0 < 5
    assert len(sleeps) == 1                       # 只等了启动循环的第一轮，没有进入同伴窗口
    assert "退出码 1" in capsys.readouterr().err


def test_foreign_service_on_the_port_is_never_reused_or_shut_down(monkeypatch, isolated_home, capsys) -> None:
    """端口上是别的服务：不往它上面发任何请求（复用 / 关停都不行），如实报错。"""
    launched = []
    monkeypatch.setattr(ba_client.subprocess, "Popen", lambda cmd, **k: launched.append(cmd))
    c, http = _client(monkeypatch, [_FOREIGN])
    assert c.start_service() is False and launched == []
    assert c.ensure_service_running() is False and c.shutdown() is False
    assert http.calls == [("GET", "http://127.0.0.1:7788/status")] * 3   # 只探测，从不 POST
    err = capsys.readouterr().err
    assert "已被其他服务占用" in err and "不动它" in err


def test_closing_service_is_not_reused_as_running(monkeypatch, isolated_home, capsys) -> None:
    """排水中的旧实例不能当成「已在运行」：它马上就要退出，带过去的新配置也不会生效。"""
    c, http = _client(monkeypatch, [_CLOSING])
    assert c.start_service() is False and http.calls == [("GET", "http://127.0.0.1:7788/status")]
    assert "正在关停" in capsys.readouterr().err


# ── 关停与重启 ───────────────────────────────────────────

def test_shutdown_posts_the_current_instance_id(monkeypatch, isolated_home) -> None:
    c, http = _client(monkeypatch, [{**_ON, "instance_id": "inst-1"}])
    assert c.shutdown() is True
    assert http.calls == [("GET", "http://127.0.0.1:7788/status"),
                          ("POST", "http://127.0.0.1:7788/shutdown", {"instance_id": "inst-1"})]


def test_shutdown_when_down_is_a_no_op(monkeypatch, isolated_home) -> None:
    c, http = _client(monkeypatch, [None])
    assert c.shutdown() is True and http.calls == [("GET", "http://127.0.0.1:7788/status")]


def test_restart_fails_honestly_when_the_old_instance_never_exits(monkeypatch, isolated_home, capsys) -> None:
    """旧实例到期不退（卡在关停排水）：不能把它当成「已在运行」复用报一个假成功——
    它连的还是旧目标，而且马上就要退出。"""
    monkeypatch.setattr(ba_client, "SERVICE_EXIT_STUCK_SEC", 0)
    monkeypatch.setattr(ba_client, "RESTART_MARGIN_SEC", 0)
    launched = []
    monkeypatch.setattr(ba_client.subprocess, "Popen", lambda cmd, **k: launched.append(cmd))
    # 关停前在跑（取到 instance_id 并提交关停）→ 之后一直以维护态应答、迟迟不退出
    c, http = _client(monkeypatch, [_ON, _ON, _CLOSING])
    assert c.restart_service() is False
    assert launched == [] and "未重启" in capsys.readouterr().err
    assert ("POST", "http://127.0.0.1:7788/shutdown", {"instance_id": ""}) in http.calls


def test_restart_waits_for_an_instance_that_is_already_draining(monkeypatch, isolated_home) -> None:
    """别的会话刚发了 shutdown、旧实例还在排水：不必再发一次关停，但要等它真正退出
    再起新的——直接报「正在关停」失败的话，shutdown 之后紧跟的 attach 就会落空。"""
    monkeypatch.setattr(ba_client, "check_system_resources", lambda: (True, ""))
    launched = []
    monkeypatch.setattr(ba_client.subprocess, "Popen", lambda cmd, **k: launched.append(cmd) or _FakeProc())
    # 在跑 → 取状态并关停 → 之后一直以维护态应答、迟迟不退 → 起新实例
    c, http = _client(monkeypatch, [_ON, _ON, _CLOSING, _CLOSING, None, None, _ON])
    assert c.restart_service() is True and len(launched) == 1 and c.started_by_me is True
    assert ("POST", "http://127.0.0.1:7788/shutdown", {"instance_id": ""}) in http.calls


def test_restart_onto_an_already_draining_instance_waits_then_starts(monkeypatch, isolated_home) -> None:
    monkeypatch.setattr(ba_client, "check_system_resources", lambda: (True, ""))
    launched = []
    monkeypatch.setattr(ba_client.subprocess, "Popen", lambda cmd, **k: launched.append(cmd) or _FakeProc())
    c, http = _client(monkeypatch, [_CLOSING, _CLOSING, None, None, _ON])   # 进来时它就已在排水
    assert c.restart_service() is True and len(launched) == 1
    assert not any(call[0] == "POST" for call in http.calls)              # 没有再发一次关停


def test_restart_launches_a_new_instance_once_the_old_one_is_gone(monkeypatch, isolated_home) -> None:
    launched = []
    monkeypatch.setattr(ba_client.subprocess, "Popen", lambda cmd, **k: launched.append(cmd) or _FakeProc())
    # 在跑 → 取状态并关停 → 等到不再应答 → 拉起新实例 → 新实例应答
    monkeypatch.setattr(ba_client, "check_system_resources", lambda: (True, ""))
    c, _ = _client(monkeypatch, [_ON, _ON, None, None, _ON])
    assert c.restart_service() is True and len(launched) == 1
    assert c.started_by_me is True


def test_ensure_service_running_logs_the_session(monkeypatch, isolated_home, capsys) -> None:
    c, _ = _client(monkeypatch, [{**_ON, "session_id": "s-7"}])
    assert c.ensure_service_running() is True
    assert "服务已就绪（会话: s-7）" in capsys.readouterr().out


# ── 错误可见性：失败原因必须出现在输出里（agent 只看得到退出码时无从下手）──

def test_run_prints_error_object_instead_of_empty_line(monkeypatch: pytest.MonkeyPatch,
                                                       capsys: pytest.CaptureFixture[str],
                                                       isolated_home) -> None:
    """服务返回无 summary 的错误对象（如浏览器启动失败）→ 原因打到输出里，不留空行。"""
    c = ba_client.BrowserAgentClient(auto_start=False)
    try:
        monkeypatch.setattr(c, "ensure_service_running", lambda: True)
        monkeypatch.setattr(c._http, "post", lambda *a, **k: _Resp(
            {"ok": False, "error": "浏览器启动失败: Missing X server"}))
        res = c.run([{"action": "get_title"}])
    finally:
        c._http.close()
    captured = capsys.readouterr()
    assert res["ok"] is False
    assert "浏览器启动失败" in captured.err
    assert "浏览器启动失败" not in captured.out and "[客户端] \n" not in captured.out


def test_check_prints_error_object_too(monkeypatch, isolated_home, capsys) -> None:
    c = ba_client.BrowserAgentClient(auto_start=False)
    try:
        monkeypatch.setattr(c, "ensure_service_running", lambda: True)
        monkeypatch.setattr(c._http, "post", lambda *a, **k: _Resp({"ok": False, "error": "会话 'x' 无可用页面"}))
        assert c.check("dom")["ok"] is False
    finally:
        c._http.close()
    assert "无可用页面" in capsys.readouterr().err


# ── 日志末尾（服务起不来时的原因来源）─────────────────────

def test_log_tail_reads_the_last_lines_and_tolerates_a_missing_file(isolated_home) -> None:
    assert logs.tail(7788) == []                       # 还没有日志文件：不报错
    path = isolated_home / "logs" / "server-7788.log"
    path.parent.mkdir(parents=True)
    path.write_text("\n".join(f"line {i}" for i in range(9)) + "\n", encoding="utf-8")
    assert logs.tail(7788) == [f"line {i}" for i in range(4, 9)]   # 默认末尾 5 行
    assert logs.tail(7788, 2) == ["line 7", "line 8"]


# ── started_by_me（谁拉起谁清理的事实源）──────────────────────

def test_started_by_me_defaults_false_and_stays_false_when_already_running(monkeypatch,
                                                                          isolated_home) -> None:
    """默认 False；服务已在运行（start_service 短路分支）不置位——那是别人拉起的。"""
    c, _ = _client(monkeypatch, [_ON])
    assert c.started_by_me is False
    assert c.start_service() is True
    assert c.started_by_me is False


def test_started_by_me_set_only_after_popen(monkeypatch, isolated_home) -> None:
    """真正 Popen 出服务进程才置 True（服务确系本进程拉起）。"""
    c, _ = _captured_launch(monkeypatch)
    assert c.started_by_me is True


# ── run 的入参先校验：形状不对时既不连接也不启动任何服务 ─────────────
# 入参不先校验的话，会先自动拉起服务和浏览器，再由服务端回一句「应为「命令对象数组」，
# 收到「数组」」——字面自相矛盾；JSON 写错了则是一页 traceback。

class _NoRequestsHttp:
    """入参不对时 HTTP 客户端一次都不该被用到。"""

    def get(self, *args, **kwargs):
        pytest.fail("入参不对，不该发任何请求")

    def post(self, *args, **kwargs):
        pytest.fail("入参不对，不该发任何请求")

    def close(self):
        pass


def _untouching_client(monkeypatch: pytest.MonkeyPatch) -> "ba_client.BrowserAgentClient":
    """真实的 BrowserAgentClient，但「连接 / 启动服务」与「发请求」都换成碰到即失败。"""
    c = ba_client.BrowserAgentClient(auto_start=False)
    c._http.close()                       # 真的 httpx 客户端用不上，先关掉
    monkeypatch.setattr(c, "_http", _NoRequestsHttp())
    monkeypatch.setattr(c, "ensure_service_running",
                        lambda: pytest.fail("入参不对，不该走到启动 / 连接服务这一步"))
    return c


@pytest.mark.parametrize("commands, expected", [
    ('{"commands":[{"action":"get_title"}]}', "入参多包了一层"),
    ({"commands": [{"action": "get_title"}], "context": "user"}, "入参多包了一层"),
    ([{"action": "get_title"}, {"foo": 1}], "第 2 条不是命令对象（缺 action）"),
    ([{"action": 3}], "第 1 条的 action 不是非空字符串"),
    ([], "命令数组为空"),
    ("{bad json", "不是合法 JSON"),
    ('"action": "fill", "value": "S3cret-Passw0rd"}', "不是合法 JSON"),   # 丢了开头的括号：按 JSON 报
    ("/no/such/batch.json", "命令批文件不存在"),
    ("my batch.json", "命令批文件不存在：my batch.json"),   # 带空格的路径：照旧回显它
    ("C:\\Users\\me\\[draft].json", "命令批文件不存在：C:\\Users\\me\\[draft].json"),   # 文件名里的方括号（重名下载）
    ("get_title", "命令批文件不存在"),          # 裸单词：既不是文件也不是 JSON
    ("true", "顶层必须是 JSON 数组或对象"),      # 合法 JSON、顶层是标量：不能说成「文件不存在」
    ("   ", "入参为空"),
    (None, "顶层必须是 JSON 数组或对象"),
])
def test_run_rejects_a_bad_batch_before_touching_the_service(
        monkeypatch: pytest.MonkeyPatch, isolated_home, commands, expected) -> None:
    c = _untouching_client(monkeypatch)
    with pytest.raises(ba_client.CommandInputError, match=re.escape(expected)) as raised:
        c.run(commands)
    assert isinstance(raised.value, ValueError)      # 「入参解析失败抛 ValueError」，老调用方照旧


def test_a_broken_inline_batch_is_never_echoed_in_the_error(monkeypatch, isolated_home) -> None:
    """没以 { 或 [ 开头的写坏的命令数组（丢了开头的括号、或前面带了不可见的字符）：内容里
    可能有口令，报错只说 JSON 错在哪一行哪一列，不回显它——像路径的文本才回显。"""
    c = _untouching_client(monkeypatch)
    for broken in ('"action": "fill", "value": "S3cret-Passw0rd"}',
                   chr(0x200B) + '{"action": "fill", "value": "S3cret-Passw0rd"}'):
        with pytest.raises(ba_client.CommandInputError) as raised:
            c.run(broken)
        assert "S3cret" not in str(raised.value) and "不是合法 JSON" in str(raised.value)


@pytest.mark.parametrize("commands, expected", [
    ([{"action": "get_title"}, {"action": "get_url"}], [{"action": "get_title"}, {"action": "get_url"}]),
    ({"action": "get_title"}, [{"action": "get_title"}]),
    ('[{"action":"get_title"}]', [{"action": "get_title"}]),
    ('  {"action":"get_title"}  ', [{"action": "get_title"}]),
    (chr(0xFEFF) + '[{"action":"get_title"}]', [{"action": "get_title"}]),   # 复制粘贴来的，前面带 BOM
])
def test_run_accepts_an_array_a_single_command_or_inline_json(monkeypatch, isolated_home,
                                                              commands, expected) -> None:
    c, _ = _client(monkeypatch, [_ON])
    assert c._parse_commands(commands) == expected


def test_a_wrapped_command_inside_a_real_array_keeps_its_position(monkeypatch, isolated_home) -> None:
    """包了一层的那一条出现在一个正经的命令数组里（第 2 条）：说的是「第 2 条」，不能整句
    换成「入参多包了一层」——入参本来就是命令数组，调用方按那句话无从改起。"""
    c = _untouching_client(monkeypatch)
    with pytest.raises(ba_client.CommandInputError) as raised:
        c.run([{"action": "get_title"}, {"commands": [{"action": "get_url"}]}])
    assert "第 2 条不是命令对象" in str(raised.value) and "多包了一层" not in str(raised.value)


def test_run_accepts_a_json_file_and_names_a_broken_one(monkeypatch, isolated_home, tmp_path) -> None:
    c, _ = _client(monkeypatch, [_ON])
    batch = tmp_path / "batch.json"
    batch.write_text('[{"action": "get_title"}]', encoding="utf-8")
    single = tmp_path / "one.json"
    single.write_text('{"action": "get_url"}', encoding="utf-8")
    with_bom = tmp_path / "bom.json"
    with_bom.write_text('[{"action": "get_title"}]', encoding="utf-8-sig")   # 记事本写出的
    utf16 = tmp_path / "ps.json"
    utf16.write_bytes('[{"action": "get_url"}]'.encode("utf-16"))            # PowerShell 5.1 的重定向写出的
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    assert c._parse_commands(str(batch)) == [{"action": "get_title"}]
    assert c._parse_commands(str(single)) == [{"action": "get_url"}]
    assert c._parse_commands(str(with_bom)) == [{"action": "get_title"}]
    assert c._parse_commands(str(utf16)) == [{"action": "get_url"}]
    with pytest.raises(ba_client.CommandInputError, match="不是合法 JSON"):
        c._parse_commands(str(broken))


def test_a_valid_batch_is_sent_as_given(monkeypatch, isolated_home) -> None:
    """校验只拦不合格的：合格的命令数组原样下发给 /run，不被改写。"""
    c = ba_client.BrowserAgentClient(auto_start=False)
    try:
        monkeypatch.setattr(c, "ensure_service_running", lambda: True)
        sent = []
        monkeypatch.setattr(c._http, "post", lambda url, json=None, **k: sent.append(json) or _Resp(
            {"ok": True, "steps": []}))
        assert c.run({"action": "get_title"})["ok"] is True
    finally:
        c._http.close()
    assert sent[0]["commands"] == [{"action": "get_title"}]
