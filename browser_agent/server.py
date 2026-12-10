#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
浏览器代理服务端 (Browser Agent Server) — 进程入口：配置解析 → 拿到端口 → 实例记录 → 监听 → 拉浏览器。

内部按职责分模块（各模块头有说明）：
  app_state  运行态：浏览器拉起 / 关闭、会话、空闲回收、浏览器树登记
  executor   命令批执行与报告
  routes     HTTP 处理函数与维护态中间件
  shutdown   关停流程
  http_guard 入口校验（来源 + 请求体字段）
  config     配置解析（与 client 同源）
  records    实例记录（~/.browser-agent/run/<端口>.json）
  instance   实例身份（实例 id / 源码指纹）

端点（请求 / 响应细节见 docs/command-reference.md；这份清单有守卫测试对着路由表核对）：
  GET  /status            健康检查（浏览器模式 / 会话 / 站点经验 / 用户数据目录；/ 同）
  GET  /stream            SSE 实时推送
  POST /session/start     启动 / 重配会话（context=isolated|user）
  POST /session/reset     重置页面（保留浏览器）
  POST /session/refresh   清除当前会话 cookies + storage（保留浏览器）
  POST /session/stop      关闭单个会话（managed 最后一个会话关闭时顺带关浏览器）
  POST /run               执行命令批次
  POST /check             预设检验套件
  GET  /auth/profiles     列出 profile 元数据（纯文件读，不拉浏览器）
  POST /auth/ensure       确保已登录：{profile, login_commands, into}
  GET  /sites             站点经验列表
  GET  /site              读取站点经验（?domain= 或 ?url=）
  POST /site              追加站点经验
  GET  /attach/discover   列出可附着的本机浏览器
  POST /attach/select     保存 / 清除附着偏好
  POST /macro/save        保存宏 {name, commands}
  POST /macro/run         运行宏 {name}
  GET  /macro/list        列出宏
  POST /shutdown          优雅关闭（带 /status 里的 instance_id）

启动：
  browser-agent-server [--port=7788] [--url=http://...] [--headless] [--slow-mo=N]
                       [--http-proxy=http://...] [--no-storage] [--no-stealth] [--no-sandbox]
                       [--attach [--attach-dir=<浏览器数据目录> | --cdp-endpoint=<端点>]]
                       [http://...]        # 裸地址等同 --url
  # 源码直跑：python -m browser_agent.server …（参数相同）
  # --no-storage 启动时不加载已保存的登录态；--no-stealth 关闭 stealth；
  # --no-sandbox 关闭 Chromium 沙箱（以 root 运行时自动关闭）

参数是严格的：不认识的参数退出码 2 并列出可用项。
退出码：0 正常退出；2 配置有误 / 端口被占（原因打到 stderr 与日志文件）。
-h / --help：放在任意位置都只打印本说明并退出 0——先于配置校验，不启动任何东西。
"""
from __future__ import annotations

import asyncio
import os
import sys
from typing import Optional

from .utils import use_utf8_stdio  # noqa: E402  先于重依赖：缺依赖时的报错也要是可读的 UTF-8

use_utf8_stdio()

try:
    from aiohttp import web
except ImportError:
    print("[错误] 缺少 aiohttp，请执行: pip install aiohttp", file=sys.stderr)
    sys.exit(1)

from . import __version__ as _VERSION  # noqa: E402
from . import app_state  # noqa: E402
from . import executor  # noqa: E402
from . import instance  # noqa: E402
from . import logs  # noqa: E402
from . import records  # noqa: E402
from . import routes  # noqa: E402
from . import shutdown  # noqa: E402
from .config import (ATTACH, ConfigError, displayless_reason, parse_server_args,  # noqa: E402
                     resolve_config, wants_help)
from .http_guard import json_body_guard, request_guard  # noqa: E402
from .logs import service as _log  # noqa: E402
from .utils import bind_listener  # noqa: E402


def build_app() -> web.Application:
    """构建 HTTP 应用（路由 + 中间件）。独立于 main()，供测试直接挂载。

    中间件顺序：来源校验（最外层，垃圾请求最先拒）→ 维护态 → 请求体形状校验
    （最内层：只对放行到处理函数的请求读请求体）。
    """
    app = web.Application(
        middlewares=[request_guard, routes.maintenance_middleware, json_body_guard])
    app.router.add_get("/status", routes.handle_status)
    app.router.add_get("/", routes.handle_status)
    app.router.add_get("/stream", routes.handle_stream)
    app.router.add_post("/session/start", routes.handle_session_start)
    app.router.add_post("/session/reset", routes.handle_session_reset)
    app.router.add_post("/session/refresh", routes.handle_session_refresh)
    app.router.add_post("/session/stop", routes.handle_session_stop)
    app.router.add_post("/run", routes.handle_run)
    app.router.add_post("/check", routes.handle_check)
    app.router.add_get("/auth/profiles", routes.handle_auth_profiles)
    app.router.add_post("/auth/ensure", routes.handle_auth_ensure)
    app.router.add_get("/sites", routes.handle_sites_list)
    app.router.add_get("/site", routes.handle_site_get)
    app.router.add_post("/site", routes.handle_site_write)
    app.router.add_get("/attach/discover", routes.handle_attach_discover)
    app.router.add_post("/attach/select", routes.handle_attach_select)
    app.router.add_post("/macro/save", routes.handle_macro_save)
    app.router.add_post("/macro/run", routes.handle_macro_run)
    app.router.add_get("/macro/list", routes.handle_macro_list)
    app.router.add_post("/shutdown", shutdown.handle_shutdown)
    return app


def _fail_startup(msg: str) -> int:
    """启动失败：日志文件与 stderr 各留一份（client 拉起时 stderr 被丢弃，只有日志
    文件能把原因带到调用方）。"""
    logs.log(f"服务启动失败：{msg}", "error")
    print(f"[错误] {msg}", file=sys.stderr)
    return 2


def main(argv: Optional[list] = None) -> int:
    """服务入口。配置有误 / 端口被占时退出码 2，把原因打到 stderr 与日志文件。

    启动顺序是一条不能换的链：配置 → 拿到端口 → 写实例记录 / 回收前任残留 → 监听 →
    拉浏览器。配置是用户的明确意图，写错了就直接报错，不替人退回默认值（解析规则与
    client 同源，见 config 模块）。
    """
    args = sys.argv[1:] if argv is None else list(argv)
    if wants_help(args):
        print(__doc__)          # 与 client / cleanup 同一约定：问用法就只给用法，什么都不启动
        return 0
    try:
        cfg = resolve_config(parse_server_args(args))
    except ConfigError as e:
        print(f"[错误] 配置有误：{e}", file=sys.stderr)
        return 2
    app_state.STATE.config.clear()
    app_state.STATE.config.update(cfg.as_dict())
    port = cfg.port

    log_path = logs.activate(port)

    # 端口是实例的身份：拿到它，这个进程才有资格以这个端口自居。拿不到就在产生任何
    # 副作用之前退出——在跑的实例、它的记录、它刚拉起的浏览器都碰不到
    sock, conflict = bind_listener(port)
    if sock is None:
        return _fail_startup(f"{conflict}：本实例不启动（已在运行的服务不受影响）")
    try:
        legacy = records.retire_legacy()
        if legacy:
            _log(f"已清理旧版遗留的单例记录文件: {legacy}")
        app_state.reap_predecessor(port)

        app = build_app()

        async def on_startup(app):
            # 走到这里端口已经在手里：现在写的记录只会属于本实例
            app_state.write_instance_record()
            _log(f"服务启动: pid={os.getpid()} port={port} version={_VERSION} "
                 f"revision={instance.REVISION} instance={instance.INSTANCE_ID} mode={cfg.mode} "
                 f"base_url={cfg.base_url} headless={cfg.headless} "
                 f"config={cfg.config_file or '默认值'} log={log_path}")
            if cfg.headless_auto:
                _log(f"{displayless_reason()}：自动使用无头模式（需要有头请配置 Xvfb 并设 DISPLAY）")
            if cfg.mode == ATTACH:
                # attach 惰性连接：服务就绪即返回，首个带会话的请求才连用户浏览器。
                # 不在启动时自动导航（attach 模式不在用户浏览器里凭空开标签页）
                _log("attach 模式：等待首个请求时连接用户浏览器")
            else:
                # HTTP 先开始应答，浏览器在后台拉起（任务挂在 app 上，不被垃圾回收）
                app["initial_launch"] = asyncio.create_task(app_state.STATE.initial_launch(cfg.base_url))

            _log(f"服务已启动 → http://127.0.0.1:{port}")
            _log(f"目标地址: {cfg.base_url} | 模式: "
                 f"{'attach（附着日常浏览器）' if cfg.mode == ATTACH else ('无头' if cfg.headless else '有头（可见）')}")

            async def _heartbeat():
                while True:
                    await asyncio.sleep(60)
                    # 页级空闲回收兜底（零流量场景；节流与错误处理复用唯一入口）
                    await executor.sweep_idle_tabs(None)
                    # 空闲回收：所有会话超时无活动 → 关浏览器释放内存（HTTP 服务保留）
                    try:
                        await app_state.STATE.idle_recycle()
                    except Exception as e:
                        _log(f"空闲回收异常: {e}")
                    if app_state.STATE.proxy and app_state.STATE.proxy.is_browser_open() \
                            and app_state.STATE.proxy._page:
                        try:
                            await app_state.STATE.proxy._page.evaluate("1+1")
                        except Exception:
                            _log("⚠️ 心跳检测失败，页面可能已失效")
            asyncio.create_task(_heartbeat())

        async def on_cleanup(app):
            # 信号关停（Ctrl+C / SIGTERM / taskkill）走这里；/shutdown 路径已自行收尾，
            # 幂等 guard 让这里的二次调用立即返回。后台的首次拉起若还在进行，
            # exit_cleanup 会等它结束（同一把登记锁）再关浏览器
            await shutdown.exit_cleanup()

        app.on_startup.append(on_startup)
        app.on_cleanup.append(on_cleanup)

        try:
            web.run_app(app, sock=sock, print=lambda *a: None)
        except OSError as e:
            return _fail_startup(f"无法监听 127.0.0.1:{port}（{e}）")
        return 0
    finally:
        sock.close()


if __name__ == '__main__':
    sys.exit(main())
