import asyncio
from datetime import datetime

import pytest

from bedrock_agentcore.tools.integrations.playwright.browser import PlaywrightBrowser

from ..fakes import FakeRequest, FakeResponse, FakeRoute

API = "**/api/**"


async def on_loop(driver, coro):
    return await driver._state.loop.run(coro)


def context_of(driver):
    return driver._state.sessions["default"].context


def main_page(driver):
    return driver._state.sessions["default"].tabs["main"]


async def hit(context, request, patterns=None):
    """Call the route handlers the way Playwright does: newest first, each falling back to the next."""
    routes = []
    for pattern, handler in reversed(list(context.routes)):
        if patterns is None or pattern in patterns:
            route = FakeRoute()
            await handler(route, request)
            routes.append(route)
    return routes


async def finish(context, request, response=None):
    if response is not None:
        await context.emit("response", response)
    await context.emit("requestfinished", request)


async def fail(context, request, failure="net::ERR_FAILED"):
    request.failure = failure
    await context.emit("requestfailed", request)


async def record(driver, request, response=None, patterns=None):
    context = context_of(driver)
    await on_loop(driver, hit(context, request, patterns))
    await on_loop(driver, finish(context, request, response))


async def read(driver, pattern=None):
    return await driver.network_intercept("read", pattern)


@pytest.fixture
async def started(driver):
    await driver.network_intercept("start", API)
    return driver


async def test_start_requires_pattern_and_empty_cases(fake, driver):
    with pytest.raises(ValueError) as e:
        await driver.network_intercept("start")
    assert str(e.value) == "pattern is required for action 'start'"
    assert await read(driver) == {"captures": {}}
    assert await driver.network_intercept("stop") == {"captures": {}}


async def test_start_and_read(fake, started):
    driver = started
    context_of(driver).route.assert_awaited_once()
    assert context_of(driver).route.await_args.args[0] == API
    request = FakeRequest(page=main_page(driver))
    await record(driver, request, FakeResponse(request))
    captures = (await read(driver))["captures"]
    info = captures[API]
    assert (info["pending"], info["remaining"], info["dropped"], info["active"]) == (0, 0, 0, True)
    [entry] = info["requests"]
    datetime.fromisoformat(entry.pop("started_at"))
    assert isinstance(entry.pop("duration_ms"), int)
    assert entry == {
        "method": "GET",
        "url": "https://example.com/api/data",
        "resource_type": "fetch",
        "status": 200,
        "status_text": "OK",
        "content_type": "application/json",
        "tab_id": "main",
        "failure": None,
        "truncated": False,
    }
    assert (await read(driver))["captures"][API]["requests"] == []


async def test_start_payload_and_restart_keeps_buffer(fake, driver):
    assert await driver.network_intercept("start", API) == {
        "pattern": API,
        "message": f"Recording requests matching {API}",
    }
    await record(driver, FakeRequest())
    await driver.network_intercept("start", API, capture_bodies=True)
    assert context_of(driver).route.await_count == 1
    request = FakeRequest(content_type="application/json", body=b'{"q": 1}')
    await record(driver, request, FakeResponse(request))
    first, second = (await read(driver))["captures"][API]["requests"]
    assert "request_body" not in first
    assert (second["request_body"], second["response_body"]) == ('{"q": 1}', '{"a": 1}')


async def test_inactive_pattern_and_pattern_limit(fake, started):
    driver = started
    for action in ("read", "stop"):
        with pytest.raises(ValueError, match=r"Active patterns: \*\*/api/\*\*"):
            await driver.network_intercept(action, "**/other/**")
    for i in range(9):
        await driver.network_intercept("start", f"**/p{i}/**")
    with pytest.raises(ValueError, match="At most 10"):
        await driver.network_intercept("start", "**/eleventh/**")


async def test_fallback_always_called_and_entry_kept_when_frame_throws(fake, started):
    driver = started
    request = FakeRequest()
    request.frame_error = RuntimeError("service worker")
    routes = await on_loop(driver, hit(context_of(driver), request))
    routes[0].fallback.assert_awaited_once()
    routes[0].fulfill.assert_not_awaited()
    routes[0].abort.assert_not_awaited()
    await on_loop(driver, finish(context_of(driver), request))
    [entry] = (await read(driver))["captures"][API]["requests"]
    assert entry["tab_id"] is None


async def test_fallback_called_when_recording_raises(fake, started, monkeypatch):
    driver = started
    network = driver._state.sessions["default"].network

    def broken(*args):
        raise RuntimeError("recording failed")

    monkeypatch.setattr(network, "_record", broken)
    routes = await on_loop(driver, hit(context_of(driver), FakeRequest()))
    routes[0].fallback.assert_awaited_once()


async def test_overlapping_patterns_both_record(fake, started):
    driver = started
    await driver.network_intercept("start", "**/data")
    await record(driver, FakeRequest())
    captures = (await read(driver))["captures"]
    assert [len(c["requests"]) for c in captures.values()] == [1, 1]


async def test_no_deadlock_with_navigate(fake, started):
    driver = started
    request = FakeRequest()

    async def goto(url):
        await hit(context_of(driver), request)
        await finish(context_of(driver), request)

    main_page(driver).goto.side_effect = goto
    await asyncio.wait_for(driver.navigate("https://example.com"), 5)
    assert len((await read(driver))["captures"][API]["requests"]) == 1


async def test_in_flight_request_returned_once_after_completion(fake, started):
    driver = started
    request = FakeRequest()
    await on_loop(driver, hit(context_of(driver), request))
    info = (await read(driver))["captures"][API]
    assert (info["requests"], info["pending"]) == ([], 1)
    await on_loop(driver, finish(context_of(driver), request))
    info = (await read(driver))["captures"][API]
    assert (len(info["requests"]), info["pending"]) == (1, 0)
    assert (await read(driver))["captures"][API]["requests"] == []


async def test_stop_returns_pending_requests_as_in_flight(fake, started):
    driver = started
    context = context_of(driver)
    request = FakeRequest(url="https://example.com/api/stream")
    await on_loop(driver, hit(context, request))
    await on_loop(driver, context.emit("response", FakeResponse(request, content_type="text/event-stream")))
    stopped = await driver.network_intercept("stop")
    info = stopped["captures"][API]
    assert (info["active"], info["pending"]) == (False, 0)
    [entry] = info["requests"]
    assert (entry["failure"], entry["status"], entry["content_type"]) == (
        "in flight at stop",
        200,
        "text/event-stream",
    )
    context.unroute.assert_awaited_once()
    assert context.routes == []
    await on_loop(driver, finish(context, request))
    assert await read(driver) == {"captures": {}}


async def test_redirect_hops_are_recorded_under_the_same_patterns(fake, started):
    driver = started
    context = context_of(driver)
    first = FakeRequest(url="https://example.com/api/old")
    await on_loop(driver, hit(context, first))
    hop = FakeRequest(url="https://example.com/new")
    hop.redirected_from = first
    await on_loop(driver, context.emit("request", hop))
    await on_loop(driver, finish(context, first, FakeResponse(first, status=302)))
    late_hop = FakeRequest(url="https://example.com/newer")
    late_hop.redirected_from = first  # first already completed
    await on_loop(driver, context.emit("request", late_hop))
    await on_loop(driver, finish(context, hop))
    await on_loop(driver, finish(context, late_hop))
    urls = [e["url"] for e in (await read(driver))["captures"][API]["requests"]]
    assert urls == ["https://example.com/api/old", "https://example.com/new", "https://example.com/newer"]


async def test_binary_bodies_are_not_read(fake, driver):
    await driver.network_intercept("start", API, capture_bodies=True)
    request = FakeRequest(method="POST", content_type="application/octet-stream", body=b"\x00\x01\x02")
    request.sizes.return_value = {"requestBodySize": 3, "responseBodySize": 1234}
    response = FakeResponse(request, content_type="image/png", body=b"png")
    await record(driver, request, response)
    [entry] = (await read(driver))["captures"][API]["requests"]
    assert (entry["request_body"], entry["response_body"]) == ("<binary, 3 bytes>", "<binary, 1234 bytes>")
    assert request.body_reads == 0
    response.body.assert_not_awaited()


async def test_request_body_judged_by_request_content_type(fake, driver):
    await driver.network_intercept("start", API, capture_bodies=True)
    request = FakeRequest(method="POST", content_type="application/x-www-form-urlencoded", body=b"a=1")
    request.sizes.return_value = {"requestBodySize": 3, "responseBodySize": 9}
    await record(driver, request, FakeResponse(request, content_type="application/pdf"))
    [entry] = (await read(driver))["captures"][API]["requests"]
    assert (entry["request_body"], entry["response_body"]) == ("a=1", "<binary, 9 bytes>")


async def test_unreadable_bodies_give_null_and_keep_the_entry(fake, driver):
    await driver.network_intercept("start", API, capture_bodies=True)
    redirect = FakeRequest()
    response = FakeResponse(redirect, status=301, content_type="text/html")
    response.body.side_effect = RuntimeError("Response body is unavailable for redirect responses")
    await record(driver, redirect, response)
    failed = FakeRequest(url="https://example.com/api/fail")
    await on_loop(driver, hit(context_of(driver), failed))
    await on_loop(driver, fail(context_of(driver), failed))
    first, second = (await read(driver))["captures"][API]["requests"]
    assert (first["status"], first["response_body"]) == (301, None)
    assert (second["failure"], second["status"], second["response_body"]) == ("net::ERR_FAILED", None, None)


async def test_budget_is_skipped_without_limit(fake, monkeypatch):
    from bedrock_agentcore.tools.integrations.playwright import browser as module

    driver = PlaywrightBrowser("us-west-2", max_content_chars=None)
    try:
        await driver.network_intercept("start", API)
        for i in range(3):
            await record(driver, FakeRequest(url=f"https://example.com/api/{i}"))
        dumps = []
        monkeypatch.setattr(module.json, "dumps", lambda *a, **k: dumps.append(1) or "")
        assert len((await read(driver))["captures"][API]["requests"]) == 3
        assert dumps == []
    finally:
        driver.close()


async def test_long_fields_are_cut(fake, driver):
    await driver.network_intercept("start", API, capture_bodies=True)
    request = FakeRequest(url="https://example.com/api/" + "u" * 3000)
    await record(driver, request, FakeResponse(request, content_type="text/plain", body=b"b" * 2500))
    [entry] = (await read(driver))["captures"][API]["requests"]
    assert entry["truncated"] is True
    assert entry["url"].endswith("... [truncated 1024 chars]")
    assert entry["response_body"] == "b" * 2000 + "... [truncated 500 chars]"


async def test_buffer_evicts_oldest_and_counts_dropped(fake, tmp_path):
    driver = PlaywrightBrowser("us-west-2", max_content_chars=None)
    try:
        await driver.network_intercept("start", API)
        for i in range(205):
            await record(driver, FakeRequest(url=f"https://example.com/api/{i}"))
        info = (await read(driver))["captures"][API]
        assert (len(info["requests"]), info["dropped"]) == (200, 5)
        assert info["requests"][0]["url"].endswith("/api/5")
        assert (await read(driver))["captures"][API]["dropped"] == 0
    finally:
        driver.close()


async def test_budget_returns_at_least_one_entry_across_all_patterns(fake):
    driver = PlaywrightBrowser("us-west-2", max_content_chars=800)
    try:
        await driver.network_intercept("start", API)
        await driver.network_intercept("start", "**/data")
        for i in range(3):
            await record(driver, FakeRequest(url=f"https://example.com/api/data?{i}"))
        info = (await read(driver))["captures"]
        assert [len(c["requests"]) for c in info.values()] == [2, 0]
        assert [c["remaining"] for c in info.values()] == [1, 3]

        driver.max_content_chars = 10
        info = (await read(driver))["captures"]
        assert [len(c["requests"]) for c in info.values()] == [1, 0]
        assert [c["remaining"] for c in info.values()] == [0, 3]

        stopped = (await driver.network_intercept("stop"))["captures"]
        assert [len(c["requests"]) for c in stopped.values()] == [0, 1]
        assert [(c["remaining"], c["dropped"]) for c in stopped.values()] == [(0, 0), (0, 2)]
    finally:
        driver.close()


async def test_single_entry_over_budget_has_its_bodies_cut(fake):
    driver = PlaywrightBrowser("us-west-2", max_content_chars=600)
    try:
        await driver.network_intercept("start", API, capture_bodies=True)
        request = FakeRequest()
        await record(driver, request, FakeResponse(request, content_type="text/plain", body=b"x" * 1500))
        payload = await read(driver)
        [entry] = payload["captures"][API]["requests"]
        assert entry["truncated"] is True
        assert "... [truncated " in entry["response_body"]
        assert len(entry["response_body"]) < 600
    finally:
        driver.close()


async def test_entries_completing_during_read_or_stop_are_returned_once(fake, driver):
    await driver.network_intercept("start", API, capture_bodies=True)
    context = context_of(driver)
    request = FakeRequest()
    response = FakeResponse(request)
    reading, release = asyncio.Event(), asyncio.Event()

    async def slow_body():
        reading.set()
        await release.wait()
        return b"{}"

    response.body.side_effect = slow_body
    await on_loop(driver, hit(context, request))
    completion = asyncio.ensure_future(on_loop(driver, finish(context, request, response)))
    await on_loop(driver, reading.wait())
    info = (await read(driver))["captures"][API]
    assert (info["requests"], info["pending"]) == ([], 1)
    await on_loop(driver, _set(release))
    await completion
    assert len((await read(driver))["captures"][API]["requests"]) == 1

    second = FakeRequest()
    second_response = FakeResponse(second)
    reading.clear()
    release.clear()
    second_response.body.side_effect = slow_body
    await on_loop(driver, hit(context, second))
    completion = asyncio.ensure_future(on_loop(driver, finish(context, second, second_response)))
    await on_loop(driver, reading.wait())
    [entry] = (await driver.network_intercept("stop"))["captures"][API]["requests"]
    assert entry["failure"] == "in flight at stop"
    await on_loop(driver, _set(release))
    await completion
    assert await read(driver) == {"captures": {}}


async def _set(event):
    event.set()


async def test_dropped_connection_discards_buffers(fake, started):
    driver = started
    await record(driver, FakeRequest())
    network = driver._state.sessions["default"].network
    fake.browsers[0].connected = False
    with pytest.raises(RuntimeError, match="lost its connection"):
        await read(driver)
    assert (network.captures, network.pending) == ({}, {})
    assert (await read(driver)) == {"captures": {}}  # a new default session records nothing


async def test_closing_session_discards_buffers(fake, started):
    driver = started
    await record(driver, FakeRequest())
    context = context_of(driver)
    network = driver._state.sessions["default"].network
    context.unroute.side_effect = lambda *_: asyncio.sleep(3600)  # unroute can hang on a stuck page
    await asyncio.wait_for(driver.close_browser_session(), 2)
    context.unroute.assert_not_called()  # closing the browser removes the routes (R12)
    assert (network.captures, network.pending) == ({}, {})


# ---------------------------------------------------------------- spec 1c413ac: T11 additions


async def hang(*_args, **_kwargs):
    await asyncio.sleep(3600)


async def test_closing_a_tab_returns_its_pending_requests(fake, started):
    driver = started
    await driver.new_tab("other")
    other = driver._state.sessions["default"].tabs["other"]
    await on_loop(driver, hit(context_of(driver), FakeRequest(page=other)))
    assert (await read(driver))["captures"][API]["pending"] == 1
    await driver.close_tab("other")
    info = (await read(driver))["captures"][API]
    assert [(e["tab_id"], e["failure"]) for e in info["requests"]] == [("other", "tab closed")]
    assert info["pending"] == 0


async def test_stop_with_a_hanging_unroute_still_stops_the_pattern(fake, started, monkeypatch):
    from bedrock_agentcore.tools.integrations.playwright import browser as module

    monkeypatch.setattr(module, "_STEP_TIMEOUT_SECONDS", 0.2)
    driver = started
    context_of(driver).unroute.side_effect = hang
    await asyncio.wait_for(driver.network_intercept("stop", API), 2)
    assert await read(driver) == {"captures": {}}


async def test_start_cancelled_by_the_action_limit_removes_its_route(fake, tmp_path):
    driver = PlaywrightBrowser("us-west-2", screenshot_dir=tmp_path, action_timeout_seconds=0.2)
    try:
        await driver.get_text()
        context = context_of(driver)

        async def route_then_hang(pattern, handler):
            context.routes.append((pattern, handler))
            await asyncio.sleep(3600)

        context.route.side_effect = route_then_hang
        with pytest.raises(RuntimeError, match="network_intercept timed out"):
            await driver.network_intercept("start", API)
        assert context.routes == []  # unrouted
        assert driver._state.sessions["default"].network.captures == {}
    finally:
        driver.close()


async def test_zero_byte_and_missing_bodies(fake, driver):
    await driver.network_intercept("start", API, capture_bodies=True)
    empty = FakeRequest(method="POST", page=main_page(driver), content_type="application/octet-stream", body=b"")
    await record(driver, empty)
    get = FakeRequest(page=main_page(driver))  # no body, no Content-Type
    await record(driver, get, FakeResponse(get, content_type=None, body=b""))
    first, second = (await read(driver))["captures"][API]["requests"]
    assert first["request_body"] == "<binary, 0 bytes>"
    assert (second["request_body"], second["response_body"]) == (None, None)


async def test_read_serialises_each_entry_once(fake, started, monkeypatch):
    from bedrock_agentcore.tools.integrations.playwright import browser as module

    driver = started
    for i in range(60):
        await record(driver, FakeRequest(url=f"https://example.com/api/{i}", page=main_page(driver)))
    calls = []
    dumps = module.json.dumps
    monkeypatch.setattr(module.json, "dumps", lambda *a, **k: calls.append(1) or dumps(*a, **k))
    assert len((await read(driver))["captures"][API]["requests"]) == 60
    assert len(calls) <= 60 + 2  # linear, not one full re-serialisation per entry
