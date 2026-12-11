#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
清单外浏览器受控探测（attach --probe 与 /attach/discover）。

依赖 browser_attach 的浏览器发现与目录校验（browser_attach 不反过来依赖本模块：依赖是
单向的，先导入谁都不会循环）。由 client（attach --probe）与 routes（/attach/discover）调用。
"""
from __future__ import annotations

import collections
import concurrent.futures
import os
import sys

from .browser_attach import (
    REMEDY_STEPS,
    _describe_browser_dir,
    _expand_safe,
    _realpath_or_self,
    default_roots,
    discover_browsers,
    is_browser_data_dir,
)

# ── 清单外浏览器探测（attach --probe）──────────────────────
# 边界由代码保证（不靠 AI 自觉）：
# - 只列应用数据根目录最外层文件夹名，不进入任何子文件夹
# - 探测范围严格限定在根目录内：拒绝 ~、越界相对路径、根目录之外/本身的
#   绝对路径；经软链接指向根目录之外的同样拒绝（根目录内的软链接允许，
#   如 snap 的 current → 修订目录）
# - 文件夹内向下最多 PROBE_MAX_DEPTH 层，以 Local State 识别 Chromium 数据
#   目录，识别后不再深入；目录数上限 PROBE_MAX_DIRS 防无界遍历
# - 无权限的目录跳过并注明；识别出的目录只读 DevToolsActivePort + TCP 探测
PROBE_MAX_DEPTH = 3
PROBE_MAX_DIRS = 500


def app_data_roots() -> list:
    """各平台浏览器数据目录通常所在的应用数据根目录（存在的才列出）。"""
    home = os.path.expanduser("~")
    if sys.platform == "darwin":
        roots = [os.path.join(home, "Library", "Application Support")]
    elif os.name == "nt":
        roots = [os.environ.get("LOCALAPPDATA"), os.environ.get("APPDATA")]
    else:
        # Linux 另含 snap（~/snap/<应用>/…）与 flatpak（~/.var/app/<应用 id>/…）
        roots = [os.path.join(home, ".config"),
                 os.path.join(home, "snap"),
                 os.path.join(home, ".var", "app")]
    return [r for r in roots if r]


def list_app_data_folders() -> list:
    """每个应用数据根目录的最外层文件夹名（只 readdir 根目录本身）。"""
    out = []
    for root in app_data_roots():
        try:
            names = sorted(
                e for e in os.listdir(root)
                if os.path.isdir(os.path.join(root, e)) or os.path.islink(os.path.join(root, e))
            )
            out.append({"root": root, "folders": names})
        except OSError as e:
            out.append({"root": root, "error": e.errno or "EIO", "detail": str(e)})
    return out


def _strictly_inside(path: str, root: str) -> bool:
    """统一路径包含谓词的模块内别名（实现在 utils.strictly_inside）。"""
    from .utils import strictly_inside
    return strictly_inside(path, root)


def _resolve_probe_targets(value: str) -> tuple:
    """文件夹参数 → (待探测绝对路径列表, 错误信息)。

    绝对/相对两分支统一为：先算候选（绝对名一个；相对名在每个根下各一个），
    再用同一谓词（存在 + 严格位于某根之内）过滤，最后按分支选错误信息。
    """
    v = value.strip()
    roots = app_data_roots()
    hint = (f"只接受应用数据根目录（{'、'.join(roots) or '当前平台未知'}）下的"
            "相对文件夹名，如 Google、BraveSoftware")
    if not v:
        return [], f"需要文件夹参数；{hint}"
    if v.startswith("~"):
        return [], f"不接受 ~ 路径；{hint}"
    is_abs = os.path.isabs(v)
    candidates = [os.path.normpath(v)] if is_abs \
        else [os.path.normpath(os.path.join(r, v)) for r in roots]
    valid = [c for c in candidates
             if os.path.exists(c) and any(
                 _strictly_inside(_realpath_or_self(c), _realpath_or_self(r))
                 for r in roots)]
    if is_abs and not valid:
        # 存在但在根外（过滤掉）与根本不存在，报不同的错误
        if os.path.exists(candidates[0]):
            return [], f"{candidates[0]} 在应用数据根目录之外，已拒绝；{hint}"
        return [], f"应用数据根目录下不存在 {candidates[0]}"
    if not valid:
        return [], f"应用数据根目录下没有文件夹 {v}；{hint}"
    return valid, None


def _known_browser_names() -> dict:
    """{realpath(数据目录): 规范名}——探测结果命名与已知清单互查用，每轮建一次。"""
    return {os.path.realpath(_expand_safe(raw)): name
            for name, raw in default_roots()}


def discover_payload() -> dict:
    """/attach/discover（HTTP）与 client attach --discover（CLI）共用的单一构造：
    已知浏览器 + 应用数据根目录文件夹名 + Agent 下一步 + 处理步骤。"""
    return {
        "ok": True,
        "browsers": discover_browsers(),
        "app_data_folders": list_app_data_folders(),
        "next_steps": [
            "1. 从 browsers 里选目标（远程调试已开的即可直接附着）；清单外浏览器从"
            " app_data_folders 的文件夹名认出候选（如 Dia、BraveSoftware）",
            "2. 清单外候选用受控探测确认数据目录与调试状态："
            'browser-agent-client attach --probe <文件夹名>',
            "3. 保存偏好并启动：browser-agent-client attach <数据目录>"
            "（之后 start 自动按偏好附着）",
            "4. 远程调试未开的浏览器，先处理开关：见 remedy",
        ],
        "probe_hint": ("清单外的浏览器：从应用数据根目录的文件夹名里认出"
                       "候选（如 Dia、BraveSoftware），用 attach --probe <文件夹> 探测"),
        "remedy": REMEDY_STEPS,
    }


def _scan_probe_folder(folder: str, real_roots: list, known_names: dict) -> dict:
    """单个候选文件夹内的受控 BFS 扫描与并发端口探测。"""
    browsers: list = []
    skipped: list = []
    truncated = False
    seen = {_realpath_or_self(folder)}
    queue = collections.deque([(folder, 0)])
    visited = 0
    while queue:
        d, depth = queue.popleft()
        visited += 1
        if visited > PROBE_MAX_DIRS:
            truncated = True
            break
        try:
            if is_browser_data_dir(d):
                browsers.append(d)
                continue  # 识别为数据目录后不再深入
            if depth < PROBE_MAX_DEPTH:
                for entry in os.listdir(d):
                    p = os.path.join(d, entry)
                    if not os.path.isdir(p):
                        continue
                    real = _realpath_or_self(p)
                    # 根目录内的软链接允许（snap current）；指向外部的拒绝
                    if any(_strictly_inside(real, r) for r in real_roots):
                        if real not in seen:
                            seen.add(real)
                            queue.append((p, depth + 1))
        except OSError as e:
            skipped.append({"dir": d, "error": e.errno or "EIO"})
    # 目录扫描先完成，TCP 探测并发做（每台浏览器最多 1s 连接超时）
    with concurrent.futures.ThreadPoolExecutor(
            max_workers=4) as pool:
        described = list(pool.map(
            lambda d: _describe_browser_dir(d, known_names), browsers))
    return {"folder": folder, "browsers": described,
            "skipped": skipped, "truncated": truncated}


def probe_app_data_folder(arg: str) -> dict:
    """在应用数据根目录内的指定文件夹里寻找 Chromium 数据目录（受控探测）。"""
    targets, err = _resolve_probe_targets(arg)
    if err:
        return {"ok": False, "error": err}
    real_roots = [_realpath_or_self(r) for r in app_data_roots()]
    known_names = _known_browser_names()
    results, found = [], 0
    for folder in targets:
        entry = _scan_probe_folder(folder, real_roots, known_names)
        found += len(entry["browsers"])
        results.append(entry)
    res = {"ok": found > 0, "folders": results}
    if not found:
        res["error"] = "探测范围内没有找到 Chromium 浏览器数据目录（Local State）"
        res["remedy"] = REMEDY_STEPS
    return res
