#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""browser-agent-client 的命令行界面（Python API 在 client.py）。

  browser-agent-client status
  browser-agent-client start [--url=http://...] [--headless] [--port=7788] [--slow-mo=N]
  browser-agent-client run '<命令数组的JSON>'   执行命令批：入参直接是 [{"action": "get_url"}, …]
                                或单条 {"action": …}；也可以给存着命令数组的 JSON 文件路径
                                （不要包一层 {"commands": …}——那是 HTTP 请求体的形状。
                                入参不对直接报错退出 1，不启动服务）。标准输出 = POST /run 的应答
                                （一份 JSON）；过程信息走标准错误。check 同理，回 /check 的应答
  browser-agent-client check <类型>
  browser-agent-client reset
  browser-agent-client stop-session        关闭本客户端会话（多任务共享服务时用它代替 shutdown）
  browser-agent-client sites               列出已积累的站点经验
  browser-agent-client sites <域名或URL>   读取该站点经验
  browser-agent-client find-url [关键词…] [--only bookmarks|history] [--browser <名>]
                                [--limit N] [--since 1d|7h|YYYY-MM-DD] [--sort recent|visits]
                                          本地检索浏览器书签/历史（内部系统、之前看过的页面）
  browser-agent-client attach --discover   列出可附着的本机浏览器（含远程调试开关状态）
  browser-agent-client attach --probe <文件夹>  探测清单外浏览器（应用数据根目录下的文件夹名）
  browser-agent-client attach <数据目录或CDP端点>   保存附着偏好并以 attach 模式启动服务
  browser-agent-client attach --forget     清除附着偏好
  browser-agent-client shutdown
  browser-agent-client -h | --help      只打印本说明并退出 0（任意子命令、任意位置都算问用法）

取值型参数两种写法都认：`--port 8000` 与 `--port=8000`。参数写错了（不认识的参数、
整数位给了非整数）直接退出码 1 并指出是哪一个——悄悄忽略一个拼错的参数，比报错糟得多。
唯一的例外是问用法：命令行里带 -h / --help（任意位置，先于一切校验），或什么参数都没给
时，只打印本说明并退出 0——不解析参数、不构造客户端、不连接服务。

退出码（agent 可据此分支，不必解析输出文本）：
  0  成功
  1  硬失败（服务未起 / 命令批失败 / 参数用法有误）
  2  需要用户动作——服务已在但浏览器未连上（attach 等待授权弹窗、目标浏览器
     未开/未开调试开关），或配置有误；处理完用户侧重试即可
"""
from __future__ import annotations

import contextlib
import json
import sys
from typing import Optional

from .client import (BrowserAgentClient, CommandInputError, _err, _log, attach_pending,
                    report_for_output)
from . import browser_attach
from .config import ConfigError, flag_int, flag_value, resolve_config, wants_help

SUBCOMMANDS = ("status", "start", "run", "check", "reset", "stop-session", "sites",
               "find-url", "attach", "shutdown")

# 取值型参数 → (选项键, 转换)。--port / --slow-mo 转 int；其余保持字符串
# （limit 交给 local_search 统一校验，坏值能干净报错）
_VALUE_FLAGS = {
    "--port": ("port", "int"), "--url": ("url", "str"), "--slow-mo": ("slow_mo", "int"),
    "--only": ("only", "str"), "--browser": ("browser", "str"), "--limit": ("limit", "str"),
    "--since": ("since", "str"), "--sort": ("sort", "str"), "--probe": ("probe", "str"),
}
# 开关（无值）
_SWITCHES = {"--headless": "headless", "--discover": "discover", "--forget": "forget"}
# 这几个子命令的位置参数是自由文本（关键词 / 域名 / 目录或端点），本身就可能是
# http 地址——不能当成 --url 吞掉（吞掉的话 `sites <URL>` 会变成「列出全部」）
_FREE_TEXT_SUBS = ("find-url", "sites", "attach")

USAGE = """用法: browser-agent-client <子命令> [参数]

子命令:
  status                                  查看服务状态（/status 原样输出）
  start [--url=地址] [--headless] [--port=N] [--slow-mo=N]    启动服务并等浏览器就绪
  run '<命令数组的JSON或JSON文件路径>'   执行命令批：[{"action": "get_url"}, …] 或单条 {"action": …}
                                标准输出是 POST /run 的应答（JSON），过程信息在标准错误上
  check [full|panels|dom|perf|a11y|interact|all]             运行预设检验
  reset                                   重置会话页面
  stop-session                            关闭本客户端会话
  sites [域名或URL]                       列出 / 读取站点经验
  find-url [关键词…] [--only …] [--since …] [--sort …]       本地检索书签 / 历史
  attach --discover | --probe <文件夹> | --forget | <目录或端点>   附着日常浏览器
  shutdown                                优雅关闭服务

可用: """ + " | ".join(SUBCOMMANDS)


class UsageError(Exception):
    """命令行用法有误（不认识的参数 / 子命令、整数位不是整数、缺取值）。"""


def parse_args(args: list) -> tuple:
    """命令行 → (子命令, 位置参数, 选项)。严格：不认识的参数一律报错，不悄悄忽略。

    `--flag=值` 与 `--flag 值` 两种写法都认；start 等子命令的裸 http(s) 地址视为 --url。
    url / port / slow_mo 缺省 None：不传就不指定——端口按配置解析，地址与延迟由
    服务端配置决定。`--headless` 只管无头，不碰延迟（让它顺手把 slow_mo 置 0 的话，
    结果会跟参数顺序有关：`--slow-mo 300 --headless` 是 0，反过来是 300）。
    """
    sub = args[0] if args else "status"
    pos, opts = [], {"port": None, "url": None, "headless": False, "slow_mo": None}
    i = 1
    while i < len(args):
        arg = args[i]
        if arg in _SWITCHES:
            opts[_SWITCHES[arg]] = True
        elif arg.startswith("--"):
            name = arg.partition("=")[0]
            if name not in _VALUE_FLAGS:
                raise UsageError(f"不认识的参数 {name}（可用：{' / '.join(sorted(_VALUE_FLAGS) + sorted(_SWITCHES))}）")
            value, i = flag_value(arg, args, i)
            if value is None:
                raise UsageError(f"参数 {name} 缺少取值")
            key, kind = _VALUE_FLAGS[name]
            if kind == "int":
                try:
                    value = flag_int(value, name)
                except ValueError as e:
                    raise UsageError(str(e)) from None
            opts[key] = value
        elif arg.startswith("-") and arg != "-":
            raise UsageError(f"不认识的参数 {arg}")
        elif sub not in _FREE_TEXT_SUBS and arg.startswith(("http://", "https://")):
            opts["url"] = arg
        else:
            pos.append(arg)
        i += 1
    return sub, pos, opts


def print_find_url(result: dict, sort: str = "recent") -> None:
    """格式化输出本地检索结果（书签/历史分节，| 分隔字段）。"""
    if not result.get("ok"):
        _err(result.get("error", "检索失败"))
        if result.get("remedy"):
            _log(f"处理步骤: {result['remedy']}")
        return
    bookmarks = result.get("bookmarks", [])
    history = result.get("history", [])
    if bookmarks:
        print(f"[书签] {len(bookmarks)} 条")
        for b in bookmarks:
            segs = [b.get("name") or "(无标题)", b.get("url", "")]
            if b.get("folder"):
                segs.append(b["folder"])
            print("  " + " | ".join(segs))
    if bookmarks and history:
        print()
    if history:
        print(f"[历史] {len(history)} 条（{'按访问次数' if sort == 'visits' else '按最近访问'}）")
        for h in history:
            segs = [h.get("title") or "(无标题)", h.get("url", ""),
                    h.get("visited_at_iso", "")]
            if h.get("visit_count", 0) > 1:
                segs.append(f"visits={h['visit_count']}")
            print("  " + " | ".join(segs))
    if not bookmarks and not history:
        print("（无匹配结果）")


def needs_user_action(client: BrowserAgentClient) -> bool:
    """服务已在但浏览器未连上（attach 等授权/目标浏览器不可用）→ 退出码 2。"""
    return attach_pending(client.get_status())


def _run_attach(pos: list, opts: dict, client: BrowserAgentClient) -> int:
    # --discover / --probe / --forget 是开关与取值参数，空格 / 等值两种写法已由 parse_args 归一
    if opts.get("discover"):
        print(json.dumps(client.attach_discover(), ensure_ascii=False, indent=2))
        return 0
    if "probe" in opts:
        folder = opts["probe"] or (pos[0] if pos else "")
        if not folder:
            _err("用法: browser-agent-client attach --probe <应用数据根目录下的文件夹>")
            return 1
        res = client.attach_probe(folder)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    if opts.get("forget"):
        browser_attach.save_preference(attach_dir="", cdp_endpoint="")
        _log("附着偏好已清除（下次 start 按配置文件 / 环境变量指定的模式启动，"
             "都没写就是 managed 模式）")
        return 0
    if client.attach(pos[0] if pos else ""):
        return 0
    return 2 if needs_user_action(client) else 1


def _emit_report(call) -> int:
    """调客户端拿回一份报告，把它的 JSON 打到 stdout——与 HTTP 应答是同一份（失败步骤的截图换成
    落盘后的路径）。起服务、摘要、报告路径、哪一步失败这些过程信息走 stderr：stdout 上只有这一份
    JSON，调用方照原样解析。入参不对时只有 stderr 上的一句原因。返回退出码。"""
    try:
        with contextlib.redirect_stdout(sys.stderr):
            result = call()
            report_for_output(result, log=_log)
    except CommandInputError as e:      # 入参不对：一句原因，不是一页 traceback
        _err(str(e))
        return 1
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0 if isinstance(result, dict) and result.get("ok") else 1


def _run_commands(pos: list, client: BrowserAgentClient) -> int:
    if not pos:
        _err("用法: browser-agent-client run '<命令数组的JSON或JSON文件路径>'\n"
             "例如: browser-agent-client run '[{\"action\": \"get_url\"}]'")
        return 1
    return _emit_report(lambda: client.run(pos[0]))


def _run_sites(pos: list, client: BrowserAgentClient) -> int:
    if pos:
        result = client.read_site(pos[0])
        if result.get("matched"):
            print(f"# {result['domain']}（更新于 {result.get('updated','-')}，匹配方式 {result.get('match_type')}）")
            print(result.get("content", "（无内容）"))
        else:
            print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        result = client.sites()
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


def _dispatch(sub: str, pos: list, opts: dict, client: BrowserAgentClient) -> int:
    if sub == "status":
        s = client.get_status()
        if s:
            print(json.dumps(s, ensure_ascii=False, indent=2))
            return 0
        print(f"服务未运行（端口 {client.port}）")   # 端口按配置解析后是什么就报什么
        return 1

    if sub == "start":
        if client.start_service():
            return 0
        return 2 if needs_user_action(client) else 1

    if sub == "run":
        return _run_commands(pos, client)

    if sub == "check":
        return _emit_report(lambda: client.check(pos[0] if pos else "full"))

    if sub == "shutdown":
        return 0 if client.shutdown() else 1

    if sub == "reset":
        return 0 if client.reset_session().get("ok") else 1

    if sub == "stop-session":
        return 0 if client.stop_session().get("ok") else 1

    if sub == "sites":
        return _run_sites(pos, client)

    if sub == "find-url":
        result = client.find_url(
            pos, only=opts.get("only"), browser=opts.get("browser"),
            limit=opts.get("limit", 20), since=opts.get("since"),
            sort=opts.get("sort", "recent"))
        print_find_url(result, sort=opts.get("sort", "recent"))
        return 0 if result.get("ok") else 1

    return _run_attach(pos, opts, client)   # sub == "attach"（其余分支已在上面返回）


def main(argv: Optional[list] = None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    if not args or wants_help(args):
        print(__doc__)          # 与 server / cleanup 同一约定：问用法就只给用法
        return 0

    try:
        sub, pos, opts = parse_args(args)
        if sub not in SUBCOMMANDS:
            raise UsageError(f"未知子命令: {sub}\n{USAGE}")
    except UsageError as e:
        _err(str(e))
        return 1

    # 要与服务打交道的子命令：配置有问题在这里就报错（退出码 2 + 指明哪一项），
    # 不带着错误配置去启动任何东西。纯本地操作（find-url、attach 的发现 / 探测 / 清除
    # 偏好）不依赖服务配置，不受影响
    local_only = sub == "find-url" or (
        sub == "attach" and (opts.get("discover") or opts.get("forget") or "probe" in opts))
    if not local_only:
        try:
            resolve_config({"port": opts["port"], "base_url": opts["url"], "slow_mo": opts["slow_mo"]})
        except ConfigError as e:
            _err(f"配置有误：{e}")
            return 2

    with BrowserAgentClient(
        port=opts["port"], base_url=opts["url"],
        headless=opts["headless"], slow_mo=opts["slow_mo"],
    ) as client:
        return _dispatch(sub, pos, opts, client)


if __name__ == "__main__":
    sys.exit(main())
