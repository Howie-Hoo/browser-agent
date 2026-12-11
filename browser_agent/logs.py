#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
服务全生命周期日志 — 滚动文件，覆盖启动/浏览器/会话/命令批/回收/关停全链路。

设计约束：
- **单写者，每个实例一份**：只有服务进程 activate(port)；client 等其他进程里 log()
  是 no-op。日志文件按端口分（server-<端口>.log）——同机多实例共用一份日志时，滚动
  会互相截断，排障时也分不清哪一行是谁写的。启动失败（端口被占）的实例也会把原因
  写进那个端口的日志：只有一行，写完即退出。
- **无副作用**：log_path(port) 只拼路径不建目录、不触发用户数据迁移
  （因此不能复用 user_data.data_dir()，路径规则与它保持一致）。
- **不落凭证**：日志只记事件与元数据（动作名/域名/会话名），凭证只落文件
  是全仓不变式，日志同样不得例外。
"""
from __future__ import annotations

import logging
import os
import threading
from datetime import datetime
from logging.handlers import RotatingFileHandler

_LOCK = threading.Lock()
_LOGGER: logging.Logger | None = None

MAX_BYTES = 2 * 1024 * 1024
BACKUP_COUNT = 7


def log_path(port: int) -> str:
    """某个端口上的服务实例的日志文件路径（无副作用；根路径规则复用 user_data.home_root 单点）。"""
    # 惰性导入：模块级 import 会成环（user_data → utils → logs）
    from .user_data import home_root
    return os.path.join(home_root(), "logs", f"server-{int(port)}.log")


def activate(port: int) -> str:
    """服务进程专属：为本实例（按端口）初始化滚动文件日志（幂等），返回日志文件路径。

    级别由 BROWSER_AGENT_LOG_LEVEL 控制（DEBUG / INFO / WARNING / ERROR / CRITICAL；
    默认 INFO，坏值回 INFO）。
    失败不致命：目录不可写时退化为仅 stderr，服务照常运行。
    """
    global _LOGGER
    with _LOCK:
        if _LOGGER is not None:
            return log_path(port)
        logger = logging.getLogger("browser_agent")
        level = os.getenv("BROWSER_AGENT_LOG_LEVEL", "INFO").upper()
        if level not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
            level = "INFO"  # 坏值不致命（回溯 activate 的"失败不致命"承诺）
        logger.setLevel(level)
        logger.propagate = False
        # 只挂文件 handler：stdout 已由调用方各自的 print 覆盖（前台直跑可见，
        # detach 时由文件兜底），再加 stderr 会造成前台双份日志
        try:
            os.makedirs(os.path.dirname(log_path(port)), exist_ok=True)
            fh = RotatingFileHandler(log_path(port), maxBytes=MAX_BYTES,
                                     backupCount=BACKUP_COUNT, encoding="utf-8")
            fh.setFormatter(logging.Formatter(
                "%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
            logger.addHandler(fh)
        except OSError:
            pass  # 目录建不出来：日志退化，服务照常运行
        _LOGGER = logger
    # 锁外返回：路径与是否可写无关（目录不可写时也已退化，路径仍用于提示）
    return log_path(port)


def log(msg: str, level: str = "info") -> None:
    """写一条生命周期日志；未 activate（client 进程等）时静默跳过。"""
    logger = _LOGGER
    if logger is None:
        return
    getattr(logger, level, logger.info)(msg)


_STDOUT_BROKEN = False


def service(msg: str, level: str = "info") -> None:
    """服务进程的一行日志：stdout（前台直跑可见；detach 后由文件兜底）+ 日志文件。

    stdout 只是给人看的副本：它坏了（前台运行时输出管道被关、BrokenPipeError）不该
    把日志函数变成一颗地雷——日志到处都在调，抛出去会砸穿处理函数，连关停收尾
    都可能因此走不到 SIGTERM。坏了就只写文件。
    """
    global _STDOUT_BROKEN
    if not _STDOUT_BROKEN:
        try:
            print(f"[服务] {datetime.now().strftime('%H:%M:%S')} {msg}", flush=True)
        except (OSError, ValueError):      # 管道断开 / 流已关闭
            _STDOUT_BROKEN = True
            log("stdout 不可写：此后的日志只写文件", "warning")
    log(msg, level)


def tail(port: int, n: int = 5) -> list:
    """某端口的实例日志末尾 n 行（client 在服务起不来时据此把原因带给调用方）；
    读不到返回空表。

    只读：日志文件可能正被服务进程追加，末行读到半截也无妨——只求把最近的
    事件带出来，不保证完整。"""
    try:
        with open(log_path(port), "r", encoding="utf-8", errors="replace") as f:
            return f.read().splitlines()[-n:]
    except OSError:
        return []
