import asyncio
import gc
import logging
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
import warnings
import weakref
from datetime import datetime, timezone
from pathlib import Path

import pytest

from bedrock_agentcore.tools.integrations.playwright import browser as browser_module
from bedrock_agentcore.tools.integrations.playwright.browser import PlaywrightBrowser

from ..fakes import FakeBrowser, FakeContext, FakePage, FakeTimeoutError

REPO_ROOT = Path(__file__).resolve().parents[5]


def session(driver, name="default"):
    return driver._state.sessions[name]


async def on_loop(driver, coro):
    return await driver._state.loop.run(coro)


def page(driver, tab="main", name="default"):
    return session(driver, name).tabs[tab]


# ---------------------------------------------------------------- T2 / T3 / T4: loop and concurrency


def test_consecutive_asyncio_run_calls_reuse_one_session(fake, driver):
    asyncio.run(driver.navigate("https://example.com"))
    asyncio.run(driver.get_text())
    assert len(fake.clients) == 1
    assert fake.playwright.chromium.connect_over_cdp.await_count == 1


async def test_concurrent_calls_on_fresh_instance_create_one_session(fake, driver):
    await asyncio.gather(*(driver.navigate(f"https://example.com/{i}") for i in range(5)))
    assert len(fake.clients) == 1
    assert fake.playwright.chromium.connect_over_cdp.await_count == 1


async def test_calls_on_two_sessions_overlap(fake, driver):
    await driver.navigate("https://example.com")
    await driver.init_browser_session("second-session", "other")
    other_ran = asyncio.Event()  # set on the driver loop by session two

    async def wait_for_other(url):
        await other_ran.wait()

    async def run_other(selector):
        other_ran.set()
        return "text"

    page(driver).goto.side_effect = wait_for_other
    page(driver, name="second-session").text_content.side_effect = run_other
    blocked = asyncio.ensure_future(driver.navigate("https://example.com/slow"))
    await asyncio.wait_for(driver.get_text(session_name="second-session"), 5)
    await asyncio.wait_for(blocked, 5)


async def test_calls_on_one_session_are_serialised(fake, driver):
    await driver.navigate("https://example.com")
    s = session(driver)
    events = []
    goto_started, release, second_waiting = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class ObservedLock(asyncio.Lock):
        async def acquire(self):
            if self.locked():
                second_waiting.set()
            return await super().acquire()

    async def slow_goto(url):
        events.append("goto start")
        goto_started.set()
        await release.wait()
        events.append("goto end")

    async def text(selector):
        events.append("text")
        return "x"

    async def setup():
        s.lock = ObservedLock()

    await on_loop(driver, setup())
    page(driver).goto.side_effect = slow_goto
    page(driver).text_content.side_effect = text
    first = asyncio.ensure_future(driver.navigate("https://example.com/slow"))
    await on_loop(driver, goto_started.wait())
    second = asyncio.ensure_future(driver.get_text())
    await on_loop(driver, second_waiting.wait())
    await on_loop(driver, _release(release))
    await asyncio.gather(first, second)
    assert events == ["goto start", "goto end", "text"]


async def _release(event):
    event.set()


async def test_loop_thread_is_lazy_named_daemon_and_boto3_runs_elsewhere(fake, driver):
    assert driver._state.loop.thread is None
    assert not any(t.name == "bedrock-agentcore-browser-loop" for t in threading.enumerate())
    await driver.navigate("https://example.com")
    await driver.close_browser_session()
    loop_thread = driver._state.loop.thread
    assert loop_thread.name == "bedrock-agentcore-browser-loop"
    assert loop_thread.daemon
    client = fake.clients[0]
    used = [client.init_thread, *client.threads]
    assert len(used) == 4  # constructor, start, generate_ws_headers, stop
    for thread in used:
        assert thread is not threading.current_thread()
        assert thread is not loop_thread


# ---------------------------------------------------------------- T5: sessions


async def test_default_session_is_lazy_and_close_does_not_create_it(fake, driver):
    assert (await driver.close_browser_session())["message"] == "Closed session default"
    await driver.stop_session()
    assert await driver.list_browser_sessions() == {"sessions": [], "total_sessions": 0}
    assert fake.clients == []
    await driver.get_text()
    assert list(driver._state.sessions) == ["default"]


@pytest.mark.parametrize("name", ["short", "Upper-case-name", "a" * 37, "under_score_name", "", "abcdefghij\n"])
async def test_session_name_rules(fake, driver, name):
    with pytest.raises(ValueError, match="10-36"):
        await driver.init_browser_session(name, "d")
    assert fake.clients == []


async def test_duplicate_and_unknown_sessions(fake, driver):
    assert await driver.init_browser_session("my-session-1", "first") == {
        "session_name": "my-session-1",
        "description": "first",
    }
    with pytest.raises(ValueError, match="already exists"):
        await driver.init_browser_session("my-session-1", "again")
    with pytest.raises(ValueError, match="not found"):
        await driver.navigate("https://example.com", session_name="missing-session")
    assert len(fake.clients) == 1


async def test_session_creation(fake, tmp_path):
    driver = PlaywrightBrowser(
        "eu-west-1",
        identifier="custom-browser",
        session_timeout_seconds=900,
        start_options={"viewport": {"width": 800, "height": 600}},
    )
    try:
        await driver.init_browser_session("my-session-1", "desc")
    finally:
        driver.close()
    client = fake.clients[0]
    assert (client.region, client.integration_source) == ("eu-west-1", "strands")
    assert client.start_kwargs == {
        "identifier": "custom-browser",
        "name": "my-session-1",
        "session_timeout_seconds": 900,
        "viewport": {"width": 800, "height": 600},
    }
    fake.playwright.chromium.connect_over_cdp.assert_awaited_once_with(
        "wss://example/automation", headers={"Authorization": "sig"}
    )


async def test_session_reuses_first_page_or_opens_one(fake, driver):
    await driver.get_text()
    context = fake.browsers[0].contexts[0]
    assert page(driver) is context.pages[0]
    context.new_page.assert_not_awaited()

    fake.next_browsers = [FakeBrowser(FakeContext(page_count=0))]
    await driver.init_browser_session("empty-session", "d")
    context = fake.browsers[1].contexts[0]
    context.new_page.assert_awaited_once()
    assert list(session(driver, "empty-session").tabs) == ["main"]


async def test_no_browser_context_is_an_error_and_stops_the_session(fake, driver):
    fake.next_browsers = [FakeBrowser(contexts=[])]
    with pytest.raises(RuntimeError, match="no browser context"):
        await driver.navigate("https://example.com")
    assert fake.clients[0].stopped
    assert driver._state.sessions == {}


async def test_close_session_order_and_failures(fake, driver):
    await driver.init_browser_session("first-session", "a")
    await driver.init_browser_session("other-session", "b")
    first_browser = fake.browsers[0]
    await driver.close_browser_session("first-session")
    assert fake.events == [("browser_close", first_browser), ("stop", fake.clients[0])]

    fake.browsers[1].close.side_effect = RuntimeError("cdp gone")
    await driver.init_browser_session("third-session", "c")
    fake.browsers[2].close.side_effect = RuntimeError("cdp gone")
    await driver.close_browser_session("third-session")
    assert fake.clients[2].stopped
    assert set(driver._state.sessions) == {"other-session"}
    assert not fake.clients[1].stopped


async def test_start_and_stop_session(fake, driver):
    await driver.start_session()
    await driver.start_session("named-session", "named")
    assert set(driver._state.sessions) == {"default", "named-session"}
    with pytest.raises(ValueError, match="already exists"):
        await driver.start_session()
    await driver.stop_session("named-session")
    await driver.stop_session()
    assert driver._state.sessions == {}
    assert all(c.stopped for c in fake.clients)


# ---------------------------------------------------------------- T6: tabs


async def test_tabs(fake, driver):
    tabs = await driver.list_tabs()
    assert tabs == {"tabs": {"main": {"url": "about:blank", "title": "Title", "active": True}}}
    created = await driver.new_tab()
    assert created == {"tab_id": "tab_1", "message": "Created tab tab_1 and made it active"}
    await driver.close_tab()
    assert (await driver.new_tab())["tab_id"] == "tab_2"  # ids never repeat


async def test_generated_ids_skip_caller_chosen_ids(fake, driver):
    await driver.new_tab("tab_2")
    popup = await on_loop(driver, fake.browsers[0].contexts[0].open_popup())
    s = session(driver)
    assert s.tab_id_of(popup) == "tab_3"
    assert list(s.tabs) == ["main", "tab_2", "tab_3"]
    assert s.active_tab_id == "tab_2"


async def test_new_tab_with_failing_url_leaves_no_tab(fake, driver):
    await driver.get_text()
    fake.browsers[0].contexts[0].new_page.side_effect = None

    async def failing_page():
        new = FakePage(fake.browsers[0].contexts[0])
        new.goto.side_effect = RuntimeError("net::ERR_NAME_NOT_RESOLVED")
        return new

    fake.browsers[0].contexts[0].new_page.side_effect = failing_page
    with pytest.raises(RuntimeError, match="Could not resolve domain"):
        await driver.new_tab("docs", url="https://nope.invalid")
    s = session(driver)
    assert (list(s.tabs), s.active_tab_id) == (["main"], "main")


async def test_popups_are_tracked_but_not_activated(fake, driver):
    await driver.get_text()
    context = fake.browsers[0].contexts[0]
    popup = await on_loop(driver, context.open_popup("https://popup"))
    s = session(driver)
    assert s.tab_id_of(popup) == "tab_1"
    assert s.active_tab_id == "main"


async def test_externally_closed_pages_are_removed_and_active_moves(fake, driver):
    await driver.new_tab("first")
    await driver.new_tab("second")
    await driver.switch_tab("second")
    await on_loop(driver, page(driver, "second").close())
    s = session(driver)
    assert list(s.tabs) == ["main", "first"]
    assert s.active_tab_id == "first"


async def test_close_last_tab_is_an_error_and_reopens_after_all_close(fake, driver):
    await driver.get_text()
    with pytest.raises(ValueError, match="last tab"):
        await driver.close_tab()
    old_main = page(driver)
    await on_loop(driver, old_main.close())
    assert session(driver).tabs == {}
    await driver.navigate("https://example.com")
    assert page(driver) is not old_main
    page(driver).goto.assert_awaited_once_with("https://example.com")


@pytest.mark.parametrize(
    "call",
    [
        lambda d: d.new_tab(),
        lambda d: d.switch_tab("main"),
        lambda d: d.get_cookies(),
        lambda d: d.set_cookies([{"name": "a", "value": "b", "url": "https://e"}]),
        lambda d: d.network_intercept("start", "**"),
    ],
)
async def test_every_action_reopens_main_after_all_tabs_close(fake, driver, call):
    await driver.get_text()
    await on_loop(driver, page(driver).close())
    await call(driver)
    assert list(session(driver).tabs)[0] == "main"
    assert (await driver.switch_tab("main"))["tab_id"] == "main"


async def test_new_tab_duplicate_and_url(fake, driver):
    with pytest.raises(ValueError, match="already exists"):
        await driver.new_tab("main")
    await driver.new_tab("docs", url="https://example.com/docs")
    page(driver, "docs").goto.assert_awaited_once_with("https://example.com/docs")
    page(driver, "docs").wait_for_load_state.assert_awaited_once_with("networkidle")


async def test_switch_tab(fake, driver):
    await driver.new_tab("other")
    with pytest.raises(ValueError, match="Available tabs: main, other"):
        await driver.switch_tab("nope")
    page(driver).bring_to_front.side_effect = RuntimeError("no focus")
    assert await driver.switch_tab("main") == {"tab_id": "main", "url": "about:blank"}
    assert session(driver).active_tab_id == "main"


async def test_close_tab_defaults_to_active(fake, driver):
    await driver.new_tab("other")
    assert await driver.close_tab() == {"closed_tab_id": "other", "active_tab_id": "main"}


async def test_list_tabs_per_tab_errors(fake, driver):
    await driver.new_tab("other")
    page(driver, "other").title.side_effect = RuntimeError("target closed")
    tabs = (await driver.list_tabs())["tabs"]
    assert tabs["other"] == {"url": "about:blank", "error": "target closed"}
    assert tabs["main"]["active"] is False


async def test_list_tabs_with_an_unresponsive_tab(fake, driver, monkeypatch):
    monkeypatch.setattr(browser_module, "_TITLE_TIMEOUT_SECONDS", 0.1)
    await driver.new_tab("stuck")
    page(driver, "stuck").title.side_effect = hang
    tabs = (await driver.list_tabs())["tabs"]
    assert tabs["stuck"] == {"url": "about:blank", "error": "tab is unresponsive"}
    assert tabs["main"] == {"url": "about:blank", "title": "Title", "active": False}


# ---------------------------------------------------------------- T7: dropped connection


LOST_DEFAULT = (
    "Session 'default' lost its connection to the browser and was closed. The next call starts a new default session."
)


async def test_drop_closes_the_default_session_and_the_next_call_starts_a_new_one(fake, driver):
    await driver.get_text()
    fake.browsers[0].connected = False
    with pytest.raises(RuntimeError) as e:
        await driver.navigate("https://example.com")
    assert str(e.value) == LOST_DEFAULT
    assert fake.events == [("browser_close", fake.browsers[0]), ("stop", fake.clients[0])]
    assert fake.clients[0].stopped and driver._state.sessions == {}
    assert fake.playwright.chromium.connect_over_cdp.await_count == 1  # no reconnect, no replacement
    await driver.navigate("https://example.com")
    assert len(fake.clients) == 2 and fake.playwright.chromium.connect_over_cdp.await_count == 2


async def test_drop_closes_a_named_session_and_later_calls_get_not_found(fake, driver):
    await driver.init_browser_session("named-session", "n")
    fake.browsers[0].connected = False
    with pytest.raises(RuntimeError) as e:
        await driver.get_text(session_name="named-session")
    assert str(e.value) == (
        "Session 'named-session' lost its connection to the browser and was closed. "
        "Create a new session with init_browser_session."
    )
    assert fake.clients[0].stopped
    with pytest.raises(ValueError, match="not found"):
        await driver.get_text(session_name="named-session")
    assert len(fake.clients) == 1


async def test_drop_during_an_action_fails_it_and_the_next_action_reports_it(fake, driver):
    await driver.get_text()

    async def drop(*_args):
        fake.browsers[0].connected = False
        raise RuntimeError("Target page, context or browser has been closed")

    page(driver).text_content.side_effect = drop
    with pytest.raises(RuntimeError) as e:  # reported by the failing call itself
        await driver.get_text()
    assert str(e.value) == LOST_DEFAULT and fake.clients[0].stopped
    assert driver._state.sessions == {}


async def test_slow_close_after_a_drop_still_returns_the_r13_error(fake, timed):
    await timed.get_text()
    fake.on_stop = lambda client: time.sleep(0.6)  # longer than the 0.2 s action limit
    fake.browsers[0].connected = False
    with pytest.raises(RuntimeError) as e:
        await timed.get_text()
    assert str(e.value) == LOST_DEFAULT
    for _ in range(50):  # the close is shielded, so it finishes after the call returned
        if fake.clients[0].stopped:
            break
        await asyncio.sleep(0.05)
    assert [event for event in fake.events if event[0] == "stop"] == [("stop", fake.clients[0])]
    assert fake.clients[0].stopped and timed._state.sessions == {}


async def test_cdp_session_for_a_tab_closed_meanwhile_is_not_kept(fake, driver):
    await driver.get_text()
    release = asyncio.Event()
    context = fake.browsers[0].contexts[0]
    opened = context.new_cdp_session.side_effect

    async def slow(p):
        await release.wait()
        return opened(p)

    context.new_cdp_session.side_effect = slow
    await driver.new_tab("x")
    new = page(driver, "x")
    await driver.close_tab("x")
    await on_loop(driver, _release(release))
    await on_loop(driver, asyncio.sleep(0))
    assert new not in session(driver).cdp_sessions


async def test_failing_cdp_session_when_a_tab_is_added_does_not_fail_the_action(fake, driver, caplog):
    await driver.get_text()
    fake.browsers[0].contexts[0].new_cdp_session.side_effect = RuntimeError("cdp")
    assert (await driver.new_tab("search"))["tab_id"] == "search"
    await on_loop(driver, asyncio.sleep(0))  # the page handler opens it in its own task
    assert page(driver, "search") not in session(driver).cdp_sessions
    assert "Failed to open a CDP session" in caplog.text


async def test_every_tab_keeps_a_cdp_session(fake, driver):
    await driver.new_tab("search")
    popup = await on_loop(driver, fake.browsers[0].contexts[0].open_popup())
    await on_loop(driver, asyncio.sleep(0))
    s = session(driver)
    assert set(s.cdp_sessions) == {page(driver), page(driver, "search"), popup}
    await on_loop(driver, popup.close())
    assert popup not in s.cdp_sessions


# ---------------------------------------------------------------- T17: timeouts


async def hang(*_args, **_kwargs):
    await asyncio.sleep(3600)


TIMEOUT_MESSAGE = (
    "get_text timed out after 0.2 s; the page may be unresponsive. Try close_tab or close_browser_session."
)


@pytest.fixture
def timed(fake, tmp_path):
    driver = PlaywrightBrowser("us-west-2", screenshot_dir=tmp_path, action_timeout_seconds=0.2)
    yield driver
    driver.close()


async def test_hung_action_times_out_and_interrupts_the_active_tab(fake, timed):
    await timed.new_tab("search")
    hung = page(timed, "search")
    hung.text_content.side_effect = hang
    context = fake.browsers[0].contexts[0]
    sessions_opened = context.new_cdp_session.await_count
    with pytest.raises(RuntimeError) as e:
        await timed.get_text()
    assert str(e.value) == TIMEOUT_MESSAGE
    assert context.cdp_calls == [(hung, "Runtime.terminateExecution")]
    assert context.new_cdp_session.await_count == sessions_opened  # uses the session kept since the tab was added
    hung.text_content.side_effect = None
    assert (await timed.get_text())["text"] == "page text"  # lock released, tab and session still open
    assert not hung.closed and not fake.clients[0].stopped and list(timed._state.sessions) == ["default"]


async def test_wait_for_the_session_lock_counts_towards_the_timeout(fake, timed):
    await timed.get_text()
    release = asyncio.Event()

    async def hold():
        async with session(timed).lock:
            await release.wait()

    holder = asyncio.run_coroutine_threadsafe(hold(), timed._state.loop.loop)
    with pytest.raises(RuntimeError, match="get_text timed out"):
        await timed.get_text()
    timed._state.loop.loop.call_soon_threadsafe(release.set)
    holder.result(5)


async def test_tab_without_kept_cdp_session_is_skipped(fake, timed):
    await timed.get_text()
    session(timed).cdp_sessions.clear()
    page(timed).text_content.side_effect = hang
    context = fake.browsers[0].contexts[0]
    opened = context.new_cdp_session.await_count
    with pytest.raises(RuntimeError, match="get_text timed out"):
        await timed.get_text()
    assert context.cdp_calls == [] and context.new_cdp_session.await_count == opened


@pytest.mark.parametrize("failure", [RuntimeError("cdp"), "hang"])
async def test_failing_or_hanging_interrupt_does_not_change_the_result(fake, timed, monkeypatch, failure):
    monkeypatch.setattr(browser_module, "_CDP_TIMEOUT_SECONDS", 0.2)
    await timed.get_text()
    page(timed).text_content.side_effect = hang
    fake.browsers[0].contexts[0].cdp.send.side_effect = hang if failure == "hang" else failure
    started = asyncio.get_running_loop().time()
    with pytest.raises(RuntimeError) as e:
        await timed.get_text()
    assert str(e.value) == TIMEOUT_MESSAGE
    assert asyncio.get_running_loop().time() - started < 2


async def test_session_tools_and_close_tab_are_not_limited(fake, timed):
    fake.on_start = lambda _client: time.sleep(0.4)
    await timed.init_browser_session("slow-session", "slow")
    await timed.new_tab("extra", session_name="slow-session")

    async def slow_close():
        await asyncio.sleep(0.4)

    page(timed, "extra", "slow-session").close.side_effect = slow_close
    await timed.close_tab("extra", session_name="slow-session")
    fake.browsers[0].close.side_effect = slow_close
    page(timed, name="slow-session").text_content.side_effect = hang
    pending = asyncio.ensure_future(timed.get_text(session_name="slow-session"))
    await asyncio.sleep(0.05)
    assert (await timed.list_browser_sessions())["total_sessions"] == 1  # while the session is busy
    await timed.close_browser_session("slow-session")
    with pytest.raises(RuntimeError, match="timed out"):
        await pending


@pytest.mark.parametrize(("limit", "limited"), [(None, False), (0.1, True)])
async def test_no_limit_when_timeout_is_none(fake, tmp_path, limit, limited):
    with PlaywrightBrowser("us-west-2", screenshot_dir=tmp_path, action_timeout_seconds=limit) as driver:
        await driver.get_text()

        async def slow(*_args):
            await asyncio.sleep(0.3)
            return "late"

        page(driver).text_content.side_effect = slow
        if limited:
            with pytest.raises(RuntimeError, match="timed out"):
                await driver.get_text()
        else:
            assert (await driver.get_text())["text"] == "late"


# ---------------------------------------------------------------- cancellation


async def test_cancelled_call_during_start_does_not_leak_the_session(fake, driver):
    started, release = threading.Event(), threading.Event()
    fake.on_start = lambda client: (started.set(), release.wait(5))
    call = asyncio.ensure_future(driver.navigate("https://example.com"))
    assert await asyncio.to_thread(started.wait, 5)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    release.set()
    await driver.get_text()  # the cancelled creation finished and registered the session
    assert len(fake.clients) == 1
    await asyncio.to_thread(driver.close)
    assert fake.clients[0].stopped


async def test_close_during_slow_start_still_stops_the_session(fake, driver, monkeypatch):
    monkeypatch.setattr(browser_module, "CLEANUP_TIMEOUT_SECONDS", 0.2)
    started, release, stopped = threading.Event(), threading.Event(), threading.Event()
    fake.on_start = lambda client: (started.set(), release.wait(5))
    fake.on_stop = lambda client: stopped.set()
    call = asyncio.ensure_future(driver.navigate("https://example.com"))
    assert await asyncio.to_thread(started.wait, 5)
    await asyncio.to_thread(driver.close)  # gives up waiting for the start
    release.set()
    assert await asyncio.to_thread(stopped.wait, 5)
    assert fake.clients[0].stopped
    with pytest.raises(RuntimeError, match="closed"):
        await call


async def test_start_overlapping_close_does_not_connect(fake, driver):
    fake.on_start = lambda client: setattr(driver._state, "closing", True)  # close() begins during start
    with pytest.raises(RuntimeError, match="closed"):
        await driver.start_session("integ-session-01")
    assert fake.clients[0].stopped
    fake.playwright.chromium.connect_over_cdp.assert_not_awaited()
    assert driver._state.sessions == {} and driver._state.creating == {}


async def test_creating_one_session_does_not_block_other_sessions(fake, driver):
    started, release = threading.Event(), threading.Event()
    fake.on_start = lambda client: (started.set(), release.wait(5)) if client is fake.clients[0] else None
    slow = asyncio.ensure_future(driver.init_browser_session("slow-session", "slow"))
    assert await asyncio.to_thread(started.wait, 5)
    with pytest.raises(ValueError, match="already exists"):  # a session being created already exists
        await asyncio.wait_for(driver.init_browser_session("slow-session", "again"), 2)
    await asyncio.wait_for(driver.init_browser_session("other-session", "other"), 2)
    await asyncio.wait_for(driver.close_browser_session("other-session"), 2)
    await asyncio.wait_for(driver.get_text(), 2)  # the default session is created meanwhile too
    assert not slow.done()
    release.set()
    await slow
    assert sorted(driver._state.sessions) == ["default", "slow-session"]
    assert len(fake.clients) == 3


async def test_close_stops_a_session_still_being_created(fake, driver):
    started, release = threading.Event(), threading.Event()
    fake.on_start = lambda client: (started.set(), release.wait(5))
    call = asyncio.ensure_future(driver.get_text())
    assert await asyncio.to_thread(started.wait, 5)
    closing = asyncio.ensure_future(asyncio.to_thread(driver.close))
    await asyncio.sleep(0.1)
    release.set()
    await closing
    with pytest.raises(RuntimeError, match="closed"):
        await call
    assert fake.clients[0].stopped and driver._state.sessions == {}


async def test_session_created_during_a_slow_close_is_still_stopped(fake, driver, monkeypatch):
    monkeypatch.setattr(browser_module, "CLEANUP_TIMEOUT_SECONDS", 1)
    await driver.init_browser_session("other-session", "other")
    fake.browsers[0].close.side_effect = hang  # close() gives up waiting for this one
    connecting, release = threading.Event(), threading.Event()
    connect = fake.playwright.chromium.connect_over_cdp.side_effect

    async def slow_connect(url, headers=None):
        connecting.set()
        await asyncio.to_thread(release.wait, 5)
        return await connect(url, headers)

    fake.playwright.chromium.connect_over_cdp.side_effect = slow_connect
    call = asyncio.ensure_future(driver.get_text())
    assert await asyncio.to_thread(connecting.wait, 5)
    closing = asyncio.ensure_future(asyncio.to_thread(driver.close))
    await asyncio.sleep(0.2)
    release.set()
    await closing
    with pytest.raises(RuntimeError, match="closed"):
        await call
    assert [c.stopped for c in fake.clients] == [True, True]


async def test_close_browser_session_waits_for_a_session_being_created(fake, driver):
    started, release = threading.Event(), threading.Event()
    fake.on_start = lambda client: (started.set(), release.wait(5))
    creating = asyncio.ensure_future(driver.init_browser_session("slow-session", "slow"))
    assert await asyncio.to_thread(started.wait, 5)
    closing = asyncio.ensure_future(driver.close_browser_session("slow-session"))
    await asyncio.sleep(0.1)
    assert not closing.done()
    release.set()
    await creating
    assert await closing == {"message": "Closed session slow-session"}
    assert driver._state.sessions == {} and fake.clients[0].stopped


async def test_sync_close_on_a_running_event_loop_warns(fake, driver, caplog):
    await driver.get_text()
    driver.close()
    assert "use aclose()" in caplog.text


async def test_aclose_does_not_warn(fake, driver, caplog):
    await driver.get_text()
    await driver.aclose()
    driver.close()
    assert "use aclose()" not in caplog.text


async def test_cancelled_close_still_stops_the_session(fake, driver):
    await driver.get_text()
    entered, release = asyncio.Event(), asyncio.Event()
    stopped = threading.Event()
    fake.on_stop = lambda client: stopped.set()

    async def slow_goto(url):
        entered.set()
        await release.wait()

    page(driver).goto.side_effect = slow_goto
    busy = asyncio.ensure_future(driver.navigate("https://example.com"))
    await on_loop(driver, entered.wait())
    closing = asyncio.ensure_future(driver.close_browser_session())
    await on_loop(driver, _yield())
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing
    await on_loop(driver, _release(release))
    await busy
    assert await asyncio.to_thread(stopped.wait, 5)
    assert driver._state.sessions == {}


async def _yield():
    await asyncio.sleep(0)


# ---------------------------------------------------------------- T8: navigation


@pytest.mark.parametrize("method", ["navigate", "back", "forward", "refresh"])
async def test_navigation_waits_for_networkidle(fake, driver, method):
    args = ("https://example.com",) if method == "navigate" else ()
    await getattr(driver, method)(*args)
    page(driver).wait_for_load_state.assert_awaited_once_with("networkidle")
    page(driver).wait_for_load_state.side_effect = FakeTimeoutError("Timeout 30000ms exceeded")
    with pytest.raises(FakeTimeoutError):
        await getattr(driver, method)(*args)


async def test_back_and_forward_with_no_history(fake, driver):
    await driver.get_text()
    p = page(driver)

    async def same_document_back(**_kwargs):
        p.url = "https://example.com/#a"

    p.go_back.side_effect = same_document_back
    assert await driver.back() == {"message": "Navigated back", "url": "https://example.com/#a"}
    assert await driver.forward() == {"message": "Navigated forward", "url": "https://example.com/#a"}
    p.go_back.assert_awaited_once_with(wait_until="commit")  # pages from the back/forward cache never "load"
    p.go_forward.assert_awaited_once_with(wait_until="commit")


async def test_navigate_payload_and_empty_url(fake, driver):
    with pytest.raises(ValueError):
        await driver.navigate("")
    await driver.get_text()
    page(driver).url = "https://example.com/"
    assert await driver.navigate("https://example.com") == {
        "message": "Navigated to https://example.com",
        "url": "https://example.com/",
        "title": "Title",
    }


# ---------------------------------------------------------------- T9: screenshots


def _writing_screenshot(path, full_page=False):
    Path(path).write_bytes(b"img")


async def test_screenshot_saved_with_absolute_path(fake, driver, tmp_path, monkeypatch):
    frozen = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(browser_module, "datetime", type("Frozen", (), {"now": staticmethod(lambda tz: frozen)}))
    await driver.get_text()
    page(driver).screenshot.side_effect = _writing_screenshot
    first = await driver.screenshot()
    second = await driver.screenshot()
    assert first["path"] != second["path"]
    for result in (first, second):
        path = Path(result["path"])
        assert path.is_absolute() and path.exists() and path.parent == tmp_path / "shots"
        assert path.name.startswith("screenshot_20260102T030405_") and path.suffix == ".png"
        assert result["message"] == f"Screenshot saved as {path}"
    page(driver).screenshot.assert_awaited_with(path=second["path"], full_page=False)


async def test_screenshot_default_dir_is_created(fake, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    driver = PlaywrightBrowser("us-west-2")
    try:
        await driver.get_text()
        page(driver).screenshot.side_effect = _writing_screenshot
        result = await driver.screenshot("a.jpeg", full_page=True)
    finally:
        driver.close()
    assert Path(result["path"]) == tmp_path / "screenshots" / "a.jpeg"
    assert (tmp_path / "screenshots" / "a.jpeg").exists()


@pytest.mark.parametrize("name", ["shot.jpg", "shot.jpeg", "shot.png", "sub/shot.png"])
async def test_screenshot_extension_selects_format(fake, driver, tmp_path, name):
    await driver.get_text()
    await driver.screenshot(name)
    page(driver).screenshot.assert_awaited_once_with(path=str(tmp_path / "shots" / name), full_page=False)


@pytest.mark.parametrize("name", ["../escape.png", "/tmp/abs.png", "shot.gif", "shot", "link/escape.png"])
async def test_screenshot_rejected_paths_write_nothing(fake, driver, tmp_path, name):
    (tmp_path / "shots").mkdir()
    (tmp_path / "outside").mkdir()
    os.symlink(tmp_path / "outside", tmp_path / "shots" / "link")
    await driver.get_text()
    with pytest.raises(ValueError):
        await driver.screenshot(name)
    page(driver).screenshot.assert_not_awaited()
    assert list((tmp_path / "outside").iterdir()) == []


# ---------------------------------------------------------------- T10: truncation


async def test_text_and_html_truncation(fake, tmp_path):
    driver = PlaywrightBrowser("us-west-2", max_content_chars=10)
    try:
        await driver.get_text()
        page(driver).text_content.return_value = "x" * 25
        assert await driver.get_text() == {"text": "x" * 10 + "... [truncated 15 chars]", "truncated": True}
        page(driver).text_content.return_value = "short"
        assert await driver.get_text() == {"text": "short", "truncated": False}
        page(driver).content.return_value = "<p>" + "y" * 20
        assert (await driver.get_html())["truncated"] is True
        page(driver).inner_html.return_value = "<b>"
        assert await driver.get_html("#id") == {"html": "<b>", "truncated": False}
    finally:
        driver.close()


async def test_evaluate_and_cdp_truncation(fake):
    driver = PlaywrightBrowser("us-west-2", max_content_chars=10)
    try:
        await driver.get_text()
        page(driver).evaluate.return_value = {"k": "v"}
        assert await driver.evaluate("x") == {"result": {"k": "v"}, "truncated": False}
        page(driver).evaluate.return_value = "日本"
        assert await driver.evaluate("x") == {"result": "日本", "truncated": False}
        page(driver).evaluate.return_value = ["a" * 20]
        assert await driver.evaluate("x") == {"result": '["aaaaaaaa... [truncated 14 chars]', "truncated": True}
        fake.browsers[0].contexts[0].cdp.send.return_value = {"data": "z" * 50}
        result = await driver.execute_cdp("Page.captureSnapshot")
        assert result["truncated"] is True and isinstance(result["result"], str)
        fake.browsers[0].contexts[0].cdp.send.return_value = {"a": 1}
        assert await driver.execute_cdp("X.y") == {"result": {"a": 1}, "truncated": False}
    finally:
        driver.close()


async def test_no_truncation_when_limit_is_none(fake):
    driver = PlaywrightBrowser("us-west-2", max_content_chars=None)
    try:
        await driver.get_text()
        page(driver).text_content.return_value = "x" * 50_000
        assert await driver.get_text() == {"text": "x" * 50_000, "truncated": False}
    finally:
        driver.close()


# ---------------------------------------------------------------- T12: execute_cdp


async def test_execute_cdp_sends_any_method_and_always_detaches(fake, driver):
    await driver.get_text()
    context = fake.browsers[0].contexts[0]
    opened = context.new_cdp_session.await_count
    assert await driver.execute_cdp("Anything.goes", {"a": 1}) == {"result": {"ok": True}, "truncated": False}
    assert context.new_cdp_session.await_count == opened + 1
    context.new_cdp_session.assert_awaited_with(page(driver))
    context.cdp.send.assert_awaited_once_with("Anything.goes", {"a": 1})
    context.cdp.detach.assert_awaited_once()
    context.cdp.send.side_effect = RuntimeError("bad method")
    with pytest.raises(RuntimeError):
        await driver.execute_cdp("Bad.method")
    assert context.cdp.detach.await_count == 2


# ---------------------------------------------------------------- T16: lifecycle


def _loop_stopped(driver):
    thread = driver._state.loop.thread
    return thread is not None and not thread.is_alive()


@pytest.mark.parametrize("how", ["close", "aclose", "with", "async with"])
async def test_close_variants_stop_everything_and_are_idempotent(fake, tmp_path, how):
    driver = PlaywrightBrowser("us-west-2")
    if how in ("with", "async with"):
        if how == "with":
            with driver:
                await driver.init_browser_session("first-session", "a")
                await driver.get_text()
        else:
            async with driver:
                await driver.init_browser_session("first-session", "a")
                await driver.get_text()
    else:
        await driver.init_browser_session("first-session", "a")
        await driver.get_text()
        await (driver.aclose() if how == "aclose" else asyncio.to_thread(driver.close))
    driver.close()
    await driver.aclose()
    assert [c.stopped for c in fake.clients] == [True, True]
    assert [e for e, _ in fake.events].count("stop") == 2
    fake.playwright.stop.assert_awaited_once()
    assert _loop_stopped(driver)
    with pytest.raises(RuntimeError, match="closed"):
        await driver.get_text()


async def test_garbage_collection_stops_sessions_and_warns_once(fake, caplog):
    driver = PlaywrightBrowser("us-west-2")
    await driver.get_text()
    ref = weakref.ref(driver)
    thread = driver._state.loop.thread
    with caplog.at_level(logging.WARNING):
        del driver
        gc.collect()
    assert ref() is None
    assert fake.clients[0].stopped
    thread.join(5)
    assert not thread.is_alive()
    assert [r.message for r in caplog.records].count(
        "PlaywrightBrowser was not closed; closing its browser sessions now. Call close() instead."
    ) == 1


async def test_close_then_garbage_collection_runs_cleanup_once_without_warning(fake, caplog):
    driver = PlaywrightBrowser("us-west-2")
    await driver.get_text()
    with caplog.at_level(logging.WARNING):
        await driver.aclose()
        del driver
        gc.collect()
    assert [e for e, _ in fake.events].count("stop") == 1
    assert "not closed" not in caplog.text


async def test_finalizer_on_loop_thread_schedules_cleanup(fake):
    driver = PlaywrightBrowser("us-west-2")
    await driver.get_text()
    loop, thread = driver._state.loop.loop, driver._state.loop.thread
    returned = threading.Event()

    def finalize_on_loop():
        driver._finalizer()
        returned.set()

    loop.call_soon_threadsafe(finalize_on_loop)
    assert await asyncio.to_thread(returned.wait, 5)
    await asyncio.to_thread(thread.join, 5)
    assert not thread.is_alive()
    assert fake.clients[0].stopped


async def test_failing_cleanup_step_does_not_stop_later_steps(fake):
    driver = PlaywrightBrowser("us-west-2")
    await driver.init_browser_session("first-session", "a")
    await driver.init_browser_session("other-session", "b")
    fake.browsers[0].close.side_effect = RuntimeError("close failed")
    fake.stop_error = RuntimeError("stop failed")
    driver.close()
    stopped = [client for event, client in fake.events if event == "stop"]  # in parallel, so in any order
    assert sorted(stopped, key=id) == sorted(fake.clients, key=id)
    fake.playwright.stop.assert_awaited_once()
    assert _loop_stopped(driver)


def test_interpreter_exit_without_close_stops_the_session(tmp_path):
    marker = tmp_path / "stopped"
    script = textwrap.dedent(
        f"""
        import asyncio
        from pathlib import Path
        from bedrock_agentcore.tools.integrations.playwright import browser as module
        from tests.bedrock_agentcore.tools.integrations.fakes import FakeEnv, FakeBrowserClient

        env = FakeEnv()

        class MarkerClient(FakeBrowserClient):
            def stop(self):
                Path({str(marker)!r}).write_text("stopped")

        module._playwright_api = lambda: env.api
        module.BrowserClient = lambda region, integration_source=None: MarkerClient(env, region, integration_source)
        driver = module.PlaywrightBrowser("us-west-2")
        asyncio.run(driver.navigate("https://example.com"))
        """
    )
    env = dict(os.environ, PYTHONPATH=str(REPO_ROOT))
    subprocess.run([sys.executable, "-c", script], cwd=REPO_ROOT, env=env, check=True, timeout=15)
    assert marker.read_text() == "stopped"


# ---------------------------------------------------------------- spec 1c413ac: T1 / T5 / T6 additions


async def test_new_tab_rejects_empty_arguments(fake, driver):
    with pytest.raises(ValueError, match="tab_id"):
        await driver.new_tab("")
    with pytest.raises(ValueError, match="url"):
        await driver.new_tab(url="")


async def test_popup_that_takes_the_requested_id_during_new_tab_stays_listed(fake, driver):
    await driver.get_text()
    context = fake.browsers[0].contexts[0]
    create = context.new_page.side_effect

    async def popup_first():
        popup = await context.open_popup("https://popup")  # gets the generated id tab_1
        created = await create()
        created.popup = popup
        return created

    context.new_page.side_effect = popup_first
    with pytest.raises(ValueError, match="already exists"):
        await driver.new_tab("tab_1")
    assert page(driver, "tab_1").url == "https://popup"
    assert session(driver).active_tab_id == "main"


async def test_evaluate_returns_repr_for_values_that_are_not_plain_json(fake, driver):
    await driver.get_text()
    page(driver).evaluate.return_value = ("https:", "example.com", "/")  # how a JS URL comes back
    assert await driver.evaluate("new URL('https://example.com/')") == {
        "result": "('https:', 'example.com', '/')",
        "truncated": False,
    }


async def test_get_text_selector_and_screenshot_full_page_are_passed(fake, driver):
    await driver.get_text("#main")
    page(driver).text_content.assert_awaited_with("#main")
    result = await driver.screenshot(full_page=True)
    page(driver).screenshot.assert_awaited_once_with(path=result["path"], full_page=True)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_content_chars": 0},
        {"max_content_chars": -1},
        {"action_timeout_seconds": 0},
        {"action_timeout_seconds": -1},
    ],
)
def test_constructor_rejects_invalid_limits(fake, kwargs):
    with pytest.raises(ValueError):
        PlaywrightBrowser("us-west-2", **kwargs)


def test_constructor_accepts_none_limits(fake):
    PlaywrightBrowser("us-west-2", max_content_chars=None, action_timeout_seconds=None).close()


async def test_browser_close_that_never_returns_still_stops_the_session(fake, driver, monkeypatch):
    monkeypatch.setattr(browser_module, "_STEP_TIMEOUT_SECONDS", 0.2)
    await driver.get_text()
    fake.browsers[0].close.side_effect = hang
    await asyncio.wait_for(driver.close_browser_session(), 2)
    assert fake.clients[0].stopped and driver._state.sessions == {}


async def test_generated_ids_never_repeat_a_closed_caller_chosen_id(fake, driver):
    await driver.new_tab("tab_2")  # ahead of the counter
    await driver.close_tab("tab_2")
    assert (await driver.new_tab())["tab_id"] not in ("tab_1", "tab_2")


async def test_screenshot_path_is_checked_again_after_the_lock_wait(fake, driver, tmp_path):
    await driver.get_text()
    outside = tmp_path / "outside"
    outside.mkdir()
    release = asyncio.Event()

    async def hold():
        async with session(driver).lock:
            await release.wait()

    holder = asyncio.run_coroutine_threadsafe(hold(), driver._state.loop.loop)
    call = asyncio.ensure_future(driver.screenshot("sub/x.png"))
    await asyncio.sleep(0)
    (tmp_path / "shots").mkdir(exist_ok=True)
    (tmp_path / "shots" / "sub").symlink_to(outside)  # appears while the call waits for the lock
    await on_loop(driver, _release(release))
    holder.result(5)
    with pytest.raises(ValueError, match="inside the screenshot directory"):
        await call
    page(driver).screenshot.assert_not_awaited()


async def test_screenshot_rejects_dotdot_inside_a_relative_path(fake, driver):
    with pytest.raises(ValueError, match=r"\.\."):
        await driver.screenshot("sub/../x.png")


# ---------------------------------------------------------------- spec 1c413ac: T7 additions


async def test_drop_during_a_timed_out_action_returns_the_r13_error(fake, timed):
    await timed.get_text()

    async def drop_and_hang(*_args):
        fake.browsers[0].connected = False
        await asyncio.sleep(3600)

    page(timed).text_content.side_effect = drop_and_hang
    stopped = threading.Event()
    fake.on_stop = lambda _client: stopped.set()
    with pytest.raises(RuntimeError) as e:
        await timed.get_text()
    assert str(e.value) == LOST_DEFAULT and timed._state.sessions == {}
    assert await asyncio.to_thread(stopped.wait, 5)  # after a timeout, closed in the background


async def test_calls_queued_when_a_drop_is_found_all_get_the_r13_error(fake, driver):
    await driver.get_text()
    entered, release = threading.Event(), asyncio.Event()

    async def blocked(*_args):
        entered.set()
        await release.wait()
        fake.browsers[0].connected = False
        raise RuntimeError("Target page, context or browser has been closed")

    page(driver).text_content.side_effect = blocked
    first = asyncio.ensure_future(driver.get_text())
    assert await asyncio.to_thread(entered.wait, 5)
    queued = [asyncio.ensure_future(driver.get_html()) for _ in range(3)]
    await asyncio.sleep(0.05)
    await on_loop(driver, _release(release))
    for call in [first, *queued]:
        with pytest.raises(RuntimeError) as e:
            await call
        assert str(e.value) == LOST_DEFAULT
    assert [event for event in fake.events if event[0] == "stop"] == [("stop", fake.clients[0])]


@pytest.mark.parametrize("probe_answers", [False, True])
async def test_frozen_connection_is_probed_after_the_interrupt_times_out(fake, timed, monkeypatch, probe_answers):
    monkeypatch.setattr(browser_module, "_CDP_TIMEOUT_SECONDS", 0.2)
    await timed.get_text()
    page(timed).text_content.side_effect = hang
    fake.browsers[0].contexts[0].cdp.send.side_effect = hang  # Runtime.terminateExecution never answers
    if not probe_answers:
        fake.browsers[0].cdp.send.side_effect = hang  # nor does Browser.getVersion
        fake.browsers[0].close.side_effect = hang  # a frozen connection doesn't close either
    stopped = threading.Event()
    fake.on_stop = lambda _client: stopped.set()
    started = time.monotonic()
    with pytest.raises(RuntimeError) as e:
        await timed.get_text()
    assert time.monotonic() - started < 0.2 + 0.2 + 0.2 + 0.5  # limit + interrupt + probe, not the close
    fake.browsers[0].cdp.send.assert_awaited_once_with("Browser.getVersion")
    if probe_answers:
        assert str(e.value) == TIMEOUT_MESSAGE and list(timed._state.sessions) == ["default"]
    else:
        assert str(e.value) == LOST_DEFAULT and timed._state.sessions == {}
        assert await asyncio.to_thread(stopped.wait, 10)  # the close (5 s limit) and stop finish later


# ---------------------------------------------------------------- spec 1c413ac: T17 additions

LIMITED = {
    "navigate": (lambda d: d.navigate("https://x"), lambda p, c: setattr(p.goto, "side_effect", hang)),
    "back": (lambda d: d.back(), lambda p, c: setattr(p.go_back, "side_effect", hang)),
    "forward": (lambda d: d.forward(), lambda p, c: setattr(p.go_forward, "side_effect", hang)),
    "refresh": (lambda d: d.refresh(), lambda p, c: setattr(p.reload, "side_effect", hang)),
    "click": (lambda d: d.click("#b"), lambda p, c: setattr(p.click, "side_effect", hang)),
    "type": (lambda d: d.type("#i", "t"), lambda p, c: setattr(p.fill, "side_effect", hang)),
    "press_key": (lambda d: d.press_key("Enter"), lambda p, c: setattr(p.keyboard.press, "side_effect", hang)),
    "get_text": (lambda d: d.get_text(), lambda p, c: setattr(p.text_content, "side_effect", hang)),
    "get_html": (lambda d: d.get_html(), lambda p, c: setattr(p.content, "side_effect", hang)),
    "screenshot": (lambda d: d.screenshot(), lambda p, c: setattr(p.screenshot, "side_effect", hang)),
    "evaluate": (lambda d: d.evaluate("1"), lambda p, c: setattr(p.evaluate, "side_effect", hang)),
    "new_tab": (lambda d: d.new_tab(), lambda p, c: setattr(c.new_page, "side_effect", hang)),
    "switch_tab": (lambda d: d.switch_tab("main"), lambda p, c: setattr(p.bring_to_front, "side_effect", hang)),
    "list_tabs": (lambda d: d.list_tabs(), lambda p, c: setattr(p.title, "side_effect", hang)),
    "get_cookies": (lambda d: d.get_cookies(), lambda p, c: setattr(c.cookies, "side_effect", hang)),
    "set_cookies": (
        lambda d: d.set_cookies([{"name": "a", "value": "b", "url": "https://e"}]),
        lambda p, c: setattr(c.add_cookies, "side_effect", hang),
    ),
    "network_intercept": (
        lambda d: d.network_intercept("start", "**"),
        lambda p, c: setattr(c.route, "side_effect", hang),
    ),
    "execute_cdp": (lambda d: d.execute_cdp("X.y"), None),
}


async def _hang_unless_terminate(method, *_params):
    if method != "Runtime.terminateExecution":
        await asyncio.sleep(3600)
    return {}


@pytest.mark.parametrize("tool", sorted(LIMITED))
async def test_every_limited_tool_times_out_and_interrupts_its_tab(fake, timed, tool):
    await timed.get_text()
    call, break_it = LIMITED[tool]
    context = fake.browsers[0].contexts[0]
    main = page(timed)
    if break_it is None:
        context.cdp.send.side_effect = _hang_unless_terminate
    else:
        break_it(main, context)
    with pytest.raises(RuntimeError) as e:
        await asyncio.wait_for(call(timed), 3)
    assert str(e.value) == TIMEOUT_MESSAGE.replace("get_text", tool)
    assert (main, "Runtime.terminateExecution") in context.cdp_calls
    assert list(timed._state.sessions) == ["default"] and not main.closed


async def test_queued_call_starts_only_after_the_interrupt(fake, timed):
    await timed.get_text()
    context = fake.browsers[0].contexts[0]
    order, terminating, gate = [], threading.Event(), asyncio.Event()

    async def send(method, *_params):
        order.append(method)
        terminating.set()
        await gate.wait()
        return {}

    context.cdp.send.side_effect = send
    context.cookies.side_effect = lambda *_: order.append("get_cookies") or []
    page(timed).text_content.side_effect = hang
    first = asyncio.ensure_future(timed.get_text())
    await asyncio.sleep(0.05)
    second = asyncio.ensure_future(timed.get_cookies())  # queued on the session lock
    assert await asyncio.to_thread(terminating.wait, 5)
    assert order == ["Runtime.terminateExecution"]  # the queued call hasn't started
    await on_loop(timed, _release(gate))
    with pytest.raises(RuntimeError, match="timed out"):
        await first
    await second
    assert order == ["Runtime.terminateExecution", "get_cookies"]


async def test_timed_out_new_tab_with_url_keeps_and_interrupts_the_new_tab(fake, timed):
    await timed.get_text()
    context = fake.browsers[0].contexts[0]
    create = context.new_page.side_effect

    async def stuck_page():
        created = await create()
        created.goto.side_effect = hang
        return created

    context.new_page.side_effect = stuck_page
    with pytest.raises(RuntimeError) as e:
        await timed.new_tab("slow", url="https://slow")
    assert str(e.value) == TIMEOUT_MESSAGE.replace("get_text", "new_tab") + " The new tab slow was kept."
    s = session(timed)
    assert s.active_tab_id == "slow" and not s.tabs["slow"].closed
    assert context.cdp_calls == [(s.tabs["slow"], "Runtime.terminateExecution")]


async def test_cleanup_that_hangs_during_cancellation_is_limited(fake, timed, monkeypatch):
    monkeypatch.setattr(browser_module, "_STEP_TIMEOUT_SECONDS", 0.3)
    await timed.get_text()
    context = fake.browsers[0].contexts[0]
    context.cdp.send.side_effect = _hang_unless_terminate
    context.cdp.detach.side_effect = hang  # execute_cdp detaches in its finally
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="execute_cdp timed out"):
        await timed.execute_cdp("X.y")
    assert time.monotonic() - started < 0.2 + 0.3 + 0.5


async def test_creating_the_default_session_is_not_counted(fake, timed):
    fake.on_start = lambda _client: time.sleep(0.4)  # longer than the 0.2 s limit
    assert (await timed.get_text())["text"] == "page text"


async def test_close_tab_with_a_hanging_close_returns_its_error(fake, driver, monkeypatch):
    monkeypatch.setattr(browser_module, "_STEP_TIMEOUT_SECONDS", 0.2)
    await driver.new_tab("stuck")
    page(driver, "stuck").close.side_effect = hang
    with pytest.raises(RuntimeError) as e:
        await asyncio.wait_for(driver.close_tab("stuck"), 2)
    assert str(e.value) == "close_tab timed out; the page may be unresponsive. Try close_browser_session."


# ---------------------------------------------------------------- spec 1c413ac: T16 additions


async def test_close_stops_slow_sessions_in_parallel(fake, driver):
    for i in range(3):
        await driver.init_browser_session(f"session-{i:04d}x", "s")
    fake.on_stop = lambda _client: time.sleep(1)
    started = time.monotonic()
    await asyncio.to_thread(driver.close)
    assert time.monotonic() - started < 2.5
    assert all(c.stopped for c in fake.clients)


async def test_second_close_waits_for_the_first(fake, driver):
    await driver.get_text()
    stopping, release = threading.Event(), threading.Event()
    fake.on_stop = lambda _client: (stopping.set(), release.wait(5))
    first = asyncio.ensure_future(asyncio.to_thread(driver.close))
    assert await asyncio.to_thread(stopping.wait, 5)
    second = asyncio.ensure_future(asyncio.to_thread(driver.close))
    await asyncio.sleep(0.1)
    assert not second.done()
    release.set()
    await first
    await second
    assert fake.clients[0].stopped


@pytest.mark.parametrize("how", ["close_browser_session", "r13"])
async def test_close_stops_a_session_whose_stop_is_still_queued(fake, driver, how):
    await driver.get_text()
    closing_browser, release = threading.Event(), threading.Event()
    stops = []
    fake.on_stop = lambda client: stops.append(client)

    async def slow_browser_close():  # the session is out of the registry; its stop() waits behind this
        closing_browser.set()
        await asyncio.to_thread(release.wait, 5)

    fake.browsers[0].close.side_effect = slow_browser_close
    if how == "r13":
        fake.browsers[0].connected = False
        call = asyncio.ensure_future(driver.get_text())
    else:
        call = asyncio.ensure_future(driver.close_browser_session())
    assert await asyncio.to_thread(closing_browser.wait, 5)
    assert driver._state.sessions == {} and not stops
    await asyncio.to_thread(driver.close)
    assert stops == [fake.clients[0]]  # close() stopped it
    release.set()
    await asyncio.gather(call, return_exceptions=True)
    assert stops == [fake.clients[0]]  # exactly once


def test_stop_reporting_an_already_stopped_session_is_not_a_warning(fake, caplog):
    class AlreadyStopped(Exception):
        response = {"Error": {"Code": "ResourceNotFoundException"}}

    fake.stop_error = AlreadyStopped()
    driver = PlaywrightBrowser("us-west-2")
    asyncio.run(driver.get_text())
    driver.close()
    assert "Failed to stop" not in caplog.text


async def test_calls_after_close_leave_no_unawaited_coroutines(fake, driver):
    await driver.get_text()
    await driver.aclose()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        for call in (
            driver.close_browser_session(),
            driver.init_browser_session("named-session", "n"),
            driver.get_text(),
        ):
            with pytest.raises(RuntimeError, match="closed"):
                await call
        gc.collect()
    assert not [w for w in caught if "never awaited" in str(w.message)]


def _run_marker_script(tmp_path, body, sigint_after=None):
    """Run ``body`` in a subprocess whose fake ``BrowserClient.stop()`` writes a marker file."""
    marker, ready = tmp_path / "stopped", tmp_path / "ready"
    script = textwrap.dedent(
        f"""
        import asyncio, threading, time
        from pathlib import Path
        from bedrock_agentcore.tools.integrations.playwright import browser as module
        from tests.bedrock_agentcore.tools.integrations.fakes import FakeEnv, FakeBrowserClient

        env = FakeEnv()
        ready = Path({str(ready)!r})

        class MarkerClient(FakeBrowserClient):
            def stop(self):
                was_active = self.active
                super().stop()  # runs env.on_stop first, so a slow stop writes the marker late
                if was_active:
                    Path({str(marker)!r}).write_text("stopped")

        module._playwright_api = lambda: env.api
        module.BrowserClient = lambda region, integration_source=None: MarkerClient(env, region, integration_source)
        driver = module.PlaywrightBrowser("us-west-2")
        """
    ) + textwrap.dedent(body)
    env = dict(os.environ, PYTHONPATH=str(REPO_ROOT))
    process = subprocess.Popen([sys.executable, "-c", script], cwd=REPO_ROOT, env=env)
    if sigint_after is not None:
        deadline = time.monotonic() + 10
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        process.send_signal(signal.SIGINT)
    process.wait(timeout=20)
    return marker


@pytest.mark.parametrize("phase", ["start", "connect"])
def test_ctrl_c_during_session_creation_stops_the_session(tmp_path, phase):
    if phase == "start":
        setup = "env.on_start = lambda client: (ready.write_text('x'), time.sleep(1))\n"
    else:
        setup = textwrap.dedent(
            """
            connect = env.playwright.chromium.connect_over_cdp.side_effect

            async def slow_connect(url, headers=None):
                ready.write_text("x")
                await asyncio.sleep(1)
                return await connect(url, headers)

            env.playwright.chromium.connect_over_cdp.side_effect = slow_connect
            """
        )
    marker = _run_marker_script(
        tmp_path, setup + "asyncio.run(driver.navigate('https://example.com'))\n", sigint_after=True
    )
    assert marker.read_text() == "stopped"


def test_exit_while_a_daemon_thread_is_in_the_first_call_stops_the_session(tmp_path):
    body = textwrap.dedent(
        """
        env.on_start = lambda client: (ready.write_text("x"), time.sleep(0.5))
        threading.Thread(target=lambda: asyncio.run(driver.navigate("https://example.com")), daemon=True).start()
        while not ready.exists():
            time.sleep(0.01)
        """
    )
    assert _run_marker_script(tmp_path, body).read_text() == "stopped"


# ---------------------------------------------------------------- review of 01aea9c


async def test_network_error_from_stop_is_logged_not_raised(fake, driver, caplog):
    import botocore.exceptions

    await driver.get_text()
    fake.stop_error = botocore.exceptions.ReadTimeoutError(endpoint_url="https://bedrock-agentcore.example")
    assert await driver.close_browser_session() == {"message": "Closed session default"}
    assert "Failed to stop AgentCore browser session default: ReadTimeoutError" in caplog.text


async def test_start_that_outlives_close_still_stops_its_session(fake, driver, monkeypatch):
    monkeypatch.setattr(browser_module, "CLEANUP_TIMEOUT_SECONDS", 0.3)
    monkeypatch.setattr(browser_module, "_STEP_TIMEOUT_SECONDS", 0.1)
    started, release, stopped = threading.Event(), threading.Event(), threading.Event()
    fake.on_start = lambda _client: (started.set(), release.wait(5))
    fake.on_stop = lambda _client: stopped.set()
    call = asyncio.ensure_future(driver.get_text())
    assert await asyncio.to_thread(started.wait, 5)
    stop_all = browser_module._stop_all
    monkeypatch.setattr(
        browser_module, "_stop_all", lambda stoppers, _deadline: stop_all(stoppers, time.monotonic() + 5)
    )
    await asyncio.to_thread(driver.close)  # its stopper gives up waiting for the start after 0.3 s
    release.set()  # start() returns only now
    assert await asyncio.to_thread(stopped.wait, 5)
    with pytest.raises(RuntimeError, match="closed"):
        await call


async def test_evaluate_returns_repr_for_a_self_referencing_value(fake, driver):
    await driver.get_text()
    cyclic = {"name": "x"}
    cyclic["self"] = cyclic
    page(driver).evaluate.return_value = cyclic
    assert await driver.evaluate("() => { const a = {name: 'x'}; a.self = a; return a }") == {
        "result": "{'name': 'x', 'self': {...}}",
        "truncated": False,
    }


async def test_stop_unroutes_all_patterns_in_parallel(fake, driver, monkeypatch):
    monkeypatch.setattr(browser_module, "_STEP_TIMEOUT_SECONDS", 0.2)
    for pattern in ("**/a/**", "**/b/**", "**/c/**"):
        await driver.network_intercept("start", pattern)
    fake.browsers[0].contexts[0].unroute.side_effect = hang
    started = time.monotonic()
    await driver.network_intercept("stop")
    assert time.monotonic() - started < 0.5  # one 0.2 s limit, not three
    assert await driver.network_intercept("read") == {"captures": {}}


async def test_cancelled_caller_releases_the_lock_after_the_action_cleanup(fake, driver):
    await driver.get_text()
    context = fake.browsers[0].contexts[0]
    order, sending = [], threading.Event()

    async def send(method, *_params):
        sending.set()
        await asyncio.sleep(3600)

    async def detach():
        order.append("detach started")
        await asyncio.sleep(0.2)
        order.append("detach finished")

    context.cdp.send.side_effect = send
    context.cdp.detach.side_effect = detach
    context.cookies.side_effect = lambda *_: order.append("next call") or []
    call = asyncio.ensure_future(driver.execute_cdp("X.y"))
    assert await asyncio.to_thread(sending.wait, 5)
    call.cancel()
    await driver.get_cookies()
    assert order == ["detach started", "detach finished", "next call"]


async def test_calls_in_flight_during_close_say_closed(fake, driver):
    await driver.get_text()
    browser = fake.browsers[0]
    entered, closed = threading.Event(), asyncio.Event()
    close = browser.close.side_effect

    async def close_and_signal():
        await close()
        closed.set()

    async def until_closed(*_args):
        entered.set()
        await closed.wait()
        raise RuntimeError("Target page, context or browser has been closed")

    browser.close.side_effect = close_and_signal
    page(driver).text_content.side_effect = until_closed
    call = asyncio.ensure_future(driver.get_text())
    assert await asyncio.to_thread(entered.wait, 5)
    await asyncio.to_thread(driver.close)
    with pytest.raises(RuntimeError) as e:
        await call
    assert "closed" in str(e.value) and "lost its connection" not in str(e.value)


async def test_caller_cancelled_as_the_lock_is_handed_over_does_not_run_its_action(fake, driver):
    await driver.get_text()
    s = session(driver)
    entered, release_first = threading.Event(), asyncio.Event()
    finished = []

    async def first(*_args):
        entered.set()
        await release_first.wait()
        return "text"

    async def content(*_args):
        finished.append(1)
        return "<html></html>"

    page(driver).text_content.side_effect = first
    page(driver).content.side_effect = content

    async def guards():
        return {t for t in asyncio.all_tasks() if "_guard" in repr(t.get_coro()) and t is not asyncio.current_task()}

    a = asyncio.ensure_future(driver.get_text())
    assert await asyncio.to_thread(entered.wait, 5)
    before = await on_loop(driver, guards())
    b = asyncio.ensure_future(driver.get_html())  # queued on the session lock
    for _ in range(100):
        if len(await on_loop(driver, guards())) > len(before):
            break
        await asyncio.sleep(0.01)

    async def arrange():
        queued = [t for t in await guards() if t not in before]
        original = s.lock.release

        def release():
            original()  # hands the lock to the queued call, whose caller cancels at that moment
            s.lock.release = original
            for t in queued:
                t.cancel()

        s.lock.release = release
        release_first.set()

    await on_loop(driver, arrange())
    assert (await a)["text"] == "text"
    with pytest.raises((asyncio.CancelledError, RuntimeError)):
        await b
    assert (await driver.get_html())["html"]  # the lock is free
    assert finished == [1]  # only the last call's action ran


def test_exit_while_the_first_call_creates_its_client_is_quick(tmp_path):
    body = textwrap.dedent(
        """
        make = module.BrowserClient

        def slow_client(region, integration_source=None):
            ready.write_text("x")
            time.sleep(0.5)
            return make(region, integration_source)

        module.BrowserClient = slow_client
        import atexit
        atexit.register(time.sleep, 0.05)  # runs before the driver's finalizer, while the client is still built
        threading.Thread(target=lambda: asyncio.run(driver.navigate("https://example.com")), daemon=True).start()
        while not ready.exists():
            time.sleep(0.01)
        """
    )
    started = time.monotonic()
    _run_marker_script(tmp_path, body)
    assert time.monotonic() - started < 8


def test_exit_right_after_a_close_on_the_loop_thread_still_stops_the_session(tmp_path):
    body = textwrap.dedent(
        """
        asyncio.run(driver.navigate("https://example.com"))
        close = env.browsers[0].close.side_effect

        async def slow_close():  # still closing when the main thread exits, so stop() isn't queued yet
            await asyncio.sleep(0.5)
            await close()

        env.browsers[0].close.side_effect = slow_close

        async def close_on_loop():
            driver.close()  # schedules the cleanup on the loop thread

        asyncio.run_coroutine_threadsafe(close_on_loop(), driver._state.loop.loop).result(5)
        """
    )
    assert _run_marker_script(tmp_path, body).read_text() == "stopped"


async def test_close_right_after_a_background_r13_close_still_stops_playwright(fake, timed, monkeypatch):
    monkeypatch.setattr(browser_module, "_CDP_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(browser_module, "_STEP_TIMEOUT_SECONDS", 0.3)
    await timed.get_text()
    page(timed).text_content.side_effect = hang
    fake.browsers[0].contexts[0].cdp.send.side_effect = hang
    fake.browsers[0].cdp.send.side_effect = hang  # frozen: the probe fails, so the session is lost
    fake.browsers[0].close.side_effect = hang
    fake.on_stop = lambda _client: time.sleep(1)  # slower than close() waits for the background close
    with pytest.raises(RuntimeError, match="lost its connection"):
        await timed.get_text()
    await timed.aclose()
    fake.playwright.stop.assert_awaited_once()
    assert fake.clients[0].stopped
