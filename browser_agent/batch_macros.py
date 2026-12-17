#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""批级宏指令 — loop 与 multi_page_batch：在分发器之外执行的一组命令。

两个宏指令直接读当前页、直接调 _dispatch：分发器的「无可用页面」兜底与成败判定都盖不到
它们，要在这里各做一份（没有页面时回同一句「无可用页面」；子命令或单个 URL 失败时
这一步算失败）。由 executor 在主循环里按命令名取用（MACRO_RUNNERS）。
"""
from __future__ import annotations

import asyncio
import json
from typing import Optional

from .logs import service as _log   # 服务日志：stdout + 全生命周期日志文件（单点实现在 logs）
from .timeouts import of_proxy, sub_step_timeout_s
from .utils import no_page_result


# ── 批级宏指令 ─────────────────────────────────────────────────────
# 两个宏指令在分发器之外直接读当前页、直接调 _dispatch：分发器的「无可用页面」兜底
# 与成败判定都盖不到它们，要在这里各做一份。

def result_ok(result) -> bool:
    """命令结果的成败（分发器的结果两种写法都认：success / ok）。"""
    if not isinstance(result, dict):
        return True
    return bool(result.get("success", result.get("ok", True)))


def first_line(error: BaseException) -> str:
    return str(error).split(chr(10))[0]


# 子命令的时限（秒）：不低于给的下限，命令自己的超时更长时跟着放长——与主循环同一条规则
# （timeouts.sub_step_timeout_s），命令到点自己报的失败才轮得到
_SUB_STEP_FLOOR_S = 30.0
_EXTRACT_FLOOR_S = 15.0                  # multi_page_batch 的 extract：内部等待缺省 3 秒


def _sub_step_timeout(proxy, cmd: dict, action: str, floor_s: float) -> float:
    return sub_step_timeout_s(cmd, action, floor_s, of_proxy(proxy))


def _sub_step_failure(error: BaseException, limit_s: Optional[float]) -> str:
    """子命令没成的原因：到时限被截断的报一句带时长的超时，别的取首行。"""
    if isinstance(error, asyncio.TimeoutError):
        return f"操作超时 (>{int(limit_s * 1000)}ms)"
    return first_line(error)


async def _dispatch_or_raise(proxy, cmd: dict, timeout: float) -> dict:
    """分发一条命令；命令自己报失败（分发器把它包成结果返回，不抛）时抛出，让调用方
    按失败处理。"""
    result = await asyncio.wait_for(proxy._dispatch(cmd), timeout=timeout)
    if not result_ok(result):
        raise RuntimeError(result.get("error") or f"{cmd.get('action')} 失败")
    return result


def _macro_without_page() -> tuple:
    """宏指令执行时会话没有可操作的页面：报的与分发器兜底是同一句话。"""
    failed = no_page_result()
    return False, {}, {"error": failed["error"], "ai_hint": failed["ai_hint"]}


def _render_loop_command(template: dict, index: int, count: int) -> dict:
    """把 loop 的命令模板里的 {{index}} / {{index_1based}} / {{count}} 换成本次迭代的值。"""
    return json.loads(json.dumps(template, ensure_ascii=False)
                      .replace("{{index}}", str(index))
                      .replace("{{index_1based}}", str(index + 1))
                      .replace("{{count}}", str(count)))


async def _run_loop_macro(proxy, cmd: dict) -> tuple:
    """loop 宏指令：对 selector 匹配到的每个元素循环执行一组命令。

    返回 (ok, data, failure)：data 进步骤记录；failure 只在宏指令本身失败（没有页面、
    读不到元素）时非空，带 error 与 ai_hint。子命令失败记在 data.results 里，不算宏失败。
    """
    selector, loop_cmds = cmd.get("selector", ""), cmd.get("commands", [])
    limit = min(cmd.get("limit", 20), 100)
    if proxy._page is None:
        return _macro_without_page()
    try:
        count = await proxy._page.locator(selector).count()
        actual = min(count, limit)
        _log(f"  🔁 loop: 对 {actual}/{count} 个 '{selector}' 执行 {len(loop_cmds)} 条指令")
        loop_results, loop_errors = [], 0
        for idx in range(actual):
            iter_steps = []
            for template in loop_cmds:
                iter_cmd = _render_loop_command(template, idx, actual)
                limit_s = None
                try:
                    limit_s = _sub_step_timeout(proxy, iter_cmd, iter_cmd.get("action", ""), _SUB_STEP_FLOOR_S)
                    iter_res = await asyncio.wait_for(proxy._dispatch(iter_cmd), timeout=limit_s)
                    iter_ok = result_ok(iter_res)
                    iter_steps.append({"action": iter_cmd.get("action"), "ok": iter_ok, "data": iter_res})
                    loop_errors += 0 if iter_ok else 1
                except Exception as e:
                    iter_steps.append({"action": iter_cmd.get("action"), "ok": False,
                                       "error": _sub_step_failure(e, limit_s)})
                    loop_errors += 1
            loop_results.append({"index": idx, "steps": iter_steps})
        loop_ok = loop_errors == 0
        data = {
            "ok": loop_ok, "total_selectors": count, "iterations": actual,
            "error_count": loop_errors, "results": loop_results,
            "ai_hint": (
                None if loop_ok else
                f"loop 执行了 {actual} 次迭代，其中 {loop_errors} 次出现错误。"
                f"请查看 results 数组中 ok=false 的迭代详情，考虑增加容错或减少迭代次数。"
            )
        }
        return loop_ok, data, None
    except Exception as e:
        err = first_line(e)
        _log(f"  ✗ loop 错误: {err}")
        return False, {}, {"error": err,
                           "ai_hint": f"loop 失败: {err}。请先确认 selector '{selector}' 是否能匹配到元素。"}


async def _run_multi_page_batch(proxy, cmd: dict) -> tuple:
    """multi_page_batch 宏指令：依次导航到一批 URL 并按 schema 提取。返回值同 _run_loop_macro；
    某个 URL 导航 / 提取失败记在 data.results 里（ok=false），不算宏指令本身失败。"""
    urls, extract_schema = cmd.get("urls", []), cmd.get("schema", {})
    limit, inter_delay = min(len(urls), cmd.get("limit", 10)), cmd.get("delay_ms", 800)
    if proxy._page is None:
        return _macro_without_page()
    _log(f"  🌐 multi_page_batch: 共 {len(urls)} 个 URL，处理前 {limit} 个")
    batch_results, success_count = [], 0
    for index, url in enumerate(urls[:limit]):
        limit_s = None
        try:
            nav = {"action": "navigate", "url": url, "wait_until": "load"}
            limit_s = _sub_step_timeout(proxy, nav, "navigate", _SUB_STEP_FLOOR_S)
            await _dispatch_or_raise(proxy, nav, limit_s)
            await asyncio.sleep(inter_delay / 1000.0)
            extracted = {}
            if extract_schema:
                pull = {"action": "extract", "schema": extract_schema}
                limit_s = _sub_step_timeout(proxy, pull, "extract", _EXTRACT_FLOOR_S)
                extracted = (await _dispatch_or_raise(proxy, pull, limit_s)).get("data", {})
            batch_results.append({"url": url, "ok": True, "index": index, "data": extracted})
            success_count += 1
        except Exception as e:
            err = _sub_step_failure(e, limit_s)
            batch_results.append({"url": url, "ok": False, "index": index, "error": err})
            _log(f"    ✗ URL [{index+1}] {url[:50]} 失败: {err}")
    batch_ok = success_count == limit
    data = {
        "urls_total": len(urls), "processed": limit,
        "success": success_count, "failed": limit - success_count,
        "results": batch_results,
        "ai_hint": (
            None if batch_ok else
            f"批量处理 {limit} 个 URL，{limit - success_count} 个失败。"
            f"请查看 results 中 ok=false 的项目详情。"
            f"建议：单独对失败的 URL 执行 navigate+extract 重试"
        )
    }
    return batch_ok, data, None


MACRO_RUNNERS = {"loop": _run_loop_macro, "multi_page_batch": _run_multi_page_batch}
