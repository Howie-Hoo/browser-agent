#!/usr/bin/env python3
"""发版闸的 CI 那一半：要发的那个提交上，CI 里 Linux 与 Windows 的作业是否全绿。

用法：python3 scripts/release_gate.py <提交 SHA> [--wait 秒]
出口：0 通过；1 等满 --wait 仍没有结论；2 没过。原因打在 stdout 上，由 release.sh 转述。

- 看的是提交，不是分支：这个提交在任何分支上跑完的 CI 都算证据，最近开始的那一轮说了算。
  PR 运行测的是合并后的提交，不算。
- 通过 = Linux 与 Windows 的作业（含 gate）不是成功就是被 gate 跳过——gate 只跳过在别处
  成功过的作业。
- 一轮里连 gate 作业都没有，就是 CI 根本没跑起来（workflow 无效时 GitHub 一个作业都不建）：
  不算通过。
- macOS 的作业不在关键路径上（排不到 runner 时一等就是 15 分钟；macOS 那一半由本机全量
  负责）：被取消的不拦（排不到 runner、超时、人为取消），失败（failure / timed_out）照样
  拦——从最近的一轮往前找，第一个有定论的 macOS 作业说了算。

只读：只查运行与作业，不重跑、不取消。查询失败分两种：限流、断网是一时的，隔 20 秒再查，
直到等满 --wait；没登录、仓库不对是重试也没用的，立刻失败。
兼容 Python 3.9（发版机上的 python3 不一定更新）。
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from typing import Callable, Optional

WORKFLOW_PATH = ".github/workflows/ci.yml"
POLL_SEC = 20.0
OK, WAIT, BAD = 0, 1, 2                    # 出口码
MACOS_PREFIX, GATE_PREFIX = "macOS", "闸"   # CI 作业名的开头（ci.yml 里 macOS 只有一个作业）
_HTTP_STATUS = re.compile(r"HTTP (\d{3})")
FAILED = {"failure", "timed_out"}
PASSED = {"success", "skipped"}

Gh = Callable[[str], dict]                 # gh api <路径> → 解析后的 JSON
JobsOf = Callable[[int], list]             # 运行号 → 那一轮最近一次尝试的作业


class GateError(Exception):
    """查不到 CI。transient = 一时的（限流、断网、返回不完整），隔一会儿再查可能就好了。"""

    def __init__(self, message: str, transient: bool = False):
        super().__init__(message)
        self.transient = transient


def _transient(detail: str) -> bool:
    """限流（429，以及 gh 报成 403 的 rate limit）与 5xx 是一时的；其余带状态码的（没登录、
    没权限、仓库不对）重试没用；没带状态码的（EOF、dial tcp）是网络，一时的。"""
    found = _HTTP_STATUS.search(detail)
    if not found:
        return True
    code = found.group(1)
    return code == "429" or code.startswith("5") or (code == "403" and "rate limit" in detail.lower())


def gh_api(path: str) -> dict:
    """gh api 的结果解析成 JSON。路径里的 {owner} / {repo} 由 gh 按当前仓库填。"""
    try:
        r = subprocess.run(["gh", "api", path], capture_output=True, text=True, timeout=60, check=False)
    except subprocess.TimeoutExpired:
        raise GateError("gh 超时没返回", transient=True) from None
    except (OSError, subprocess.SubprocessError) as e:
        raise GateError("调不动 gh：" + str(e)) from None
    if r.returncode != 0:
        detail = (r.stderr or r.stdout).strip()[:300]
        raise GateError("gh api 失败：" + detail, transient=_transient(detail))
    try:
        return json.loads(r.stdout)
    except ValueError:
        raise GateError("gh api 返回的不是 JSON", transient=True) from None


def completed_runs(gh: Gh, sha: str) -> list:
    """这个提交上、这个 workflow 跑完的运行，最近开始的在前。"""
    data = gh("repos/{owner}/{repo}/actions/runs?head_sha=" + sha
              + "&per_page=100&exclude_pull_requests=true")
    runs = [r for r in data.get("workflow_runs", [])
            if r.get("path") == WORKFLOW_PATH and r.get("status") == "completed"]
    return sorted(runs, key=_started, reverse=True)


def _started(run: dict) -> tuple:
    """重跑算新的开始：按最近一次尝试的开始时间排，没有这个字段的按运行号。"""
    return (str(run.get("run_started_at") or ""), int(run.get("id") or 0))


def latest_jobs(gh: Gh, run_id: int) -> list:
    return gh("repos/{owner}/{repo}/actions/runs/%d/jobs?per_page=100" % run_id).get("jobs", [])


def _named(job: dict, prefix: str) -> bool:
    return str(job.get("name", "")).startswith(prefix)


def _listed(names: list) -> str:
    return "、".join(names)


def _rerun_hint(run_id: int) -> str:
    return "（运行 %d；偶发的话 gh run rerun %d --failed）" % (run_id, run_id)


def judge(runs: list, jobs_of: JobsOf) -> tuple:
    """→ (出口码, 原因)。runs 最近开始的在前；jobs_of(运行号) 给出那一轮的作业。"""
    if not runs:
        return WAIT, "这个提交还没有跑完的一轮 CI"
    mac_failed = _macos_failure(runs, jobs_of)
    if mac_failed:
        return BAD, mac_failed
    newest = runs[0]["id"]
    rest = [j for j in jobs_of(newest) if not _named(j, MACOS_PREFIX)]
    failed = [j["name"] for j in rest if j.get("conclusion") in FAILED]
    if failed:
        return BAD, "Linux / Windows 的作业没过：" + _listed(failed) + _rerun_hint(newest)
    if not any(_named(j, GATE_PREFIX) for j in rest):
        # gate 是每轮的第一道作业：没有它，这一轮什么都没检验过（workflow 无效时 GitHub 一个作业
        # 都不建，整轮以 failure 结束）
        return BAD, ("运行 %d 里没有 gate 作业，这一轮不算数（workflow 无效时一个作业都不会建）；"
                     "那一轮的结论是 %s" % (newest, runs[0].get("conclusion")))
    # 被更新的运行抢占（concurrency）而取消的作业没有定论：等新一轮跑完
    undecided = [j["name"] for j in rest if j.get("conclusion") not in PASSED]
    if undecided:
        return WAIT, "运行 %d 里还没定论的作业：%s" % (newest, _listed(undecided))
    return OK, "这个提交的 CI 里 Linux 与 Windows 全绿（运行 %d）" % newest


def _macos_failure(runs: list, jobs_of: JobsOf) -> str:
    """macOS 作业真失败的原因；没有就返回空串。从最近的一轮往前找，第一个有定论的说了算：
    最近一轮排不到 runner 被取消时，更早一轮的真失败不能被它盖过去。"""
    for run in runs:
        verdicts = [j.get("conclusion") for j in jobs_of(run["id"]) if _named(j, MACOS_PREFIX)]
        if any(v in FAILED for v in verdicts):
            return "macOS 的 CI 作业真失败了：" + _rerun_hint(run["id"])
        if any(v in PASSED for v in verdicts):
            return ""
    return ""


def _memoized(gh: Gh) -> JobsOf:
    cache: dict = {}

    def jobs_of(run_id: int) -> list:
        if run_id not in cache:
            cache[run_id] = latest_jobs(gh, run_id)
        return cache[run_id]
    return jobs_of


def main(argv: Optional[list] = None, gh: Optional[Gh] = None) -> int:
    """反复查到有结论或等满 --wait。gh 是测试替身的入口（默认真的调 gh）。"""
    parser = argparse.ArgumentParser(description="发版闸的 CI 那一半（口径见文件头）")
    parser.add_argument("sha", help="要发的提交")
    parser.add_argument("--wait", type=float, default=900.0, help="没有结论时最多等多少秒（默认 900）")
    args = parser.parse_args(argv)
    gh = gh or gh_api
    deadline = time.monotonic() + args.wait
    while True:
        try:
            code, reason = judge(completed_runs(gh, args.sha), _memoized(gh))
        except GateError as e:
            code, reason = (WAIT if e.transient else BAD), str(e)
        if code != WAIT or time.monotonic() + POLL_SEC > deadline:
            print(("✓ " if code == OK else "✗ ") + reason, flush=True)
            return code
        print("等 CI：" + reason, flush=True)
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    sys.exit(main())
