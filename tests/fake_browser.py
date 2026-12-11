"""假浏览器栈（页面 / context / 浏览器 / Playwright 入口）。

给「真实 BrowserProxy + 真实运行态 + 真实执行器」的单测用：底下不碰 Playwright
（conftest 禁止单测起真的 driver）。接口与真实对象被调用到的那一部分一致——
注册页面时挂监听、设超时；命令会 goto / title / evaluate；收养会读页面的前台状态。
"""
import asyncio
import playwright.async_api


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
        self.state = None              # (是否在前台显示, 是否有焦点)；None = 读不了
        self.timeout = None
        self.match_count = 0          # locator(...).count() 的返回值（loop 宏指令用）
        self.unreachable = ()         # goto 到这些地址时抛错（导航失败的场景）
        self.title_hangs = False      # title() 永不返回（页面卡住的场景）

    async def goto(self, url, wait_until=None):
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

    async def evaluate(self, script, *args):
        if script.startswith("ping: "):
            return script              # 把脚本原样回出来：测试据此看到模板替换后的文本
        if "visibilityState" in script:
            if self.state is None:
                raise RuntimeError("Execution context was destroyed")
            return {"visible": self.state[0], "focused": self.state[1]}
        raise AssertionError(f"测试没打算让页面执行脚本: {script[:60]}")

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
        self.handlers[event] = handler

    def set_default_timeout(self, ms):
        self.timeout = ms

    async def route(self, pattern, handler):
        self.routes.append(pattern)

    async def unroute(self, pattern):
        if pattern in self.routes:
            self.routes.remove(pattern)


class Locator:
    """假定位器：只支持命令面里最浅的一层（.first.count()）。匹配数由页面说了算。"""

    def __init__(self, page):
        self.first = self
        self._page = page

    async def count(self):
        return self._page.match_count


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


class Browser:
    def __init__(self, contexts=None):
        self.contexts = list(contexts or [])
        self.connected = True
        self.handlers = {}
        self.version = "130.0"

    def is_connected(self):
        return self.connected

    def on(self, event, handler):
        self.handlers[event] = handler

    async def new_context(self, **kwargs) -> Context:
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
