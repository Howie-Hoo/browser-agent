"""无显示环境自动无头单测 — Linux 上没有 DISPLAY / WAYLAND_DISPLAY 时 managed 模式改无头。

有头 Chromium 在无显示环境（SSH / CI / 容器）起不来（Missing X server）。
判定是纯函数（任意平台可测）；决策落在**拉起浏览器的地方**（AppState.ensure_proxy），
配置 / CLI / 请求体（session/start 会把 headless 写回配置）都盖不掉它。
运行：pytest tests/test_headless_default.py -q
"""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import server  # noqa: E402
from browser_agent import utils  # noqa: E402
from test_server_sessions import FakeContext, FakePage, FakeProxy  # noqa: E402


@pytest.mark.parametrize("platform", ["linux", "linux2"])
def test_linux_without_display_needs_headless(platform: str) -> None:
    assert server.auto_headless_reason(platform=platform, env={}) != ""


@pytest.mark.parametrize("env", [{"DISPLAY": ":0"}, {"WAYLAND_DISPLAY": "wayland-0"},
                                 {"DISPLAY": ":1", "WAYLAND_DISPLAY": "wayland-0"}])
def test_linux_with_display_stays_headed(env: dict) -> None:
    assert server.auto_headless_reason(platform="linux", env=env) == ""


@pytest.mark.parametrize("platform", ["darwin", "win32", "cygwin", ""])
def test_other_platforms_never_auto_headless(platform: str) -> None:
    """macOS / Windows 的窗口服务始终在场；未知平台不擅自改用户的显示配置。"""
    assert server.auto_headless_reason(platform=platform, env={}) == ""


def test_real_environment_decision_is_explained() -> None:
    """当前环境：需要改无头时给出可读原因，不需要时为空串（两种结果都合法）。"""
    reason = server.auto_headless_reason()
    assert reason == "" or "无显示环境" in reason


# ── 决策落在拉起浏览器的地方 ────────────────────────────────

class _RecordingProxy(FakeProxy):
    """记下 ensure_proxy 传给 BrowserProxy 的实例级配置（headless 等）。"""

    def __init__(self, **kwargs) -> None:
        super().__init__()
        self.kwargs = kwargs

    async def start(self) -> None:
        # 与真实 start() 之后的状态对齐：default context + 初始页
        default_ctx = FakeContext("default")
        self._contexts["default"] = default_ctx
        self._pages["default"] = FakePage(default_ctx)
        self._active_tab = "default"


def _launch(monkeypatch: pytest.MonkeyPatch, reason: str, **config) -> dict:
    monkeypatch.setattr(server, "BrowserProxy", _RecordingProxy)
    monkeypatch.setattr(server, "auto_headless_reason", lambda *a, **k: reason)
    monkeypatch.setattr(utils, "check_system_resources", lambda: (True, "ok"))
    state = server.AppState()
    state.config.update(config)
    asyncio.run(state.ensure_proxy())
    return state.proxy.kwargs


def test_launch_forces_headless_even_if_config_or_request_says_headed(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """session/start 的请求体会把 headless 写回配置——无显示环境下照样无头启动。"""
    seen = _launch(monkeypatch, "无显示环境", headless=False, mode="managed")
    assert seen["headless"] is True


def test_launch_keeps_headed_when_display_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _launch(monkeypatch, "", headless=False, mode="managed")
    assert seen["headless"] is False


def test_launch_auto_headless_does_not_touch_attach_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """attach 模式不拉浏览器，配置原样透传。"""
    seen = _launch(monkeypatch, "无显示环境", headless=False, mode="attach")
    assert seen["headless"] is False
