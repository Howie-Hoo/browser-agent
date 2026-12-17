"""文档的守卫测试 — 能机械判断的几件事。

- CLAUDE.md 是指向 AGENTS.md 的指针 + 少量硬规则。AGENTS.md 是唯一的正文（GEMINI.md
  是它的软链接）。Claude Code 只自动加载 CLAUDE.md，所以「违反了会伤到用户机器」的几条
  要直接写在 CLAUDE.md 里；其余不能在那里长出第二份正文。守的是：CLAUDE.md 保持短；
  每条硬规则的标志性写法都在（删掉某条规则会红）；它用反引号点名的东西在 AGENTS.md
  里都找得到。两份文件在语义上是否一致，守卫看不出来——改其中一份时另一份要对着读。
- 文档里的数量与清单跟代码走：分发器认识的每条命令都在 command-reference 里点名；
  README 中英两份写的命令数等于分发器的命令数；文档里的相对链接都指向存在的文件。
  这些是会随代码漂移的事实，靠人数会漏。
"""
from __future__ import annotations

import asyncio
import ast
import re
from pathlib import Path

import pytest
import yaml

from browser_agent import client, utils
from browser_agent.proxy import BrowserProxy

REPO = Path(__file__).resolve().parents[1]
MAX_CLAUDE_MD_LINES = 15
MAX_CLAUDE_MD_BYTES = 3072
DOCS = ("README.md", "README.en.md", "AGENTS.md", "SKILL.md", "docs/command-reference.md",
        "docs/data-migration.md")

# 每条硬规则的标志性写法：CLAUDE.md 里必须都有，且在 AGENTS.md 里都找得到
HARD_RULE_MARKERS = (
    "7788", "~/.browser-agent", "GET /status", "不替他重启或关停",   # 不碰用户真实的服务、浏览器与数据
    "BROWSER_AGENT_HOME", "--headless", "server.main", "cleanup.main",          # 探测必须隔离
    "browser-agent-cleanup", "pkill -f", "--orphans-only", "没有只读模式",       # 清理只走清理工具
    "pytest tests/ -q", "独立评审", "scripts/release.sh", "只在用户要求时",     # 提交与发版的前置
    "发版闸", "Linux 与 Windows", "本机全量",                                 # 发版闸看哪些 CI
    "任务简报",                                                                 # 委派子代理
)


def _text(name: str) -> str:
    return (REPO / name).read_text(encoding="utf-8")


def _missing(text: str, items: tuple) -> set:
    return {item for item in items if item not in text}


def test_claude_md_stays_a_pointer_with_hard_rules_only() -> None:
    """CLAUDE.md 只放指针与硬规则：行数或字节数超了，就是在长第二份正文（每个 Claude Code
    会话都会自动加载它，近 40KB 的 AGENTS.md 不该整份进上下文——所以字节数也要守）。"""
    claude = _text("CLAUDE.md")
    assert "[AGENTS.md](AGENTS.md)" in claude
    assert len([line for line in claude.splitlines() if line.strip()]) <= MAX_CLAUDE_MD_LINES
    assert len(claude.encode("utf-8")) <= MAX_CLAUDE_MD_BYTES


def test_every_hard_rule_is_still_in_claude_md() -> None:
    """硬规则被删掉一条（哪怕其余的还在）就红：几条规则各自的标志性写法必须都在。"""
    assert not _missing(_text("CLAUDE.md"), HARD_RULE_MARKERS), _missing(_text("CLAUDE.md"), HARD_RULE_MARKERS)


def test_everything_claude_md_names_is_spelled_out_in_agents_md() -> None:
    """CLAUDE.md 里用反引号点名的东西（`--headless`、`--orphans-only`、`server.main` …）必须在
    AGENTS.md 里有对应内容：AGENTS.md 删掉或改了名，这里会先红。"""
    named = set(re.findall(r"`([^`]+)`", _text("CLAUDE.md"))) - {"AGENTS.md"}
    assert named, "CLAUDE.md 里一条硬规则都没点名"
    assert not _missing(_text("AGENTS.md"), (*HARD_RULE_MARKERS, *named))


# ── 文档里的数量与清单跟代码走 ───────────────────────────────────

def _dispatched_actions() -> set:
    """分发器认识的全部命令：取自「未知命令」报文里的支持清单（事实来源就是 _dispatch）。"""
    err = asyncio.run(BrowserProxy()._dispatch({"action": "__no_such_command__"}))["error"]
    return set(ast.literal_eval(err.split("支持: ", 1)[1]))


def test_every_dispatch_command_is_named_in_the_command_reference() -> None:
    """加了一条命令却没写进命令参考，这里会红。"""
    reference = _text("docs/command-reference.md")
    undocumented = sorted(a for a in _dispatched_actions() if not re.search(rf"(?<![a-z_]){a}(?![a-z_])", reference))
    assert not undocumented, f"命令参考里没有这些命令：{undocumented}"


def test_readme_command_counts_match_the_dispatcher() -> None:
    zh = re.search(r"全部 (\d+) 条命令", _text("README.md"))
    en = re.search(r"All (\d+) commands", _text("README.en.md"))
    assert zh and en, "README 中英两份都要写明命令数（「全部 N 条命令」/「All N commands」）"
    assert int(zh.group(1)) == int(en.group(1)) == len(_dispatched_actions())


def test_relative_links_in_docs_point_to_existing_files() -> None:
    bad = []
    for name in DOCS:
        text = _text(name)
        for target in re.findall(r"\[[^\]]*\]\(([^)#\s]+)(?:#[^)\s]*)?\)", text):
            if re.match(r"^[a-z]+:", target) or target.startswith("#"):
                continue
            if not ((REPO / name).parent / target).exists():
                bad.append(f"{name} → {target}")
    assert not bad, bad


def test_agents_md_test_counts_match_the_collected_suite(request: pytest.FixtureRequest) -> None:
    """AGENTS.md 回归命令旁写的单测数与 E2E 数，等于整套运行时收集到的数量。只在整套
    `pytest tests/` 时核对——单跑一个文件时收集到的不是全量。"""
    files = [Path(item.fspath).name for item in request.session.items]
    if not {"test_cleanup.py", "test_server_lifecycle.py", "test_lazy_pages.py"} <= set(files):
        pytest.skip("只在整套运行时核对")
    e2e = sum(1 for name in files if name.startswith("test_e2e_"))
    agents = _text("AGENTS.md")
    assert int(re.search(r"# (\d+) 单测", agents).group(1)) == len(files) - e2e
    assert int(re.search(r"另有 (\d+) 个 E2E 用例", agents).group(1)) == e2e


def test_ci_runs_every_e2e_file() -> None:
    """CI 的 E2E 作业把要跑的文件一个个写死了：新加一套 E2E 忘了登记，它在 CI 上就永远不会跑
    （Windows / Linux 的行为以 CI 为准，漏跑等于没验证）。"""
    e2e_files = {path.name for path in (REPO / "tests").glob("test_e2e_*.py")}
    listed = set(re.findall(r"tests/(test_e2e_\w+\.py)", _text(".github/workflows/ci.yml")))
    assert listed == e2e_files, (sorted(listed), sorted(e2e_files))


def _ci_workflow() -> dict:
    return yaml.safe_load(_text(".github/workflows/ci.yml"))


def test_the_gate_names_every_job_the_workflow_defines() -> None:
    """gate 按作业名查「这个作业在别的分支上成功过」：名字对不上不会出错，只会永远不跳过。
    这里钉住两件事——workflow 里每个作业展开后的名字都在 gate 的名单里，名单里也没有
    已经不存在的名字。"""
    jobs = _ci_workflow()["jobs"]
    gate_script = "\n".join(step.get("run", "") for step in jobs["gate"]["steps"])
    listed = set(re.findall(r'"((?:单测|E2E|macOS)[^"]*)"', gate_script))
    defined = set()
    for job_id, job in jobs.items():
        if job_id == "gate":
            continue
        template = job["name"]
        matrix = job.get("strategy", {}).get("matrix", {}) or {}
        combos = matrix.get("include", [{}])          # include 列表逐项就是一组取值
        for axis, values in matrix.items():
            if axis != "include":
                combos = [{**combo, axis: value} for combo in combos for value in values]
        for combo in combos:
            defined.add(re.sub(r"\$\{\{ *matrix\.(\w+) *\}\}", lambda m: str(combo.get(m.group(1), m.group(0))), template))
    assert defined == listed, (sorted(defined - listed), sorted(listed - defined))


def test_heavy_jobs_wait_for_the_gate_and_macos_is_one_runner() -> None:
    """除 gate 外每个作业都要先问 gate；macOS 只占一台 runner（单测与 E2E 串在同一个作业里），
    tag 推送不触发。"""
    jobs = _ci_workflow()["jobs"]
    for job_id, job in jobs.items():
        if job_id != "gate":
            assert job["needs"] == "gate" and job["if"] == f"needs.gate.outputs.{job_id} != 'skip'", job_id
    assert [job_id for job_id, job in jobs.items() if "macos" in str(job["runs-on"])] == ["macos"]
    triggers = _ci_workflow()                            # PyYAML 按 YAML 1.1 把键 on 读成 True
    triggers = triggers.get(True, triggers.get("on"))
    assert "branches" in triggers["push"]               # 只限分支：tag 推送不触发


def test_example_command_batches_are_valid() -> None:
    """examples/ 里的每个示例都是能直接下发的命令批：形状合格，命令是分发器认识的。"""
    known = _dispatched_actions() | utils.BATCH_MACROS
    examples = sorted((REPO / "examples").glob("*.json"))
    assert examples, "examples/ 下没有示例"
    for path in examples:
        commands = client._load_commands(path.read_text(encoding="utf-8"))
        assert not utils.commands_problem(commands), path.name
        unknown = sorted({c["action"] for c in commands if c["action"] not in known})
        assert not unknown, f"{path.name} 里有分发器不认识的命令：{unknown}"
