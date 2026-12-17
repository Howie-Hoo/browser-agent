"""文档的守卫测试 — 能机械判断的几件事。

- CLAUDE.md 是指向 AGENTS.md 的指针 + 少量硬规则。AGENTS.md 是唯一的正文（GEMINI.md
  是它的软链接）。Claude Code 只自动加载 CLAUDE.md，所以「违反了会伤到用户机器」的几条
  要直接写在 CLAUDE.md 里；其余不能在那里长出第二份正文。守的是：CLAUDE.md 保持短；
  每条硬规则的标志性写法都在（删掉某条规则会红）；它用反引号点名的东西在 AGENTS.md
  里都找得到。两份文件在语义上是否一致，守卫看不出来——改其中一份时另一份要对着读。
- 文档里的数量与清单跟代码走：分发器认识的每条命令都在 command-reference 里点名；
  README 中英两份写的命令数等于分发器的命令数；文档里的相对链接都指向存在的文件；
  CI 只占一台 macOS runner、tag 与 PR 事件不触发、E2E 文件之间不共用端口。
  这些是会随代码漂移的事实，靠人数会漏。
"""
from __future__ import annotations

import asyncio
import ast
import itertools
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
    """CI 把要跑的 E2E 文件一个个写死了：新加一套 E2E 忘了登记，它在 CI 上就永远不会跑；
    哪一步漏列一个文件，那一步就少跑一套（Windows / Linux / macOS 的行为以 CI 为准，漏跑
    等于没验证）。每一条跑 E2E 的命令都要列全，三处还得是同一份清单。"""
    e2e_files = {path.name for path in (REPO / "tests").glob("test_e2e_*.py")}
    commands = [line.strip() for line in _text(".github/workflows/ci.yml").splitlines()
                if "pytest" in line and "test_e2e_" in line]
    assert len(commands) == 2 and commands[0] == commands[1], commands   # Linux / Windows 一处，macOS 一处
    listed = set(re.findall(r"tests/(test_e2e_\w+\.py)", commands[0]))
    assert listed == e2e_files, (commands[0], sorted(e2e_files - listed))


def _ci_workflow() -> dict:
    return yaml.safe_load(_text(".github/workflows/ci.yml"))


def _expanded_jobs() -> list:
    """gate 以外每个作业按矩阵展开后的 (名字, runs-on)。"""
    expanded = []
    for job_id, job in _ci_workflow()["jobs"].items():
        if job_id == "gate":
            continue
        matrix = job.get("strategy", {}).get("matrix", {}) or {}
        combos = matrix.get("include", [{}])          # include 列表逐项就是一组取值
        for axis, values in matrix.items():
            if axis != "include":
                combos = [{**combo, axis: value} for combo in combos for value in values]
        for combo in combos:
            def fill(text, combo=combo):              # 把 ${{ matrix.轴 }} 换成这一组的取值
                return re.sub(r"\$\{\{ *matrix\.(\w+) *\}\}", lambda m: str(combo.get(m.group(1), m.group(0))), text)
            expanded.append((fill(job["name"]), fill(str(job["runs-on"]))))
    return expanded


def _triggers() -> dict:
    triggers = _ci_workflow()                            # PyYAML 按 YAML 1.1 把键 on 读成 True
    return triggers.get(True, triggers.get("on"))


def test_the_gate_names_every_job_the_workflow_defines() -> None:
    """gate 按作业名查「这个作业在别的分支上成功过」：名字对不上不会出错，只会永远不跳过。
    这里钉住两件事——workflow 里每个作业展开后的名字都在 gate 的名单里，名单里也没有
    已经不存在的名字。"""
    gate_script = "\n".join(step.get("run", "") for step in _ci_workflow()["jobs"]["gate"]["steps"])
    listed = set(re.findall(r'"((?:单测|E2E|macOS)[^"]*)"', gate_script))
    defined = {name for name, _ in _expanded_jobs()}
    assert defined == listed, (sorted(defined - listed), sorted(listed - defined))


def test_heavy_jobs_wait_for_the_gate_and_macos_is_one_runner() -> None:
    """除 gate 外每个作业都要先问 gate；macOS 只占一台 runner（单测与 E2E 串在同一个作业里，
    矩阵里也不许再排 macOS）；tag 推送与 PR 事件不触发。"""
    jobs = _ci_workflow()["jobs"]
    for job_id, job in jobs.items():
        if job_id != "gate":
            assert job["needs"] == "gate" and job["if"] == f"needs.gate.outputs.{job_id} != 'skip'", job_id
    on_macos = [name for name, runs_on in _expanded_jobs() if "macos" in runs_on]
    assert on_macos == ["macOS · 单测 3.10 / 3.13 + E2E"], on_macos
    push = _triggers()["push"]
    assert "branches" in push and "tags" not in push    # 只限分支：tag 指向的提交已经跑过
    assert "pull_request" not in _triggers()            # PR 分支的推送已经跑过同一个提交


# E2E 的端口一律取这个段：延时、毫秒数都不在其中，文件里落在这段里的整数常量就都是端口
_E2E_PORT_BLOCK = range(18000, 19000)
_PORT_IN_TEXT = re.compile(r"(?<!\d)18\d{3}(?!\d)")     # 字符串里的端口（地址字面量）


def _const_of(node: ast.expr, consts: dict):
    """模块级常量表达式求值：整数、已经求过的常量名、两者之间的加减；别的形状返回 None。"""
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    if isinstance(node, ast.Name):
        return consts.get(node.id)
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub)):
        left, right = _const_of(node.left, consts), _const_of(node.right, consts)
        if left is None or right is None:
            return None
        return left + right if isinstance(node.op, ast.Add) else left - right
    return None


def _e2e_ports(path: Path) -> tuple:
    """一个 E2E 文件用到的端口 → (端口集合, 取在端口段之外的 *PORT 常量名)。

    文件里落在端口段内的整数常量、以及字符串里写着的端口（地址字面量）都算端口；模块级常量
    之间的加减（PAGE_PORT + 1）也求值。直接拿一个段外的数字去绑端口、又不经 *PORT 常量的
    写法，这里看不见。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    ports = {node.value for node in ast.walk(tree)
             if isinstance(node, ast.Constant) and type(node.value) is int and node.value in _E2E_PORT_BLOCK}
    ports.update(int(found) for node in ast.walk(tree)
                 if isinstance(node, ast.Constant) and isinstance(node.value, str)
                 for found in _PORT_IN_TEXT.findall(node.value))
    consts: dict = {}
    stray = []
    for stmt in tree.body:
        if not (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name)):
            continue
        name, value = stmt.targets[0].id, _const_of(stmt.value, consts)
        if value is None:
            continue
        consts[name] = value
        if value in _E2E_PORT_BLOCK:
            ports.add(value)
        elif "PORT" in name:
            stray.append(name)
    return ports, stray


def test_e2e_files_never_share_a_port() -> None:
    """E2E 按文件分给几个 worker 并行跑。两个文件用到同一个端口时，轻则一方启动超时，重则
    一方的清理命中另一方正在跑的实例——报错指向的还是无关的文件。每个文件用到的端口号
    两两不相交，且都取在 E2E 端口段里。"""
    scans = {path.name: _e2e_ports(path) for path in (REPO / "tests").glob("test_e2e_*.py")}
    stray = {name: found for name, (_, found) in scans.items() if found}
    assert not stray, f"端口要取 {_E2E_PORT_BLOCK.start}–{_E2E_PORT_BLOCK.stop - 1} 里的号：{stray}"
    ports = {name: found for name, (found, _) in scans.items()}
    assert all(ports.values()), sorted(name for name, found in ports.items() if not found)
    shared = {}
    for first, second in itertools.combinations(sorted(ports), 2):
        if ports[first] & ports[second]:
            shared[f"{first} / {second}"] = sorted(ports[first] & ports[second])
    assert not shared, shared


def test_port_scan_follows_module_constants(tmp_path) -> None:
    """端口写成算式（PAGE_PORT + 1）、写进地址字符串里也认得；延时、毫秒数不在端口段里，不算端口。"""
    path = tmp_path / "test_e2e_sample.py"
    path.write_text("PAGE_PORT = 18791\nSVC_PORT = PAGE_PORT + 1\nWAIT_MS = 1500\nAPI_PORT = 9333\n"
                    "BASE = 'http://127.0.0.1:18799/x'\n", encoding="utf-8")
    assert _e2e_ports(path) == ({18791, 18792, 18799}, ["API_PORT"])


def test_the_rerun_workflow_names_the_repo_on_gh_run_calls() -> None:
    """自动重跑的作业不 checkout，当前目录不是 git 仓库：`gh run …` 认不出仓库就会失败
    （`gh api` 走的是路径里的仓库，不受影响）。每一条 `gh run` 都要带 --repo。"""
    calls = [line for line in _text(".github/workflows/ci-rerun.yml").splitlines()
             if "gh run " in line and not line.lstrip().startswith("#")]
    assert calls and all('--repo "$GITHUB_REPOSITORY"' in line for line in calls), calls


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
