"""配置文件查找单测 — 环境变量 → 仓库根（源码直跑）→ 用户数据目录（安装后）。

安装后的包落在 site-packages，「包目录上一级」放不了文件：任何目录下启动服务
都读得到的位置只有用户数据目录。全部用例在隔离 HOME / 临时包目录下运行，
不读真实 ~/.browser-agent。
运行：pytest tests/test_config_file.py -q
"""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import server  # noqa: E402


@pytest.fixture
def fake_pkg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把「包目录」指到 tmp_path（包目录上一级 = 伪仓库根），与真实仓库隔离。"""
    pkg = tmp_path / "repo" / "browser_agent"
    pkg.mkdir(parents=True)
    monkeypatch.setattr(server, "_HERE", str(pkg))
    monkeypatch.delenv("BROWSER_AGENT_CONFIG", raising=False)
    return tmp_path / "repo"


def test_env_var_wins_even_if_missing(fake_pkg: Path, isolated_home: Path,
                                      monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BROWSER_AGENT_CONFIG", str(tmp_path / "explicit.yaml"))
    (fake_pkg / "browser_agent.yaml").write_text("server: {port: 1}", encoding="utf-8")
    assert server.resolve_config_file() == str(tmp_path / "explicit.yaml")


def test_repo_root_config_when_running_from_source(fake_pkg: Path, isolated_home: Path) -> None:
    (fake_pkg / "browser_agent.yaml").write_text("server: {port: 1}", encoding="utf-8")
    assert os.path.normpath(server.resolve_config_file()) == str(fake_pkg / "browser_agent.yaml")


def test_user_data_dir_config_for_installed_package(fake_pkg: Path, isolated_home: Path) -> None:
    """安装后（仓库根无配置）：读用户数据目录里的 browser_agent.yaml。"""
    isolated_home.mkdir(parents=True)
    cfg = isolated_home / "browser_agent.yaml"
    cfg.write_text("server: {port: 2}", encoding="utf-8")
    assert server.resolve_config_file() == str(cfg)


def test_repo_root_beats_user_data_dir(fake_pkg: Path, isolated_home: Path) -> None:
    """两处都有（开发者本机装了全局配置又在仓库里调试）：就近的仓库根优先。"""
    isolated_home.mkdir(parents=True)
    (isolated_home / "browser_agent.yaml").write_text("server: {port: 2}", encoding="utf-8")
    (fake_pkg / "browser_agent.yaml").write_text("server: {port: 1}", encoding="utf-8")
    assert os.path.normpath(server.resolve_config_file()) == str(fake_pkg / "browser_agent.yaml")


def test_no_config_anywhere_is_empty_and_side_effect_free(fake_pkg: Path,
                                                          isolated_home: Path) -> None:
    """都没有：返回空串，且不凭空创建用户数据目录（纯路径计算）。

    与真实仓库隔离：fake_pkg 已把包目录指到临时位置，开发者本机的仓库根配置不参与。
    """
    assert server.resolve_config_file() == ""
    assert not isolated_home.exists()
