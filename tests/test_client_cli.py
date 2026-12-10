"""client CLI 解析与输出单测 — find-url 旗标 / attach --probe / 结果格式化。
不启动服务、不触碰真实浏览器数据。
运行：pytest tests/test_client_cli.py -q
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import client as ba_client  # noqa: E402


def test_parse_args_find_url_flags():
    """旗标一律等值形式（--only=bookmarks）；多关键词按位置参数收集。"""
    sub, pos, opts = ba_client._parse_args([
        "find-url", "财务", "平台", "--only=bookmarks", "--browser=Chrome",
        "--limit=0", "--since=1d", "--sort=visits",
    ])
    assert sub == "find-url" and pos == ["财务", "平台"]
    assert opts["only"] == "bookmarks" and opts["browser"] == "Chrome"
    assert opts["limit"] == "0" and opts["since"] == "1d" and opts["sort"] == "visits"


def test_parse_args_probe_flag_swallowed_safely():
    sub, pos, opts = ba_client._parse_args(["attach", "--probe=Google"])
    assert sub == "attach" and pos == [] and "--probe=Google" not in pos


def test_print_find_url_bookmarks_and_history(capsys):
    ba_client._print_find_url({
        "ok": True,
        "bookmarks": [{"name": "内部门户", "url": "https://p.internal/x",
                       "folder": "工作"}],
        "history": [{"title": "页面", "url": "https://h.com/1",
                     "visited_at_iso": "2026-11-21T10:00:00", "visit_count": 3}],
    })
    out = capsys.readouterr().out
    assert "[书签] 1 条" in out and "内部门户 | https://p.internal/x | 工作" in out
    assert "[历史] 1 条（按最近访问）" in out and "visits=3" in out


def test_print_find_url_empty_and_sort_label(capsys):
    ba_client._print_find_url({"ok": True, "bookmarks": [], "history": []},
                              sort="visits")
    assert "（无匹配结果）" in capsys.readouterr().out


def test_print_find_url_error_path(capsys):
    ba_client._print_find_url({"ok": False, "error": "未找到任何可辨认的浏览器",
                               "remedy": "安装 Chrome"})
    captured = capsys.readouterr()
    assert "未找到任何可辨认" in captured.err
    assert "安装 Chrome" in captured.out


def test_parse_args_space_form_flags():
    """空格式（--only history）与等值式（--only=history）都解析——SKILL.md
    文档示例用的是空格式，解析器不能只认等值式把值吞进关键词。"""
    sub, pos, opts = ba_client._parse_args(
        ["find-url", "agent", "--only", "history", "--limit", "0"])
    assert sub == "find-url" and pos == ["agent"]
    assert opts["only"] == "history" and opts["limit"] == "0"
    sub2, pos2, opts2 = ba_client._parse_args(
        ["find-url", "--since=7d", "--sort=visits"])
    assert pos2 == [] and opts2["since"] == "7d" and opts2["sort"] == "visits"


def test_parse_args_probe_space_form():
    sub, pos, opts = ba_client._parse_args(["attach", "--probe", "Google"])
    assert sub == "attach" and opts.get("probe") == "Google" and pos == []


def test_find_url_bad_limit_isolated(monkeypatch):
    """测试纪律：不在单测里触碰真实浏览器数据——根清单指向空。"""
    from browser_agent import browser_attach as ba
    monkeypatch.setattr(ba, "default_roots", lambda: [])
    c = ba_client.BrowserAgentClient(auto_start=False)
    res = c.find_url(["x"], limit="abc")
    assert res["ok"] is False and "--limit" in res["error"]
    res2 = c.find_url(["x"], limit="0")
    assert res2["ok"] is False and "未找到任何可辨认" in res2["error"]


# ── 实例级配置只在显式给出时才下发给服务端 ─────────────────
# client 的默认值不是用户的意图：默认下发会把服务端配置文件整个盖掉
# （配置里的 browser.base_url 曾因此经 client 永远不生效）

def test_session_start_sends_only_explicit_instance_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """/session/start 会把请求体里的实例级配置写进服务端配置——同理只发显式给出的。"""
    sent = []

    class _Resp:
        def json(self):
            return {"ok": True}

    def _client(**kwargs):
        c = ba_client.BrowserAgentClient(auto_start=False, **kwargs)
        monkeypatch.setattr(c, "ensure_service_running", lambda: True)
        monkeypatch.setattr(c._http, "post",
                            lambda url, json=None, timeout=None: sent.append(json) or _Resp())
        return c

    plain, explicit = _client(), _client(base_url="http://b.example/", headless=True, slow_mo=3)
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


def test_cli_instance_config_defaults_to_unspecified() -> None:
    """CLI 不传地址 / 延迟 = 不指定（服务端配置决定）；显式给出才下发；
    --headless 保持「无头即无延迟」。"""
    _, _, opts = ba_client._parse_args(["start"])
    assert opts["url"] is None and opts["slow_mo"] is None and opts["headless"] is False
    assert ba_client._parse_args(["start", "--url=http://a.example"])[2]["url"] == "http://a.example"
    assert ba_client._parse_args(["start", "http://b.example"])[2]["url"] == "http://b.example"
    assert ba_client._parse_args(["start", "--slow-mo=7"])[2]["slow_mo"] == 7
    assert ba_client._parse_args(["start", "--headless"])[2]["slow_mo"] == 0


def test_cli_wires_unspecified_url_to_client(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = {}

    class _Rec(_StubClient):
        def __init__(self, **kwargs):
            seen.update(kwargs)
            super().__init__()

    from browser_agent import client as cli
    monkeypatch.setattr(cli, "BrowserAgentClient", lambda **kw: _Rec(**kw))
    with pytest.raises(SystemExit):
        _run_main(cli, ["start"])
    assert seen == {"port": None, "base_url": None, "slow_mo": None, "headless": False}


# ── 浏览器就绪等待：两种模式一个口径（返回 True 才算 start 成功）──────────

_ON = {"service": "browser_agent", "browser_active": True}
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


def _client(monkeypatch, statuses, **kwargs):
    c = ba_client.BrowserAgentClient(auto_start=False, **kwargs)
    http = _FakeHttp(statuses)
    monkeypatch.setattr(c, "_http", http)
    monkeypatch.setattr(ba_client.time, "sleep", lambda s: None)
    return c, http


def test_ready_immediately_when_browser_is_active(monkeypatch) -> None:
    c, http = _client(monkeypatch, [_ON])
    assert c._await_browser_ready(_ON) is True
    assert http.calls == []                      # 已就绪：不触发任何会话请求
    assert c._await_browser_ready() is True      # 不传状态时自己读一次 /status


def test_attach_pending_then_connected(monkeypatch) -> None:
    """等授权期间以 /session/start 触发连接；连上即成功。"""
    monkeypatch.setenv("BROWSER_AGENT_ATTACH_READY_SEC", "20")
    c, http = _client(monkeypatch, [_ATTACH_PENDING, _ATTACH_PENDING, {**_ON, "browser_mode": "attach"}])
    assert c._await_browser_ready(_ATTACH_PENDING) is True
    assert http.calls[0] == ("POST", "http://127.0.0.1:7788/session/start",
                             {"session_id": "default", "context": "user"})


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
    """managed 下 Chromium 起不来：start 就失败并给出原因——此前服务一应答就返回成功，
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
    assert ba_client._attach_ready_sec() == 20.0
    monkeypatch.setenv("BROWSER_AGENT_ATTACH_READY_SEC", "3")
    assert ba_client._attach_ready_sec() == 3.0


# ── 启动：只下发显式给出的配置；两种模式都以浏览器就绪为准 ─────────────

_LAUNCH_PREFIX = [sys.executable, "-m", "browser_agent.server"]


def _captured_launch(monkeypatch, precheck=(True, ""), launch=None, **kwargs):
    """跑一次 start_service（服务未在跑 → 拉起 → 就绪），返回 (client, 传给 Popen 的命令行)。"""
    c, http = _client(monkeypatch, [None, _ON], **kwargs)
    prechecks = []
    monkeypatch.setattr(ba_client, "check_system_resources", lambda: prechecks.append(1) or precheck)
    launched = []
    monkeypatch.setattr(ba_client.subprocess, "Popen", lambda cmd, **k: launched.append(cmd))
    ok = c.start_service(launch)
    assert ok is True and len(launched) == 1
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
    """没显式给端口：按配置文件解析（此前配置里的 server.port 经 client 启动不生效）。"""
    isolated_home.mkdir(parents=True)
    (isolated_home / "browser_agent.yaml").write_text("server: {port: 7100}", encoding="utf-8")
    c, cmd = _captured_launch(monkeypatch)
    assert cmd == _LAUNCH_PREFIX + ["--port=7100"]
    assert c.port == 7100 and c._base == "http://127.0.0.1:7100"


def test_launch_with_saved_attach_preference_skips_precheck_and_passes_no_attach_flags(
        monkeypatch, isolated_home) -> None:
    """上次 attach 记住过目标：client 按 attach 处理（不做资源预检），但不再自己拼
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
    import browser_agent.utils as bau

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
    monkeypatch.setattr(ba_client.subprocess, "Popen", lambda cmd, **k: None)
    assert c.start_service() is False and c.started_by_me is True


def test_service_start_timeout_is_reported(monkeypatch, isolated_home) -> None:
    """服务进程迟迟不应答：30s 后带日志路径失败（替身里 sleep 不真等）。"""
    c, _ = _client(monkeypatch, [None])
    monkeypatch.setattr(ba_client.subprocess, "Popen", lambda cmd, **k: None)
    assert c.start_service() is False


# ── 退出码契约（0 成功 / 1 硬失败 / 2 需用户动作 / 配置有误）────

class _StubClient:
    """CLI 层测试替身：只提供 main() 用到的表面。"""

    def __init__(self, status=None, started=True):
        self._status = status
        self._started = started

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def start_service(self, launch=None):
        return self._started

    def get_status(self):
        return self._status


def _run_main(cli, argv):
    old_argv = sys.argv
    sys.argv = ["browser-agent-client"] + argv
    try:
        return cli.main()
    finally:
        sys.argv = old_argv


def _exit_code(monkeypatch, status, started=True) -> int:
    from browser_agent import client as cli

    monkeypatch.setattr(cli, "BrowserAgentClient", lambda **kw: _StubClient(status, started))
    with pytest.raises(SystemExit) as e:
        _run_main(cli, ["start"])
    return e.value.code


def test_exit_codes_follow_browser_usability(monkeypatch, isolated_home) -> None:
    """0 = 浏览器真可用；1 = 硬失败（起不来）；2 = 需要用户动作（attach 等授权 / 目标不可用）。"""
    assert _exit_code(monkeypatch, None, started=True) == 0
    assert _exit_code(monkeypatch, _ATTACH_PENDING, started=False) == 2
    assert _exit_code(monkeypatch, _ATTACH_FAILED, started=False) == 2
    assert _exit_code(monkeypatch, _MANAGED_FAILED, started=False) == 1
    assert _exit_code(monkeypatch, None, started=False) == 1


def test_cli_broken_config_exits_2_before_starting_anything(monkeypatch, isolated_home, capsys) -> None:
    """配置有误：退出码 2 + 指明哪一项，不构造客户端、不启动任何东西。"""
    from browser_agent import client as cli

    isolated_home.mkdir(parents=True)
    (isolated_home / "browser_agent.yaml").write_text("server: {prot: 1}", encoding="utf-8")
    monkeypatch.setattr(cli, "BrowserAgentClient", lambda **kw: pytest.fail("不该构造客户端"))
    for argv in (["status"], ["start"], ["run", '{"commands": [{"action": "get_title"}]}'], ["shutdown"]):
        with pytest.raises(SystemExit) as e:
            _run_main(cli, argv)
        assert e.value.code == 2 and "server.prot" in capsys.readouterr().err


def test_local_only_subcommands_ignore_a_broken_config(monkeypatch, isolated_home) -> None:
    """find-url 与 attach 的发现 / 探测 / 清除偏好不依赖服务配置：配置有误也照常可用。"""
    from browser_agent import browser_attach as ba
    from browser_agent import client as cli

    isolated_home.mkdir(parents=True)
    (isolated_home / "browser_agent.yaml").write_text("server: {prot: 1}", encoding="utf-8")
    monkeypatch.setattr(ba, "default_roots", lambda: [])
    seen = {}
    real_client_cls = cli.BrowserAgentClient       # 先留真类：替换之后再取就是替身自己了

    def _fake_client(**kwargs):
        seen.update(kwargs)
        return real_client_cls(auto_start=False)

    monkeypatch.setattr(cli, "BrowserAgentClient", _fake_client)
    with pytest.raises(SystemExit) as e:
        _run_main(cli, ["find-url", "x", "--limit=abc"])
    assert e.value.code == 1 and seen["port"] is None          # 走到了客户端：没被配置错误拦下
    with pytest.raises(SystemExit) as e:
        _run_main(cli, ["attach", "--forget"])
    assert e.value.code == 0


# ── 错误可见性：失败原因必须出现在输出里（agent 只看得到退出码时无从下手）──

REPO = os.path.join(os.path.dirname(__file__), "..")


_CLI_ENV_EXTRAS = {"PYTHONFAULTHANDLER": "1"}


def _real_cli(home: Path, *args: str) -> tuple[int, str]:
    """真实 CLI 子进程（args 为 browser_agent.client 之后的参数；不起服务）。

    严格按 UTF-8 解码：CLI 的 stdout / stderr 都必须是合法 UTF-8——Windows 上
    stderr 曾是系统代码页，非 UTF-8 字节会让捕获端整段丢失或得到乱码。
    """
    r = subprocess.run(
        [sys.executable, "-m", "browser_agent.client", *args],
        capture_output=True, encoding="utf-8", timeout=120, check=False,
        cwd=REPO, env=dict(os.environ, BROWSER_AGENT_HOME=str(home), PYTHONPATH=REPO,
                           **_CLI_ENV_EXTRAS))
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def _diag_report(home: Path) -> dict:
    """断言失败时才跑的诊断变体：把「哪个环节不出声」一次定位出来。"""
    variants = {
        "stderr-print": [sys.executable, "-c",
                         "import sys; print('err-中文', file=sys.stderr, flush=True); sys.exit(3)"],
        "attach --discover": [sys.executable, "-m", "browser_agent.client",
                              "attach", "--discover"],
        "attach --probe": [sys.executable, "-m", "browser_agent.client", "attach",
                           "--probe", "NoSuchFolderXyz"],
        "attach bad-dir (again)": [sys.executable, "-m", "browser_agent.client", "attach",
                                   os.path.join(str(home), "nope-again")],
    }
    report = {}
    for name, cmd in variants.items():
        r = subprocess.run(
            cmd, capture_output=True, encoding="utf-8", errors="replace", timeout=120,
            check=False, cwd=REPO,
            env=dict(os.environ, BROWSER_AGENT_HOME=str(home), PYTHONPATH=REPO,
                     PYTHONFAULTHANDLER="1"))
        report[name] = {"exit": f"0x{r.returncode & 0xFFFFFFFF:08X}",
                        "stdout": (r.stdout or "")[-400:],
                        "stderr": (r.stderr or "")[-1200:]}
    return report


def test_cli_attach_non_browser_dir_prints_reason(tmp_path: Path) -> None:
    """attach 指向非浏览器目录 → 立即拒绝（不启动服务）、退出码 1，且把原因打出来。

    原因走 stderr：必须是原样的 UTF-8 中文，不能是 \\uXXXX 转义（Windows 上 stderr
    默认系统代码页时就是这样）。
    """
    target = tmp_path / "not-a-browser"
    target.mkdir()
    code, out = _real_cli(tmp_path / "home", "attach", str(target))
    if not (code == 1 and "Local State" in out and "目录不是浏览器数据目录" in out):
        import json
        raise AssertionError(f"exit=0x{code & 0xFFFFFFFF:08X} out={out!r}\n"
                             f"诊断变体: {json.dumps(_diag_report(tmp_path / 'home'), ensure_ascii=False)}")


def test_cli_streams_are_utf8(tmp_path: Path) -> None:
    """CLI 入口把 stdout 与 stderr 都统一成 UTF-8（真实子进程里看实际编码）。
    Windows 上 stderr 默认是系统代码页——同一条报错两个流两种编码，agent 捕获输出
    时拿到的是乱码或替换字符。"""
    r = subprocess.run(
        [sys.executable, "-c",
         "import sys, browser_agent.client; "
         "print(sys.stdout.encoding.lower(), sys.stderr.encoding.lower())"],
        capture_output=True, encoding="utf-8", timeout=60, check=False, cwd=REPO,
        env=dict(os.environ, PYTHONPATH=REPO, **_CLI_ENV_EXTRAS))
    assert (r.stdout or "").strip().split() == ["utf-8", "utf-8"], (r.stdout, r.stderr)


def test_run_prints_error_object_instead_of_empty_line(monkeypatch: pytest.MonkeyPatch,
                                                       capsys: pytest.CaptureFixture[str],
                                                       isolated_home: Path) -> None:
    """服务返回无 summary 的错误对象（如浏览器启动失败）→ 原因打到输出里，不留空行。"""
    class _Resp:
        def __init__(self, data):
            self._data = data

        def json(self):
            return self._data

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
