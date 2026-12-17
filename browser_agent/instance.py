#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""服务实例身份 — 实例 id、启动时间、核心源码指纹。

- 实例 id：客户端与维护操作（关停实例门、清理工具）据此确认连的是同一个实例；
  写进 /status 与实例记录（records）。每次进程启动生成一个新的，服务被替换后
  旧 id 立即失效。
- revision：核心源码的指纹——代码升级后旧服务仍在跑可被识别。

不依赖项目内其他模块：谁都可以在最早期取用它。
"""
from __future__ import annotations

import hashlib
import os
import uuid
from datetime import datetime

# 客户端/维护操作据此确认连的是同一个实例；REVISION 是核心源码指纹，
# 代码升级后旧服务仍在跑可被识别（升级需重启服务生效）。
INSTANCE_ID = uuid.uuid4().hex
STARTED_AT = datetime.now().isoformat(timespec="seconds")


def running_revision() -> str:
    """核心源码指纹（sha256 前 12 位）；读不到的文件以文件名占位。

    参与指纹的是决定服务运行期行为的全部模块：其中任何一个变了，在跑的旧服务就与新代码
    不一致——/status 的 revision 据此可被识别（升级需重启服务才生效）。"""
    h = hashlib.sha256()
    pkg = os.path.dirname(os.path.abspath(__file__))
    for name in ("proxy.py", "proxy_lifecycle.py", "proxy_dispatch.py", "proxy_tabs.py",
                 "proxy_input.py", "proxy_dom.py", "proxy_wait.py", "proxy_extract.py",
                 "proxy_act.py", "proxy_capture.py", "proxy_auth.py", "proxy_network.py",
                 "site_patterns.py", "browser_attach.py", "browser_probe.py",
                 "local_search.py", "user_data.py", "config.py", "http_guard.py",
                 "records.py", "proc_tree.py", "session_pages.py", "app_state.py",
                 "executor.py", "batch_macros.py", "reports.py", "run_check.py", "routes.py",
                 "shutdown.py", "server.py", "client.py", "cli.py", "logs.py", "utils.py",
                 "timeouts.py"):
        try:
            with open(os.path.join(pkg, name), "rb") as f:
                h.update(f.read())
        except OSError:
            h.update(name.encode("utf-8"))
    return h.hexdigest()[:12]


REVISION = running_revision()

# ─────────────────────────────────────────────────────────
# 应用状态
