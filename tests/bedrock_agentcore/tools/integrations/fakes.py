"""Fake Playwright and BrowserClient objects for the browser tools tests."""

import asyncio
import inspect
import itertools
import threading
from collections import defaultdict
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock


class FakeTimeoutError(Exception):
    pass


class Emitter:
    def __init__(self):
        self.handlers = defaultdict(list)

    def on(self, event, handler):
        self.handlers[event].append(handler)

    async def emit(self, event, *args):
        for handler in list(self.handlers[event]):
            result = handler(*args)
            if inspect.isawaitable(result):  # like pyee: async handlers run as separate tasks
                asyncio.ensure_future(result)


_page_ids = itertools.count(1)


class FakePage(Emitter):
    def __init__(self, context, url="about:blank"):
        super().__init__()
        self.id = next(_page_ids)
        self.context = context
        self.url = url
        self.closed = False
        self.goto = AsyncMock()
        self.go_back = AsyncMock(return_value=None)
        self.go_forward = AsyncMock(return_value=None)
        self.reload = AsyncMock()
        self.wait_for_load_state = AsyncMock()
        self.title = AsyncMock(return_value="Title")
        self.click = AsyncMock()
        self.fill = AsyncMock()
        self.locator_obj = MagicMock()
        self.locator_obj.press_sequentially = AsyncMock()
        self.locator = MagicMock(return_value=self.locator_obj)
        self.keyboard = SimpleNamespace(press=AsyncMock())
        self.text_content = AsyncMock(return_value="page text")
        self.content = AsyncMock(return_value="<html></html>")
        self.wait_for_selector = AsyncMock()
        self.inner_html = AsyncMock(return_value="<p>inner</p>")
        self.screenshot = AsyncMock()
        self.evaluate = AsyncMock(return_value=42)
        self.bring_to_front = AsyncMock()
        self.close = AsyncMock(side_effect=self._close)

    async def _close(self):
        self.closed = True
        if self in self.context.pages:
            self.context.pages.remove(self)
        await self.emit("close", self)


class FakeCDPSession:
    def __init__(self):
        self.send = AsyncMock(return_value={"ok": True})
        self.detach = AsyncMock()


class PageCDPSession:
    """A CDP session for one page; calls go to ``context.cdp`` and are logged in ``context.cdp_calls``."""

    def __init__(self, context, page):
        self.context = context
        self.page = page

    async def send(self, method, *params):
        self.context.cdp_calls.append((self.page, method))
        return await self.context.cdp.send(method, *params)

    async def detach(self):
        await self.context.cdp.detach()


class FakeContext(Emitter):
    def __init__(self, page_count=1):
        super().__init__()
        self.pages = [FakePage(self) for _ in range(page_count)]
        self.new_page = AsyncMock(side_effect=self._new_page)
        self.cookies = AsyncMock(return_value=[{"name": "c", "value": "v"}])
        self.add_cookies = AsyncMock()
        self.routes = []
        self.route = AsyncMock(side_effect=lambda pattern, handler: self.routes.append((pattern, handler)))
        self.unroute = AsyncMock(side_effect=lambda pattern, handler: self.routes.remove((pattern, handler)))
        self.cdp = FakeCDPSession()
        self.cdp_calls = []
        self.new_cdp_session = AsyncMock(side_effect=lambda page: PageCDPSession(self, page))

    async def _new_page(self):
        page = FakePage(self)
        self.pages.append(page)
        await self.emit("page", page)
        return page

    async def open_popup(self, url="about:blank"):
        page = FakePage(self, url)
        self.pages.append(page)
        await self.emit("page", page)
        return page


class FakeBrowser:
    def __init__(self, context=None, contexts=None):
        self.contexts = contexts if contexts is not None else [context or FakeContext()]
        self.connected = True
        self.close = AsyncMock(side_effect=self._close)
        self.cdp = FakeCDPSession()  # browser-level, for the R13 probe
        self.new_browser_cdp_session = AsyncMock(return_value=self.cdp)

    def is_connected(self):
        return self.connected

    async def _close(self):
        self.connected = False


class FakeBrowserClient:
    def __init__(self, env, region, integration_source=None):
        self.env = env
        self.region = region
        self.integration_source = integration_source
        self.init_thread = threading.current_thread()
        self.threads = []
        self.start_kwargs = None
        self.stopped = False
        self.active = False
        env.clients.append(self)

    def start(self, **kwargs):
        self.threads.append(threading.current_thread())
        self.start_kwargs = kwargs
        if self.env.on_start:
            self.env.on_start(self)
        self.active = True
        return "session-id"

    def generate_ws_headers(self):
        self.threads.append(threading.current_thread())
        return "wss://example/automation", {"Authorization": "sig"}

    def stop(self):
        self.threads.append(threading.current_thread())
        self.env.events.append(("stop", self))
        if self.env.stop_error:
            raise self.env.stop_error
        if self.active:  # like BrowserClient.stop: a no-op without a started session
            self.active, self.stopped = False, True
            if self.env.on_stop:
                self.env.on_stop(self)
        return True


class FakeEnv:
    """One fake Playwright installation plus a ``BrowserClient`` factory."""

    def __init__(self):
        self.clients = []
        self.browsers = []
        self.events = []
        self.on_start = None
        self.on_stop = None
        self.stop_error = None
        self.next_browsers = []
        self.playwright = SimpleNamespace(
            chromium=SimpleNamespace(connect_over_cdp=AsyncMock(side_effect=self._connect)),
            stop=AsyncMock(side_effect=lambda: self.events.append(("playwright_stop", None))),
        )
        self.api = SimpleNamespace(
            async_playwright=MagicMock(return_value=SimpleNamespace(start=AsyncMock(return_value=self.playwright))),
            TimeoutError=FakeTimeoutError,
        )

    async def _connect(self, url, headers=None):
        browser = self.next_browsers.pop(0) if self.next_browsers else FakeBrowser()
        if isinstance(browser, Exception):
            raise browser
        original_close = browser.close.side_effect

        async def close():
            self.events.append(("browser_close", browser))
            await original_close()

        browser.close.side_effect = close
        self.browsers.append(browser)
        return browser

    def client_factory(self, region, integration_source=None):
        return FakeBrowserClient(self, region, integration_source)


class FakeRequest:
    def __init__(self, url="https://example.com/api/data", method="GET", page=None, content_type=None, body=None):
        self.url = url
        self.method = method
        self.resource_type = "fetch"
        self.redirected_from = None
        self.failure = None
        self.headers = {"content-type": content_type} if content_type else {}
        self._body = body
        self.body_reads = 0
        self._page = page
        self.frame_error = None
        self.response = AsyncMock(return_value=None)
        self.sizes = AsyncMock(return_value={"requestBodySize": len(body or b""), "responseBodySize": 0})

    @property
    def frame(self):
        if self.frame_error:
            raise self.frame_error
        return SimpleNamespace(page=self._page)

    @property
    def post_data_buffer(self):
        self.body_reads += 1
        return self._body


class FakeResponse:
    def __init__(self, request, status=200, content_type="application/json", body=b'{"a": 1}'):
        self.request = request
        self.status = status
        self.status_text = "OK"
        self.headers = {"content-type": content_type} if content_type else {}
        self.body = AsyncMock(return_value=body)


class FakeRoute:
    def __init__(self):
        self.fallback = AsyncMock()
        self.fulfill = AsyncMock()
        self.abort = AsyncMock()
