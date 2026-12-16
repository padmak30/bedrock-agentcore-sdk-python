"""Integration tests for the Strands browser tools against a real AgentCore Browser.

Run with: uv run pytest tests_integ/tools/integrations/strands -xvs
"""

import os
import uuid

import boto3
import pytest
from strands import Agent

from bedrock_agentcore.tools.browser_client import BrowserClient
from bedrock_agentcore.tools.integrations.strands import BrowserTools

REGION = os.environ.get("BEDROCK_TEST_REGION", "us-west-2")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(boto3.Session().get_credentials() is None, reason="AWS credentials required"),
]


def _session_ids(browser):
    return {s.client.session_id for s in browser.get_client()._state.sessions.values()}


def _ready_session_ids():
    client, ids, token = BrowserClient(REGION), set(), None
    while True:
        page = client.list_sessions(browser_id="aws.browser.v1", status="READY", max_results=100, next_token=token)
        ids |= {item["sessionId"] for item in page["items"]}
        token = page.get("nextToken")
        if not token:
            return ids


def _assert_stopped(session_ids):
    assert session_ids.isdisjoint(_ready_session_ids())


def _ok(result):
    assert result["status"] == "success", result
    return result["content"][0]["json"]


def test_usage_snippet():
    with BrowserTools(region=REGION, session_timeout_seconds=900) as browser:
        agent = Agent(tools=browser.tools, callback_handler=None)
        agent("Open https://example.com and tell me the title")
        page = browser.get_client()._state.sessions["default"].tabs["main"]
        assert "example.com" in page.url  # checks what the tools did, not the model's wording
        agent("Open https://example.org in a new tab, then list the tabs")
        session_ids = _session_ids(browser)
    assert session_ids
    _assert_stopped(session_ids)


async def test_every_tool(tmp_path):
    named = f"integ-{uuid.uuid4().hex[:12]}"
    async with BrowserTools(region=REGION, screenshot_dir=tmp_path, session_timeout_seconds=900) as b:
        _ok(await b.network_intercept(action="start", pattern="https://example.com/**", capture_bodies=True))
        assert _ok(await b.navigate(url="https://example.com"))["title"] == "Example Domain"
        captured = _ok(await b.network_intercept(action="read"))["captures"]["https://example.com/**"]["requests"]
        page_request = next(e for e in captured if e["resource_type"] == "document")
        assert page_request["status"] == 200 and "Example Domain" in page_request["response_body"]

        assert _ok(await b.get_text())["text"].strip()
        assert "<title>Example Domain</title>" in _ok(await b.get_html())["html"]
        assert _ok(await b.evaluate(script="document.title"))["result"] == "Example Domain"
        assert _ok(await b.evaluate(script="return 1 + 1"))["wrapped"] is True
        assert os.path.exists(_ok(await b.screenshot(path="page.png"))["path"])
        assert _ok(await b.execute_cdp(method="Browser.getVersion"))["result"]["product"]
        _ok(await b.refresh())
        _ok(
            await b.evaluate(
                script="document.body.innerHTML += '<input id=integ-q><a id=integ-next href=\"#clicked\">next</a>'"
            )
        )
        _ok(await b.type(selector="#integ-q", text="hello"))
        _ok(await b.type(selector="#integ-q", text="!", clear=False, delay=10))
        assert _ok(await b.evaluate(script="document.querySelector('#integ-q').value"))["result"] == "hello!"
        _ok(await b.press_key(key="Enter"))
        _ok(await b.click(selector="#integ-next"))
        assert _ok(await b.evaluate(script="location.hash"))["result"] == "#clicked"
        _ok(await b.back())
        _ok(await b.forward())
        _ok(await b.set_cookies(cookies=[{"name": "integ", "value": "1", "url": "https://example.com"}]))
        assert any(c["name"] == "integ" for c in _ok(await b.get_cookies(urls=["https://example.com"]))["cookies"])
        assert _ok(await b.new_tab(tab_id="second", url="https://example.com"))["tab_id"] == "second"
        assert set(_ok(await b.list_tabs())["tabs"]) == {"main", "second"}
        _ok(await b.switch_tab(tab_id="main"))
        assert _ok(await b.close_tab(tab_id="second"))["active_tab_id"] == "main"
        _ok(await b.network_intercept(action="stop"))

        _ok(await b.init_browser_session(session_name=named, description="integration test"))
        _ok(await b.navigate(url="https://example.com", session_name=named))
        sessions = _ok(await b.list_browser_sessions())["sessions"]
        assert {s["session_name"] for s in sessions} == {"default", named}
        session_ids = _session_ids(b)
        _ok(await b.close_browser_session(session_name=named))
    _assert_stopped(session_ids)
