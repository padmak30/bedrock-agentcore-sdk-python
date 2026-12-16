import asyncio
import gc
import inspect
import json
import logging
import subprocess
import sys
import weakref
from pathlib import Path

import pytest
from strands import Agent
from strands.models import Model

from bedrock_agentcore.tools.integrations.strands import BrowserTools

from ..fakes import FakeRequest, FakeResponse, FakeRoute, FakeTimeoutError

REPO_ROOT = Path(__file__).resolve().parents[5]

NAMES = [
    "init_browser_session",
    "list_browser_sessions",
    "close_browser_session",
    "navigate",
    "back",
    "forward",
    "refresh",
    "click",
    "type",
    "press_key",
    "get_text",
    "get_html",
    "screenshot",
    "evaluate",
    "new_tab",
    "switch_tab",
    "close_tab",
    "list_tabs",
    "get_cookies",
    "set_cookies",
    "network_intercept",
    "execute_cdp",
]

SECRET = "s3cret-content"


@pytest.fixture
def browser(fake, tmp_path):
    tools = BrowserTools("us-west-2", screenshot_dir=tmp_path / "shots")
    yield tools
    tools.close()


def ok(result):
    assert result["status"] == "success", result
    [block] = result["content"]
    return block["json"]


def err(result):
    assert result["status"] == "error", result
    assert set(result) == {"status", "content"}
    [block] = result["content"]
    assert block["text"].startswith("Error: ")
    return block["text"]


def main_page(browser, tab="main"):
    return browser.get_client()._state.sessions["default"].tabs[tab]


def context_of(browser):
    return browser.get_client()._state.sessions["default"].context


class ScriptedModel(Model):
    """Returns the scripted tool calls turn by turn, then a final text message."""

    def __init__(self, *turns):
        self.turns = list(turns)
        self.ids = iter(range(1000))

    def update_config(self, **model_config):
        pass

    def get_config(self):
        return {}

    async def structured_output(self, output_model, prompt, system_prompt=None, **kwargs):
        raise NotImplementedError
        yield

    async def stream(self, messages, tool_specs=None, system_prompt=None, **kwargs):
        turn = self.turns.pop(0) if self.turns else "done"
        yield {"messageStart": {"role": "assistant"}}
        if isinstance(turn, str):
            yield {"contentBlockStart": {"start": {}}}
            yield {"contentBlockDelta": {"delta": {"text": turn}}}
            yield {"contentBlockStop": {}}
            yield {"messageStop": {"stopReason": "end_turn"}}
            return
        for name, tool_input in turn:
            yield {"contentBlockStart": {"start": {"toolUse": {"toolUseId": f"t{next(self.ids)}", "name": name}}}}
            yield {"contentBlockDelta": {"delta": {"toolUse": {"input": json.dumps(tool_input)}}}}
            yield {"contentBlockStop": {}}
        yield {"messageStop": {"stopReason": "tool_use"}}


def tool_results(agent):
    return [block["toolResult"] for message in agent.messages for block in message["content"] if "toolResult" in block]


# ---------------------------------------------------------------- T1: per tool

SUCCESS_CASES = [
    ("init_browser_session", {"session_name": "my-session-1", "description": "d"}, {"session_name", "description"}),
    ("list_browser_sessions", {}, {"sessions", "total_sessions"}),
    ("close_browser_session", {}, {"message"}),
    ("navigate", {"url": "https://example.com"}, {"message", "url", "title"}),
    ("back", {}, {"message", "url"}),
    ("forward", {}, {"message", "url"}),
    ("refresh", {}, {"message", "url"}),
    ("click", {"selector": "#b"}, {"message"}),
    ("type", {"selector": "#i", "text": SECRET}, {"message"}),
    ("press_key", {"key": "Enter"}, {"message"}),
    ("get_text", {}, {"text", "truncated"}),
    ("get_html", {}, {"html", "truncated"}),
    ("screenshot", {}, {"message", "path"}),
    ("evaluate", {"script": "1"}, {"result", "truncated"}),
    ("new_tab", {}, {"tab_id", "message"}),
    ("switch_tab", {"tab_id": "main"}, {"tab_id", "url"}),
    ("close_tab", {"tab_id": "extra"}, {"closed_tab_id", "active_tab_id"}),
    ("list_tabs", {}, {"tabs"}),
    ("get_cookies", {}, {"cookies"}),
    ("set_cookies", {"cookies": [{"name": "a", "value": "b", "url": "https://example.com"}]}, {"message"}),
    ("network_intercept", {"pattern": "**/api/**"}, {"pattern", "message"}),
    ("execute_cdp", {"method": "Browser.getVersion"}, {"result", "truncated"}),
]


@pytest.mark.parametrize(("name", "kwargs", "keys"), SUCCESS_CASES, ids=[c[0] for c in SUCCESS_CASES])
async def test_success_shape(fake, browser, name, kwargs, keys):
    await browser.new_tab(tab_id="extra")
    await browser.switch_tab(tab_id="main")
    assert set(ok(await getattr(browser, name)(**kwargs))) == keys


BREAKERS = {
    "navigate": ("goto", {"url": "https://x"}),
    "back": ("go_back", {}),
    "forward": ("go_forward", {}),
    "refresh": ("reload", {}),
    "click": ("click", {"selector": "#b"}),
    "type": ("fill", {"selector": "#i", "text": "t"}),
    "get_text": ("text_content", {}),
    "get_html": ("content", {}),
    "screenshot": ("screenshot", {}),
    "evaluate": ("evaluate", {"script": "1"}),
}


@pytest.mark.parametrize("name", [n for n in NAMES if n not in ("list_browser_sessions", "close_browser_session")])
async def test_dependency_failure_becomes_error_result(fake, browser, name):
    fake.playwright.chromium.connect_over_cdp.side_effect = ConnectionError("cdp refused")
    kwargs = next(c[1] for c in SUCCESS_CASES if c[0] == name)
    assert "Error: " in err(await getattr(browser, name)(**kwargs))


@pytest.mark.parametrize("name", sorted(BREAKERS))
async def test_page_failure_becomes_error_result(fake, browser, name):
    await browser.get_text()
    method, kwargs = BREAKERS[name]
    getattr(main_page(browser), method).side_effect = RuntimeError("page crashed")
    assert err(await getattr(browser, name)(**kwargs)) == "Error: page crashed"


async def test_other_dependency_failures(fake, browser):
    await browser.get_text()
    context = context_of(browser)
    main_page(browser).keyboard.press.side_effect = RuntimeError("x")
    context.cookies.side_effect = RuntimeError("x")
    context.add_cookies.side_effect = RuntimeError("x")
    context.new_page.side_effect = RuntimeError("x")
    context.route.side_effect = RuntimeError("x")
    context.new_cdp_session.side_effect = RuntimeError("x")
    err(await browser.press_key(key="Enter"))
    err(await browser.get_cookies())
    err(await browser.set_cookies(cookies=[{"name": "a", "value": "b", "url": "https://e"}]))
    err(await browser.new_tab())
    err(await browser.network_intercept(pattern="**"))
    err(await browser.execute_cdp(method="X.y"))
    fake.stop_error = RuntimeError("stop failed")
    assert ok(await browser.close_browser_session()) == {"message": "Closed session default"}


@pytest.mark.parametrize(
    ("name", "kwargs"),
    [
        ("click", {"selector": "#b", "timeout": 0}),
        ("type", {"selector": "#i", "text": "t", "timeout": -1}),
        ("type", {"selector": "#i", "text": "t", "delay": 0}),
        ("navigate", {"url": ""}),
        ("set_cookies", {"cookies": []}),
        ("init_browser_session", {"session_name": "BAD", "description": "d"}),
        ("screenshot", {"path": "x.gif"}),
        ("network_intercept", {"action": "start"}),
        ("network_intercept", {"action": "bogus", "pattern": "**"}),
    ],
)
async def test_validation_errors(fake, browser, name, kwargs):
    err(await getattr(browser, name)(**kwargs))


async def test_omitted_arguments_are_not_passed(fake, browser):
    await browser.get_text()
    page = main_page(browser)
    await browser.click(selector="#b")
    page.click.assert_awaited_once_with("#b")
    await browser.click(selector="#b", timeout=50)
    page.click.assert_awaited_with("#b", timeout=50)
    await browser.type(selector="#i", text="hi")
    page.fill.assert_awaited_once_with("#i", "hi")
    await browser.evaluate(script="x")
    page.evaluate.assert_awaited_once_with("x")
    await browser.evaluate(script="(a) => a", arg=[1])
    page.evaluate.assert_awaited_with("(a) => a", [1])
    await browser.get_cookies()
    context_of(browser).cookies.assert_awaited_once_with()
    await browser.get_cookies(urls=["https://e"])
    context_of(browser).cookies.assert_awaited_with(["https://e"])
    await browser.execute_cdp(method="X.y")
    context_of(browser).cdp.send.assert_awaited_once_with("X.y", {})
    await browser.get_text()
    page.text_content.assert_awaited_with("body")
    await browser.press_key(key="Tab")
    page.keyboard.press.assert_awaited_once_with("Tab")


async def test_type_modes_and_result_without_text(fake, browser):
    await browser.get_text()
    page = main_page(browser)
    result = await browser.type(selector="#i", text=SECRET)
    page.fill.assert_awaited_once_with("#i", SECRET)
    page.locator_obj.press_sequentially.assert_not_awaited()
    assert SECRET not in json.dumps(result)
    assert ok(result) == {"message": "Typed text into #i"}

    page.fill.reset_mock()
    await browser.type(selector="#i", text=SECRET, delay=20, timeout=100)
    page.fill.assert_awaited_once_with("#i", "", timeout=100)
    page.locator.assert_called_with("#i")
    page.locator_obj.press_sequentially.assert_awaited_once_with(SECRET, timeout=100, delay=20)

    page.fill.reset_mock()
    page.locator_obj.press_sequentially.reset_mock()
    await browser.type(selector="#i", text="x", clear=False)
    page.fill.assert_not_awaited()
    page.locator_obj.press_sequentially.assert_awaited_once_with("x")


async def test_evaluate_retry_and_repr(fake, browser):
    await browser.get_text()
    page = main_page(browser)
    page.evaluate.side_effect = [RuntimeError("SyntaxError: Illegal return statement"), 7]
    assert ok(await browser.evaluate(script="return 7")) == {"result": 7, "truncated": False, "wrapped": True}
    assert page.evaluate.await_args.args == ("(function() {\nreturn 7\n})()",)
    page.evaluate.side_effect = None
    page.evaluate.return_value = {1, 2}
    assert ok(await browser.evaluate(script="s")) == {"result": "{1, 2}", "truncated": False}
    page.evaluate.return_value = float("nan")
    assert ok(await browser.evaluate(script="s")) == {"result": "nan", "truncated": False}


async def test_get_html_selector(fake, browser):
    await browser.get_text()
    page = main_page(browser)
    assert ok(await browser.get_html(selector="#x")) == {"html": "<p>inner</p>", "truncated": False}
    page.wait_for_selector.assert_awaited_once_with("#x", timeout=5000)
    page.wait_for_selector.side_effect = FakeTimeoutError("Timeout 5000ms exceeded")
    assert err(await browser.get_html(selector="#x")) == (
        "Error: Element with selector '#x' not found on the page. Please verify the selector is correct."
    )


async def test_action_timeout_becomes_error_result(fake, tmp_path):
    async def hang(*_args):
        await asyncio.sleep(3600)

    async with BrowserTools("us-west-2", screenshot_dir=tmp_path, action_timeout_seconds=0.2) as tools:
        await tools.get_text()
        main_page(tools).text_content.side_effect = hang
        assert err(await tools.get_text()) == (
            "Error: get_text timed out after 0.2 s; the page may be unresponsive. "
            "Try close_tab or close_browser_session."
        )
        main_page(tools).text_content.side_effect = None
        assert ok(await tools.get_text())["text"] == "page text"


def test_every_tool_is_a_coroutine_function(fake, browser):
    for agent_tool in browser.tools:
        assert inspect.iscoroutinefunction(agent_tool.__wrapped__), agent_tool.tool_name


# ---------------------------------------------------------------- T8: navigate messages

NAV_CASES = [
    (
        "net::ERR_NAME_NOT_RESOLVED at https://x",
        "Could not resolve domain 'https://x'. The website might not exist or a network connectivity issue.",
    ),  # noqa: E501
    (
        "net::ERR_CONNECTION_REFUSED",
        "Connection refused for 'https://x'. The server might be down or blocking requests.",
    ),
    ("net::ERR_CONNECTION_TIMED_OUT", "Connection timed out for 'https://x'. The server might be slow or unreachable."),
    (
        "net::ERR_SSL_PROTOCOL_ERROR",
        "SSL/TLS error when connecting to 'https://x'. The site might have an invalid or expired certificate.",
    ),  # noqa: E501
    (
        "net::ERR_CERT_AUTHORITY_INVALID",
        "Certificate error when connecting to 'https://x'. The site's security certificate might be invalid.",
    ),  # noqa: E501
    (
        "net::ERR_CERT_DATE_INVALID",
        "Certificate error when connecting to 'https://x'. The site's security certificate might be invalid.",
    ),  # noqa: E501
    ("something else broke", "something else broke"),
]


@pytest.mark.parametrize(("raised", "message"), NAV_CASES)
async def test_navigate_error_messages(fake, browser, raised, message):
    await browser.get_text()
    main_page(browser).goto.side_effect = RuntimeError(raised)
    assert err(await browser.navigate(url="https://x")) == f"Error: {message}"


# ---------------------------------------------------------------- T13: naming and subsets


def test_default_names_and_attributes(fake, browser):
    assert [t.tool_name for t in browser.tools] == NAMES
    for name in NAMES:
        assert getattr(browser, name).tool_name == name


def test_include_exclude(fake):
    with BrowserTools("us-west-2", include=["navigate", "get_text"]) as b:
        assert [t.tool_name for t in b.tools] == ["navigate", "get_text"]
        assert b.execute_cdp.tool_name == "execute_cdp"
    with BrowserTools("us-west-2", exclude=["execute_cdp", "evaluate"]) as b:
        assert len(b.tools) == 20 and "execute_cdp" not in [t.tool_name for t in b.tools]
        assert b.execute_cdp.tool_name == "execute_cdp"
    for kwargs in ({"include": ["nope"]}, {"exclude": ["nope"]}, {"include": ["navigate"], "exclude": ["back"]}):
        with pytest.raises(ValueError):
            BrowserTools("us-west-2", **kwargs)


def test_invalid_subset_does_not_warn_about_cleanup(fake, caplog):
    with caplog.at_level(logging.WARNING), pytest.raises(ValueError):
        BrowserTools("us-west-2", include=["bogus"])
    gc.collect()
    assert "not closed" not in caplog.text


def test_options_are_keyword_only(fake):
    with pytest.raises(TypeError):
        BrowserTools("us-west-2", "aws.browser.v1")


def test_region_defaults_to_boto3_session(fake, monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-south-1")
    with BrowserTools() as b:
        assert b.get_client().region == "ap-south-1"


def test_agent_with_attribute_subset_shares_default_session(fake, browser):
    model = ScriptedModel(
        [("navigate", {"url": "https://example.com"})],
        [("get_text", {})],
        "The page says hello",
    )
    agent = Agent(model=model, tools=[browser.navigate, browser.get_text], callback_handler=None)
    agent("Open example.com and read it")
    results = tool_results(agent)
    assert [r["status"] for r in results] == ["success", "success"]
    assert results[1]["content"] == [{"json": {"text": "page text", "truncated": False}}]
    assert len(fake.clients) == 1
    main_page(browser).goto.assert_awaited_once_with("https://example.com")
    main_page(browser).text_content.assert_awaited_once_with("body")


# ---------------------------------------------------------------- T2: sync agent calls


def test_two_sync_agent_calls_reuse_session_and_connection(fake, browser):
    model = ScriptedModel(
        [("navigate", {"url": "https://example.com"}), ("get_text", {})],
        "first",
        [("new_tab", {"url": "https://example.org"}), ("list_tabs", {})],
        "second",
    )
    agent = Agent(model=model, tools=browser.tools, callback_handler=None)
    agent("Open https://example.com and tell me the title")
    agent("Open https://example.org in a new tab, then list the tabs")
    results = tool_results(agent)
    assert [r["status"] for r in results] == ["success"] * 4
    assert set(results[3]["content"][0]["json"]["tabs"]) == {"main", "tab_1"}
    assert len(fake.clients) == 1
    assert fake.playwright.chromium.connect_over_cdp.await_count == 1


# ---------------------------------------------------------------- T5: BrowserTools sessions


async def test_start_stop_session_and_get_client(fake, browser):
    from bedrock_agentcore.tools.integrations.playwright import PlaywrightBrowser

    assert isinstance(browser.get_client(), PlaywrightBrowser)
    await browser.start_session()
    await browser.start_session("named-session", "named")
    sessions = ok(await browser.list_browser_sessions())["sessions"]
    assert [s["session_name"] for s in sessions] == ["default", "named-session"]
    await browser.stop_session("named-session")
    await browser.stop_session()
    assert ok(await browser.list_browser_sessions())["total_sessions"] == 0
    assert all(c.stopped for c in fake.clients)


# ---------------------------------------------------------------- T14: imports


def _run(code):
    return subprocess.run(
        [sys.executable, "-c", code], cwd=REPO_ROOT, capture_output=True, text=True, check=True, timeout=60
    ).stdout.strip()


def test_core_imports_do_not_import_strands_or_playwright():
    check = "import sys; print(any(m == n or m.startswith(n + '.') for m in sys.modules for n in {names}))"
    assert _run("import bedrock_agentcore; " + check.format(names="('strands', 'playwright')")) == "False"
    assert _run("import bedrock_agentcore.tools; " + check.format(names="('strands', 'playwright')")) == "False"
    assert (
        _run("import bedrock_agentcore.tools.integrations.strands; " + check.format(names="('playwright',)")) == "False"
    )


def test_missing_playwright_gives_install_hint():
    code = (
        "import sys, asyncio; sys.modules['playwright'] = None; sys.modules['playwright.async_api'] = None\n"
        "from bedrock_agentcore.tools.integrations.strands import BrowserTools\n"
        "b = BrowserTools('us-west-2')\n"
        "print(asyncio.run(b.navigate(url='https://example.com'))['content'][0]['text'])\n"
        "b.close()"
    )
    out = _run(code)
    assert out.startswith("Error: ")
    assert "pip install 'bedrock-agentcore[strands-agents-browser]'" in out


def test_missing_strands_gives_install_hint():
    code = (
        "import sys; sys.modules['strands'] = None\n"
        "try:\n"
        "    from bedrock_agentcore.tools.integrations.strands import BrowserTools\n"
        "except ImportError as e:\n"
        "    print(e)\n"
    )
    assert "pip install 'bedrock-agentcore[strands-agents-browser]'" in _run(code)


# ---------------------------------------------------------------- T15: logs


async def test_logs_contain_no_content(fake, browser, caplog):
    caplog.set_level(logging.DEBUG)
    await browser.get_text()
    page, context = main_page(browser), context_of(browser)
    page.text_content.return_value = SECRET
    page.content.return_value = SECRET
    page.evaluate.return_value = SECRET
    context.cookies.return_value = [{"name": SECRET, "value": SECRET}]
    context.cdp.send.return_value = {"v": SECRET}
    await browser.type(selector="#i", text=SECRET)
    await browser.get_text()
    await browser.get_html()
    await browser.evaluate(script=f"'{SECRET}'")
    await browser.get_cookies()
    await browser.set_cookies(cookies=[{"name": SECRET, "value": SECRET, "url": "https://e"}])
    await browser.execute_cdp(method="X.y", params={"p": SECRET})
    await browser.network_intercept(pattern="**/api/**", capture_bodies=True)
    request = FakeRequest(url=f"https://example.com/api/{SECRET}", content_type="text/plain", body=SECRET.encode())
    response = FakeResponse(request, content_type="text/plain", body=SECRET.encode())
    loop = browser.get_client()._state.loop
    for _, handler in context.routes:
        await loop.run(handler(FakeRoute(), request))
    await loop.run(context.emit("response", response))
    await loop.run(context.emit("requestfinished", request))
    assert SECRET in json.dumps(await browser.network_intercept(action="read"))
    page.evaluate.side_effect = RuntimeError(f"ReferenceError: {SECRET}")
    await browser.evaluate(script=SECRET)
    await browser.network_intercept(action="stop")
    assert SECRET not in caplog.text
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("evaluate" in r.getMessage() and "RuntimeError" in r.getMessage() for r in warnings)


# ---------------------------------------------------------------- T16: held by an agent


def test_not_collected_while_an_agent_holds_its_tools(fake):
    browser = BrowserTools("us-west-2")
    driver_ref = weakref.ref(browser.get_client())
    agent = Agent(model=ScriptedModel("hi"), tools=browser.tools, callback_handler=None)
    del browser
    gc.collect()
    assert driver_ref() is not None
    driver_ref().close()
    del agent
    gc.collect()
    assert driver_ref() is None
