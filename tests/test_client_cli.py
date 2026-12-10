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


# ── 退出码契约（0 成功 / 1 硬失败 / 2 需用户动作）──────────

class _StubClient:
    """CLI 层测试替身：只提供 main() 用到的表面（start_service/get_status）。"""

    def __init__(self, status=None):
        self._status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def start_service(self):
        return False

    def get_status(self):
        return self._status


def test_exit_code_2_when_attach_browser_not_connected(monkeypatch, capsys):
    """服务在但 attach 浏览器未连上（等授权/目标不可用）→ CLI 退出码 2。"""
    from browser_agent import client as cli

    monkeypatch.setattr(cli, "BrowserAgentClient", lambda **kw: _StubClient(
        status={"service": "browser_agent", "browser_mode": "attach",
                "browser_active": False}))
    with pytest.raises(SystemExit) as e:
        _run_main(cli, ["start"])
    assert e.value.code == 2


def _run_main(cli, argv):
    import sys as _sys
    old = _sys.argv
    _sys.argv = ["browser-agent-client"] + argv
    try:
        return cli.main()
    finally:
        _sys.argv = old


def test_exit_code_1_on_plain_failure(monkeypatch):
    from browser_agent import client as cli

    monkeypatch.setattr(cli, "BrowserAgentClient", lambda **kw: _StubClient(status=None))
    with pytest.raises(SystemExit) as e:
        _run_main(cli, ["start"])
    assert e.value.code == 1


# ── attach 就绪等待（授权提示 + 超时返回 False）────────────

def test_await_attach_ready_success_then_timeout(monkeypatch, isolated_home):
    from types import SimpleNamespace
    from browser_agent.client import BrowserAgentClient

    monkeypatch.setenv("BROWSER_AGENT_ATTACH_READY_SEC", "1")
    monkeypatch.setattr("time.sleep", lambda s: None)  # 纯逻辑测试不吃真实等待
    c = BrowserAgentClient.__new__(BrowserAgentClient)
    c._http = SimpleNamespace(post=lambda *a, **k: None)

    seq = [{"browser_active": False}, {"browser_active": True}]
    monkeypatch.setattr(c, "get_status",
                        lambda: seq.pop(0) if seq else {"browser_active": True})
    assert c._await_attach_ready() is True

    seq2 = [{"browser_active": False}] * 50
    monkeypatch.setattr(c, "get_status",
                        lambda: seq2.pop(0) if seq2 else {"browser_active": False})
    assert c._await_attach_ready() is False


def test_start_service_waits_when_attach_not_connected(monkeypatch):
    """服务已在但 attach 未连上：start 补就绪等待（退出码契约），不假成功。"""
    from types import SimpleNamespace
    from browser_agent.client import BrowserAgentClient

    c = BrowserAgentClient.__new__(BrowserAgentClient)
    c._http = SimpleNamespace(post=lambda *a, **k: None)
    monkeypatch.setattr(c, "is_running", lambda: True)
    waited = []
    monkeypatch.setattr(c, "_await_attach_ready", lambda: waited.append(1) or True)

    monkeypatch.setattr(c, "get_status",
                        lambda: {"service": "browser_agent", "browser_mode": "attach", "browser_active": False})
    assert c.start_service() is True and waited == [1]

    monkeypatch.setattr(c, "get_status",
                        lambda: {"service": "browser_agent", "browser_mode": "managed", "browser_active": True})
    waited.clear()
    assert c.start_service() is True and waited == []


# ── 实例级配置只在显式给出时才下发给服务端 ─────────────────
# client 的默认值不是用户的意图：默认下发会把服务端配置文件整个盖掉
# （配置里的 browser.base_url 曾因此经 client 永远不生效）

def _captured_launch(monkeypatch: pytest.MonkeyPatch, isolated_home: Path,
                     **kwargs) -> list:
    """跑一次 start_service，返回传给 Popen 的命令行。隔离 HOME：不读真实 attach 偏好。"""
    import browser_agent.utils as bau

    c = ba_client.BrowserAgentClient(auto_start=False, **kwargs)
    monkeypatch.setattr(c, "get_status", lambda: None)
    monkeypatch.setattr(bau, "check_system_resources", lambda: (True, ""))
    launched = []
    monkeypatch.setattr(ba_client.subprocess, "Popen", lambda cmd, **k: launched.append(cmd))
    monkeypatch.setattr(c, "is_running", lambda: True)   # 就绪轮询立即成功
    monkeypatch.setattr(ba_client.time, "sleep", lambda s: None)
    assert c.start_service() is True
    return launched[0]


def test_launch_does_not_override_server_config_by_default(monkeypatch: pytest.MonkeyPatch,
                                                           isolated_home: Path) -> None:
    cmd = _captured_launch(monkeypatch, isolated_home)
    assert "--port=7788" in cmd                      # 端口必须给：client 要靠它通信
    assert not [a for a in cmd if a.startswith("--url") or a.startswith("--slow-mo")]
    assert "--headless" not in cmd


def test_launch_passes_explicit_instance_config(monkeypatch: pytest.MonkeyPatch,
                                                isolated_home: Path) -> None:
    cmd = _captured_launch(monkeypatch, isolated_home, base_url="http://explicit.example",
                           slow_mo=5, headless=True)
    assert "--url=http://explicit.example" in cmd
    assert "--slow-mo=5" in cmd and "--headless" in cmd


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
    assert seen["base_url"] is None and seen["slow_mo"] is None and seen["headless"] is False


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

def test_started_by_me_defaults_false_and_stays_false_when_already_running(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """默认 False；服务已在运行（start_service 短路分支）不置位——那是别人拉起的。"""
    from browser_agent.client import BrowserAgentClient

    c = BrowserAgentClient(auto_start=False)
    assert c.started_by_me is False
    monkeypatch.setattr(c, "get_status",
                        lambda: {"service": "browser_agent", "pid": 1})
    assert c.start_service() is True
    assert c.started_by_me is False


def test_started_by_me_set_only_after_popen(isolated_home: Path,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
    """真正 Popen 出服务进程才置 True（服务确系本进程拉起）。

    isolated_home 必须：否则 start_service 会读到真实 ~/.browser-agent 里已保存的
    attach 偏好而走 attach 分支——那不是「拉起」路径，还会真等 20s 授权窗口。"""
    import browser_agent.utils as bau
    from browser_agent.client import BrowserAgentClient

    monkeypatch.setattr(ba_client.time, "sleep", lambda s: None)  # 就绪轮询不吃真实等待
    c = BrowserAgentClient(auto_start=False)
    monkeypatch.setattr(c, "get_status", lambda: None)
    monkeypatch.setattr(bau, "check_system_resources", lambda: (True, ""))
    popened = []
    monkeypatch.setattr(ba_client.subprocess, "Popen", lambda *a, **k: popened.append(1))
    monkeypatch.setattr(c, "is_running", lambda: True)   # 就绪轮询立即成功
    assert c.start_service() is True
    assert popened == [1] and c.started_by_me is True
