"""browser-agent-client 命令行界面单测 — 参数解析（严格）/ 输出格式化 / 退出码 /
配置有误时不启动任何东西。Python API 的单测在 tests/test_client.py。
不启动服务、不触碰真实浏览器数据；真实子进程用例只用只读的 status 与本地操作。
运行：pytest tests/test_cli.py -q
"""
import base64
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import cli, client as client_mod  # noqa: E402

REPO = os.path.join(os.path.dirname(__file__), "..")

_ON = {"service": "browser_agent", "browser_active": True}
_ATTACH_PENDING = {"service": "browser_agent", "browser_mode": "attach",
                   "browser_active": False, "browser_starting": True}
_ATTACH_FAILED = {"service": "browser_agent", "browser_mode": "attach", "browser_active": False,
                  "browser_error": "浏览器 Chrome 的远程调试端口不可用…"}
_MANAGED_FAILED = {"service": "browser_agent", "browser_mode": "managed", "browser_active": False,
                   "browser_error": "Executable doesn't exist at …/chrome-headless-shell"}


# ── 参数解析 ─────────────────────────────────────────────

def test_parse_args_find_url_flags():
    """旗标一律等值形式（--only=bookmarks）；多关键词按位置参数收集。"""
    sub, pos, opts = cli.parse_args([
        "find-url", "财务", "平台", "--only=bookmarks", "--browser=Chrome",
        "--limit=0", "--since=1d", "--sort=visits",
    ])
    assert sub == "find-url" and pos == ["财务", "平台"]
    assert opts["only"] == "bookmarks" and opts["browser"] == "Chrome"
    assert opts["limit"] == "0" and opts["since"] == "1d" and opts["sort"] == "visits"


def test_parse_args_space_form_flags():
    """空格式（--only history）与等值式（--only=history）都解析——SKILL.md
    文档示例用的是空格式，解析器不能只认等值式把值吞进关键词。"""
    sub, pos, opts = cli.parse_args(
        ["find-url", "agent", "--only", "history", "--limit", "0"])
    assert sub == "find-url" and pos == ["agent"]
    assert opts["only"] == "history" and opts["limit"] == "0"
    sub2, pos2, opts2 = cli.parse_args(
        ["find-url", "--since=7d", "--sort=visits"])
    assert pos2 == [] and opts2["since"] == "7d" and opts2["sort"] == "visits"


@pytest.mark.parametrize("argv", [["attach", "--probe=Google"], ["attach", "--probe", "Google"]])
def test_parse_args_probe_flag_in_both_forms(argv):
    sub, pos, opts = cli.parse_args(argv)
    assert sub == "attach" and pos == [] and opts["probe"] == "Google"


def test_instance_config_defaults_to_unspecified() -> None:
    """不传地址 / 延迟 = 不指定（服务端配置决定）；显式给出才下发。"""
    _, _, opts = cli.parse_args(["start"])
    assert opts["url"] is None and opts["slow_mo"] is None and opts["headless"] is False
    assert cli.parse_args(["start", "--url=http://a.example"])[2]["url"] == "http://a.example"
    assert cli.parse_args(["start", "http://b.example"])[2]["url"] == "http://b.example"
    assert cli.parse_args(["start", "--slow-mo=7"])[2]["slow_mo"] == 7
    assert cli.parse_args(["start", "--slow-mo", "7"])[2]["slow_mo"] == 7
    assert cli.parse_args(["start", "--port", "7100"])[2]["port"] == 7100


def test_headless_does_not_touch_slow_mo_whatever_the_order() -> None:
    """`--headless` 只管无头。它若把 slow_mo 置 0，结果就跟参数顺序有关：
    `--slow-mo 300 --headless` 是 0，反过来是 300——同一个命令行两种语义。"""
    assert cli.parse_args(["start", "--slow-mo", "300", "--headless"])[2]["slow_mo"] == 300
    assert cli.parse_args(["start", "--headless", "--slow-mo", "300"])[2]["slow_mo"] == 300
    assert cli.parse_args(["start", "--headless"])[2]["slow_mo"] is None   # 不指定，不抢配置的活


@pytest.mark.parametrize("argv,word", [
    (["find-url", "http://intranet.example/x"], "http://intranet.example/x"),
    (["sites", "https://example.com/x"], "https://example.com/x"),
    (["attach", "http://127.0.0.1:9222"], "http://127.0.0.1:9222"),
])
def test_free_text_positionals_that_look_like_urls_stay_positional(argv, word) -> None:
    """`sites <URL>` 是读该站点的经验、attach 的目标可以是 http 端点、find-url 的关键词
    可以是地址——它们不能被当成 --url 吞掉（当成 --url 吞掉的话，`sites <URL>` 会变成「列出全部」）。"""
    sub, pos, opts = cli.parse_args(argv)
    assert pos == [word] and opts["url"] is None and sub == argv[0]


@pytest.mark.parametrize("argv,fragment", [
    (["status", "--prot", "8000"], "不认识的参数 --prot"),      # 拼错的参数不会被悄悄忽略
    (["start", "--headles"], "不认识的参数 --headles"),
    (["start", "-x"], "不认识的参数 -x"),
    (["status", "--port=abc"], "参数 --port 应为整数，收到 'abc'"),
    (["status", "--port"], "参数 --port 缺少取值"),
    (["start", "--url", "--headless"], "参数 --url 缺少取值"),   # 不能把 --headless 当成地址
])
def test_parse_args_is_strict(argv, fragment) -> None:
    with pytest.raises(cli.UsageError) as e:
        cli.parse_args(argv)
    assert fragment in str(e.value)


# ── 输出格式化 ───────────────────────────────────────────

def test_print_find_url_bookmarks_and_history(capsys):
    cli.print_find_url({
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
    cli.print_find_url({"ok": True, "bookmarks": [], "history": []}, sort="visits")
    assert "（无匹配结果）" in capsys.readouterr().out


def test_print_find_url_error_path(capsys):
    cli.print_find_url({"ok": False, "error": "未找到任何可辨认的浏览器",
                        "remedy": "安装 Chrome"})
    captured = capsys.readouterr()
    assert "未找到任何可辨认" in captured.err
    assert "安装 Chrome" in captured.out


def test_find_url_bad_limit_isolated(monkeypatch):
    """测试纪律：不在单测里触碰真实浏览器数据——根清单指向空。"""
    from browser_agent import browser_attach as ba
    monkeypatch.setattr(ba, "default_roots", lambda: [])
    c = cli.BrowserAgentClient(auto_start=False)
    res = c.find_url(["x"], limit="abc")
    assert res["ok"] is False and "--limit" in res["error"]
    res2 = c.find_url(["x"], limit="0")
    assert res2["ok"] is False and "未找到任何可辨认" in res2["error"]


# ── main：退出码契约（0 成功 / 1 硬失败 / 2 需要用户动作 / 配置有误）────

class _StubClient:
    """CLI 层测试替身：只提供 main() 用到的表面。"""

    port = 7788

    def __init__(self, status=None, started=True, **kwargs):
        self._status = status
        self._started = started
        self.kwargs = kwargs

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def start_service(self, launch=None):
        return self._started

    def get_status(self):
        return self._status


def _main(monkeypatch, argv, **stub) -> int:
    """用替身客户端跑 main，返回退出码（start 的退出码只取决于浏览器的实际可用性）。"""
    monkeypatch.setattr(cli, "BrowserAgentClient", lambda **kw: _StubClient(**stub))
    return cli.main(argv)


def test_exit_codes_follow_browser_usability(monkeypatch, isolated_home) -> None:
    """0 = 浏览器真可用；1 = 硬失败（起不来 / managed 浏览器起不来）；2 = 需要用户动作
    （attach 等授权 / 目标不可用）。"""
    assert _main(monkeypatch, ["start"], status=None, started=True) == 0
    assert _main(monkeypatch, ["start"], status=_ATTACH_PENDING, started=False) == 2
    assert _main(monkeypatch, ["start"], status=_ATTACH_FAILED, started=False) == 2
    assert _main(monkeypatch, ["start"], status=_MANAGED_FAILED, started=False) == 1
    assert _main(monkeypatch, ["start"], status=None, started=False) == 1


def test_cli_wires_explicit_options_to_the_client(monkeypatch, isolated_home) -> None:
    seen = {}

    class _Rec(_StubClient):
        def __init__(self, **kwargs):
            seen.update(kwargs)
            super().__init__()

    monkeypatch.setattr(cli, "BrowserAgentClient", lambda **kw: _Rec(**kw))
    assert cli.main(["start", "--headless", "--port=7100", "--slow-mo", "7",
                     "--url=http://a.example"]) == 0
    assert seen == {"port": 7100, "base_url": "http://a.example", "slow_mo": 7, "headless": True}


def test_status_reports_the_port_it_actually_probed(monkeypatch, isolated_home, capsys) -> None:
    """端口按配置解析后是什么就报什么（不固定打印字面量 None）。"""
    isolated_home.mkdir(parents=True)
    (isolated_home / "browser_agent.yaml").write_text("server: {port: 7100}", encoding="utf-8")

    class _On7100(_StubClient):
        port = 7100

    monkeypatch.setattr(cli, "BrowserAgentClient", lambda **kw: _On7100())
    assert cli.main(["status"]) == 1
    assert "服务未运行（端口 7100）" in capsys.readouterr().out


def test_cli_broken_config_exits_2_before_starting_anything(monkeypatch, isolated_home, capsys) -> None:
    """配置有误：退出码 2 + 指明哪一项，不构造客户端、不启动任何东西。"""
    isolated_home.mkdir(parents=True)
    (isolated_home / "browser_agent.yaml").write_text("server: {prot: 1}", encoding="utf-8")
    monkeypatch.setattr(cli, "BrowserAgentClient", lambda **kw: pytest.fail("不该构造客户端"))
    for argv in (["status"], ["start"], ["run", '{"commands": [{"action": "get_title"}]}'], ["shutdown"]):
        assert cli.main(argv) == 2 and "server.prot" in capsys.readouterr().err


def test_cli_bad_url_is_a_config_error_before_any_launch(monkeypatch, isolated_home, capsys) -> None:
    """地址漏了协议头（localhost:3000）在配置这一层就指出来，不等到每次导航报「网络不通」。"""
    monkeypatch.setattr(cli, "BrowserAgentClient", lambda **kw: pytest.fail("不该构造客户端"))
    assert cli.main(["start", "--url", "localhost:3000"]) == 2
    assert "base_url 应为完整的绝对地址" in capsys.readouterr().err


def test_local_only_subcommands_ignore_a_broken_config(monkeypatch, isolated_home) -> None:
    """find-url 与 attach 的发现 / 探测 / 清除偏好不依赖服务配置：配置有误也照常可用。"""
    from browser_agent import browser_attach as ba
    isolated_home.mkdir(parents=True)
    (isolated_home / "browser_agent.yaml").write_text("server: {prot: 1}", encoding="utf-8")
    monkeypatch.setattr(ba, "default_roots", lambda: [])
    real_client_cls = cli.BrowserAgentClient       # 先留真类：替换之后再取就是替身自己了

    def _fake_client(**kwargs):
        return real_client_cls(auto_start=False)

    monkeypatch.setattr(cli, "BrowserAgentClient", _fake_client)
    assert cli.main(["find-url", "x", "--limit=abc"]) == 1     # 走到了客户端：没被配置错误拦下
    assert cli.main(["attach", "--forget"]) == 0
    discover = cli.main(["attach", "--discover"])
    assert discover == 0


def test_unknown_subcommand_and_flags_exit_1_without_a_client(monkeypatch, isolated_home, capsys) -> None:
    monkeypatch.setattr(cli, "BrowserAgentClient", lambda **kw: pytest.fail("用法有误不该构造客户端"))
    assert cli.main(["strt"]) == 1 and "未知子命令: strt" in capsys.readouterr().err
    assert cli.main(["start", "--headles"]) == 1 and "不认识的参数 --headles" in capsys.readouterr().err
    assert cli.main([]) == 0 and "browser-agent-client status" in capsys.readouterr().out   # 用法总览
    # -h / --help 的「任意位置、只打印用法」是三个入口的同一约定，统一在 test_help_flag.py 里验


def test_run_without_a_batch_is_a_usage_error(monkeypatch, isolated_home, capsys) -> None:
    monkeypatch.setattr(cli, "BrowserAgentClient", lambda **kw: _StubClient())
    assert cli.main(["run"]) == 1 and "用法: browser-agent-client run" in capsys.readouterr().err


class _NoRequestsHttp:
    """入参不对时 HTTP 客户端一次都不该被用到。"""

    def get(self, *args, **kwargs):
        pytest.fail("入参不对，不该发任何请求")

    def post(self, *args, **kwargs):
        pytest.fail("入参不对，不该发任何请求")

    def close(self):
        pass


def test_run_with_a_bad_batch_exits_1_with_the_reason_and_no_traceback(
        monkeypatch, isolated_home, capsys) -> None:
    """走真实的 client.run：入参不对 → 退出码 1 + 一句原因（stderr），不是一页 traceback；
    期间不连接、不启动服务（下面的替身碰到就判失败）。入参不先校验的话，`run '{"commands":[…]}'`
    会先拉起服务和浏览器，再回一句自相矛盾的 400；JSON 写错则是一页 traceback。"""
    real_cls = cli.BrowserAgentClient
    made = []

    def _guarded_client(**kwargs):
        c = real_cls(auto_start=False, **kwargs)
        c._http.close()
        monkeypatch.setattr(c, "_http", _NoRequestsHttp())
        monkeypatch.setattr(c, "ensure_service_running", lambda: pytest.fail("不该走到启动 / 连接服务"))
        made.append(c)
        return c

    monkeypatch.setattr(cli, "BrowserAgentClient", _guarded_client)
    assert cli.main(["run", '{"commands":[{"action":"get_url"}]}', f"--port={TEST_PORT}"]) == 1
    assert cli.main(["run", "{bad json", f"--port={TEST_PORT}"]) == 1
    err = capsys.readouterr().err
    assert "入参多包了一层" in err and "不是合法 JSON" in err and "Traceback" not in err
    assert made


# ── 真实子进程：入口、输出编码、错误原因可见 ──────────────────

_CLI_ENV_EXTRAS = {"PYTHONFAULTHANDLER": "1"}


# 单测里真实 CLI 子进程统一使用的测试端口：上面没有服务（连接被拒 → 如实报「未运行」）。
# 必须显式给——不给就落到默认端口 7788，那是用户真实服务的端口：只读的 status / attach
# 失败后的退出码判定都会打到它上面，用例结果还会随那台服务的状态漂移
TEST_PORT = "18899"


def _real_cli(home: Path, *args: str, module: str = "browser_agent.client") -> tuple[int, str]:
    """真实 CLI 子进程（args 为模块名之后的参数；不起服务；端口恒为测试端口）。
    严格按 UTF-8 解码：CLI 的 stdout / stderr 都必须是合法 UTF-8——stderr 若按 Windows
    默认的系统代码页输出，非 UTF-8 字节会让捕获端整段丢失或得到乱码。"""
    r = subprocess.run(
        [sys.executable, "-m", module, *args, f"--port={TEST_PORT}"],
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
                                   os.path.join(str(home), "nope-again"), f"--port={TEST_PORT}"],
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
    for module in ("browser_agent.client", "browser_agent.cli"):
        r = subprocess.run(
            [sys.executable, "-c",
             f"import sys, {module}; "
             "print(sys.stdout.encoding.lower(), sys.stderr.encoding.lower())"],
            capture_output=True, encoding="utf-8", timeout=60, check=False, cwd=REPO,
            env=dict(os.environ, PYTHONPATH=REPO, **_CLI_ENV_EXTRAS))
        assert (r.stdout or "").strip().split() == ["utf-8", "utf-8"], (r.stdout, r.stderr)


def test_both_module_entry_points_reach_the_cli(tmp_path: Path) -> None:
    """`python -m browser_agent.client`（Python API 所在的模块）与 `browser_agent.cli`（控制台脚本
    指向的入口）进的是同一个界面；测试端口上没有服务，只读探测后如实退出 1。"""
    for module in ("browser_agent.client", "browser_agent.cli"):
        code, out = _real_cli(tmp_path, "status", module=module)
        assert code == 1 and "服务未运行（端口 18899）" in out, (module, code, out)


def test_real_cli_reports_a_bad_flag_instead_of_a_traceback(tmp_path: Path) -> None:
    """真实子进程里：拼错的参数 / 非整数端口是一句原因 + 退出码 1，不是一页 traceback。"""
    code, out = _real_cli(tmp_path, "status", "--port=abc")
    assert code == 1 and "Traceback" not in out and "应为整数" in out
    code, out = _real_cli(tmp_path, "status", "--prot", "8000")
    assert code == 1 and "Traceback" not in out and "不认识的参数 --prot" in out


# ── 每个子命令的退出码映射（业务成败 → 0 / 1；start / attach 另有「需要用户动作」= 2）──

class _ScriptedClient:
    """按脚本返回结果的替身：方法名 → 返回值；记录调用。"""

    port = 7788

    def __init__(self, script: dict):
        self.script = script
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def __getattr__(self, name):
        def _call(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            value = self.script.get(name, {"ok": True})
            return value() if callable(value) else value
        return _call


@pytest.mark.parametrize("argv, method, result, code", [
    (["run", '{"commands": [{"action": "get_title"}]}'], "run", {"ok": True}, 0),
    (["run", '{"commands": []}'], "run", {"ok": False, "error": "x"}, 1),
    (["check", "dom"], "check", {"ok": True}, 0),
    (["check"], "check", {"ok": False}, 1),
    (["reset"], "reset_session", {"ok": True}, 0),
    (["stop-session"], "stop_session", {"ok": False}, 1),
    (["shutdown"], "shutdown", True, 0),
    (["shutdown"], "shutdown", False, 1),
    (["sites"], "sites", {"ok": True, "patterns": []}, 0),
    (["sites", "example.com"], "read_site", {"ok": False, "matched": False}, 1),
    (["attach", "--discover"], "attach_discover", {"ok": True, "browsers": []}, 0),
    (["attach"], "attach", False, 1),              # 没连上但不是 attach 待授权 → 硬失败
])
def test_subcommand_exit_codes(monkeypatch, isolated_home, capsys, argv, method, result, code):
    script = {name: {"service": None} for name in ("get_status",)}      # 端口上没有服务
    script[method] = result
    client = _ScriptedClient(script)
    monkeypatch.setattr(cli, "BrowserAgentClient", lambda **kw: client)
    assert cli.main(argv) == code
    assert method in {c[0] for c in client.calls}          # 落到了对应的客户端方法上


def test_start_exits_2_only_when_attach_is_pending(monkeypatch, isolated_home, capsys):
    for status, expected in ((_ATTACH_PENDING, 2), (_MANAGED_FAILED, 1), (None, 1)):
        client = _ScriptedClient({"start_service": False, "get_status": status})
        monkeypatch.setattr(cli, "BrowserAgentClient", lambda **kw: client)
        assert cli.main(["start"]) == expected, (status, expected)


def test_sites_reads_the_named_site(monkeypatch, isolated_home, capsys):
    client = _ScriptedClient({"read_site": {"ok": True, "matched": True, "domain": "example.com",
                                            "updated": "2026-12-10", "match_type": "domain",
                                            "content": "经验正文"}})
    monkeypatch.setattr(cli, "BrowserAgentClient", lambda **kw: client)
    assert cli.main(["sites", "https://example.com/x"]) == 0     # 位置参数原样传给 read_site
    assert client.calls[0] == ("read_site", ("https://example.com/x",), {})
    out = capsys.readouterr().out
    assert "# example.com" in out and "经验正文" in out


def test_find_url_and_check_pass_their_options_through(monkeypatch, isolated_home, capsys):
    client = _ScriptedClient({"find_url": {"ok": False, "error": "未找到任何可辨认的浏览器"},
                              "check": {"ok": True, "summary": "检验 [dom] 完成"}})
    monkeypatch.setattr(cli, "BrowserAgentClient", lambda **kw: client)
    assert cli.main(["find-url", "财务", "平台", "--only", "history", "--limit", "5",
                     "--since=7d", "--sort=visits"]) == 1
    assert client.calls[0] == ("find_url", (["财务", "平台"],),
                               {"only": "history", "browser": None, "limit": "5",
                                "since": "7d", "sort": "visits"})
    assert cli.main(["check", "perf"]) == 0
    assert client.calls[-1] == ("check", ("perf",), {})


@pytest.mark.parametrize("batch, expected", [
    ("{bad json", "不是合法 JSON"),
    ("/no/such/batch.json", "命令批文件不存在"),
])
def test_real_run_with_unparsable_input_fails_cleanly(tmp_path: Path, batch: str, expected: str) -> None:
    """真实子进程：run 的入参解析不了 → 退出码 1、原因在输出里、没有 traceback
    （不先校验、直接当 JSON 解析是一页 JSONDecodeError，打错的路径也报成 JSON 语法错）。
    解析先于一切服务交互，所以这两个入参在任何情况下都不会启动服务。"""
    code, out = _real_cli(tmp_path / "home", "run", batch, "--headless")
    assert code == 1 and expected in out and "Traceback" not in out, (code, out)


# ── run / check：stdout 上是报告的 JSON ───────────────────────────────

_PNG = b"\x89PNG\r\n\x1a\nfake"
_ERROR = "未找到匹配 '结算' 的元素"


def _report(tmp_path: Path, written: bool = True) -> dict:
    """一份带失败步骤的报告：失败提示里有整屏截图的 base64。written：报告文件真的落了盘。"""
    (tmp_path / "reports").mkdir(exist_ok=True)
    report_file = str(tmp_path / "reports" / "report_cli-abc_20261221_120000.md")
    return {"ok": False, "session_id": "cli-abc", "summary": "执行了 2 步，1 步成功，1 步失败。",
            "screenshots": [], "errors": [{"step": 2, "action": "find_and_act", "error": _ERROR}],
            "steps": [
                {"step": 1, "action": "get_title", "ok": True, "data": {"title": "示例页"}, "duration_ms": 12},
                {"step": 2, "action": "find_and_act", "ok": False, "error": _ERROR, "duration_ms": 3,
                 "data": {"candidates": []},
                 "hint": {"possible_cause": _ERROR, "suggestion": "看 all_elements",
                          "screenshot_base64": base64.b64encode(_PNG).decode()}},
            ], **({"report_file": report_file} if written else {})}


def test_run_prints_the_report_as_json_on_stdout(monkeypatch, isolated_home, capsys, tmp_path) -> None:
    """命令行的 run 与 POST /run 回的是同一份报告：stdout 上只有这一份 JSON（一行，原样可解析），
    成功步骤的数据、失败步骤的原因与候选都在里面；退出码照旧看 ok。"""
    monkeypatch.setattr(cli, "BrowserAgentClient", lambda **kw: _ScriptedClient({"run": _report(tmp_path)}))
    assert cli.main(["run", '[{"action": "get_title"}]']) == 1
    out, err = capsys.readouterr()
    assert out.count("\n") == 1 and not out.startswith("[客户端]")
    report = json.loads(out)
    assert report["ok"] is False and report["steps"][0]["data"]["title"] == "示例页"
    failed = report["steps"][1]
    assert failed["error"] == _ERROR and failed["data"]["candidates"] == [] and "screenshot_base64" not in failed["hint"]
    assert failed["hint"]["screenshot_path"] == str(tmp_path / "reports" / "report_cli-abc_20261221_120000_step2.png")
    assert Path(failed["hint"]["screenshot_path"]).read_bytes() == _PNG          # 截图落成文件，打不开的 base64 不进终端
    assert "失败截图（步骤 2）" in err and "Traceback" not in err


def test_run_output_is_utf8_without_ascii_escapes(monkeypatch, isolated_home, capsys) -> None:
    monkeypatch.setattr(cli, "BrowserAgentClient",
                        lambda **kw: _ScriptedClient({"run": {"ok": True, "steps": [{"step": 1, "ok": True,
                                                                              "data": {"text": "中文 ✓"}}]}}))
    assert cli.main(["run", '[{"action": "get_text"}]']) == 0
    out, _ = capsys.readouterr()
    assert "中文 ✓" in out and "\\u" not in out and json.loads(out)["steps"][0]["data"]["text"] == "中文 ✓"


def test_run_keeps_the_inline_screenshot_when_it_has_nowhere_to_be_saved(monkeypatch, isolated_home, capsys, tmp_path) -> None:
    """没生成报告文件、或报告目录写不进去：截图留在报告里（base64），不弄丢。"""
    for report in (_report(tmp_path, written=False), {**_report(tmp_path, written=False),
                                                      "report_file": str(tmp_path / "no-such-dir" / "r.md")}):
        monkeypatch.setattr(cli, "BrowserAgentClient", lambda r=report, **kw: _ScriptedClient({"run": r}))
        assert cli.main(["run", '[{"action": "get_title"}]']) == 1
        out, err = capsys.readouterr()
        hint = json.loads(out)["steps"][1]["hint"]
        assert hint["screenshot_base64"] == base64.b64encode(_PNG).decode() and "screenshot_path" not in hint
        assert "失败截图" not in err


def test_progress_lines_of_the_client_go_to_stderr_not_into_the_json(monkeypatch, isolated_home, capsys) -> None:
    """真实客户端在 run 里会打「服务已就绪」「执行了几步」「哪一步失败」：它们走 stderr，stdout 仍然是
    纯粹的一份 JSON。"""
    class _Chatty:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def run(self, batch):
            client_mod._log("服务已就绪（会话: default）")
            client_mod._log("执行了 1 步，1 步成功。")
            return {"ok": True, "steps": [{"step": 1, "ok": True, "data": {"url": "http://x/"}}]}

    monkeypatch.setattr(cli, "BrowserAgentClient", lambda **kw: _Chatty())
    assert cli.main(["run", '[{"action": "get_url"}]']) == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["steps"][0]["data"] == {"url": "http://x/"}
    assert "服务已就绪" in err and "执行了 1 步，1 步成功。" in err and "[客户端]" not in out


def test_check_prints_its_report_as_json_too(monkeypatch, isolated_home, capsys) -> None:
    result = {"ok": True, "type": "dom", "data": {"dom": {"dom_report": [{"label": "button", "count": 3}]}}}
    monkeypatch.setattr(cli, "BrowserAgentClient", lambda **kw: _ScriptedClient({"check": result}))
    assert cli.main(["check", "dom"]) == 0
    out, _ = capsys.readouterr()
    assert json.loads(out) == result and out.count("\n") == 1


def test_run_output_for_a_service_that_is_down_is_still_json(monkeypatch, isolated_home, capsys) -> None:
    down = {"ok": False, "error": "服务未运行", "steps": [], "screenshots": [], "errors": []}
    monkeypatch.setattr(cli, "BrowserAgentClient", lambda **kw: _ScriptedClient({"run": down}))
    assert cli.main(["run", '[{"action": "get_title"}]']) == 1
    out, _ = capsys.readouterr()
    assert json.loads(out) == down
