"""系统资源预检单测 — 三平台可用内存取数 / 阈值与 cgroup 判定 / 报告目录。

内存取数不依赖 psutil：各平台的解析是纯函数（任意平台可测），当前平台的
原生读取器再真跑一次（CI 三平台矩阵各自验证自己那一支）——「预检在该平台
确实生效」正是这组测试要守住的不变式：只靠可选的 psutil 时，macOS /
Windows 上的资源预检会静默变成空操作。
运行：pytest tests/test_resources.py -q
"""
import ctypes
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Optional

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import utils  # noqa: E402

MB = 1024 * 1024

VM_STAT = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                                    17101.
Pages active:                                1586581.
Pages inactive:                              1587299.
Pages speculative:                               808.
Pages wired down:                             336713.
"""


def _total_mb() -> float:
    """本机物理内存总量（MB）——按平台各自独立取证，作为 available 的上界参照。"""
    if sys.platform == "darwin":
        out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True,
                             text=True, check=False)
        return int(out.stdout.strip()) / MB
    if os.name == "nt":
        class _MemoryStatusEx(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong)] + [
                (name, ctypes.c_ulonglong) for name in (
                    "ullTotalPhys", "ullAvailPhys", "ullTotalPageFile", "ullAvailPageFile",
                    "ullTotalVirtual", "ullAvailVirtual", "ullAvailExtendedVirtual")]

        stat = _MemoryStatusEx()
        stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
        assert ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat))
        return stat.ullTotalPhys / MB
    with open("/proc/meminfo", encoding="ascii") as f:
        for line in f:
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) / 1024
    raise AssertionError("/proc/meminfo 无 MemTotal")


def _force_reader(monkeypatch: pytest.MonkeyPatch, reader: Callable[[], Optional[float]]) -> None:
    """让当前平台的原生读取器变成 reader（表内平台改表项，其余改默认函数）。"""
    if sys.platform in utils._NATIVE_MEM_READERS:
        monkeypatch.setitem(utils._NATIVE_MEM_READERS, sys.platform, reader)
    else:
        monkeypatch.setattr(utils, "_proc_meminfo_available_mb", reader)


# ── 各平台解析：纯函数，任意平台可测 ─────────────────────────

def test_meminfo_parse_reads_mem_available() -> None:
    text = ("MemTotal:       16384000 kB\nMemFree:          123456 kB\n"
            "MemAvailable:    8192000 kB\nBuffers:           20480 kB\n")
    assert utils._parse_meminfo_available_mb(text) == 8000.0


@pytest.mark.parametrize("text", ["MemFree: 1 kB\n", "", "MemAvailable: abc kB\n"])
def test_meminfo_parse_missing_or_malformed_is_none(text: str) -> None:
    """极老内核没有 MemAvailable、或行损坏：返回 None（预检跳过），不抛异常。"""
    assert utils._parse_meminfo_available_mb(text) is None


def test_vm_stat_parse_counts_inactive_as_available() -> None:
    """可用量 =（free + inactive）× 页大小，与 psutil 在 macOS 上的口径一致。"""
    assert utils._parse_vm_stat_mb(VM_STAT) == (17101 + 1587299) * 16384 / MB
    # free 只有约 266MB：只看 free 会把内存充裕的机器误判成不足
    assert utils._parse_vm_stat_mb(VM_STAT) > utils.DEFAULT_MIN_FREE_MB


@pytest.mark.parametrize("broken", [
    "",
    "Mach Virtual Memory Statistics: (page size of 16384 bytes)\n",
    VM_STAT.replace("Pages inactive:", "Pages gone:"),
    VM_STAT.replace("page size of 16384 bytes", "page size of ? bytes"),
])
def test_vm_stat_parse_missing_fields_is_none(broken: str) -> None:
    assert utils._parse_vm_stat_mb(broken) is None


class _FakeKernel32:
    """GlobalMemoryStatusEx 替身：按真实协议往调用方传入的结构体里写结果。"""

    def __init__(self, ok: bool = True, avail_phys: int = 0) -> None:
        self.ok = ok
        self.avail_phys = avail_phys
        self.seen_lengths: list = []

    def GlobalMemoryStatusEx(self, ptr: object) -> int:
        contents = ptr.contents  # type: ignore[attr-defined]
        self.seen_lengths.append(contents.dwLength)
        contents.ullAvailPhys = self.avail_phys
        return 1 if self.ok else 0


def test_windows_reader_uses_avail_phys(monkeypatch: pytest.MonkeyPatch) -> None:
    kernel = _FakeKernel32(avail_phys=3 * 1024 * MB)
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=kernel), raising=False)
    assert utils._windows_mem_available_mb() == 3072.0
    # dwLength 必须填结构体大小，API 才受理；Windows 上该结构体恒为 64 字节
    assert len(kernel.seen_lengths) == 1 and kernel.seen_lengths[0] > 0
    if os.name == "nt":
        assert kernel.seen_lengths[0] == 64


def test_windows_reader_none_when_api_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    kernel = _FakeKernel32(ok=False, avail_phys=3 * 1024 * MB)
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=kernel), raising=False)
    assert utils._windows_mem_available_mb() is None  # 调用失败不能拿脏数据当真


# ── 原生读取器在当前平台必须真的生效（CI 三平台矩阵各验自己这一支）────

def test_native_reader_is_live_on_this_platform() -> None:
    available = utils._host_mem_available_mb()
    assert available is not None, "原生读取器失效会让资源预检静默跳过"
    assert 0 < available <= _total_mb() * 1.02


@pytest.mark.skipif(sys.platform != "darwin", reason="仅 macOS（真跑 vm_stat）")
def test_macos_reader_real_process() -> None:
    assert 0 < utils._macos_mem_available_mb() <= _total_mb() * 1.02


@pytest.mark.skipif(os.name != "nt", reason="仅 Windows（真调 GlobalMemoryStatusEx）")
def test_windows_reader_real_api() -> None:
    assert 0 < utils._windows_mem_available_mb() <= _total_mb() * 1.02


def test_native_unreadable_falls_back_to_psutil(monkeypatch: pytest.MonkeyPatch) -> None:
    _force_reader(monkeypatch, lambda: None)
    fake = SimpleNamespace(virtual_memory=lambda: SimpleNamespace(available=4096 * MB))
    monkeypatch.setitem(sys.modules, "psutil", fake)
    assert utils._host_mem_available_mb() == 4096.0


def test_native_reader_crashing_still_falls_back_to_psutil(monkeypatch: pytest.MonkeyPatch) -> None:
    """原生读取器抛错（沙箱禁了 vm_stat 之类）与读不到同样处理：仍退回 psutil。"""

    def boom() -> None:
        raise RuntimeError("boom")

    _force_reader(monkeypatch, boom)
    fake = SimpleNamespace(virtual_memory=lambda: SimpleNamespace(available=2048 * MB))
    monkeypatch.setitem(sys.modules, "psutil", fake)
    assert utils._host_mem_available_mb() == 2048.0


def test_unreadable_everywhere_is_none_not_crash(monkeypatch: pytest.MonkeyPatch) -> None:
    """原生读取器抛异常、psutil 也没有：返回 None（预检跳过），绝不炸调用方。"""

    def boom() -> None:
        raise RuntimeError("boom")

    _force_reader(monkeypatch, boom)
    monkeypatch.setitem(sys.modules, "psutil", None)  # None 在 sys.modules 里 = 导入失败
    assert utils._host_mem_available_mb() is None


# ── cgroup v2 余量 ──────────────────────────────────────────

def _cgroup(tmp_path: Path, limit: str, current: str) -> str:
    (tmp_path / "memory.max").write_text(limit, encoding="ascii")
    (tmp_path / "memory.current").write_text(current, encoding="ascii")
    return str(tmp_path)


def test_cgroup_available_mb(tmp_path: Path) -> None:
    root = _cgroup(tmp_path, str(2048 * MB), str(512 * MB))
    assert utils._cgroup_mem_available_mb(root) == 1536.0


@pytest.mark.parametrize("limit,current", [
    ("max", str(512 * MB)),       # 不限额
    (str(2048 * MB), "garbage"),  # 读数损坏
])
def test_cgroup_unlimited_or_corrupt_is_none(tmp_path: Path, limit: str, current: str) -> None:
    assert utils._cgroup_mem_available_mb(_cgroup(tmp_path, limit, current)) is None


def test_cgroup_absent_is_none(tmp_path: Path) -> None:
    assert utils._cgroup_mem_available_mb(str(tmp_path)) is None  # 不在容器里


# ── 阈值判定 ────────────────────────────────────────────────

def test_check_rejects_below_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BROWSER_AGENT_MIN_FREE_MB", "1024")
    monkeypatch.setattr(utils, "_host_mem_available_mb", lambda: 512.0)
    ok, detail = utils.check_system_resources()
    assert ok is False
    assert "512" in detail and "1024" in detail and "BROWSER_AGENT_MIN_FREE_MB" in detail


def test_check_uses_cgroup_ceiling_when_lower(monkeypatch: pytest.MonkeyPatch,
                                              tmp_path: Path) -> None:
    """宿主余量充裕但容器限额见底：取较小者，按容器余量拒绝。"""
    monkeypatch.setattr(utils, "_host_mem_available_mb", lambda: 8000.0)
    root = _cgroup(tmp_path, str(600 * MB), str(100 * MB))
    original = utils._cgroup_mem_available_mb
    monkeypatch.setattr(utils, "_cgroup_mem_available_mb", lambda: original(root))
    ok, detail = utils.check_system_resources()
    assert ok is False and "500" in detail


def test_check_passes_with_available_in_message(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BROWSER_AGENT_MAX_LOAD", raising=False)
    monkeypatch.setattr(utils, "_host_mem_available_mb", lambda: 8000.0)
    monkeypatch.setattr(utils, "_cgroup_mem_available_mb", lambda *a, **k: None)
    ok, detail = utils.check_system_resources()
    assert ok is True and "8000" in detail


def test_check_skips_when_memory_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    """读不到内存信息（不支持的平台）：跳过而非拒绝——可用性优先。"""
    monkeypatch.setattr(utils, "_host_mem_available_mb", lambda: None)
    monkeypatch.setattr(utils, "_cgroup_mem_available_mb", lambda *a, **k: None)
    ok, detail = utils.check_system_resources()
    assert ok is True and "跳过" in detail


def test_bad_threshold_env_falls_back_to_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BROWSER_AGENT_MIN_FREE_MB", "not-a-number")
    monkeypatch.setattr(utils, "_host_mem_available_mb", lambda: 700.0)  # 低于默认 768
    ok, detail = utils.check_system_resources()
    assert ok is False and "768" in detail


@pytest.mark.skipif(not hasattr(os, "getloadavg"), reason="本平台无 loadavg（负载检查跳过）")
def test_max_load_rejects_when_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BROWSER_AGENT_MAX_LOAD", "0.000001")
    monkeypatch.setattr(utils, "_host_mem_available_mb", lambda: 8000.0)
    ok, detail = utils.check_system_resources()
    assert ok is False and "BROWSER_AGENT_MAX_LOAD" in detail


def test_max_load_ignored_without_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BROWSER_AGENT_MAX_LOAD", raising=False)
    monkeypatch.setattr(utils, "_host_mem_available_mb", lambda: 8000.0)
    monkeypatch.setattr(utils, "_cgroup_mem_available_mb", lambda *a, **k: None)
    assert utils.check_system_resources()[0] is True


# ── 报告产物目录 ────────────────────────────────────────────

def test_report_dir_override_relative_resolves_to_absolute(tmp_path: Path,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    """相对的 BROWSER_AGENT_REPORT_DIR 按服务进程 cwd 解析成绝对路径再返回。"""
    monkeypatch.setenv("BROWSER_AGENT_REPORT_DIR", "reports")
    monkeypatch.chdir(tmp_path)
    d = utils.report_dir()
    assert d == os.path.join(os.getcwd(), "reports") and os.path.isdir(d)


def test_report_dir_default_is_absolute_temp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BROWSER_AGENT_REPORT_DIR", raising=False)
    d = utils.report_dir()
    assert os.path.isabs(d) and os.path.basename(d) == "temp" and os.path.isdir(d)
