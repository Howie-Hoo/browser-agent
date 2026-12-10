"""三个入口的 -h / --help 同一约定，以及用法说明不漂移。

问用法就只给用法：client / server / cleanup 对同一份命令行矩阵必须给出同一个结果——
退出 0、用法恰好打印一次、stderr 为空，而且解析 / 配置 / 端口 / 客户端 / 清理一概不碰。
用例把这些「帮助判断之后才会走到」的步骤全换成碰到即失败的替身：即使帮助判断哪天
失效，用例也起不了服务、关不了任何东西。
"""
from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path
from types import ModuleType

import pytest

from browser_agent import cleanup, cli, config, server

REPO = Path(__file__).resolve().parents[1]

# 真实子进程统一使用的测试端口（问用法不绑、不连；显式给出是纪律：不给就落到默认
# 端口 7788，那是用户真实服务的端口）
TEST_PORT = "18899"

# 入口 → (所在模块, 帮助判断之后才会走到的步骤)
_ENTRIES = (
    pytest.param("client", cli, ("parse_args", "resolve_config", "BrowserAgentClient"),
                 id="client"),
    pytest.param("server", server,
                 ("parse_server_args", "resolve_config", "bind_listener", "build_app", "logs"),
                 id="server"),
    pytest.param("cleanup", cleanup, ("cleanup",), id="cleanup"),
)

# 同一份矩阵喂给三个入口：任意位置都算问用法，哪怕同一行里还有拼错的参数
_ANYWHERE = [
    pytest.param(["-h"], id="-h"),
    pytest.param(["--help"], id="--help"),
    pytest.param(["--port=18999", "--help"], id="开关之后"),
    pytest.param(["status", "-h"], id="子命令之后"),
    pytest.param(["--port", "-h"], id="取值位"),
    pytest.param(["--port", "abc", "--help"], id="坏取值之后"),
    pytest.param(["--bogus", "--help"], id="不认识的参数之后"),
    pytest.param(["strt", "-h"], id="拼错的子命令之后"),
]

# `python -m <模块> --help` 打印的是哪个模块的说明（client 模块的命令行在 cli 里）
_REAL_ENTRIES = {
    "browser_agent.client": cli,
    "browser_agent.server": server,
    "browser_agent.cleanup": cleanup,
}


class _Forbidden:
    """「碰到即失败」的替身：被调用、被取属性都判失败。"""

    def __init__(self, name: str) -> None:
        self._name = name

    def __call__(self, *args: object, **kwargs: object) -> None:
        pytest.fail(f"问用法不该走到 {self._name}")

    def __getattr__(self, attr: str) -> None:
        if attr.startswith("__"):
            raise AttributeError(attr)
        pytest.fail(f"问用法不该走到 {self._name}.{attr}")


def _missing(doc: str, items: Iterable[str]) -> set:
    return {item for item in items if item not in doc}


@pytest.mark.parametrize("argv", _ANYWHERE)
@pytest.mark.parametrize("name, module, next_steps", _ENTRIES)
def test_help_anywhere_prints_usage_once_and_touches_nothing(
        name: str, module: ModuleType, next_steps: tuple, argv: list,
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    main = module.main
    for attr in next_steps:
        monkeypatch.setattr(module, attr, _Forbidden(f"{name}.{attr}"))

    assert main(argv) == 0

    out, err = capsys.readouterr()
    assert out == module.__doc__ + "\n"        # 用法恰好一次，没有别的输出
    assert err == ""


@pytest.mark.parametrize("module_name", sorted(_REAL_ENTRIES))
def test_real_entry_help_exits_0(tmp_path: Path, module_name: str) -> None:
    """真实子进程：`python -m <入口> --help` 退出 0、stdout 只有用法、stderr 为空——
    当初报上来的就是这条命令（服务端把它当成不认识的参数，退出码 2）。"""
    result = subprocess.run(
        [sys.executable, "-m", module_name, f"--port={TEST_PORT}", "--help"],
        capture_output=True, encoding="utf-8", timeout=120, check=False, cwd=REPO,
        env=dict(os.environ, BROWSER_AGENT_HOME=str(tmp_path / "home"),
                 PYTHONPATH=str(REPO)))
    assert result.returncode == 0 and result.stderr == ""
    assert result.stdout == _REAL_ENTRIES[module_name].__doc__ + "\n"


def test_server_usage_lists_every_route_and_flag() -> None:
    """`--help` 打印的就是模块说明，而它是正式的用法来源：路由与参数以代码为准，
    加路由 / 加参数不更新说明会直接红（此前只列了 20 个端点里的 11 个、11 个参数里的 7 个）。"""
    doc = server.__doc__
    registered = {route.resource.canonical for route in server.build_app().router.routes()}
    assert not _missing(doc, registered - {"/"})
    assert not _missing(doc, {*config._SERVER_SWITCHES, *config._SERVER_VALUE_FLAGS})


def test_client_usage_lists_every_subcommand_and_flag() -> None:
    doc = cli.__doc__
    assert not _missing(doc, cli.SUBCOMMANDS)
    assert not _missing(doc, {*cli._VALUE_FLAGS, *cli._SWITCHES})


def test_cleanup_usage_lists_its_flags() -> None:
    assert not _missing(cleanup.__doc__, ("--port", "--orphans-only"))


@pytest.mark.parametrize("module", [cli, server, cleanup], ids=["client", "server", "cleanup"])
def test_usage_tells_how_to_ask_for_usage(module: ModuleType) -> None:
    """用法自己得说得出怎么问用法，否则这条约定无从发现。"""
    assert "-h / --help" in module.__doc__


def test_help_flag_is_an_exact_token() -> None:
    assert config.wants_help(["--port", "-h"]) and config.wants_help(["status", "--help"])
    assert not config.wants_help(["--helpme", "-H", "help"])
