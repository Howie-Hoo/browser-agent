"""报告落盘 — 执行报告里的错误原因与内嵌截图：错误原因转义后写进 Markdown，截图的 MIME 按后缀认。

运行：pytest tests/test_reports.py -q
"""
from __future__ import annotations

import base64
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent.reports import write_run_report  # noqa: E402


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
