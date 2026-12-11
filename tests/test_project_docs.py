"""项目指令文件的守卫测试 — CLAUDE.md 是指向 AGENTS.md 的指针 + 少量硬规则。

AGENTS.md 是唯一的正文（GEMINI.md 是它的软链接）。Claude Code 只自动加载 CLAUDE.md，
所以「违反了会伤到用户机器」的几条要直接写在 CLAUDE.md 里；其余不能在那里长出第二份
正文。这里守两件事：CLAUDE.md 保持短；它点名的命令 / 开关 / 入口在 AGENTS.md 里都有
对应内容——细节只活在唯一的正文里，不会和它漂移。
"""
from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
MAX_CLAUDE_MD_LINES = 15


def _text(name: str) -> str:
    return (REPO / name).read_text(encoding="utf-8")


def test_claude_md_stays_a_pointer_with_hard_rules_only() -> None:
    """CLAUDE.md 只放指针与硬规则：超过 15 行就是在长第二份正文（每个 Claude Code 会话
    都会自动加载它，近 40KB 的 AGENTS.md 不该整份进上下文）。"""
    claude = _text("CLAUDE.md")
    assert "[AGENTS.md](AGENTS.md)" in claude
    assert len([line for line in claude.splitlines() if line.strip()]) <= MAX_CLAUDE_MD_LINES


def test_everything_claude_md_names_is_spelled_out_in_agents_md() -> None:
    """CLAUDE.md 里用反引号点名的东西（`--headless`、`--orphans-only`、`server.main` …）
    必须在 AGENTS.md 里有对应内容：AGENTS.md 删掉或改了名，这里会先红。"""
    named = set(re.findall(r"`([^`]+)`", _text("CLAUDE.md"))) - {"AGENTS.md"}
    missing = {item for item in named if item not in _text("AGENTS.md")}
    assert named and not missing, missing
