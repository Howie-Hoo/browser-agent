"""ensure_auth 与 /auth/ensure — 开工前否决、带 profile 时不为会话开页。

运行：pytest tests/test_auth_ensure.py -q
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from browser_agent import routes  # noqa: E402  HTTP 处理函数
from browser_harness import (  # noqa: E402
    actions as _actions,
    attached_with_user_tabs as _attached_with_user_tabs,
    post as _post,
    run_batch as _run,
    tab_urls as _tab_urls,
    wired as _wired,
)
from fake_browser import open_tabs  # noqa: E402


def test_auth_ensure_opens_the_page_for_the_login_flow(monkeypatch):
    state, proxy = _wired(monkeypatch)
    out = _post(routes.handle_auth_ensure, {"session_id": "s"})
    assert out["ok"], out
    assert _tab_urls(proxy) == ["about:blank"]             # 开了页；去哪儿由登录命令自己说


# ── ensure_auth：只复用或续登已有的 profile ────────────────────

def test_auth_ensure_for_a_missing_profile_is_refused_without_opening_a_page(monkeypatch):
    """profile 不存在时 ensure_auth 什么都做不成（没有 profile 就没有 auth.check，登录之后
    判不了登录态）：请求直接拒——不登记会话、不开页，也不拿登录命令去动任何页。"""
    state, proxy = _wired(monkeypatch)
    out = _post(routes.handle_auth_ensure, {
        "profile": "never-saved", "session_id": "s",
        "login_commands": [{"action": "navigate", "url": "http://login.example/"}]})
    assert out["ok"] is False and out["result"] == "unknown_profile"
    assert "save_profile" in out["ai_hint"] and state.sessions == {} and open_tabs(proxy) == []


def test_auth_ensure_for_a_profile_without_a_check_rule_is_refused(monkeypatch):
    """profile 在、但没有 auth.check（只存了一份登录态）：判不了登录态，续登之后也落不了
    盘——同样开工前就拒，不执行登录命令。"""
    state, proxy = _wired(monkeypatch)
    out = _run([{"action": "navigate", "url": "http://target.example/"},
                {"action": "save_profile", "name": "ruleless"}])
    assert out["ok"], out
    out = _post(routes.handle_auth_ensure, {
        "profile": "ruleless", "session_id": "fresh",
        "login_commands": [{"action": "navigate", "url": "http://login.example/"}]})
    assert out["ok"] is False and out["result"] == "no_auth_check"
    assert "fresh" not in state.sessions and _tab_urls(proxy) == ["http://target.example/"]


def test_the_ensure_auth_command_for_a_missing_profile_runs_no_login_command(monkeypatch):
    state, proxy = _wired(monkeypatch)
    _run([{"action": "navigate", "url": "http://target.example/"}])
    report = _run([{"action": "ensure_auth", "name": "never-saved",
                    "login_commands": [{"action": "navigate", "url": "http://login.example/"}]}])
    assert _actions(report) == ["ensure_auth"] and report["ok"] is False
    assert "不存在" in report["steps"][0]["error"] and _tab_urls(proxy) == ["http://target.example/"]


# ── ensure_auth 命令：带 name 时不开页 ─────────────────────────

def test_a_doomed_ensure_auth_command_opens_no_page(monkeypatch):
    """attach 的 default 会话（用户的 context）里一条注定被否决的 ensure_auth：不开页——
    开了就是留在用户浏览器里的一张空白页。"""
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")
    report = _run([{"action": "ensure_auth", "name": "ghost"}], sid="default")
    assert _actions(report) == ["ensure_auth"] and report["ok"] is False
    assert "不存在" in report["steps"][0]["error"] and open_tabs(proxy) == [inbox]


def test_ensure_auth_for_an_existing_profile_needs_no_page_of_the_session(monkeypatch):
    """带 name 的 ensure_auth 在 profile 自己的隔离 context 里判定，用不到会话的页：
    刚登记、还没有页的会话照常走通，也不为它开页。"""
    from browser_agent.proxy_auth import profile_path
    state, proxy = _wired(monkeypatch)
    os.makedirs(os.path.dirname(profile_path("shop")), exist_ok=True)
    with open(profile_path("shop"), "w", encoding="utf-8") as f:
        json.dump({"name": "shop",
                   "auth": {"origin": "https://shop.example",
                            "check": {"type": "url_pattern", "pattern": "shop\\.example"}},
                   "storage_state": {"cookies": [], "origins": []}}, f)
    report = _run([{"action": "ensure_auth", "name": "shop"}])
    assert report["ok"] and report["steps"][0]["data"]["result"] == "reused", report
    assert "s" not in proxy._pages and state.sessions["s"].active_tab == "profile::shop"


def test_auth_ensure_with_a_profile_opens_no_page_of_the_session(monkeypatch):
    """带 profile 的 /auth/ensure：判定与登录命令都在 profile 自己的隔离 context 里，
    不为这个请求开页（attach 的 default 会话里，开了就是留在用户浏览器里的一张空白页）。"""
    from browser_agent.proxy_auth import profile_path
    state, proxy, (inbox,) = _attached_with_user_tabs(monkeypatch, "https://mail.example/inbox")
    os.makedirs(os.path.dirname(profile_path("shop")), exist_ok=True)
    with open(profile_path("shop"), "w", encoding="utf-8") as f:
        json.dump({"name": "shop",
                   "auth": {"origin": "https://shop.example",
                            "check": {"type": "url_pattern", "pattern": "shop\\.example"}},
                   "storage_state": {"cookies": [], "origins": []}}, f)
    out = _post(routes.handle_auth_ensure, {"profile": "shop", "session_id": "default"})
    assert out["ok"] and out["result"] == "reused", out
    assert proxy._contexts["default"].pages == [inbox] and "default" not in proxy._pages


def test_auth_ensure_for_an_unreadable_profile_file_says_so(monkeypatch):
    """profile 文件在但读不出来：报「读不出来」，不是「不存在」。"""
    from browser_agent.proxy_auth import profile_path
    state, proxy = _wired(monkeypatch)
    os.makedirs(os.path.dirname(profile_path("broken")), exist_ok=True)
    with open(profile_path("broken"), "w", encoding="utf-8") as f:
        f.write("{not json")
    out = _post(routes.handle_auth_ensure, {"profile": "broken", "session_id": "s"})
    assert out["ok"] is False and out["result"] == "unreadable_profile" and "读不出来" in out["error"]
