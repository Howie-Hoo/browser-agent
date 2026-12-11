"""项目指令文件的守卫测试 — CLAUDE.md 是指向 AGENTS.md 的指针 + 少量硬规则。

AGENTS.md 是唯一的正文（GEMINI.md 是它的软链接）。Claude Code 只自动加载 CLAUDE.md，
所以「违反了会伤到用户机器」的几条要直接写在 CLAUDE.md 里；其余不能在那里长出第二份
正文。这里守的是三件能机械判断的事：CLAUDE.md 保持短；每条硬规则的标志性写法都在
（删掉某条规则会红）；它用反引号点名的东西在 AGENTS.md 里都找得到（细节只活在唯一的
正文里）。两份文件在语义上是否一致，守卫看不出来——改其中一份时另一份要对着读。
"""
from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
MAX_CLAUDE_MD_LINES = 15
MAX_CLAUDE_MD_BYTES = 3072

# 每条硬规则的标志性写法：CLAUDE.md 里必须都有，且在 AGENTS.md 里都找得到
HARD_RULE_MARKERS = (
    "7788", "~/.browser-agent", "GET /status", "不替他重启或关停",   # 不碰用户真实的服务、浏览器与数据
    "BROWSER_AGENT_HOME", "--headless", "server.main", "cleanup.main",          # 探测必须隔离
    "browser-agent-cleanup", "pkill -f", "--orphans-only", "没有只读模式",       # 清理只走清理工具
    "pytest tests/ -q", "独立评审", "scripts/release.sh", "只在用户要求时",     # 提交与发版的前置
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
