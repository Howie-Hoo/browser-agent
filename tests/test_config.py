"""配置解析单测 — config 模块（client 与 server 共用的唯一解析入口）。

覆盖：配置文件定位与严格校验、优先级（显式给出 > 环境变量 > 配置文件 > 已存偏好 >
默认值）、模式推导、无显示自动无头、服务端命令行解析，以及两条防再犯的守卫：
配置示例里的每个键都被真的读取；Config 里没有哪个来源都设不到的死字段。
全部用例在隔离 HOME / 临时包目录下运行，不读真实 ~/.browser-agent。
运行：pytest tests/test_config.py -q
"""
import dataclasses
import os
import re
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import config as cfg  # noqa: E402
from browser_agent import app_state  # noqa: E402
from browser_agent import server  # noqa: E402

REPO = os.path.join(os.path.dirname(__file__), "..")


@pytest.fixture
def isolated(isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """与真实环境隔离：包目录指到临时位置（伪仓库根），不读环境变量、不读真实偏好。"""
    pkg = tmp_path / "repo" / "browser_agent"
    pkg.mkdir(parents=True)
    monkeypatch.setattr(cfg, "_HERE", str(pkg))
    for name in ("BROWSER_AGENT_CONFIG", "BROWSER_AGENT_MODE",
                 "BROWSER_AGENT_ATTACH_DIR", "BROWSER_AGENT_CDP_ENDPOINT"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path / "repo"


def _user_yaml(home: Path, text: str) -> Path:
    home.mkdir(parents=True, exist_ok=True)
    path = home / "browser_agent.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def _defaults_on_this_platform(**changes) -> cfg.Config:
    """默认配置在当前平台上的实际样子：无显示的 Linux（CI / SSH）上 managed 模式自动
    改无头——有桌面的机器上才是原样的默认值。"""
    expected = cfg.Config(**changes)
    if cfg.displayless_reason():
        expected = dataclasses.replace(expected, headless=True, headless_auto=True)
    return expected


# ── 配置文件定位 ──────────────────────────────────────────

def test_no_config_anywhere_means_defaults_without_side_effects(isolated, isolated_home):
    assert cfg.config_file_path() == ""
    resolved = cfg.resolve_config()
    assert resolved == _defaults_on_this_platform(config_file="")
    assert not isolated_home.exists()          # 纯路径计算：不建目录


def test_repo_root_config_when_running_from_source(isolated: Path, isolated_home) -> None:
    (isolated / "browser_agent.yaml").write_text("server: {port: 7001}", encoding="utf-8")
    assert os.path.normpath(cfg.config_file_path()) == str(isolated / "browser_agent.yaml")


def test_user_data_dir_config_for_installed_package(isolated, isolated_home) -> None:
    path = _user_yaml(isolated_home, "server: {port: 7002}")
    assert cfg.config_file_path() == str(path)


def test_repo_root_beats_user_data_dir(isolated: Path, isolated_home) -> None:
    _user_yaml(isolated_home, "server: {port: 7002}")
    (isolated / "browser_agent.yaml").write_text("server: {port: 7001}", encoding="utf-8")
    assert os.path.normpath(cfg.config_file_path()) == str(isolated / "browser_agent.yaml")


def test_env_config_path_wins_and_missing_file_is_an_error(isolated, isolated_home, tmp_path,
                                                          monkeypatch) -> None:
    """BROWSER_AGENT_CONFIG 指定了就以它为准：文件不存在直接报错，不悄悄改读别处。"""
    _user_yaml(isolated_home, "server: {port: 7002}")
    explicit = tmp_path / "explicit.yaml"
    monkeypatch.setenv("BROWSER_AGENT_CONFIG", str(explicit))
    assert cfg.config_file_path() == str(explicit)
    with pytest.raises(cfg.ConfigError, match="读不了配置文件"):
        cfg.resolve_config()
    explicit.write_text("server: {port: 7003}", encoding="utf-8")
    assert cfg.resolve_config().port == 7003


# ── 严格校验 ──────────────────────────────────────────────

def test_valid_config_is_read(isolated, isolated_home) -> None:
    _user_yaml(isolated_home, """
browser:
  base_url: "http://app.example"
  headless: true
  slow_mo: 25
  viewport: {width: 800, height: 600}
  timeout: 5000
  ignore_https_errors: true
  no_sandbox: true
  record_video_dir: "/tmp/rec"
  record_har_path: "/tmp/rec.har"
server: {port: 7004}
proxy: {server: "http://proxy:8080", username: "u", password: "p"}
stealth: {enabled: false}
storage: {auto_load_state: false, auto_save_state: true}
""")
    c = cfg.resolve_config()
    assert (c.port, c.base_url, c.headless, c.slow_mo) == (7004, "http://app.example", True, 25)
    assert (c.viewport_w, c.viewport_h, c.timeout_ms) == (800, 600, 5000)
    assert (c.ignore_https_errors, c.no_sandbox, c.record_video_dir, c.record_har_path) == (
        True, True, "/tmp/rec", "/tmp/rec.har")
    assert c.proxy_server == "http://proxy:8080" and c.proxy_username == "u" and c.proxy_password == "p"
    assert (c.stealth_enabled, c.auto_load_state, c.auto_save_state) == (False, False, True)
    assert c.config_file == str(isolated_home / "browser_agent.yaml")


@pytest.mark.parametrize("text,fragment", [
    ("server: {port: ", "不是合法 YAML"),
    ("server: {prot: 7001}", "不认识的配置项 server.prot"),
    ("port: 7001", "不认识的配置项 port"),                 # 只认嵌套格式
    ("browser: {slowmo: 1}", "不认识的配置项 browser.slowmo"),
    ("server: [7001]", "应为配置表"),
    ("server: {port: '7001'}", "port 应为"),
    ("server: {port: 0}", "port 应为"),
    ("browser: {headless: 'false'}", "headless 应为"),
    ("browser: {mode: remote}", "mode 应为"),
    ("browser: {viewport: {width: 'wide'}}", "viewport.width 应为"),
])
def test_broken_config_fails_fast_with_a_pointing_message(isolated, isolated_home, text, fragment) -> None:
    """配置是用户的明确意图：写错了直接报错并指出是哪一项，不静默退回默认值。"""
    path = _user_yaml(isolated_home, text)
    with pytest.raises(cfg.ConfigError) as e:
        cfg.resolve_config()
    assert fragment in str(e.value) and str(path) in str(e.value)


def test_config_errors_never_echo_a_password(isolated, isolated_home) -> None:
    """校验报错会进 stderr 和日志文件：口令类型的配置项写错了，只说哪一项不对、不回显取值；
    YAML 语法错只说问题与行列，不带出错那一行的内容（那一行可能就是口令）。"""
    _user_yaml(isolated_home, 'proxy: {server: "http://proxy:8080", password: 123456}')
    with pytest.raises(cfg.ConfigError) as e:
        cfg.resolve_config()
    assert "proxy.password 应为字符串" in str(e.value) and "123456" not in str(e.value)
    assert "<已隐藏>（整数）" in str(e.value)      # 取值藏起来，类型留着：这句错多半是口令没加引号

    _user_yaml(isolated_home, 'server: {port: 7001}\nproxy:\n  password: "S3cret-Passw0rd\n')   # 引号没闭合
    with pytest.raises(cfg.ConfigError) as e:
        cfg.resolve_config()
    assert "不是合法 YAML" in str(e.value) and re.search(r"第 \d+ 行第 \d+ 列", str(e.value))
    assert "S3cret" not in str(e.value)
    # 不涉及口令的取值照旧回显——那是定位问题最直接的信息
    _user_yaml(isolated_home, "server: {port: 7001}\nbrowser: {slow_mo: fast}\n")
    with pytest.raises(cfg.ConfigError) as e:
        cfg.resolve_config()
    assert "'fast'" in str(e.value)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16"])
def test_config_file_is_decoded_by_its_bom(isolated, isolated_home, encoding) -> None:
    """配置文件按 BOM 判断编码：记事本写出的 UTF-8 带 BOM，PowerShell 5.1 的 Out-File 写出的是 UTF-16。"""
    isolated_home.mkdir(parents=True, exist_ok=True)
    (isolated_home / "browser_agent.yaml").write_bytes("server: {port: 7011}\n".encode(encoding))
    assert cfg.resolve_config().port == 7011


def test_undecodable_config_file_is_a_config_error_not_a_traceback(isolated, isolated_home) -> None:
    """latin-1 之类的编码：以前抛 UnicodeDecodeError（CLI 给一页 traceback），现在是 ConfigError——
    指明文件、出错的字节位置并提示另存为 UTF-8，退出码 2；不回显内容。"""
    isolated_home.mkdir(parents=True, exist_ok=True)
    (isolated_home / "browser_agent.yaml").write_bytes(b"# caf\xe9\nserver: {port: 7011}\n")
    with pytest.raises(cfg.ConfigError) as e:
        cfg.resolve_config()
    assert "不是 UTF-8 文本" in str(e.value) and "另存为 UTF-8" in str(e.value)
    assert "caf" not in str(e.value)


def test_empty_config_file_means_defaults(isolated, isolated_home) -> None:
    _user_yaml(isolated_home, "# 只有注释\n")
    assert cfg.resolve_config() == _defaults_on_this_platform(
        config_file=str(isolated_home / "browser_agent.yaml"))


# ── 优先级：显式给出 > 环境变量 > 配置文件 > 已存偏好 > 默认值 ──

def test_file_overrides_defaults_and_cli_overrides_file(isolated, isolated_home) -> None:
    _user_yaml(isolated_home, 'browser: {base_url: "http://from-file", slow_mo: 3}\nserver: {port: 7005}')
    c = cfg.resolve_config()
    assert (c.base_url, c.slow_mo, c.port) == ("http://from-file", 3, 7005)
    c = cfg.resolve_config({"base_url": "http://from-cli", "port": 7006, "headless": True})
    assert (c.base_url, c.port, c.headless, c.slow_mo) == ("http://from-cli", 7006, True, 3)


def test_env_beats_file_for_attach_target(isolated, isolated_home, monkeypatch, tmp_path) -> None:
    """附着目标：环境变量 > 配置文件。以前配置文件里的 attach_dir 会赢过环境变量
    （直接起 server 时），而经 client 启动时又是环境变量赢——同一份配置两种启动
    方式结果不同。"""
    from browser_agent import browser_attach as ba
    norm = ba.expand_path            # 附着目标统一归一（Windows 上路径分隔符会变）
    _user_yaml(isolated_home, 'browser: {attach_dir: "/from-file"}')
    c = cfg.resolve_config()
    assert c.mode == "attach" and c.attach_dir == norm("/from-file")
    monkeypatch.setenv("BROWSER_AGENT_ATTACH_DIR", str(tmp_path))
    c = cfg.resolve_config()
    assert c.attach_dir == norm(str(tmp_path))
    c = cfg.resolve_config({"attach_dir": "/from-cli"})
    assert c.attach_dir == norm("/from-cli")


def test_env_mode_beats_file_mode(isolated, isolated_home, monkeypatch) -> None:
    _user_yaml(isolated_home, "browser: {mode: managed}")
    monkeypatch.setenv("BROWSER_AGENT_MODE", "attach")
    assert cfg.resolve_config().mode == "attach"
    assert cfg.resolve_config({"mode": "managed"}).mode == "managed"


def test_bad_env_value_is_an_error(isolated, isolated_home, monkeypatch) -> None:
    monkeypatch.setenv("BROWSER_AGENT_MODE", "remote")
    with pytest.raises(cfg.ConfigError, match="BROWSER_AGENT_MODE"):
        cfg.resolve_config()


# ── 模式推导 ──────────────────────────────────────────────

def test_mode_defaults_to_managed_without_any_target(isolated) -> None:
    assert cfg.resolve_config().mode == "managed"


def test_attach_target_implies_attach_mode(isolated, isolated_home) -> None:
    _user_yaml(isolated_home, 'browser: {cdp_endpoint: "ws://127.0.0.1:9222/devtools/browser/x"}')
    assert cfg.resolve_config().mode == "attach"


def test_saved_preference_implies_attach_mode(isolated, isolated_home) -> None:
    """上次 `attach <目录>` 记住过目标：之后的 start 仍按 attach 启动。"""
    isolated_home.mkdir(parents=True)
    (isolated_home / "attach.env").write_text("BROWSER_AGENT_ATTACH_DIR=/saved/dir\n", encoding="utf-8")
    c = cfg.resolve_config()
    assert c.mode == "attach"


def test_explicit_managed_mode_beats_saved_preference(isolated, isolated_home) -> None:
    """配置文件显式写了 managed：显式配置优先于「上次记住的选择」。"""
    _user_yaml(isolated_home, "browser: {mode: managed}")
    (isolated_home / "attach.env").write_text("BROWSER_AGENT_ATTACH_DIR=/saved/dir\n", encoding="utf-8")
    c = cfg.resolve_config()
    assert c.mode == "managed" and c.attach_dir == ""


def test_managed_mode_drops_attach_targets(isolated, isolated_home) -> None:
    _user_yaml(isolated_home, 'browser: {mode: managed, attach_dir: "/x", cdp_endpoint: "ws://y"}')
    c = cfg.resolve_config()
    assert c.mode == "managed" and c.attach_dir == "" and c.cdp_endpoint == ""


def test_attach_dir_is_expanded_to_an_absolute_path(isolated) -> None:
    c = cfg.resolve_config({"mode": "attach", "attach_dir": "~"})
    assert c.attach_dir == os.path.expanduser("~") and os.path.isabs(c.attach_dir)
    c = cfg.resolve_config({"mode": "attach", "attach_dir": ' "C:\\Chrome" '})
    assert c.attach_dir == "C:\\Chrome"          # 成对引号被去掉


@pytest.mark.skipif(os.name != "nt", reason="Windows 环境变量展开（%VAR%）只在 Windows 生效")
def test_bad_windows_env_reference_in_attach_dir_is_an_error(isolated) -> None:
    with pytest.raises(cfg.ConfigError, match="attach_dir 无效"):
        cfg.resolve_config({"mode": "attach", "attach_dir": "%NO_SUCH_VAR_XYZ%\\Chrome"})


# ── 无显示的 Linux 自动无头 ────────────────────────────────

@pytest.mark.parametrize("platform", ["linux", "linux2"])
def test_linux_without_display_needs_headless(platform: str) -> None:
    assert cfg.displayless_reason(platform=platform, env={}) != ""


@pytest.mark.parametrize("env", [{"DISPLAY": ":0"}, {"WAYLAND_DISPLAY": "wayland-0"},
                                 {"DISPLAY": ":1", "WAYLAND_DISPLAY": "wayland-0"}])
def test_linux_with_display_stays_headed(env: dict) -> None:
    assert cfg.displayless_reason(platform="linux", env=env) == ""


@pytest.mark.parametrize("platform", ["darwin", "win32", "cygwin", ""])
def test_other_platforms_never_auto_headless(platform: str) -> None:
    """macOS / Windows 的窗口服务始终在场；未知平台不擅自改用户的显示配置。"""
    assert cfg.displayless_reason(platform=platform, env={}) == ""


# ── 服务端命令行 ──────────────────────────────────────────

def test_server_args_parse_both_spellings_and_bare_url() -> None:
    out = cfg.parse_server_args(["--headless", "--port=7799", "http://x.example", "--slow-mo", "5",
                                 "--attach-dir=/d", "--no-storage", "--no-stealth", "--http-proxy=http://p"])
    assert out == {"headless": True, "port": 7799, "base_url": "http://x.example", "slow_mo": 5,
                   "attach_dir": "/d", "mode": "attach", "auto_load_state": False,
                   "stealth_enabled": False, "proxy_server": "http://p"}
    out = cfg.parse_server_args(["--attach", "--cdp-endpoint", "ws://127.0.0.1:9222/x", "--no-sandbox"])
    assert out == {"mode": "attach", "cdp_endpoint": "ws://127.0.0.1:9222/x", "no_sandbox": True}


def test_server_args_only_carry_what_was_given() -> None:
    """没给的参数不出现——client 与 server 的「显式给出」就靠这一条区分。"""
    assert cfg.parse_server_args([]) == {}
    assert cfg.parse_server_args(["--headless"]) == {"headless": True}


@pytest.mark.parametrize("argv,fragment", [
    (["--port=abc"], "--port 应为整数"),
    (["--slow-mo=x"], "--slow-mo 应为整数"),
    (["--bogus"], "不认识的服务端参数 --bogus"),
    (["nonsense"], "不认识的服务端参数 nonsense"),
    (["--url"], "参数 --url 缺少取值"),
])
def test_server_args_are_strict(argv, fragment) -> None:
    with pytest.raises(cfg.ConfigError, match=fragment):
        cfg.parse_server_args(argv)


def test_server_main_exits_2_on_broken_config(isolated, isolated_home, monkeypatch, capsys) -> None:
    _user_yaml(isolated_home, "server: {prot: 1}")
    assert server.main(["--port=7788"]) == 2
    err = capsys.readouterr().err
    assert "配置有误" in err and "server.prot" in err


def test_server_main_reports_broken_cli_args(isolated, monkeypatch, capsys) -> None:
    assert server.main(["--port=abc"]) == 2
    assert "--port 应为整数" in capsys.readouterr().err


# ── 防再犯的守卫 ──────────────────────────────────────────

def _example_keys() -> set:
    table = yaml.safe_load(open(os.path.join(REPO, "config.example.yaml"), encoding="utf-8"))
    out = set()
    for section, body in table.items():
        for key, value in body.items():
            out.add(f"{section}.{key}")
            if isinstance(value, dict):
                out.update(f"{section}.{key}.{k}" for k in value)
    return out


def _schema_keys() -> set:
    out = set()
    for section, body in cfg.FILE_KEYS.items():
        for key, value in body.items():
            out.add(f"{section}.{key}")
            if isinstance(value, dict):
                out.update(f"{section}.{key}.{k}" for k in value)
    return out


def test_every_key_in_the_documented_example_is_really_read() -> None:
    """配置示例里不许有「文档写了、代码从不读」的键——曾经有 6 个。"""
    assert _example_keys() == _schema_keys()


def test_every_config_field_is_reachable_from_some_source() -> None:
    """Config 里不许有哪个来源都设不到的死字段。"""
    from dataclasses import fields

    def _leaves(table: dict) -> set:
        return {leaf for v in table.values() for leaf in (v.values() if isinstance(v, dict) else [v])}

    reachable = {leaf for section in cfg.FILE_KEYS.values() for leaf in _leaves(section)}
    reachable |= set(cfg._SERVER_VALUE_FLAGS.values()) | {v[0] for v in cfg._SERVER_SWITCHES.values()}
    reachable |= set(cfg.ENV_KEYS.values())
    declared = {f.name for f in fields(cfg.Config)} - {"config_file", "headless_auto"}
    assert declared == reachable, (declared ^ reachable)


def test_appstate_defaults_come_from_the_single_config_source() -> None:
    assert set(app_state.AppState().config) == set(cfg.Config().as_dict())
    assert app_state.AppState().config["port"] == cfg.Config().port == 7788


# ── config.example.yaml 是「默认值的文档」────────────────

def test_example_config_mirrors_the_code_defaults(repo_root) -> None:
    """示例配置的每一项取值都必须等于代码默认值：照抄它与不配完全一样。
    文档与代码各说各话时（示例写 ignore_https_errors: true、代码默认 false），用户照示例
    抄一份就悄悄换了一套行为。"""
    example = repo_root / "config.example.yaml"
    assert example.exists(), "示例配置文件缺失"
    values = cfg.load_config_file(str(example))
    defaults = cfg.Config().as_dict()
    assert set(values) == set(k for k in defaults if k not in ("config_file", "headless_auto")), \
        "示例配置没有覆盖全部配置项"
    assert values == {k: defaults[k] for k in values}
    # 示例里出现的键必须全部是代码认得的（load_config_file 已严格校验），且没有注释掉的死键
    assert "browser_type" not in example.read_text(encoding="utf-8")
