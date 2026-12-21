"""假浏览器栈（页面 / context / 浏览器 / Playwright 入口）。

给「真实 BrowserProxy + 真实运行态 + 真实执行器」的单测用：底下不碰 Playwright
（conftest 禁止单测起真的 driver）。接口与真实对象被调用到的那一部分一致——
注册页面时挂监听、设超时；命令会 goto / title / evaluate；收养会读页面的前台状态。
页面上的可交互元素是一份清单（Page.set_elements）：列清单、标注、按编号取元素这三段脚本
按脚本本身认（proxy_dom 里的常量），取到的元素是 Element（假句柄，能 click / fill / check）。
"""
import asyncio
from types import SimpleNamespace

import playwright.async_api

from browser_agent import proxy_act, proxy_dom


class Page:
    """假页面：地址由 goto 改写，标题由 title_text 给出。"""

    def __init__(self, context, url="about:blank", title=""):
        self.context = context
        self.url = url
        self.title_text = title or f"title of {url}"
        self.goto_calls = []
        self.reload_calls = []
        self.handlers = {}
        self.routes = []
        self.closed = False
        self.front = 0                 # bring_to_front 的次数
        self.state = None              # 页面自报是否在前台显示；None = 读不了
        self.timeout = None
        self.match_count = 0          # locator(...).count() 的返回值（loop 宏指令用）
        self.visible_text = ""        # 页面上能找到的文字（get_by_text 据此数个数，自愈路径用）
        self.unreachable = ()         # goto 到这些地址时抛错（导航失败的场景）
        self.title_hangs = False      # title() 永不返回（页面卡住的场景）
        self.elements = []            # 页面上渲染出来的可交互元素（set_elements 给的那一份）
        self.listing_override = None  # 清单脚本改为回这一份（列出清单之后页面变了、清单已经过时的情景）
        self.listings = 0             # 清单脚本被执行了几回
        self.limits = []             # 每回列清单时的上限（limit 参数）
        self.actions = []             # 对元素做过的动作：[(元素, 动作名, 位置参数, 关键字参数)]
        self.handles = []            # 按编号交出去过的元素句柄
        self.frames_running = True   # 页面现在出不出帧（不出帧时按编号 / 语义操作走「不等稳定」的那条路）
        self.mouse_clicks = []       # 按坐标发过的真实鼠标点击：[(x, y)]
        self.typed = []              # 键盘插进去过的文字

    async def goto(self, url, wait_until=None, timeout=None):
        if url in self.unreachable:
            raise RuntimeError(f"net::ERR_CONNECTION_REFUSED at {url}")
        self.url = url
        self.goto_calls.append(url)

    async def reload(self, wait_until=None):
        self.reload_calls.append(wait_until)

    async def title(self):
        if self.title_hangs:
            await asyncio.sleep(3600)
        return self.title_text

    def locator(self, _selector):
        return Locator(self)

    def get_by_text(self, text):
        return TextLocator(self, text)

    async def evaluate(self, script, *args):
        if script == proxy_act._FRAMES_RUNNING_JS:
            return self.frames_running
        if script == proxy_dom.INTERACTIVE_ELEMENTS_JS:
            self.listings += 1
            self.limits.append(args[0])
            return [dict(entry) for entry in (self.listing_override or self._listing())[:args[0]]]
        if script == proxy_dom.ANNOTATED_DOM_JS:
            return [{"id": e["id"], "tag": e["type"].split("[")[0], "text": e["text"]} for e in self._listing()]
        if "__ai_anno_box" in script:
            return None               # 标注画完之后的清理
        if script.startswith("ping: "):
            return script              # 把脚本原样回出来：测试据此看到模板替换后的文本
        if "visibilityState" in script:
            if self.state is None:
                raise RuntimeError("Execution context was destroyed")
            return self.state
        raise AssertionError(f"测试没打算让页面执行脚本: {script[:60]}")

    async def mouse_click(self, x, y):
        self.mouse_clicks.append((x, y))

    async def insert_text(self, text):
        self.typed.append(text)

    @property
    def mouse(self):
        return SimpleNamespace(click=self.mouse_click)

    @property
    def keyboard(self):
        return SimpleNamespace(insert_text=self.insert_text)

    async def evaluate_handle(self, script, index):
        """按编号取元素：清单里这个编号上有元素就是它（假句柄），没有就是一个「空句柄」。"""
        assert script == proxy_dom.ELEMENT_AT_JS, "测试没打算让页面执行这段脚本"
        if isinstance(index, int) and 1 <= index <= len(self.elements):
            element = self.elements[index - 1]
            handle = Element(self, self._desc(element))
            handle.error = element.get("error")
            for name in ("point", "fill_prep", "checkable", "checked"):    # 用例对检查脚本答案的设定
                if name in element:
                    setattr(handle, name, element[name])
        else:
            handle = NullHandle()
        self.handles.append(handle)
        return handle

    def set_elements(self, *elements: dict) -> None:
        """页面上的可交互元素（文档顺序）：每项写 tag、text，可再写 id / type / cls 与匹配源字段
        （placeholder / ariaLabel / title / label / name / testid / href）。"""
        self.elements = [dict(e) for e in elements]

    def _listing(self) -> list:
        return [self._entry(e, i) for i, e in enumerate(self.elements)]

    def _entry(self, e: dict, index: int) -> dict:
        tag, kind = e.get("tag", "button"), e.get("type")
        selector = (f"#{e['id']}" if e.get("id") else f"[name=\"{e['name']}\"]" if e.get("name") else None)
        return {"id": index + 1, "type": f"{tag}[{kind}]" if kind else tag, "text": e.get("text", ""),
                "placeholder": e.get("placeholder"), "ariaLabel": e.get("ariaLabel"), "title": e.get("title"),
                "label": e.get("label"), "selector": e.get("selector", selector), "href": e.get("href")}

    def _desc(self, e: dict) -> dict:
        return {"tag": e.get("tag", "button"), "text": e.get("text", ""), "id_attr": e.get("id"),
                "classes": e.get("cls", ""), "type": e.get("type"), "ariaLabel": e.get("ariaLabel"),
                "placeholder": e.get("placeholder"), "title": e.get("title"), "label": e.get("label")}

    async def bring_to_front(self):
        self.front += 1

    async def screenshot(self, path=None, **kwargs):
        data = b"\x89PNG\r\n\x1a\nfake"
        if path:
            with open(path, "wb") as f:
                f.write(data)
        return data

    async def close(self):
        self.closed = True
        if self in self.context.pages:
            self.context.pages.remove(self)

    def is_closed(self):
        return self.closed

    def on(self, event, handler):
        """与真实 Playwright 一致：同一事件的监听器是追加的，不是覆盖。"""
        self.handlers.setdefault(event, []).append(handler)

    def remove_listener(self, event, handler):
        if handler in self.listeners(event):
            self.handlers[event].remove(handler)

    def listeners(self, event) -> list:
        return self.handlers.get(event, [])

    def respond(self, url, **kwargs):
        """页上来了一个响应：触发登记过的全部 response 监听器（网络记录用）。"""
        for handler in list(self.listeners("response")):
            handler(Response(url, **kwargs))

    def set_default_timeout(self, ms):
        self.timeout = ms

    async def route(self, pattern, handler):
        self.routes.append(pattern)

    async def unroute(self, pattern):
        if pattern in self.routes:
            self.routes.remove(pattern)


class Element:
    """页面上一个元素的假句柄（按编号取到的那个）：能 click / fill / check，动作记到页面的
    actions 上；error 给一个异常时动作抛它（被遮罩挡住、元素已经不在了……的情景）。"""

    def __init__(self, page, desc):
        self.page, self.desc, self.error, self.disposed = page, desc, None, False
        # 页面不出帧时那套检查脚本的答案：点得到（给出主视口坐标）/ 可以填 / 是不是复选框、勾没勾
        self.point = {"x": 10.0, "y": 20.0}
        self.fill_prep = {"ready": True}
        self.checkable, self.checked = True, False
        self.checks = 0                     # 不出帧时被检查过几回

    async def evaluate(self, script, *args):
        answers = {proxy_dom.ELEMENT_DESC_JS: lambda: dict(self.desc),
                   proxy_act._ELEMENT_POINT_JS: lambda: dict(self.point),
                   proxy_act._FILL_PREP_JS: lambda: dict(self.fill_prep),
                   proxy_act._CHECKABLE_JS: lambda: self.checkable,
                   proxy_act._CHECKED_JS: lambda: self.checked}
        assert script in answers, "测试没打算在元素上执行这段脚本"
        if script is not proxy_dom.ELEMENT_DESC_JS:
            self.checks += 1
        return answers[script]()

    async def _act(self, name, *args, **kwargs):
        self.page.actions.append((self, name, args, kwargs))
        if self.error is not None:
            raise self.error

    async def click(self, **kwargs):
        await self._act("click", **kwargs)

    async def fill(self, value, **kwargs):
        await self._act("fill", value, **kwargs)

    async def check(self, **kwargs):
        await self._act("check", **kwargs)

    async def dispose(self):
        self.disposed = True


class NullHandle:
    """编号上没有元素：读描述得到 None。"""

    disposed = False

    async def evaluate(self, script, *args):
        return None

    async def dispose(self):
        self.disposed = True


class Request:
    """假请求：网络记录的监听器只读它的地址、方法与请求体。"""

    def __init__(self, url, method="GET", post_data=None):
        self.url, self.method, self.post_data = url, method, post_data


class Response:
    """假响应。body_error 给一个异常时，读正文会抛它（页面已关 / 重定向的情景）。"""

    def __init__(self, url, method="GET", status=200, mime="application/json",
                 req_body=None, res_body="{}", body_error=None):
        self.url = url
        self.status = status
        self.headers = {"content-type": mime} if mime else {}
        self.request = Request(url, method, req_body)
        self._res_body, self._body_error = res_body, body_error

    async def text(self):
        if self._body_error is not None:
            raise self._body_error
        return self._res_body


class Locator:
    """假定位器：只支持命令面里最浅的一层（.first.count()）。匹配数由页面说了算。"""

    def __init__(self, page):
        self.first = self
        self._page = page

    async def count(self):
        return self._page.match_count


class TextLocator:
    """页面上「含某段文字的元素」的定位器：只支持 count()。"""

    def __init__(self, page, text):
        self._page, self._text = page, text

    async def count(self):
        return 1 if self._text in self._page.visible_text else 0


class Context:
    def __init__(self, name=""):
        self.name = name
        self.pages = []
        self.closed = False
        self.cookies = []
        self.clear_cookies_calls = 0

    def add_page(self, url="about:blank", title="") -> Page:
        """不经服务建出来的页——attach 模式下相当于用户自己打开的标签页。"""
        page = Page(self, url, title)
        self.pages.append(page)
        return page

    async def new_page(self) -> Page:
        return self.add_page()

    async def cookies(self):
        return list(self.cookies)

    async def clear_cookies(self):
        self.clear_cookies_calls += 1
        self.cookies.clear()

    async def add_cookies(self, cookies):
        self.cookies.extend(cookies)

    async def storage_state(self):
        return {"cookies": list(self.cookies), "origins": []}

    async def close(self):
        self.closed = True


class Browser:
    def __init__(self, contexts=None):
        self.contexts = list(contexts or [])
        self.context_args = []         # 每次 new_context 收到的参数：断言建 context 时带了什么
        self.connected = True
        self.handlers = {}
        self.version = "130.0"

    def is_connected(self):
        return self.connected

    def on(self, event, handler):
        self.handlers[event] = handler

    async def new_context(self, **kwargs) -> Context:
        self.context_args.append(kwargs)
        context = Context()
        self.contexts.append(context)
        return context

    async def close(self):
        self.connected = False


class _Chromium:
    def __init__(self, launch, connect):
        self._launch, self._connect = launch, connect
        self.launch_args = None
        self.connect_args = None

    async def launch(self, **kwargs):
        self.launch_args = kwargs
        return self._launch() if callable(self._launch) else self._launch

    async def connect_over_cdp(self, endpoint, timeout=None):
        self.connect_args = {"endpoint": endpoint, "timeout": timeout}
        return self._connect() if callable(self._connect) else self._connect


class _Playwright:
    def __init__(self, chromium):
        self.chromium = chromium
        self.stopped = False

    async def stop(self):
        self.stopped = True


class _Entry:
    """`async_playwright()` 返回的东西：只被 `await .start()` 一次。"""

    def __init__(self, playwright):
        self._playwright = playwright

    async def start(self):
        return self._playwright


def patch_playwright(monkeypatch, launch: Browser = None, connect: Browser = None) -> _Chromium:
    """把 `async_playwright()` 换成返回假栈的入口。launch：managed 模式 launch() 拿到的
    浏览器；connect：attach 模式 connect_over_cdp() 连上的浏览器（带着它的 context）。"""
    chromium = _Chromium(launch or Browser(), connect or Browser())
    stack = _Playwright(chromium)
    monkeypatch.setattr(playwright.async_api, "async_playwright", lambda: _Entry(stack))
    return chromium


def open_tabs(proxy) -> list:
    """这台（假）浏览器里此刻开着的全部标签页——用户能看到的那几页。"""
    return [page for context in proxy._browser.contexts for page in context.pages]
