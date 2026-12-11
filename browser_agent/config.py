#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""服务配置的唯一解析入口 — client 与 server 共用同一份规则、同一份默认值。

优先级（高 → 低）：命令行 / Python API 显式给出的值 > 环境变量 > 配置文件 >
已保存的附着偏好（attach.env）> 默认值。

为什么要有这个模块：此前默认值与解析逻辑散在 client、server、proxy、AppState
四处，而且 client 根本不读配置文件——配置里的 server.port 经 client 启动不生效；
配置成 attach 时 client 仍按 managed 处理，服务一应答就返回成功，不等浏览器连上。

分工边界：
- **配置文件**描述「服务与浏览器怎么跑」（端口 / 地址 / 模式 / 无头 / 视口 / 代理 /
  录制 / 凭证加载）。只认嵌套格式，键与类型严格校验——配置是用户的明确意图，
  写错了直接报错，不静默退回默认值（那只会让人以为生效了）。
- **运行时旋钮**（排队与空闲超时、日志级别、报告目录、资源阈值）只走环境变量：
  它们随部署环境变，不属于服务的长期配置。

解析是纯计算：不建目录、不写文件。除配置文件与附着偏好外不读任何状态。
"""
from __future__ import annotations

import os
import sys
import urllib.parse
from dataclasses import asdict, dataclass
from typing import Any, Callable, Mapping, Optional

import yaml

from . import browser_attach, utils
from .user_data import home_root

MANAGED = "managed"
ATTACH = "attach"

CONFIG_FILE_NAME = "browser_agent.yaml"


class ConfigError(ValueError):
    """配置有误（配置文件 / 环境变量 / 命令行参数）。消息自包含，可直接展示给用户。"""


# ── 字段规格（类型与取值范围的唯一事实来源）──────────────────

def _no_detail(value: Any) -> str:
    """没有可补的：用通用的类型报文。"""
    return ""


@dataclass(frozen=True)
class _Spec:
    typ: str                              # 展示给用户的类型说明
    check: Callable[[Any], bool]
    # 类型对、取值不对时补的一句（HTTP 400 的报文用；返回空串 = 用通用的类型报文）。
    # 只说取值哪里不对，不回显取值——配置文件里的口令、请求体里的登录命令都可能经过这里
    detail: Callable[[Any], str] = _no_detail


def _int_range(lo: int, hi: int) -> _Spec:
    return _Spec(f"{lo}–{hi} 的整数", lambda v: type(v) is int and lo <= v <= hi,
                 detail=lambda v: "收到的整数不在该范围内" if type(v) is int else "")


_BOOL = _Spec("布尔值（true / false）", lambda v: isinstance(v, bool))
_STR = _Spec("字符串", lambda v: isinstance(v, str))
_MODE = _Spec("managed 或 attach", lambda v: v in (MANAGED, ATTACH))


def _is_absolute_url(value: Any) -> bool:
    """完整的绝对地址：带协议头（http / https / file / data），前后不留空白。

    地址是每次导航与相对路径拼接的基准，写残了（`localhost:3000` 漏了协议头）
    不会在启动时报错，只会在之后每一次导航时报一个像「网络不通」的错——
    配置的错误就该在配置这一层指出来。
    """
    if not isinstance(value, str) or not value or value != value.strip():
        return False
    try:
        parts = urllib.parse.urlsplit(value)
    except ValueError:          # 非法的 IPv6 地址（http://[::1）：校验函数只说「不合格」，不抛
        return False
    if parts.scheme not in ("http", "https", "file", "data"):
        return False
    if parts.scheme in ("http", "https"):
        return bool(parts.netloc)
    return bool(value.split(":", 1)[1])


_URL_SCHEMES = ("http", "https", "file", "data")


def _url_problem(value: Any) -> str:
    """地址不合格的原因（只说哪里不对，不回显取值）。"""
    if not isinstance(value, str):
        return ""
    if value != value.strip():
        return "地址前后不能留空白"
    scheme = value.split(":", 1)[0].lower()
    if scheme not in _URL_SCHEMES:
        return "地址要以 http:// 、https:// 、file: 或 data: 开头"
    if scheme in ("http", "https"):
        return "协议头后面要有主机名（如 http://example.com；IPv6 地址要写在方括号里）"
    return "冒号后面要有内容（如 file:///path/to/file、data:text/html,<h1>hi</h1>）"


_URL = _Spec("完整的绝对地址（http:// https:// file: data:）", _is_absolute_url, detail=_url_problem)

FIELDS: dict = {
    "port": _int_range(1, 65535),
    "base_url": _URL,
    "headless": _BOOL,
    "slow_mo": _int_range(0, 60000),
    "viewport_w": _int_range(1, 10000),
    "viewport_h": _int_range(1, 10000),
    "timeout_ms": _int_range(0, 3600000),
    "proxy_server": _STR,
    "proxy_username": _STR,
    "proxy_password": _STR,
    "record_video_dir": _STR,
    "record_har_path": _STR,
    "ignore_https_errors": _BOOL,
    "mode": _MODE,
    "attach_dir": _STR,
    "cdp_endpoint": _STR,
    "stealth_enabled": _BOOL,
    "auto_load_state": _BOOL,
    "auto_save_state": _BOOL,
    "no_sandbox": _BOOL,
}

# 配置文件（嵌套）→ 字段。「viewport」的值是子表。
FILE_KEYS: dict = {
    "browser": {
        "mode": "mode", "attach_dir": "attach_dir", "cdp_endpoint": "cdp_endpoint",
        "headless": "headless", "base_url": "base_url", "timeout": "timeout_ms",
        "slow_mo": "slow_mo", "ignore_https_errors": "ignore_https_errors",
        "no_sandbox": "no_sandbox", "record_video_dir": "record_video_dir",
        "record_har_path": "record_har_path",
        "viewport": {"width": "viewport_w", "height": "viewport_h"},
    },
    "server": {"port": "port"},
    "proxy": {"server": "proxy_server", "username": "proxy_username", "password": "proxy_password"},
    "stealth": {"enabled": "stealth_enabled"},
    "storage": {"auto_load_state": "auto_load_state", "auto_save_state": "auto_save_state"},
}

# 与配置项重叠的环境变量（运行时旋钮不在此列，由各自模块直接读）
ENV_KEYS = {
    "BROWSER_AGENT_MODE": "mode",
    "BROWSER_AGENT_ATTACH_DIR": "attach_dir",
    "BROWSER_AGENT_CDP_ENDPOINT": "cdp_endpoint",
}


# ── 生效配置 ──────────────────────────────────────────────

@dataclass(frozen=True)
class Config:
    """一次解析的生效结果（不可变）。client 与 server 看到的是同一份。"""

    port: int = 7788
    base_url: str = "http://localhost:3000"
    headless: bool = False
    slow_mo: int = 0
    viewport_w: int = 1440
    viewport_h: int = 900
    timeout_ms: int = 30000
    proxy_server: str = ""
    proxy_username: str = ""
    proxy_password: str = ""
    record_video_dir: str = ""
    record_har_path: str = ""
    ignore_https_errors: bool = False
    mode: str = MANAGED
    attach_dir: str = ""
    cdp_endpoint: str = ""
    stealth_enabled: bool = True
    auto_load_state: bool = True
    auto_save_state: bool = False
    no_sandbox: bool = False
    # 解析来源（只读信息）：配置文件路径（空串 = 没有配置文件）；
    # headless_auto = 无头不是用户设的，而是「无显示的 Linux 起不了有头浏览器」推出来的
    config_file: str = ""
    headless_auto: bool = False

    def as_dict(self) -> dict:
        """给按字典取值的服务端运行态用（AppState.config）。"""
        return asdict(self)


# ── 配置文件定位 ──────────────────────────────────────────

_HERE = os.path.dirname(os.path.abspath(__file__))


def _source_config_file() -> str:
    """源码直跑时的仓库根配置（包目录上一级）。"""
    return os.path.normpath(os.path.join(_HERE, "..", CONFIG_FILE_NAME))


def config_file_path() -> str:
    """配置文件路径（可能为空串 = 没有配置文件）。纯路径计算，不建目录。

    BROWSER_AGENT_CONFIG 指定了就以它为准（不存在时由解析阶段报错，不悄悄改读别处）；
    否则依次找仓库根（源码直跑）与用户数据目录（安装后的全局位置）。
    """
    explicit = (os.getenv("BROWSER_AGENT_CONFIG") or "").strip()
    if explicit:
        return os.path.abspath(os.path.expanduser(explicit))
    for candidate in (_source_config_file(), os.path.join(home_root(), CONFIG_FILE_NAME)):
        if os.path.isfile(candidate):
            return candidate
    return ""


# 名字像口令 / 令牌的配置项：校验报错不回显取值——报错会进 stderr 和日志文件
_SECRET_KEY_PARTS = ("password", "secret", "token")


def _reject(where: str, path: str, value: Any, spec: _Spec) -> None:
    key = path.rsplit(".", 1)[-1].lower()
    if any(part in key for part in _SECRET_KEY_PARTS):
        # 取值不回显，但类型要说——最常见的错就是口令没加引号、被读成了数字
        shown = f"<已隐藏>（{utils.json_type_name(value)}）"
    else:
        shown = repr(value)
    raise ConfigError(f"{where}：{path} 应为{spec.typ}，收到 {shown}")


def _walk_table(table: Any, keys: Mapping, where: str, path: str, out: dict) -> None:
    """按键表递归展开并校验一层配置。不认识的键直接报错（拼错键名不该被当成生效）。"""
    if not isinstance(table, dict):
        raise ConfigError(f"{where}：{path or '顶层'} 应为配置表（键值对），收到 {_type_name(table)}")
    allowed = " / ".join(sorted(keys))
    for key, value in table.items():
        key = str(key)
        if key not in keys:
            raise ConfigError(f"{where}：不认识的配置项 {path}{key}（可用：{allowed}）")
        target = keys[key]
        if isinstance(target, dict):
            _walk_table(value, target, where, f"{path}{key}.", out)
            continue
        if not FIELDS[target].check(value):
            _reject(where, f"{path}{key}", value, FIELDS[target])
        out[target] = value


def _type_name(value: Any) -> str:
    return "数组" if isinstance(value, list) else type(value).__name__


def _yaml_error_summary(error: yaml.YAMLError) -> str:
    """YAML 语法错的一句话原因：只说问题与行列，不带出错那一行的内容——配置文件里
    可能有代理口令，报错会进 stderr 和日志文件。"""
    problem = getattr(error, "problem", None)
    mark = getattr(error, "problem_mark", None)
    if problem and mark is not None:
        return f"{problem}（第 {mark.line + 1} 行第 {mark.column + 1} 列）"
    return str(error)


def load_config_file(path: str) -> dict:
    """读配置文件 → {字段: 值}。YAML 语法错、未知键、类型不对都抛 ConfigError。"""
    if not path:
        return {}
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError as e:
        raise ConfigError(f"读不了配置文件 {path}：{e}") from None
    try:
        # 带 BOM 的 UTF-8 / UTF-16 也认（PowerShell 5.1 的 Out-File 写出的是后者）
        text = utils.decode_text_with_bom(raw)
    except UnicodeDecodeError as e:
        # 以前这里抛的是 UnicodeDecodeError：CLI 给一页 traceback，而不是指明原因 + 退出码 2
        raise ConfigError(f"配置文件 {path} 不是 UTF-8 文本（{e}）——请另存为 UTF-8") from None
    try:
        table = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ConfigError(f"配置文件 {path} 不是合法 YAML：{_yaml_error_summary(e)}") from None
    if table is None:
        return {}
    out: dict = {}
    _walk_table(table, FILE_KEYS, f"配置文件 {path}", "", out)
    return out


# ── 各来源 → 字段 ─────────────────────────────────────────

def _saved_preference() -> dict:
    """已保存的附着偏好（最低一层：用户上次 `attach <目录>` 记住的选择）。"""
    pref = browser_attach.read_saved_preference()
    return {k: v for k, v in (("attach_dir", pref["attach_dir"]),
                              ("cdp_endpoint", pref["cdp_endpoint"])) if v}


def _env_layer() -> dict:
    out = {}
    for name, field in ENV_KEYS.items():
        value = (os.getenv(name) or "").strip()
        if not value:
            continue
        if not FIELDS[field].check(value):
            _reject(f"环境变量 {name}", name, value, FIELDS[field])
        out[field] = value
    return out


def _overrides_layer(overrides: Optional[Mapping[str, Any]]) -> dict:
    """命令行 / Python API 显式给出的值（None = 没给，不参与覆盖）。"""
    out = {}
    for field, value in (overrides or {}).items():
        if value is None:
            continue
        if field not in FIELDS:
            raise ConfigError(f"内部错误：未登记的配置项 {field!r}")
        if not FIELDS[field].check(value):
            _reject("命令行参数", field, value, FIELDS[field])
        out[field] = value
    return out


def _normalize_attach_target(values: dict) -> dict:
    """附着目标统一归一：attach_dir 展开 ~ 与 Windows 环境变量（坏引用报错，不保留字面量）；
    cdp_endpoint 去首尾空白。"""
    out = dict(values)
    if out.get("attach_dir"):
        try:
            out["attach_dir"] = browser_attach.expand_path(out["attach_dir"])
        except ValueError as e:
            raise ConfigError(f"attach_dir 无效：{e}") from None
    if out.get("cdp_endpoint"):
        out["cdp_endpoint"] = out["cdp_endpoint"].strip()
    return out


def displayless_reason(platform: str = sys.platform,
                       env: Optional[Mapping[str, str]] = None) -> str:
    """无显示环境下需要改无头时返回原因（空串 = 不需要）。纯函数，任意平台可测。

    Linux 无显示环境（SSH / CI / 容器）下有头 Chromium 起不来（Missing X server）；
    macOS / Windows 的窗口服务始终在场，不涉及。
    """
    if not platform.startswith("linux"):
        return ""
    e = os.environ if env is None else env
    if e.get("DISPLAY") or e.get("WAYLAND_DISPLAY"):
        return ""
    return "无显示环境（未设 DISPLAY / WAYLAND_DISPLAY）"


def resolve_config(overrides: Optional[Mapping[str, Any]] = None) -> Config:
    """解析出生效配置。优先级：overrides > 环境变量 > 配置文件 > 已保存偏好 > 默认值。

    :param overrides: 命令行 / Python API **显式给出**的值（未给的不传）——client 的
                       默认值不是用户的意图，调用方只应把用户真正给出的东西放进来。
    :raises ConfigError: 任一来源有误。消息里写明是哪个文件 / 环境变量 / 参数的哪一项。
    """
    path = config_file_path()
    # 后写覆盖先写：文件 < 环境变量 < 显式给出
    values: dict = {}
    for layer in (load_config_file(path), _env_layer(), _overrides_layer(overrides)):
        values.update(layer)
    values = _normalize_attach_target(values)
    has_target = bool(values.get("attach_dir") or values.get("cdp_endpoint"))
    # 模式以显式给出为准；没给就看有没有附着目标——显式配置了目标，或上次 attach 记住过
    values.setdefault("mode", ATTACH if (has_target or _saved_preference()) else MANAGED)
    if values["mode"] == MANAGED:
        # managed 模式用不到附着目标：清掉，免得 /status 与日志里出现误导性的值
        values["attach_dir"] = values["cdp_endpoint"] = ""
    headless_auto = values["mode"] == MANAGED and not values.get("headless", False) \
        and bool(displayless_reason())
    values["headless"] = bool(values.get("headless")) or headless_auto
    return Config(**values, config_file=path, headless_auto=headless_auto)


# ── 命令行参数取值 ────────────────────────────────────────

def flag_value(arg: str, argv: list, i: int) -> tuple:
    """`--flag=值` 与 `--flag 值` 两种写法取值 → (值, 下一个下标)。

    空格式从下一个参数取；没有可取的（到头了，或下一个也是 -- 参数）返回
    (None, i)——调用方按自己的方式报「缺少取值」，不要把 `--url --headless`
    解析成「地址是 --headless」。
    """
    _name, sep, value = arg.partition("=")
    if sep:
        return value, i
    if i + 1 < len(argv) and not argv[i + 1].startswith("--"):
        return argv[i + 1], i + 1
    return None, i


def flag_int(value: str, name: str) -> int:
    """整数参数：转不了抛 ValueError（消息带参数名与原值），由各入口换成自己的报错口径。"""
    try:
        return int(value)
    except ValueError:
        raise ValueError(f"参数 {name} 应为整数，收到 {value!r}") from None


def wants_help(argv: list) -> bool:
    """命令行是否在问用法：`-h` / `--help` 出现任意位置（取值位也算，如 `--port -h`）。

    三个入口（client / server / cleanup）同一约定，判断只在这里写一份：问用法就只给
    用法——先于参数校验，不启动、不清理任何东西。整词相等才算，`--helpme` 不算。
    """
    return "-h" in argv or "--help" in argv


# ── 服务端命令行参数 ──────────────────────────────────────

# 开关（无值）→ (字段, 取值)
_SERVER_SWITCHES = {
    "--headless": ("headless", True),
    "--no-storage": ("auto_load_state", False),
    "--no-stealth": ("stealth_enabled", False),
    "--no-sandbox": ("no_sandbox", True),
    "--attach": ("mode", ATTACH),
}
# 取值参数 → 字段；attach 类参数同时把模式置为 attach
_SERVER_VALUE_FLAGS = {
    "--port": "port", "--url": "base_url", "--slow-mo": "slow_mo", "--http-proxy": "proxy_server",
    "--attach-dir": "attach_dir", "--cdp-endpoint": "cdp_endpoint",
}
_INT_FIELDS = ("port", "slow_mo")


def parse_server_args(argv: list) -> dict:
    """服务端命令行 → 显式给出的配置项（未给的不出现）。严格：不认识的参数直接报错。

    `--flag=值` 与 `--flag 值` 两种写法都认；裸的 http(s) 地址视为 --url。
    """
    out: dict = {}
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in _SERVER_SWITCHES:
            field, value = _SERVER_SWITCHES[arg]
            out[field] = value
        elif arg.startswith("--"):
            name, sep, value = arg.partition("=")
            if name not in _SERVER_VALUE_FLAGS:
                raise ConfigError(f"不认识的服务端参数 {arg}（可用：{' / '.join(sorted(_SERVER_SWITCHES) + sorted(_SERVER_VALUE_FLAGS))}）")
            if not sep:
                value, i = flag_value(arg, argv, i)
                if value is None:
                    raise ConfigError(f"参数 {name} 缺少取值")
            field = _SERVER_VALUE_FLAGS[name]
            if field in _INT_FIELDS:
                try:
                    value = flag_int(value, name)
                except ValueError as e:
                    raise ConfigError(str(e)) from None
            out[field] = value
            if name in ("--attach-dir", "--cdp-endpoint"):
                out["mode"] = ATTACH
        elif arg.startswith("http://") or arg.startswith("https://"):
            out["base_url"] = arg
        else:
            raise ConfigError(f"不认识的服务端参数 {arg}")
        i += 1
    return out
