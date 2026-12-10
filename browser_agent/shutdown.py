#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""关停流程 — 实例门 → 排水 → 收尾（关浏览器、回收登记的残留、删实例记录）→ 退出。

两条入口共用同一段收尾（exit_cleanup，幂等，只做一次）：
- POST /shutdown：受理即进维护态（拒绝新请求），排空在途命令批后收尾，再以 SIGTERM
  走 aiohttp 的官方优雅退出通道；
- 信号（Ctrl+C / SIGTERM / taskkill）：aiohttp 的 on_cleanup 直接进收尾。

收尾的顺序不能反：先关浏览器并确认记录在案的进程树已收干净，最后才删实例记录——
记录一删，残留就无人认领。
"""
from __future__ import annotations

import asyncio
import os
import signal
import time

from aiohttp import web

from . import app_state
from . import instance
from . import records
from .logs import service as _log   # 服务日志：stdout + 全生命周期日志文件（单点实现在 logs）
from .routes import json_response, read_body
from .utils import SERVER_DRAIN_SEC


async def handle_shutdown(request: web.Request) -> web.Response:
    """维护端点 — 必须携带当前实例的 instance_id（先 GET /status 取得）。

    实例身份门：防止两类事故——
    - 任意网页/误操作触发关停（来源校验已拦 Origin，这里是第二道门）；
    - 维护竞态：调用方按旧 /status 关停时服务已被替换，错杀新实例上
      其他会话正在跑的批（409 + 当前 instance_id 让调用方重新确认）。
    校验顺序：**先验身份再看维护态**——排水中的同 id 重试拿到 ok:true
    （关停确实在进行），过期 id 任何时候都是 409，绝不含糊。
    关停语义不变：接受即进维护态，排水（≤10s）后关浏览器退出。
    """
    body = await read_body(request)
    supplied = str(body.get("instance_id") or "")
    if supplied != instance.INSTANCE_ID:
        _log(f"关停请求被拒：instance_id 不匹配（服务实例 { instance.INSTANCE_ID }）")
        return json_response({"ok": False,
                              "error": "instance_id 不匹配或缺失（先 GET /status 取得当前实例的 instance_id）",
                              "instance_id": instance.INSTANCE_ID}, 409)
    if app_state.STATE.maintenance:
        # 已在关停流程中（前一个请求已受理）：不重复触发，如实回报
        return json_response({"ok": True, "message": "正在关停（排水中）...",
                             "instance_id": instance.INSTANCE_ID, "maintenance": True})
    _log(f"关停请求受理（instance { instance.INSTANCE_ID }，排水开始）")
    # 维护态先行：排水期间拒绝新命令批/新会话（/status 仍可用，供观察退出）
    app_state.STATE.maintenance = True
    resp = json_response({"ok": True, "message": "正在关闭...", "instance_id": instance.INSTANCE_ID})
    asyncio.get_event_loop().call_later(0.3, lambda: asyncio.ensure_future(do_shutdown()))
    return resp


async def do_shutdown():
    """优雅关停：排水（等在途命令批收尾）→ 收尾（关浏览器、回收残留、删记录）→ SIGTERM 退出。

    不能在 handler task 里调 app.shutdown()/app.cleanup()（自等死锁，进程不退——
    旧版即此 bug，一直靠进程名查杀兜底）；也不能直接 loop.stop()——新版 aiohttp 的
    run_app 用 run_until_complete 包着 main_task，强停会抛 RuntimeError。SIGTERM 是
    run_app 注册的官方优雅退出通道。
    SIGTERM 在 finally 里：收尾途中抛出任何异常也必须走到它——否则进程僵死且
    maintenance 永久为真、所有请求被拒，而且收尾的幂等闩已经落下，信号路径再进来
    也不会重做。
    """
    try:
        # 排水：在途命令批最多等 SERVER_DRAIN_SEC；超时则如实记录并继续（关停是显式意图）
        deadline = time.time() + SERVER_DRAIN_SEC
        while app_state.STATE.inflight > 0 and time.time() < deadline:
            await asyncio.sleep(0.2)
        if app_state.STATE.inflight > 0:
            _log(f"关停排水超时：仍有 {app_state.STATE.inflight} 个命令批在执行，继续关停")
    except Exception as e:
        _log(f"关停排水异常（继续关停）: {e}")
    try:
        await exit_cleanup()
    finally:
        # Windows 无 add_signal_handler；os.kill(pid, SIGTERM) 在 Windows 即
        # TerminateProcess——浏览器落盘/关闭已在上方尽力完成，此处终止进程本体
        os.kill(os.getpid(), signal.SIGTERM)


_EXIT_DONE = False


async def exit_cleanup() -> None:
    """服务退出路径的收尾（/shutdown 与信号关停两条路共用；幂等，只做一次）。

    顺序不能反：先关浏览器、确认登记在案的进程树已收干净，最后才删实例记录——
    记录一删，残留就无人认领。driver 挂死时浏览器关不掉（BrowserProxy.stop 限时
    放弃），必须在这里按登记把它回收掉。确认不了（回收出错、进程表拿不到）或还有
    残留时，记录留着：它还指得出该收谁，交给清理工具或下一个同端口实例收尾。
    """
    global _EXIT_DONE
    if _EXIT_DONE:
        return
    _EXIT_DONE = True
    _log("服务退出清理开始")
    try:
        # False = 没能关干净，shutdown_browser 已按登记回收过残留
        already_reaped = await app_state.STATE.shutdown_browser() is False
    except Exception as e:
        _log(f"关停时浏览器落盘/关闭异常（继续退出）: {e}")
        already_reaped = False
    if not already_reaped:
        # 关闭之后核对一遍：stop 正常返回不等于整棵树都已退出（浏览器可能晚一拍），
        # 关闭途中出错更说不准——记录马上要删，这是按登记回收的最后机会
        try:
            await asyncio.to_thread(app_state.reap_recorded_tree, "服务退出")
        except Exception as e:
            _log(f"服务退出时回收浏览器树残留失败（实例记录保留，交给清理工具收尾）（继续退出）: {e}")
            return
    try:
        left = await asyncio.to_thread(records.leftovers)
    except Exception as e:
        left = None
        _log(f"服务退出时核对浏览器树残留出错: {e}")
    if left is None or left:
        _log(f"登记在案的浏览器树{'仍有残留' if left else '无法确认已全部回收'}："
             "实例记录保留，交给清理工具收尾（browser-agent-cleanup --port "
             f"{app_state.STATE.config['port']}）")
        return
    try:
        records.remove(app_state.STATE.config["port"], instance.INSTANCE_ID)
    except Exception as e:
        _log(f"服务退出时删除实例记录失败（继续退出）: {e}")
    # Windows 上进程随后被直接终止，on_cleanup 不会运行：收尾日志在这里落定，
    # 三平台的生命周期日志链保持一致（排障时「关停后日志断在半截」会误导判断）
    _log("服务退出清理完成")
