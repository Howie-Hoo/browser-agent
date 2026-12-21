#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""报告落盘 — 命令批的执行报告与检验报告（Markdown），以及旧报告的清理。

拿到步骤 / 截图 / 错误数据写文件，不认识运行态与 HTTP；由 executor 调用。out_dir 由
调用方给绝对路径（utils.report_dir），返回写出的文件路径。报告目录里最多留
MAX_REPORT_FILES 份，多的从旧的删起。
"""
from __future__ import annotations

import os
import re
from datetime import datetime

from .logs import service as _log   # 服务日志：stdout + 全生命周期日志文件（单点实现在 logs）

# ─────────────────────────────────────────────────────────
# 报告生成
# ─────────────────────────────────────────────────────────
MAX_REPORT_FILES = 200
# 命令行给失败步骤落下的截图（client.report_for_output）：报告名加 _stepN。它跟着报告走
_FAILURE_SHOT = re.compile(r"report_.+_\d{8}_\d{6}_step\d+\.png")


def _cleanup_reports(out_dir: str, max_files: int = MAX_REPORT_FILES):
    """清理旧报告文件，保留最新的 max_files 个。失败截图（report_<名>_stepN.png）跟着它的报告走：
    报告不在了——被这个上限清掉，或调用方没留报告——就一并删掉，否则只增不减。"""
    try:
        files = sorted(
            [f for f in os.listdir(out_dir) if f.endswith('.md')],
            key=lambda f: os.path.getmtime(os.path.join(out_dir, f))
        )
        cut = max(0, len(files) - max_files)
        kept = {os.path.splitext(f)[0] for f in files[cut:]}
        doomed = files[:cut] + [f for f in os.listdir(out_dir)
                                if _FAILURE_SHOT.fullmatch(f) and f.rsplit("_step", 1)[0] not in kept]
        for f in doomed:
            try:
                os.remove(os.path.join(out_dir, f))
            except OSError:
                pass
    except Exception:
        pass


_IMAGE_MIME_BY_SUFFIX = {".jpg": "jpeg", ".jpeg": "jpeg"}


def _image_mime(path: str) -> str:
    """报告内嵌截图的 MIME：按后缀认（截图的格式由 path 后缀决定）。"""
    return _IMAGE_MIME_BY_SUFFIX.get(os.path.splitext(path)[1].lower(), "png")


def _md_error(text: str) -> str:
    """错误原因写进 Markdown：转义 HTML 与表格竖线，压成一行——原因里有取自页面的元素预览
    与地址，原样写进去会被当成标记。"""
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace("|", "\\|").replace("\n", " "))


def write_run_report(session_id, steps, screenshots, errors, summary, out_dir, video_path="") -> str:
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = os.path.join(out_dir, f"report_{session_id}_{ts}.md")
    lines = [
        "# 浏览器代理执行报告", "",
        f"- **会话**: `{session_id}`",
        f"- **时间**: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"- **摘要**: {summary}", "",
        "## 步骤", "",
        "| # | 操作 | 状态 | 耗时(ms) | 备注 |",
        "|---|---|---|---|---|",
    ]
    for s in steps:
        status = "✅" if s["ok"] else "❌"
        note = s.get("comment", "")
        if not s["ok"]:
            note += (" — " if note else "") + _md_error(s.get("error", ""))
        elif s.get("healed_selector"):
            note = f"🤖 [AI已愈] {s.get('healed_selector')} (原: {note})"
        lines.append(f"| {s['step']} | `{s['action']}` | {status} | {s.get('duration_ms','-')} | {note} |")

    if video_path and os.path.exists(video_path):
        lines += ["", "## 录屏记录", ""]
        lines.append(f'<video controls src="file://{os.path.abspath(video_path).replace(os.path.sep, "/")}" width="800"></video>')

    if screenshots:
        lines += ["", "## 截图", ""]
        import base64
        for p in screenshots:
            try:
                with open(p, "rb") as f:
                    b64 = base64.b64encode(f.read()).decode()
                lines.append(f"![截图]({p})")
                lines.append(f'<img src="data:image/{_image_mime(p)};base64,{b64}" width="800" />\n')
            except Exception:
                lines.append(f"- `{p}`")
    if errors:
        lines += ["", "## 错误", ""]
        lines += [f"- **步骤 {e['step']}** `{e['action']}`: {_md_error(e['error'])}" for e in errors]
    os.makedirs(out_dir, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    _log(f"报告: {path}")
    _cleanup_reports(out_dir)
    return path


def write_check_report(session_id, check_type, screenshots, data, out_dir) -> str:
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = os.path.join(out_dir, f"check_{check_type}_{session_id}_{ts}.md")
    lines = [f"# 检验报告 [{check_type}]", "", f"- **会话**: `{session_id}`",
             f"- **时间**: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}", ""]
    if screenshots:
        lines += ["## 截图", ""] + [f"- `{p}`" for p in screenshots] + [""]
    if "dom" in data:
        lines += ["## DOM", "", "| 元素 | 数量 |", "|---|---|"]
        lines += [f"| {i['label']} | {i['count']} |" for i in data["dom"].get("dom_report", [])]
        lines.append("")
    if "perf" in data:
        lines += ["## 性能", "", "| 指标 | 值 |", "|---|---|"]
        for k, v in data["perf"].get("perf_report", {}).items():
            unit = "ms" if "loaded" in k.lower() or "complete" in k.lower() else ""
            lines.append(f"| {k} | {v}{unit} |")
        lines.append("")
    if "a11y" in data:
        cnt = data["a11y"].get("a11y_report", {}).get("issueCount", 0)
        lines += ["## 可访问性", "", f"发现 **{cnt}** 个问题。", ""]
    if "interact" in data:
        ir = data["interact"]
        lines += ["## 交互", "", f"通过 **{ir.get('passed',0)}/{ir.get('total',0)}**。", ""]
    os.makedirs(out_dir, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    _log(f"检验报告: {path}")
    _cleanup_reports(out_dir)
    return path
