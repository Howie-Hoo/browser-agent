"""发版闸的 CI 那一半（scripts/release_gate.py）— 哪些作业算证据、什么时候等、什么时候拦。

运行：pytest tests/test_release_gate.py -q
"""
from __future__ import annotations

import importlib.util
import sys
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]


def _load():
    spec = importlib.util.spec_from_file_location("release_gate", REPO / "scripts" / "release_gate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gate = _load()

GATE = "闸 · 这个提交哪些作业已经绿过"
MAC = "macOS · 单测 3.10 / 3.13 + E2E"
LINUX, WINDOWS = "E2E · ubuntu-latest", "E2E · windows-latest"
GREEN = {GATE: "success", LINUX: "success", WINDOWS: "success", MAC: "cancelled"}


def _run(run_id: int, started: str = "2026-12-17T12:00:00Z") -> dict:
    return {"id": run_id, "run_started_at": started, "status": "completed", "path": gate.WORKFLOW_PATH}


def _jobs(**conclusions: str) -> list:
    return [{"name": name, "conclusion": conclusion} for name, conclusion in conclusions.items()]


def _judge(runs: list, jobs_by_id: dict) -> tuple:
    """judge 的入口：runs 与 {运行号: 作业清单}。"""
    return gate.judge(runs, jobs_by_id.__getitem__)


# ── 定口径：哪些算证据 ─────────────────────────────────────

def test_linux_and_windows_green_passes_even_if_macos_never_got_a_runner() -> None:
    code, reason = _judge([_run(7)], {7: _jobs(**GREEN)})
    assert code == gate.OK and reason == "这个提交的 CI 里 Linux 与 Windows 全绿（运行 7）"


def test_jobs_the_gate_skipped_count_as_passed() -> None:
    """gate 只跳过在别处成功过的作业：main 上那一轮把它们跳过，证据在分支上那一轮。"""
    skipped = {GATE: "success", LINUX: "skipped", WINDOWS: "skipped", MAC: "cancelled"}
    assert _judge([_run(8)], {8: _jobs(**skipped)})[0] == gate.OK


@pytest.mark.parametrize("failed", [LINUX, WINDOWS, GATE])
def test_a_failed_linux_windows_or_gate_job_blocks_and_names_the_run(failed: str) -> None:
    """gate 自己失败了时其余作业全是 skipped——不能因此算全绿。"""
    code, reason = _judge([_run(9)], {9: _jobs(**{**GREEN, failed: "failure"})})
    assert code == gate.BAD
    assert failed in reason and "运行 9" in reason and "gh run rerun 9 --failed" in reason


@pytest.mark.parametrize("jobs", [[], [*_jobs(**{MAC: "cancelled"})]],
                         ids=["一个作业都没有", "只有 macOS 作业"])
def test_a_run_without_the_gate_job_never_counts_as_green(jobs: list) -> None:
    """workflow 无效时 GitHub 一个作业都不建、整轮 failure：没有 gate 作业就是 CI 没跑起来，
    其余作业「不是成功就是被跳过」的检查不能因此空转成全绿。"""
    broken = {**_run(21), "conclusion": "failure"}
    code, reason = _judge([broken], {21: jobs})
    assert code == gate.BAD and "运行 21" in reason and "failure" in reason


def test_nothing_completed_yet_means_wait() -> None:
    assert _judge([], {}) == (gate.WAIT, "这个提交还没有跑完的一轮 CI")


def test_a_job_cancelled_by_a_newer_run_has_no_verdict_yet() -> None:
    """被更新的运行抢占（concurrency）而取消：等新一轮跑完再说，既不算过也不算没过。"""
    superseded = {GATE: "success", LINUX: "cancelled", WINDOWS: "success", MAC: "cancelled"}
    code, reason = _judge([_run(10)], {10: _jobs(**superseded)})
    assert code == gate.WAIT and LINUX in reason and WINDOWS not in reason


def test_the_most_recently_started_run_decides() -> None:
    """重跑过的旧运行算新的开始，比后来才建的运行更能代表现状；取数的顺序不作数。"""
    rerun, later = _run(1, "2026-12-17T13:00:00Z"), _run(2, "2026-12-17T12:30:00Z")
    runs = gate.completed_runs(lambda path: {"workflow_runs": [later, rerun]}, "abc")
    assert [run["id"] for run in runs] == [1, 2]
    jobs = {1: _jobs(**{**GREEN, LINUX: "failure"}), 2: _jobs(**GREEN)}
    assert _judge(runs, jobs)[0] == gate.BAD                  # 最近重跑的那一轮没过：main 上的跳过不算数
    jobs = {1: _jobs(**GREEN), 2: _jobs(**{**GREEN, LINUX: "failure"})}
    assert _judge(runs, jobs)[0] == gate.OK                   # 最近一轮全绿：更早的失败已经被它翻案


# ── macOS：不在关键路径上，但真失败照样拦 ───────────────────

def test_a_real_macos_failure_blocks() -> None:
    code, reason = _judge([_run(11)], {11: _jobs(**{**GREEN, MAC: "failure"})})
    assert code == gate.BAD and "macOS" in reason and "运行 11" in reason


def test_macos_timing_out_is_a_real_failure() -> None:
    assert _judge([_run(12)], {12: _jobs(**{**GREEN, MAC: "timed_out"})})[0] == gate.BAD


def test_a_macos_failure_in_an_older_run_is_not_hidden_by_a_cancelled_newer_run() -> None:
    newer = _run(14, "2026-12-17T13:00:00Z")             # main 上那一轮：macOS 又排不到 runner
    older = _run(13, "2026-12-17T12:00:00Z")
    code, reason = _judge([newer, older], {14: _jobs(**GREEN), 13: _jobs(**{**GREEN, MAC: "failure"})})
    assert code == gate.BAD and "运行 13" in reason


def test_a_later_macos_success_closes_an_earlier_macos_failure() -> None:
    newer = _run(16, "2026-12-17T13:00:00Z")
    older = _run(15, "2026-12-17T12:00:00Z")
    jobs = {16: _jobs(**{**GREEN, MAC: "success"}), 15: _jobs(**{**GREEN, MAC: "failure"})}
    assert _judge([newer, older], jobs)[0] == gate.OK


# ── 取数：哪些运行算、查询失败算什么 ───────────────────────

def test_only_completed_runs_of_this_workflow_count_newest_first() -> None:
    calls = []

    def gh(path: str) -> dict:
        calls.append(path)
        return {"workflow_runs": [
            _run(1, "2026-12-17T10:00:00Z"),
            {**_run(2, "2026-12-17T12:00:00Z"), "status": "in_progress"},
            {**_run(3, "2026-12-17T11:00:00Z"), "path": ".github/workflows/ci-rerun.yml"},
            _run(4, "2026-12-17T11:30:00Z"),
        ]}
    assert [run["id"] for run in gate.completed_runs(gh, "abc123")] == [4, 1]
    assert "head_sha=abc123" in calls[0] and "exclude_pull_requests=true" in calls[0]


@pytest.mark.parametrize("stderr, transient", [
    ('Get "https://api.github.com/…": EOF', True),          # 断网、连接被掐
    ("HTTP 429: API rate limit exceeded", True),            # 限流
    ("HTTP 502: Bad Gateway", True),
    ("gh: API rate limit exceeded for 1.2.3.4. (Retry after 01:00) (HTTP 403)", True),   # gh 把限流报成 403
    ("HTTP 401: Bad credentials", False),                   # 没登录：重试没用
    ("HTTP 403: Resource not accessible by integration", False),   # 没权限：重试也没用
    ("HTTP 404: Not Found", False),
])
def test_api_failures_split_into_retryable_and_hopeless(monkeypatch, stderr: str, transient: bool) -> None:
    monkeypatch.setattr(gate.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr=stderr))
    with pytest.raises(gate.GateError) as caught:
        gate.gh_api("repos/{owner}/{repo}")
    assert caught.value.transient is transient and stderr in str(caught.value)


def test_a_missing_gh_is_hopeless_a_hang_or_a_truncated_reply_is_retryable(monkeypatch) -> None:
    def missing(*a, **k):
        raise OSError("No such file or directory: 'gh'")
    monkeypatch.setattr(gate.subprocess, "run", missing)
    with pytest.raises(gate.GateError) as caught:
        gate.gh_api("repos/{owner}/{repo}")
    assert caught.value.transient is False
    monkeypatch.setattr(gate.subprocess, "run",
                        lambda *a, **k: (_ for _ in ()).throw(gate.subprocess.TimeoutExpired("gh", 60)))
    with pytest.raises(gate.GateError) as caught:
        gate.gh_api("repos/{owner}/{repo}")
    assert caught.value.transient is True
    monkeypatch.setattr(gate.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout="{", stderr=""))
    with pytest.raises(gate.GateError) as caught:
        gate.gh_api("repos/{owner}/{repo}")
    assert caught.value.transient is True


# ── 等与退出 ───────────────────────────────────────────────

def _main(monkeypatch, answers: list, *argv: str) -> tuple:
    """按顺序应答每次查询（异常照抛）；→ (出口码, 打印的内容, 睡眠的秒数)。"""
    sleeps, out = [], StringIO()
    pending = list(answers)

    def gh(path: str) -> dict:
        answer = pending.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(gate.time, "sleep", sleeps.append)
    with redirect_stdout(out):
        code = gate.main([*argv], gh=gh)
    return code, out.getvalue(), sleeps


RUNS = {"workflow_runs": [_run(20)]}


def test_main_exits_with_the_verdict(monkeypatch) -> None:
    jobs = lambda: {"jobs": _jobs(**GREEN)}                 # noqa: E731
    code, out, sleeps = _main(monkeypatch, [RUNS, jobs()], "abc", "--wait", "0")
    assert code == gate.OK and out.startswith("✓ ") and sleeps == []
    code, out, sleeps = _main(monkeypatch, [{"workflow_runs": []}], "abc", "--wait", "0")
    assert code == gate.WAIT and out == "✗ 这个提交还没有跑完的一轮 CI\n" and sleeps == []
    failed = {"jobs": _jobs(**{**GREEN, WINDOWS: "failure"})}
    code, out, _ = _main(monkeypatch, [RUNS, failed], "abc", "--wait", "0")
    assert code == gate.BAD and WINDOWS in out


def test_main_polls_until_there_is_a_verdict(monkeypatch) -> None:
    jobs = {"jobs": _jobs(**GREEN)}
    code, out, sleeps = _main(monkeypatch, [{"workflow_runs": []}, RUNS, jobs], "abc", "--wait", "600")
    assert code == gate.OK and sleeps == [gate.POLL_SEC]
    assert out.count("等 CI：") == 1 and out.rstrip().endswith("全绿（运行 20）")


def test_a_flaky_api_is_retried_but_a_hopeless_error_is_not(monkeypatch) -> None:
    jobs = {"jobs": _jobs(**GREEN)}
    retry = _main(monkeypatch, [gate.GateError("EOF", transient=True), RUNS, jobs], "abc", "--wait", "600")
    assert retry[0] == gate.OK and retry[2] == [gate.POLL_SEC]
    hopeless = _main(monkeypatch, [gate.GateError("HTTP 401: Bad credentials")], "abc", "--wait", "600")
    assert hopeless[0] == gate.BAD and hopeless[2] == [] and "401" in hopeless[1]


def test_gate_looks_for_jobs_the_workflow_actually_defines() -> None:
    """闸按名字前缀认 macOS 作业与 gate 作业：作业改了名，闸要么永远拦，要么把 macOS 作业当成
    Linux 的——这里先红。"""
    workflow = yaml.safe_load((REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    names = [job["name"] for job in workflow["jobs"].values()]
    assert [name for name in names if name.startswith(gate.MACOS_PREFIX)] == [MAC]
    assert [name for name in names if name.startswith(gate.GATE_PREFIX)] == [GATE]


def test_release_script_runs_the_whole_gate() -> None:
    """发版闸由 release.sh 执行，不靠记性：本机全量里的 E2E 与 CI 那一半，少一样这里会红。"""
    script = (REPO / "scripts" / "release.sh").read_text(encoding="utf-8")
    for marker in ("RUN_E2E=1", "--dist loadfile", "scripts/release_gate.py", '"$(uname -s)" = "Darwin"'):
        assert marker in script, marker
