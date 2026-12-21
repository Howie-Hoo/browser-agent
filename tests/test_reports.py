"""报告落盘 — 执行报告里的错误原因与内嵌截图：错误原因转义后写进 Markdown，截图的 MIME 按后缀认。

运行：pytest tests/test_reports.py -q
"""
from __future__ import annotations

import base64
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent.reports import MAX_REPORT_FILES, _cleanup_reports, write_run_report  # noqa: E402


def _report(tmp_path, **parts) -> str:
    path = write_run_report("s", summary="s", out_dir=str(tmp_path), **parts)
    with open(path, encoding="utf-8") as f:
        return f.read()


def test_error_reasons_are_escaped_for_markdown(tmp_path):
    """原因里有取自页面的元素预览与地址：原样写进 Markdown 会被当成标记、撑破表格。"""
    reason = 'Page.click: Timeout 30000ms exceeded. — <div id="mask"></div> | x\ny & z'
    error = {"step": 1, "action": "click", "error": reason}
    step = {"step": 1, "action": "click", "comment": "", "ok": False, "error": reason, "duration_ms": 1}
    text = _report(tmp_path, steps=[step], screenshots=[], errors=[error])
    assert '<div id="mask"></div>' not in text and "| x\ny" not in text
    escaped = 'Page.click: Timeout 30000ms exceeded. — &lt;div id="mask"&gt;&lt;/div&gt; \\| x y &amp; z'
    assert text.count(escaped) == 2                 # 步骤表一次，「错误」一节一次


def test_embedded_screenshots_use_the_mime_of_their_suffix(tmp_path):
    jpg, png = str(tmp_path / "a.jpg"), str(tmp_path / "b.png")
    images = {jpg: b"\xff\xd8\xff", png: b"\x89PNG\r\n\x1a\n"}
    for path, data in images.items():
        with open(path, "wb") as f:
            f.write(data)
    text = _report(tmp_path, steps=[], screenshots=[jpg, png], errors=[])
    for path, data in images.items():
        mime = "jpeg" if path.endswith(".jpg") else "png"
        assert f'src="data:image/{mime};base64,{base64.b64encode(data).decode()}"' in text


def _touch(path, age=0):
    path.write_bytes(b"x")
    os.utime(path, (1_700_000_000 + age, 1_700_000_000 + age))


def test_failure_screenshots_go_with_their_report(tmp_path):
    """命令行给失败步骤落下的截图（report_<名>_stepN.png）跟着报告走：报告被上限清掉、或根本没留
    报告，截图一并删；报告还留着的截图不动；别的 PNG（标注图、调用方自己截的图）不归这里管。"""
    total = MAX_REPORT_FILES + 5
    for i in range(total):
        _touch(tmp_path / f"report_s_{i:08d}_120000.md", age=i)
    kept_shot = tmp_path / f"report_s_{total - 1:08d}_120000_step2.png"
    gone_shots = [tmp_path / "report_s_00000000_120000_step1.png",
                  tmp_path / "report_cli-zz_20261220_235959_step3.png"]     # 后一个没有对应的报告
    others = [tmp_path / name for name in ("annotated_1.png", "full_1234.png", "report_notes_step1.png")]
    for path in [kept_shot, *gone_shots, *others]:
        path.write_bytes(b"png")
    _cleanup_reports(str(tmp_path))
    names = set(os.listdir(tmp_path))
    assert len([n for n in names if n.endswith(".md")]) == MAX_REPORT_FILES
    assert "report_s_00000000_120000.md" not in names
    assert kept_shot.name in names and not {p.name for p in gone_shots} & names
    assert {p.name for p in others} <= names


def test_cleanup_keeps_everything_when_there_are_few_reports(tmp_path):
    _touch(tmp_path / "report_a_20261221_120000.md", age=0)
    shot, orphan = tmp_path / "report_a_20261221_120000_step1.png", tmp_path / "report_b_20261221_120001_step1.png"
    shot.write_bytes(b"png")
    orphan.write_bytes(b"png")
    _cleanup_reports(str(tmp_path))
    assert set(os.listdir(tmp_path)) == {"report_a_20261221_120000.md", shot.name}

