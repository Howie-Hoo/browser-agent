#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
BrowserProxyExtract — 结构化抽取、表单分析/填写与验证码识别 Mixin
由 BrowserProxy 通过继承组合使用，不独立实例化。
"""

from __future__ import annotations

import base64
from typing import Optional

from .timeouts import playwright_error, playwright_timeout_kw
from .utils import emit


_DETECT_CAPTCHA_JS = """
            () => {
                const checks = {
                    recaptcha: !!document.querySelector('.g-recaptcha, iframe[src*="recaptcha"]'),
                    hcaptcha: !!document.querySelector('.h-captcha, iframe[src*="hcaptcha"]'),
                    slider: !!(document.querySelector('[class*="slider-captcha"],[class*="drag-captcha"],[class*="verify-slider"],[id*="slider"],[class*="nc-lang-cnt"]')),
                    image_click: !!(document.querySelector('[class*="geetest"],[class*="captcha-image"],canvas[class*="captcha"]')),
                    sms_dialog: !!(document.querySelector('[placeholder*="验证码"],[placeholder*="短信"]') &&
                                   document.querySelector('[class*="dialog"],[class*="modal"],[role="dialog"]')),
                    text_captcha: !!document.querySelector('input[class*="verify"],img[class*="captcha"]'),
                    cloudflare: !!document.querySelector('#challenge-form, #challenge-running, .cf-challenge-running'),
                };
                const found = Object.entries(checks).filter(([k,v]) => v).map(([k]) => k);
                const kw_found = ['blocked','robot','captcha','verify','human','验证','机器人','人机校验'].filter(
                    kw => document.body.innerText.toLowerCase().includes(kw.toLowerCase())
                );
                return { types: found, keywords: kw_found, page_title: document.title };
            }
            """

_FORM_ANALYZE_JS_TEMPLATE = """
            () => {
                const container = document.querySelector('__SEL__') || document.body;
                const inputs = container.querySelectorAll('input:not([type=hidden]), select, textarea, [contenteditable="true"]');
                const seen = new Set(), result = [];
                inputs.forEach(el => {
                    if (seen.has(el) || (!el.offsetParent && el.type !== 'submit')) return;
                    seen.add(el);
                    const labelEl = el.id ? document.querySelector('label[for="'+el.id+'"]') : el.closest('label');
                    const label = (labelEl && labelEl !== el) ? labelEl.innerText.trim().replace(/\\s+/g,' ').substring(0,60) : '';
                    const f = {
                        tag: el.tagName.toLowerCase(), type: el.type || 'text',
                        name: el.name || null, id: el.id || null, label: label || null,
                        placeholder: el.placeholder || null, required: el.required,
                        disabled: el.disabled, current_value: el.value || null,
                        max_length: el.maxLength > 0 ? el.maxLength : null,
                        pattern: el.pattern || null,
                        selector: el.id ? '#'+el.id : (el.name ? '[name="'+el.name+'"]' : null),
                    };
                    if (el.tagName === 'SELECT') {
                        f.options = Array.from(el.options).map(o => ({value:o.value, label:o.text.trim(), selected:o.selected}));
                    }
                    if (el.type === 'radio' || el.type === 'checkbox') {
                        const grp = el.name ? container.querySelectorAll('[name="'+el.name+'"]') : [el];
                        f.options = Array.from(grp).map(r => ({value:r.value, label:(r.labels&&r.labels[0]&&r.labels[0].innerText)||r.value, checked:r.checked}));
                    }
                    result.push(f);
                });
                return result;
            }
            """


def _make_form_analyze_js(sel: str) -> str:
    """按给定容器选择器生成表单分析脚本。"""
    return _FORM_ANALYZE_JS_TEMPLATE.replace("__SEL__", sel)


def _build_captcha_hint(has_captcha: bool, data_quality: str, types: list, keywords: list) -> Optional[str]:
    """根据验证码探测结果构造 ai_hint 文本。"""
    hint_lines = []
    if has_captcha:
        hint_lines.append("❗ 检测到验证码，建议处理方式（按优先级）：")
        hint_lines.append("1. [推荐] 暂停任务，通过 notify_user 提示用户手动完成验证后继续（永远保留此选项）；")
        hint_lines.append("2. 若是滑块，可尝试 eval_js 注入 mouse.move 模拟拖拽；")
        hint_lines.append("3. 若是 reCAPTCHA/hCaptcha，可接入第三方打码服务（2captcha/Anti-Captcha）；")
        hint_lines.append("4. 刷新页面重试（navigate 当前 URL）看是否概率出现；")
        hint_lines.append(f"已截图供视觉确认（screenshot_base64）。类型信号：{types}，关键字：{keywords}")
    elif data_quality == "partial":
        hint_lines.append("低信号（仅关键字匹配）：建议查看 screenshot_base64 截图人工确认是否有验证码。")
    return "\n".join(hint_lines) if hint_lines else None


async def _extract_row_fields(el, fields: dict) -> dict:
    """从单个列表项元素中按 fields 定义提取一行字典。"""
    row = {}
    for fname, fdef in fields.items():
        try:
            if fdef is None:
                row[fname] = (await el.inner_text()).strip()
            elif isinstance(fdef, str) and fdef.startswith("@"):
                row[fname] = await el.get_attribute(fdef[1:])
            elif isinstance(fdef, str):
                child = el.locator(fdef).first
                row[fname] = (await child.inner_text()).strip() if await child.count() > 0 else None
        except Exception:
            row[fname] = None
    return row


class BrowserProxyExtract:
    """结构化数据提取、表单分析/填写与验证码探测。"""

    async def fill_form(self, fields: dict, timeout: Optional[int] = None) -> dict:
        """批量填写表单。fields 为 {selector: value} 字典，自动选择 fill/check/ select 方式。

        timeout（毫秒）逐个转给 Playwright：每个字段等它出现、做动作各最多这么久（通常只用到
        其中一段；步骤时限 = timeout × 字段数 + 缓冲，见 timeouts.step_timeout_ms）。能填的都填；没填上的逐个记在 results 里（error 带原因），
        有没填上的字段时 ok=false，error 列出是哪几个、为什么。
        """
        if not isinstance(fields, dict) or not all(isinstance(selector, str) and selector.strip()
                                                   for selector in fields):
            return {"ok": False, "error": "fields 需为 {selector: value} 字典",
                    "ai_hint": '例如 {"#phone": "13800138000", "#pwd": "secret"}'}
        kw = playwright_timeout_kw(timeout)          # 写坏了的 timeout：报一句原因，一个字段都不碰
        results = []
        for selector, value in fields.items():
            try:
                await self._fill_one(selector, value, kw)
                results.append({"selector": selector, "ok": True})
            except Exception as e:
                results.append({"selector": selector, "ok": False, "error": playwright_error(e)})
        failed = [item for item in results if not item["ok"]]
        result = {"ok": not failed, "results": results}
        if failed:
            result["error"] = "; ".join(f"{item['selector']}: {item['error']}" for item in failed)
            result["ai_hint"] = ("有字段没填上（results 里 ok=false 的项带原因，error 里也列了）。"
                                 "改对之后只重填这几个字段")
        emit({"type": "fill_form", "fields": len(fields), "all_ok": not failed})
        return result

    async def _fill_one(self, selector: str, value, kw: dict) -> None:
        """填一个字段：下拉框选值，复选 / 单选按真值勾选，其余 fill。kw 是转给 Playwright 的
        timeout——先按它等字段出现（读类型的那一步自己不带时限，等不到字段会一直挂着），
        再按它做动作。"""
        el = self._page.locator(selector).first
        await el.wait_for(state="attached", **kw)
        tag, input_type = await el.evaluate("el => [el.tagName.toLowerCase(), el.type || '']")
        if tag == "select":
            await el.select_option(str(value), **kw)
        elif input_type in ("checkbox", "radio"):
            if value:
                await el.check(**kw)
            else:
                await el.uncheck(**kw)
        else:
            await el.fill(str(value), **kw)

    async def _try_ssr_extraction(self) -> Optional[dict]:
        """尝试从主流 SSR 框架的内联数据块中提取初始化数据。"""
        try:
            return await self._page.evaluate("""
            () => {
                if (window.__NEXT_DATA__?.props?.pageProps)
                    return {framework: 'Next.js', data: window.__NEXT_DATA__.props.pageProps};
                if (window.__NUXT__?.data)
                    return {framework: 'Nuxt.js', data: window.__NUXT__.data};
                if (window.__nuxt_payload)
                    return {framework: 'Nuxt3', data: window.__nuxt_payload};
                for (const key of ['__INITIAL_STATE__', '__STATE__', '__APP_STATE__', 'initialData']) {
                    if (window[key]) return {framework: 'SPA', key, data: window[key]};
                }
                const scriptEl = document.querySelector('script[type="application/json"]');
                if (scriptEl) {
                    try { return {framework: 'json-script', data: JSON.parse(scriptEl.textContent)}; } catch {}
                }
                return null;
            }
            """)
        except Exception:
            return None

    async def _extract_single_text(self, selector: str, timeout: int) -> Optional[str]:
        """提取单个元素文本，内置等待 + Shadow DOM 穿透兜底。"""
        try:
            try:
                await self._page.wait_for_selector(selector, timeout=min(timeout, 2000))
            except Exception:
                pass
            loc = self._page.locator(selector).first
            if not await loc.count():
                return None
            # inner_text 可能在 data:/file: URL 中返回空，回退 textContent
            text = (await loc.inner_text()).strip()
            if not text:
                text = (await loc.evaluate("el => el.textContent || el.value || ''")).strip()
            return text or None
        except Exception:
            try:
                safe_sel = selector.replace("'", '"')
                return await self._page.evaluate(f"""
                () => {{
                    function deepQuery(root, sel) {{
                        const el = root.querySelector(sel);
                        if (el) return el.innerText?.trim() || null;
                        for (const child of root.querySelectorAll('*')) {{
                            if (child.shadowRoot) {{
                                const found = deepQuery(child.shadowRoot, sel);
                                if (found) return found;
                            }}
                        }}
                        return null;
                    }}
                    return deepQuery(document, '{safe_sel}');
                }}
                """)
            except Exception:
                return None

    async def _extract_str_field(self, key: str, definition: str, wait_timeout: int, quality_issues: list) -> Optional[str]:
        """提取字符串选择器定义对应的单个文本字段。"""
        val = await self._extract_single_text(definition, wait_timeout)
        if val is None:
            quality_issues.append({
                "key": key, "selector": definition,
                "reason": "选择器未匹配到元素，可能是异步渲染未完成或选择器失效",
                "alternatives": [
                    "先调用 wait_for_stable 等待渲染",
                    "用 get_page_summary.body_text 提取页面文本",
                    "用 eval_js 手动查询"
                ]
            })
        return val

    async def _extract_list_field(self, key: str, definition: dict, wait_timeout: int, quality_issues: list) -> dict:
        """提取列表/表格选择器定义对应的结构化数据块。"""
        sel = definition["selector"]
        fields = definition.get("fields", {})
        attr_only = definition.get("attribute")
        limit = definition.get("limit", 100)

        # wait_for_selector 仅作预热；失败后仍然直接查 count()，
        # 兼容 data: URL / file:// 等非标协议下 networkidle 超时的场景
        try:
            await self._page.wait_for_selector(sel, timeout=min(wait_timeout, 2000))
        except Exception:
            pass
        count = await self._page.locator(sel).count()

        if count == 0:
            ssr_data = await self._try_ssr_extraction()
            quality_issues.append({
                "key": key, "selector": sel,
                "reason": "选择器匹配 0 个元素，可能是客户端渲染尚未完成",
                "alternatives": [
                    "调用 wait_for_stable 后重试",
                    "若 ssr_data_available=true，数据已在 ssr_data 字段中",
                    f"用 eval_js: document.querySelectorAll('{sel}').length 验证"
                ]
            })
            return {"items": [], "count": 0, "ssr_data_available": bool(ssr_data), "ssr_data": ssr_data}

        items = []
        for i in range(min(count, limit)):
            el = self._page.locator(sel).nth(i)
            if attr_only:
                items.append(await el.get_attribute(attr_only))
            elif fields:
                items.append(await _extract_row_fields(el, fields))
            else:
                items.append((await el.inner_text()).strip())

        # 数据质量检测：80% 行为空则告警
        if items and fields:
            empty_rows = sum(1 for r in items if isinstance(r, dict) and all(v is None or v == "" for v in r.values()))
            if len(items) > 0 and empty_rows / len(items) > 0.8:
                quality_issues.append({
                    "key": key, "selector": sel,
                    "reason": f"提取到 {len(items)} 个元素但 {empty_rows} 个内容为空，可能是虚拟 DOM 未挂载素材",
                    "alternatives": ["调用 wait_for_stable 后重试", "调用 scroll 触发懒加载后重试", "用 eval_js 验证元素内容是否真实存在"]
                })
        return {"items": items, "count": len(items)}

    async def extract(self, schema: dict, wait_timeout: int = 3000) -> dict:
        """
        多框架兼容的结构化数据提取。
        兼容 Vue / React / Next.js / Nuxt / 原生 HTML。
        内置 4 层兼容策略：
          1. 标准 DOM querySelector（含等待异步渲染）
          2. Shadow DOM 穿透提取
          3. SSR/框架数据块嗅探 (__NEXT_DATA__, __NUXT__ 等)
          4. 数据质量检测 + quality_issues 告知 AI 备用方案
        schema 格式：
          "key": "css-selector"                             → 提取该选择器文本
          "key": {"selector": ".row", "fields": {          → 列表/表格提取
              "name": "td:nth-child(1)",
              "price": "td:nth-child(2)",
              "link": "@href"                               → @前缀取属性
          }}
        """
        result_data = {}
        quality_issues = []

        for key, definition in schema.items():
            try:
                if isinstance(definition, str):
                    result_data[key] = await self._extract_str_field(key, definition, wait_timeout, quality_issues)
                elif isinstance(definition, dict) and "selector" in definition:
                    result_data[key] = await self._extract_list_field(key, definition, wait_timeout, quality_issues)
            except Exception as e:
                result_data[key] = {"error": str(e).split("\n")[0]}
                quality_issues.append({
                    "key": key,
                    "reason": str(e).split("\n")[0],
                    "alternatives": ["尝试 eval_js 或 get_page_summary"]
                })

        data_quality = "good" if not quality_issues else ("partial" if result_data else "failed")
        emit({"type": "extract", "keys": list(result_data.keys()), "quality": data_quality})
        return {
            "ok": True,
            "data": result_data,
            "data_quality": data_quality,
            "quality_issues": quality_issues,
            "ai_hint": (None if not quality_issues else
                        f"提取存在 {len(quality_issues)} 个问题。请查看 quality_issues 中的 alternatives 字段采取备用方案。")
        }

    async def detect_captcha(self) -> dict:
        """
        探测当前页面是否存在验证码，并识别类型（滑块/图片/reCAPTCHA/hCaptcha/短信验证码）。
        兜底机制（始终保留）：
          1. 一旦检测到验证码，ai_hint 第一条建议始终是"提示用户手动操作"
          2. 若 JS 探测失败，回退到关键字扫描 + screenshot，让 AI 视觉判断
        数据质量：探测到的信号越多越可靠，partial 时需 AI 结合截图确认。
        """
        try:
            js_result = await self._main_page.evaluate(_DETECT_CAPTCHA_JS)
            types = js_result.get("types", [])
            keywords = js_result.get("keywords", [])
            has_captcha = bool(types) or len(keywords) >= 2
            data_quality = "good" if types else ("partial" if keywords else "good")
        except Exception:
            types, keywords, has_captcha = [], [], False
            data_quality = "error"

        # 兜底截图（无论如何都截一张）
        try:
            shot_bytes = await self._main_page.screenshot(type="jpeg", quality=60)
            shot_b64 = base64.b64encode(shot_bytes).decode()
        except Exception:
            shot_b64 = None

        emit({"type": "detect_captcha", "has_captcha": has_captcha, "types": types, "quality": data_quality})
        return {
            "ok": True,
            "has_captcha": has_captcha,
            "captcha_types": types,
            "blocked_keywords": keywords,
            "data_quality": data_quality,
            "screenshot_base64": shot_b64,
            "ai_hint": _build_captcha_hint(has_captcha, data_quality, types, keywords),
        }

    async def form_analyze(self, form_selector: str = "form") -> dict:
        """
        分析表单结构，返回所有字段类型/必填/校验规则/下拉选项。
        AI 填表前先调用，获取完整表单蓝图，避免盲填失败。
        兜底机制：
          - 若 form_selector 找不到表单，自动放宽到 body 范围扫描
          - 返回 fill_guide（直接可用的 fill_form 参考格式）
        数据质量：若字段数为 0，告知 AI 原因和备选方案。
        """
        # 先尝试指定选择器，若无结果降级到 body
        fields = await self._page.evaluate(_make_form_analyze_js(form_selector))
        fallback_used = False
        if not fields and form_selector != "body":
            fields = await self._page.evaluate(_make_form_analyze_js("body"))
            fallback_used = True

        required = [f for f in fields if f.get("required")]
        fill_guide = {
            f.get("selector") or f.get("name"): f"[{f.get('type')}]{(' (必填)' if f.get('required') else '')} {f.get('label') or f.get('placeholder') or ''}"
            for f in fields if (f.get("selector") or f.get("name")) and not f.get("disabled")
        }

        quality = "good" if fields else "empty"
        hint = None
        if not fields:
            hint = (f"选择器 '{form_selector}' 未找到表单字段（已自动扩展到 body 范围仍为空）。"
                    "建议：1) 检查页面是否已完全加载（wait_for_stable）；"
                    "2) 用 get_page_summary 查看页面是否有动态渲染的表单；"
                    "3) 直接用 eval_js 查询具体字段选择器后 fill 填写")
        elif fallback_used:
            hint = f"在 '{form_selector}' 未找到表单，已自动扩展至 body 范围找到 {len(fields)} 个字段。"

        emit({"type": "form_analyze", "fields": len(fields), "ok": True})
        return {
            "ok": True, "total_fields": len(fields),
            "required_count": len(required), "fields": fields,
            "required_fields": required, "fill_guide": fill_guide,
            "data_quality": quality, "fallback_to_body": fallback_used,
            "ai_hint": hint,
        }
