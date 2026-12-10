#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""服务实例记录 — 每个端口一份：~/.browser-agent/run/<端口>.json。

记什么：实例的 pid、端口、实例 id，以及它拉起的浏览器树身份（proc_tree）。
谁用它：
- 清理工具据此找到实例、核对身份，并回收**记录在案**的进程树；
- 新实例启动时据此回收同端口前任留下的残留；
- 服务自己每次拉起浏览器后更新它，退出前按它收干净自己的浏览器树。

为什么按端口分文件：同一台机器可以同时跑多个实例（各占一个端口，共用一份用户
数据目录）。以前全机只有一份 browser_agent.pid——后启动的实例会盖掉先启动的
记录，先启动的那台被硬杀后，它的浏览器树就从此无人认领；启动失败（端口被占）
的实例还会顺手把在跑实例的记录删掉。现在一个实例只写自己的文件：端口是实例的
身份，拿不到端口就不以它自居。

本模块只做文件操作与进程树登记，不打日志——发生了什么交给调用方汇报。
"""
from __future__ import annotations

import json
import os
import re
from typing import Optional

from . import SERVICE_NAME
from . import proc_tree
from .user_data import home_root
from .utils import read_json

DIR_NAME = "run"
# 旧版（单例时代）的记录文件，落在用户数据根下
LEGACY_FILE_NAME = "browser_agent.pid"

_FILE_RE = re.compile(r"^(\d{1,5})\.json$")


def empty_tree() -> dict:
    """「没有登记任何人」的空树（形状的唯一出处是 proc_tree）。"""
    return proc_tree.empty_tree()


# ── 记录文件的读写 ────────────────────────────────────────

def path_for(port: int) -> str:
    return os.path.join(home_root(), DIR_NAME, f"{int(port)}.json")


def write(port: int, pid: int, instance_id: str, tree: Optional[dict] = None) -> None:
    """写入本实例的记录。原子写（临时文件 + 替换）：清理工具随时可能来读，不能读到半截。"""
    path = path_for(port)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"service": SERVICE_NAME, "pid": int(pid), "port": int(port),
                   "instance_id": instance_id, "tree": dict(tree or empty_tree())}, f)
    os.replace(tmp, path)


def read(port: int) -> Optional[dict]:
    """某端口的记录。没有 / 读不了 / 内容不是 JSON 对象 → None；字段是否可信由调用方校验。"""
    return read_json(path_for(port), None)


def remove(port: int, instance_id: str = "") -> None:
    """删除记录。给了 instance_id 就只删自己的——文件已被别的实例接手时不动它。"""
    path = path_for(port)
    if instance_id and (read(port) or {}).get("instance_id") != instance_id:
        return
    try:
        os.remove(path)
    except OSError:
        pass


def entries() -> list:
    """全部实例记录 → [(端口, 记录内容)]，按端口升序。

    记录内容是 dict；文件在但读不出 JSON 对象（损坏）时为 None，由调用方按
    「删文件、不据此动任何进程」处理。目录不存在 = 机器上没有任何实例记录。
    """
    try:
        names = os.listdir(os.path.join(home_root(), DIR_NAME))
    except OSError:
        return []
    out = []
    for name in names:
        match = _FILE_RE.match(name)
        if not match or not 1 <= int(match.group(1)) <= 65535:
            continue  # 不是实例记录（临时文件、别人的文件）：不认也不动
        port = int(match.group(1))
        out.append((port, read_json(path_for(port), None)))
    return sorted(out)


def retire_legacy() -> Optional[str]:
    """清掉旧版遗留的单例记录文件；返回被删掉的路径（没有可删的 → None）。

    文件里记的进程还活着 = 那是一台仍在运行的旧版实例，文件归它管，不动；
    已经退出（或 pid 根本解析不了）= 无人认领的残留，顺手清掉。
    """
    path = os.path.join(home_root(), LEGACY_FILE_NAME)
    if not os.path.isfile(path):
        return None
    try:
        pid = int((read_json(path, None) or {}).get("pid") or 0)
    except (TypeError, ValueError):
        pid = 0
    if pid > 0 and proc_tree.is_alive(pid):
        return None
    try:
        os.remove(path)
    except OSError:
        return None
    return path


# ── 本进程的浏览器树登记 ──────────────────────────────────
# 当前登记在案的浏览器树身份。服务每次拉起浏览器（含半途失败）后刷新，
# 退出前、以及关闭没关干净时，都按它回收残留——没有登记就不回收任何人。
_tree: dict = empty_tree()


def current_tree() -> dict:
    return dict(_tree)


def adopt_tree(tree: dict) -> None:
    """把一棵登记接过来当作自己的（前任实例留下、此刻无法确认是否已回收的残留）：
    之后每次拉起浏览器、服务退出时都会再按它回收一次，清理工具也还能按它认。"""
    global _tree
    _tree = proc_tree.sanitize_tree(tree)


def clear_tree() -> None:
    """清空登记：树里的进程已确认全部退出。留着一个过期的 driver pid 没有好处——
    那个 pid 迟早会被别的进程（可能是别的项目的 Playwright driver）占用。"""
    global _tree
    _tree = empty_tree()


def refresh_tree(server_pid: int) -> tuple:
    """回收上一次登记的残留，再记下 server_pid 此刻的浏览器树。

    返回 (回收掉的残留 [(pid, 命令行摘要)], 新登记的树)。拉起失败时也调用：
    先把半启动的这一棵记下来，之后关不掉的进程才有据可查。
    """
    global _tree
    previous, _tree = _tree, empty_tree()
    reaped = proc_tree.reap_tree(previous)
    _tree = {**empty_tree(), **(proc_tree.snapshot_tree(server_pid) or {})}
    return reaped, dict(_tree)


def reap_recorded() -> list:
    """回收当前登记在案的浏览器树残留，返回确认已消失的 [(pid, 命令行摘要)]。"""
    return proc_tree.reap_tree(dict(_tree))


def leftovers() -> Optional[list]:
    """登记在案的树里此刻还活着的成员；进程表拿不到返回 None（无从确认）。"""
    return proc_tree.tree_leftovers(dict(_tree))
