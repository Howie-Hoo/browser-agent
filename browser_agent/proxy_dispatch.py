#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""命令分发（BrowserProxy 的 mixin）— _dispatch：一切执行路径的唯一咽喉点。

/run 主循环、loop 子命令、if_error_then 降级链、ensure_auth 的 login_commands 都从这里
下发命令。在这里统一做四件事：标签页键按会话命名空间化（sid::name，多会话不撞键不误关）；
未知命令（附相近的命令名）与「需要页面而没有页面」的兜底；结果补 success 标志、命令内部的
异常包成结果字典（不抛，只在异常路径上做某件事等于对普通的命令失败不做），原因带上 Playwright
报错里最关键的一条线索（timeouts.playwright_error）；改变页面状态的操作后清元素缓存。
命令表按命令族分成几张小表，每个命令读哪些参数在表里原样列出。

由 BrowserProxy 通过继承组合使用，不独立实例化：命令方法与运行态来自 BrowserProxy 及其
余 mixin。
"""
from __future__ import annotations

import difflib

from . import user_data
from .timeouts import playwright_error
from .utils import command_needs_page, emit, no_page_result


def _unknown_command_result(action, known: list) -> dict:
    """未知命令的失败结果：「支持: […]」之后是完整名单；命令名是字符串时再列出几个相近的。"""
    result = {"success": False, "error": f"未知命令: '{action}'。支持: {known}"}
    close = difflib.get_close_matches(action, known, n=5, cutoff=0.45) \
        if isinstance(action, str) else []
    if close:
        result["ai_hint"] = f"相近命令：{close}"
    return result


# 改变页面状态的操作之后清元素缓存
_CACHE_INVALIDATING_ACTIONS = {
    "navigate", "click", "click_xy", "click_text", "click_nth", "click_by_id", "fill", "type",
    "select", "check", "uncheck", "fill_form", "scroll", "scroll_to_element",
    "reload", "switch_tab", "switch_frame", "switch_to_main_frame",
    "new_tab", "drag_and_drop", "drag_drop", "hover", "find_and_act", "load_profile",
}


class BrowserProxyDispatch:
    """命令分发。_TAB_KEY_ACTIONS 是「注册 / 查找标签页的命令及其键参数」的唯一事实来源。"""

    _TAB_KEY_ACTIONS = {"new_tab", "switch_tab", "close_tab",
                        "new_isolated_session", "new_shared_session",
                        "adopt_tab"}
    # 注意：load_profile 不在此列——其 name 是 profile 文件名而非标签页名，
    # 作用域化会破坏 profile 查找（profile::name 页键维持全局共享语义）

    async def _dispatch(self, cmd: dict) -> dict:
        action = cmd.get("action", "")
        p = self._command_params(cmd)
        handlers = self._handlers(p)

        if action not in handlers:
            return _unknown_command_result(action, sorted(handlers.keys()))
        if self._page is None and command_needs_page(cmd):
            return no_page_result()

        try:
            res = await handlers[action]()
            if isinstance(res, dict):
                # success 缺省回落 ok：拒绝/失败类结果（如 clear_storage 守卫拒绝）
                # 只带 ok=false，若默认 success=True 会把失败步骤误判为成功
                res["success"] = res.get("success", res.get("ok", True))
            if action in _CACHE_INVALIDATING_ACTIONS:
                self._cache_invalidate()
            return res
        except Exception as e:
            err_msg = playwright_error(e)
            emit({"type": action, "success": False, "error": err_msg})
            return {"success": False, "error": err_msg}

    def _command_params(self, cmd: dict) -> dict:
        """命令的参数：去掉流程控制字段；标签页键按会话命名空间化（sid::name）。

        在 dispatch 咽喉点统一进行，/run 主循环、loop 子命令、if_error_then 降级链、
        ensure_auth 的 login_commands——一切执行路径全部覆盖。
        """
        p = {k: v for k, v in cmd.items() if k not in ("action", "stop_on_error", "comment")}
        action = cmd.get("action", "")
        sid = self._router_sid()
        if sid and action in self._TAB_KEY_ACTIONS:
            if action == "new_tab" and not p.get("name"):
                p["name"] = f"tab_{len(self._pages)}"
            if "name" in p:
                p["name"] = self.tab_key(sid, p["name"])
        return p

    def _handlers(self, p: dict) -> dict:
        """全部分发器认识的命令：命令名 → 调用方法的无参函数。"""
        return {
            **self._navigation_handlers(p), **self._input_handlers(p), **self._reading_handlers(p),
            **self._automation_handlers(p), **self._tab_handlers(p), **self._knowledge_handlers(p),
        }

    def _navigation_handlers(self, p: dict) -> dict:
        """导航、页面信息与截图。"""
        return {
            "navigate":          lambda: self.navigate(p.get("url"), p.get("wait_until", "networkidle"),
                                                        p.get("timeout")),
            "screenshot":        lambda: self.screenshot(p.get("path"), p.get("full_page", True),
                                                         p.get("selector"), p.get("clip"), p.get("return_base64", False),
                                                         p.get("image_type"), p.get("quality", 80), p.get("scale")),
            "reload":            lambda: self.reload(p.get("wait_until", "networkidle")),
            "go_back":           lambda: self.go_back(p.get("wait_until", "load")),
            "get_title":         lambda: self.get_title(),
            "get_url":           lambda: self.get_url(),
            "clip_screenshot":   lambda: self.clip_screenshot(p["selector"], p.get("path")),
        }


    def _input_handlers(self, p: dict) -> dict:
        """点击 / 输入 / 表单 / 滚动 / 拖拽与基础等待。"""
        return {
            "click":             lambda: self.click(p["selector"], p.get("button", "left"),
                                                    p.get("click_count", 1), p.get("delay", 0), p.get("position"),
                                                    p.get("timeout")),
            "click_xy":          lambda: self.click_xy(p["x"], p["y"], p.get("button", "left"),
                                                       p.get("click_count", 1), p.get("delay", 0)),
            "click_text":        lambda: self.click_text(p["text"], p.get("exact", False), p.get("timeout")),
            "click_nth":         lambda: self.click_nth(p["selector"], p.get("index", 0), p.get("timeout")),
            "type":              lambda: self.type_text(p["selector"], p["text"], p.get("clear_first", True),
                                                        p.get("delay", 0), p.get("timeout")),
            "fill":              lambda: self.fill(p["selector"], p["value"], p.get("timeout")),
            "clear":             lambda: self.clear(p["selector"], p.get("timeout")),
            "press_key":         lambda: self.press_key(p["key"], p.get("selector")),
            "select":            lambda: self.select_option(p["selector"], p.get("value"), p.get("label"),
                                                            p.get("index"), p.get("timeout")),
            "check":             lambda: self.check(p["selector"], p.get("force", False), p.get("timeout")),
            "uncheck":           lambda: self.uncheck(p["selector"], p.get("timeout")),
            "upload_file":       lambda: self.upload_file(p["selector"], p.get("files") or p.get("file_path")),
            "hover":             lambda: self.hover(p["selector"], p.get("timeout")),
            "scroll":            lambda: self.scroll(p.get("selector"), p.get("x", 0), p.get("y", 500),
                                                     p.get("direction")),
            "scroll_to_element": lambda: self.scroll_to_element(p["selector"]),
            "drag_and_drop":     lambda: self.drag_and_drop(p["source"], p["target"]),
            "wait_for":          lambda: self.wait_for(p["selector"], p.get("state", "visible"), p.get("timeout")),
            "wait_for_text":     lambda: self.wait_for_text(p["text"], p.get("timeout")),
            "wait_ms":           lambda: self.wait_ms(p.get("ms", 1000)),
        }


    def _reading_handlers(self, p: dict) -> dict:
        """DOM 读取、求值、页面结构、iframe 与断言。"""
        return {
            "get_text":          lambda: self.get_text(p["selector"]),
            "get_all_text":      lambda: self.get_all_text(p["selector"]),
            "get_attr":          lambda: self.get_attr(p["selector"], p["attr"]),
            "get_count":         lambda: self.get_count(p["selector"]),
            "get_html":          lambda: self.get_html(p.get("selector"), p.get("outer", False)),
            "get_style":         lambda: self.get_style(p["selector"], p["prop"]),
            "get_bounding_box":  lambda: self.get_bounding_box(p["selector"]),
            "get_value":         lambda: self.get_value(p["selector"]),
            "is_visible":        lambda: self.is_visible(p["selector"]),
            "is_enabled":        lambda: self.is_enabled(p["selector"]),
            "is_checked":        lambda: self.is_checked(p["selector"]),
            "eval_js":           lambda: self.eval_js(p["script"], p.get("selector"), p.get("isolated", False)),
            "get_annotated_dom": lambda: self.get_annotated_dom(),
            "get_page_summary":  lambda: self.get_page_summary(),
            "snapshot_dom":      lambda: self._snapshot_dom(),
            "get_dom_diff":      lambda: self.get_dom_diff(p.get("snapshot")),
            "get_session_context": lambda: self.get_session_context(),
            "get_interactive_elements": lambda: self.get_interactive_elements(p.get("limit", 50), p.get("_use_cache", True)),
            "get_a11y_tree":     lambda: self.get_a11y_tree(p.get("root_selector"), p.get("interesting_only", True)),
            "list_frames":       lambda: self.list_frames(),
            "switch_frame":      lambda: self.switch_frame(p.get("selector"), p.get("name"), p.get("url_contains")),
            "switch_to_main_frame": lambda: self.switch_to_main_frame(),
            "get_page_health":   lambda: self.get_page_health(),
            "assert_text":       lambda: self.assert_text(p["selector"], p["expected"]),
            "assert_url":        lambda: self.assert_url(p["expected"]),
            "assert_visible":    lambda: self.assert_visible(p["selector"]),
            "assert_value":      lambda: self.assert_value(p["selector"], p["expected"]),
        }


    def _automation_handlers(self, p: dict) -> dict:
        """语义动作与智能等待。"""
        return {
            "fill_form":         lambda: self.fill_form(p["fields"], p.get("timeout")),
            "wait_for_stable":   lambda: self.wait_for_stable(p.get("timeout", 10000)),
            "click_by_id":       lambda: self.click_by_id(p.get("id"), p.get("timeout"), p.get("text")),
            "extract":           lambda: self.extract(p["schema"], p.get("wait_timeout", 3000)),
            "scroll_until_found": lambda: self.scroll_until_found(p["selector"], p.get("max_scrolls", 10), p.get("scroll_step", 800), p.get("timeout_per_scroll", 1000)),
            "find_and_act":      lambda: self.find_and_act(p.get("description"), p.get("act", "click"), p.get("value"),
                                             p.get("timeout")),
            "detect_captcha":    lambda: self.detect_captcha(),
            "form_analyze":      lambda: self.form_analyze(p.get("form_selector", "form")),
            "watch_for_change":  lambda: self.watch_for_change(p["conditions"], p.get("timeout", 10000), p.get("poll_interval", 500)),
            "hover_submenu":     lambda: self.hover_submenu(p["hover_selector"], p.get("click_selector"), p.get("wait_after_hover", 600)),
            "smart_wait":        lambda: self.smart_wait(p["condition"], p.get("value"), p.get("timeout", 10000)),
            "drag_drop":         lambda: self.drag_drop(p["source_selector"], p.get("target_selector"), p.get("target_x"), p.get("target_y"), p.get("steps", 15)),
        }


    def _tab_handlers(self, p: dict) -> dict:
        """标签页与收养、网络拦截与存储、下载。"""
        return {
            "new_tab":           lambda: self.new_tab(p.get("name", "tab_" + str(len(self._pages)))),
            "new_isolated_session": lambda: self.new_isolated_session(p["name"], p.get("profile")),
            "new_shared_session": lambda: self.new_shared_session(p["name"]),
            "switch_tab":        lambda: self.switch_tab(p["name"]),
            "close_tab":         lambda: self.close_tab(p["name"]),
            "list_user_tabs":    lambda: self.list_user_tabs(),
            "adopt_tab":         lambda: self.adopt_tab(p.get("index"), p.get("name", ""), p.get("activate", True),
                                                      p.get("url", ""), p.get("title", ""), p.get("active", False)),
            "mock_route":        lambda: self.mock_route(p["url_pattern"], p.get("response_data", {})),
            "clear_routes":      lambda: self.clear_routes(),
            "analyze_network":   lambda: self.analyze_network(),
            "wait_for_download": lambda: self.wait_for_download(p["filename"]),
            "save_cookies":      lambda: self.save_cookies(p.get("path", user_data.cookies_file())),
            "load_cookies":      lambda: self.load_cookies(p.get("path", user_data.cookies_file())),
            "save_storage":      lambda: self.save_storage(p.get("path", user_data.state_file())),
            "clear_storage":     lambda: self.clear_storage(),
        }


    def _knowledge_handlers(self, p: dict) -> dict:
        """站点经验、本地检索与登录态。"""
        return {
            "list_sites":        lambda: self.list_sites(),
            "read_site":         lambda: self.read_site(p.get("domain") or p.get("url")),
            "write_site":        lambda: self.write_site(p["domain"], p.get("aliases"), p.get("platform"), p.get("patterns"), p.get("pitfalls")),
            "delete_site":       lambda: self.delete_site(p["domain"]),
            "search_local":      lambda: self.search_local(p.get("keywords", p.get("keyword")),
                                                           p.get("only"), p.get("browser"),
                                                           p.get("limit", 20), p.get("since"),
                                                           p.get("sort", "recent")),
            "save_profile":      lambda: self.save_profile(p["name"], p.get("include_auth", True)),
            "load_profile":      lambda: self.load_profile(p["name"], p.get("into", "new"), p.get("navigate", True)),
            "has_profile":       lambda: self.has_profile(p["name"]),
            "list_profiles":     lambda: self.list_profiles(),
            "delete_profile":    lambda: self.delete_profile(p["name"]),
            "check_auth":        lambda: self.check_auth(p.get("name")),
            "ensure_auth":       lambda: self.ensure_auth(p.get("name"), p.get("login_commands")),
        }
