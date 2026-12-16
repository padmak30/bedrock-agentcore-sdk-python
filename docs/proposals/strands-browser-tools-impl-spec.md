# Implementation spec: Strands browser tools for AgentCore Browser (Python SDK)

Status: ready for implementation.
Requirements use MUST / SHOULD / MAY. Where this spec is silent, follow `AGENTS.md`,
`CONTRIBUTING.md` and `TESTING.md`.

## 1. Scope

Add `BrowserTools` to `bedrock-agentcore`: 22 Strands tools, one per browser action, backed by an
AgentCore Browser session driven through Playwright.

Functional reference: the `browser` tool in `strands-agents-tools` v0.8.12
(`src/strands_tools/browser/{browser.py,models.py,agent_core_browser.py}`). Fetch with
`gh api "repos/strands-agents/tools/contents/<path>?ref=v0.8.12" --jq .content | base64 -d`. Use it for
action semantics and docstrings only; where it differs from this spec, this spec wins.

Out of scope: changes to `BrowserClient`; a dependency on `strands-agents-tools`; accepting the
reference's `browser_input` shape; TypeScript changes.

## 2. Public API

```python
from bedrock_agentcore.tools.integrations.strands import BrowserTools
from bedrock_agentcore.tools.integrations.playwright import PlaywrightBrowser
```

```python
class BrowserTools:
    def __init__(
        self,
        region: str | None = None,
        *,
        identifier: str = "aws.browser.v1",
        session_timeout_seconds: int = 3600,
        start_options: dict[str, Any] | None = None,   # forwarded to BrowserClient.start (viewport, proxy, profile, ...)
        max_content_chars: int | None = 20_000,        # None = no truncation
        screenshot_dir: str | os.PathLike = "screenshots",  # where screenshots are saved; relative to the working directory
        action_timeout_seconds: float | None = 120,    # per-action limit (R21); None = no limit
        include: Iterable[str] | None = None,          # tool names
        exclude: Iterable[str] | None = None,
    ) -> None: ...

    tools: list[AgentTool]            # all 22 by default, after include/exclude
    # every tool is also an attribute, e.g. browser.navigate
    async def start_session(self, session_name: str | None = None, description: str = "Default session") -> None: ...
    async def stop_session(self, session_name: str | None = None) -> None: ...
    def get_client(self) -> PlaywrightBrowser: ...
    def close(self) -> None: ...
    async def aclose(self) -> None: ...
    # sync and async context managers call close() / aclose()
```

- `region`: if `None`, resolve it as the SDK's other clients do. MUST NOT add an environment variable.
- `include` and `exclude`: unknown names, or both set → `ValueError`.
- `max_content_chars` MUST be `None` or an int ≥ 1, and `action_timeout_seconds` `None` or > 0;
  otherwise `ValueError`.
- **Driver:** `PlaywrightBrowser`. It owns the event loop thread (R2), Playwright and the session
  registry (R8), and exposes one async method per action (§5). `BrowserTools` creates one driver,
  wraps its methods as Strands tools and returns it from `get_client()`. "The driver" in this spec
  means this object.

Usage that MUST work as written:

```python
with BrowserTools(region="us-west-2") as browser:
    agent = Agent(tools=browser.tools)
    agent("Open https://example.com and tell me the title")
    agent("Open https://example.org in a new tab, then list the tabs")
```

## 3. Package layout

```
src/bedrock_agentcore/tools/integrations/
  __init__.py
  playwright/{__init__.py, browser.py, _loop.py}
  strands/{__init__.py, _results.py, _naming.py, README.md, py.typed}
  strands/browser/{__init__.py, tools.py, session_tools.py, navigation_tools.py,
                   interaction_tools.py, content_tools.py, tab_tools.py,
                   cookie_tools.py, network_tools.py}
```

If `tools/integrations/strands/` already exists, extend its `__init__.py` exports and README; don't
replace them.

## 4. Runtime requirements

**Event loop and concurrency**

- R1. Every tool MUST be an `async def` decorated with `strands.tool`.
- R2. All Playwright objects MUST be created and used only on one long-lived event loop that the
  driver owns. It runs on a daemon thread named `bedrock-agentcore-browser-loop`, started lazily.
  Driver methods MUST be awaitable from any event loop, because Strands runs each sync `agent(...)`
  call on a new, temporary loop.
- R3. Blocking calls (all `BrowserClient` / boto3 calls) MUST NOT run on an event loop thread. Use
  `asyncio.to_thread`.
- R4. Concurrent tool calls (Strands runs them concurrently by default) MUST NOT create duplicate
  sessions. Actions on one session MUST be serialized. Actions on different sessions MAY run in
  parallel.
- R5. Nothing in the package MAY use `nest_asyncio`, change the global event loop, or access
  private Strands or Playwright attributes.

**Imports**

- R6. `import bedrock_agentcore` and `import bedrock_agentcore.tools` MUST NOT import `strands` or
  `playwright`. Importing `bedrock_agentcore.tools.integrations.strands` MUST NOT import
  `playwright`.
- R7. If `playwright` is missing, the first tool call MUST return an error result containing
  `pip install 'bedrock-agentcore[strands-agents-browser]'`.

**Sessions**

- R8. A session is one AgentCore browser session, one CDP connection, one browser context, and its
  tabs. The driver keeps open sessions in an in-memory **registry**: a dict from session name to that
  session's state (`BrowserClient`, Playwright browser, context, tabs, active tab, lock).
  `list_browser_sessions` reads it, and creating or removing an entry is guarded by one lock (R4).
- R9. Tools called with `session_name=None` use the session named `"default"`, which is created on
  first use. Only the default session is created implicitly. `close_browser_session` and
  `stop_session` on a session that doesn't exist MUST succeed without creating it.
- R10. `init_browser_session` names MUST match `^[a-z0-9-]{10,36}$`. A duplicate name → error.
- R11. Creating a session:
  1. `BrowserClient(region, integration_source="strands")`.
  2. `start(identifier=..., name=<session name>, session_timeout_seconds=..., **start_options)`.
  3. `generate_ws_headers()`.
  4. `chromium.connect_over_cdp(url, headers=headers)`.
  5. Use `contexts[0]` (none → error), and its first page or a new one, as tab `"main"`.

- R12. Closing a session MUST close the Playwright browser and then call `BrowserClient.stop()`. Each
  step is best-effort; the session is always removed from the registry (R8), even if a step failed.
  The browser close is limited to 5 s, so a stuck page or a frozen connection can't delay `stop()`;
  `stop()` MUST be called even when the close timed out. Nothing else (for example `unroute`, §6)
  runs before the browser close.
- R13. There is no reconnect. Before each action, if the session's CDP connection has dropped:
  - close the session as R12 does (best-effort browser close, then `BrowserClient.stop()`, and
    remove it from the registry), so the AgentCore session doesn't keep running
  - return `Error: Session '<name>' lost its connection to the browser and was closed. Create a new
    session with init_browser_session.` For the default session, say instead that the next call
    starts a new default session.
  - the session MUST NOT be replaced in the same call; the model always gets this error first. After
    that, the default session is created again on first use (R9).

  The same check runs when an action fails or times out: if the connection has dropped by then,
  close the session the same way and return this error from that call instead of Playwright's error
  or the R21 message. A call that was waiting for the session lock and finds the session closed
  because of a drop gets this error too, not a generic "was closed".

  A connection can also freeze without closing (no data, `is_connected()` still true). When the
  R21 interrupt times out, probe the browser with `Browser.getVersion` through a browser-level CDP
  session kept from connect (`browser.new_browser_cdp_session()`), limited to 5 s. If the probe
  fails or times out, treat the connection as dropped as above.
- R14. Tab tracking:
  - Pages opened by the site or by CDP (`context.on("page")`) are added as tabs and don't become
    active.
  - Pages that close for any reason (`page.on("close")`) are removed. If the active tab closed, the
    newest remaining tab becomes active. If none remain, the next action opens a new `"main"` page.
  - Generated tab ids are `tab_<n>`, with `n` strictly increasing per session.
  - When a tab is added (`main`, `new_tab`, pop-ups), open `context.new_cdp_session(page)` and keep
    it for the tab's lifetime; R21 uses it. A session attached after a page is stuck can't reach the
    page, so it MUST be opened when the tab is added. If that fails, log it and keep the tab without
    one. A pop-up in its own renderer that is already stuck when the `page` event fires can't be
    reached this way; it can only be closed (`close_tab`). The README MUST say so.

**Lifecycle**

- R15. `close()` / `aclose()` close all sessions, stop Playwright, then stop and join the loop thread.
  The whole call takes at most 10 s, including the `BrowserClient.stop()` calls, which run in
  parallel. Idempotent.
- R16. If the driver is never closed, the same cleanup MUST run on garbage collection or at
  interpreter exit, through `weakref.finalize` (not `__del__`):
  - Cleanup state MUST live in an object that doesn't reference the driver.
  - Cleanup MUST run at most once, whichever path triggers it.
  - On the loop thread, schedule the cleanup and don't wait. On any other thread, wait at most 10 s.
  - Each cleanup step is best-effort.
  - Log one WARNING when cleanup runs without `close()` having been called.
- R16a. Every `BrowserClient` whose `start()` was called and whose `stop()` hasn't finished MUST be
  stopped by `close()` and by R16 cleanup, including sessions still being created and sessions
  already removed from the registry whose `stop()` is still queued or running. Track them in the
  cleanup state from just before `start()` until `stop()` returns; `stop()` runs at most once per
  client. At interpreter exit the default executor may already be shut down (`to_thread` raises
  `RuntimeError`), so cleanup MUST be able to call `stop()` on the calling thread instead.

**Results and logging**

- R17. Success result: `{"status": "success", "content": [{"json": <payload>}]}`. No tool returns
  image content. If Strands 1.x doesn't accept `json` blocks from decorated tools, use `text` with
  `json.dumps`.
- R18. Errors MUST be returned as `{"status": "error", "content": [{"text": "Error: <message>"}]}`,
  matching the reference. Tools MUST NOT raise.
- R19. Logs MUST NOT contain page text or HTML, typed text, scripts, cookies, CDP params or results,
  or captured URLs and bodies. A WARNING for a failure MUST include the tool name and the exception
  type.
- R20. Truncation: text over `max_content_chars` is cut and gets the suffix
  `... [truncated <n> chars]`, and the payload gets `"truncated": true`.

**Timeouts**

- R21. Every action except `init_browser_session`, `list_browser_sessions`, `close_browser_session`
  and `close_tab` MUST be limited to `action_timeout_seconds`; `None` means no limit. The limit
  starts once the session exists (creating the default session isn't counted; AgentCore start and
  the CDP connect have their own timeouts) and covers waiting for the session lock and the action.
  On timeout:
  - while still holding the session lock, cancel the action, then send `Runtime.terminateExecution`
    to the tab the action was running on (for `new_tab`, the new tab) through that tab's kept CDP
    session (R14), best-effort and limited to 5 s. This stops a script that keeps the page's main
    thread busy. A tab without a kept session is skipped (a new session can't reach a stuck page).
    Only then release the lock, so the interrupt can't hit the next queued action.
  - if the interrupt timed out, probe the connection (R13)
  - return `Error: <tool> timed out after <n> s; the page may be unresponsive. Try close_tab or
    close_browser_session.`
  - the timeout MUST NOT close the tab or the session
  - code that runs while an action is being cancelled (`except` / `finally`) MUST NOT await anything
    without a limit: a timed-out call returns within `action_timeout_seconds` + 5 s (+ 5 s for the
    probe)

  `close_tab` and the R12 close steps are each limited to 5 s instead. A `close_tab` that times out
  returns `Error: close_tab timed out; the page may be unresponsive. Try close_browser_session.`

## 5. Tools

Every tool except `list_browser_sessions` takes `session_name`. On `init_browser_session` it's
required (the name to create); on every other tool it's `str | None = None`, where `None` means the
default session (R9). Timeouts and delays are milliseconds and MUST be positive.
Arguments the caller omits MUST NOT be passed to Playwright. Docstrings: adapt the reference action's
docstring to the arguments below.

| Tool | Arguments | Behaviour | Success payload |
|---|---|---|---|
| `init_browser_session` | `session_name: str`, `description: str` | R10, R11 | `{session_name, description}` |
| `list_browser_sessions` | — | — | `{sessions: [{session_name, description, tab_count, active_tab_id}], total_sessions}` |
| `close_browser_session` | — | R9, R12; this session only | `{message: "Closed session <name>"}` |
| `navigate` | `url: str` (non-empty; any scheme) | `page.goto(url)`, then `page.wait_for_load_state("networkidle")`, default timeouts. Network failures → messages in §5.1 | `{message: "Navigated to <url>", url, title}` |
| `back` / `forward` | — | `go_back(wait_until="commit")` / `go_forward(wait_until="commit")`, then `wait_for_load_state("networkidle")`. `commit` is required: a page restored from Chrome's back/forward cache never fires `load`, and Playwright turns that cache off only in browsers it launches, not over `connect_over_cdp`. ("Omitted arguments MUST NOT be passed" is about the model's arguments, not these.) Ignore the return value: `None` doesn't mean "no history" (same-document and `pushState` navigations also return `None`), and with no history the call does nothing and still succeeds. `url` is `page.url` after the call | `{message: "Navigated back"/"Navigated forward", url}` |
| `refresh` | — | `reload`, then `wait_for_load_state("networkidle")` | `{message: "Page refreshed", url}` |
| `click` | `selector: str`, `timeout: int \| None` | `page.click` | `{message: "Clicked element: <selector>"}` |
| `type` | `selector: str`, `text: str`, `clear: bool = True`, `delay: int \| None`, `timeout: int \| None` | `clear` with no `delay`: `page.fill`. Otherwise: `fill(selector, "")` if `clear`, then `locator.press_sequentially(text, delay=delay)` | `{message: "Typed text into <selector>"}`, without the text |
| `press_key` | `key: str` | `page.keyboard.press` | `{message: "Pressed key: <key>"}` |
| `get_text` | `selector: str \| None` | `page.text_content(selector)`, or `page.text_content("body")` if `None`; R20 | `{text, truncated}` |
| `get_html` | `selector: str \| None` | `page.content()`; or `wait_for_selector(selector, timeout=5000)`, then `inner_html` (timeout → `Element with selector '<s>' not found on the page. Please verify the selector is correct.`); R20 | `{html, truncated}` |
| `screenshot` | `path: str \| None`, `full_page: bool = False` | `page.screenshot(path=<resolved>, full_page=...)`; no `type` argument: Playwright takes the format from the extension, as in the reference. `path` MUST end in `.png`, `.jpg` or `.jpeg`, otherwise error with nothing written. Always saves to disk; the image MUST NOT be returned to the model. `path` omitted → `screenshot_<UTC yyyymmddTHHMMSS>_<8 hex chars>.png`. `path` given → MUST be relative and resolve inside `screenshot_dir` (reject `..`, absolute paths, symlinks that escape it). Create the directory if missing | `{message: "Screenshot saved as <path>", path}`, where `path` is the saved file's absolute path |
| `evaluate` | `script: str`, `arg: Any \| None` | `page.evaluate(script, arg)`. On `Illegal return statement`, retry once with `(function() { <script> })()` (without `arg`) and add `"wrapped": true`. Result: JSON-serialisable value, or `repr()` if it isn't; R20 applies to its serialised form | `{result, truncated}`, plus `wrapped: true` after a retry. If `truncated` is true, `result` is the cut JSON string; otherwise it's the value |
| `new_tab` | `tab_id: str \| None` (non-empty if given), `url: str \| None` (non-empty if given) | `context.new_page()`; duplicate id → error, checked again after `new_page()` returns so a pop-up that took the id meanwhile isn't overwritten; becomes active; navigates if `url` is given (as `navigate`). If that navigation fails with an error, close the new tab (limited to 5 s), make the previous tab active again and return the error. If it times out (R21), keep the tab active and add ` The new tab <id> was kept.` to the R21 message | `{tab_id, message: "Created tab <id> and made it active"}` |
| `switch_tab` | `tab_id: str` | unknown → error listing ids; `bring_to_front()` (log a failure, don't fail) | `{tab_id, url}` |
| `close_tab` | `tab_id: str \| None` (default: active) | closing the last tab → error; otherwise R14 | `{closed_tab_id, active_tab_id}` |
| `list_tabs` | — | `page.url` needs no round trip; `page.title()` is limited to 2 s per tab. Per-tab failures and timeouts become `{url, error}` (`"tab is unresponsive"` on timeout), so one stuck tab doesn't fail the call | `{tabs: {<id>: {url, title, active}}}` |
| `get_cookies` | `urls: list[str] \| None` | `context.cookies(urls)` | `{cookies}` |
| `set_cookies` | `cookies: list[dict]` (non-empty). The argument description and docstring MUST state that each cookie needs `name`, `value`, and either `url` or both `domain` and `path`; optional: `expires`, `httpOnly`, `secure`, `sameSite` | `context.add_cookies`; Playwright validates the fields | `{message: "Set <n> cookies"}` |
| `network_intercept` | `action: Literal["start","read","stop"] = "start"`, `pattern: str \| None`, `capture_bodies: bool = False` | §6 | §6 |
| `execute_cdp` | `method: str`, `params: dict \| None` | `context.new_cdp_session(page)`, then `send(method, params or {})`; always `detach()` in `finally`. No method restrictions; removable via `exclude`; R20 applies to the serialised result | `{result, truncated}`. If `truncated` is true, `result` is the cut JSON string; otherwise it's the value |

### 5.1 `navigate` error messages

If the exception text contains a code below, the error text MUST be `Error: <message>` with the
message shown, where `<url>` is the `url` argument. Check in this order; the first match wins. Any
other exception: `Error: <exception text>`.

| Code in exception text | Message |
|---|---|
| `ERR_NAME_NOT_RESOLVED` | `Could not resolve domain '<url>'. The website might not exist or a network connectivity issue.` |
| `ERR_CONNECTION_REFUSED` | `Connection refused for '<url>'. The server might be down or blocking requests.` |
| `ERR_CONNECTION_TIMED_OUT` | `Connection timed out for '<url>'. The server might be slow or unreachable.` |
| `ERR_SSL_PROTOCOL_ERROR` | `SSL/TLS error when connecting to '<url>'. The site might have an invalid or expired certificate.` |
| `ERR_CERT_` (any suffix) | `Certificate error when connecting to '<url>'. The site's security certificate might be invalid.` |

## 6. `network_intercept`

| `action` | `pattern` | Behaviour | Payload |
|---|---|---|---|
| `start` | required, a non-empty Playwright URL glob; missing → error `pattern is required for action 'start'` | start recording matching requests in every tab of the session, including later ones; already active → update `capture_bodies` (applies to requests that complete after the call), keep the buffer | `{pattern, message: "Recording requests matching <pattern>"}` |
| `read` | optional (all active patterns if omitted) | return completed entries, oldest first, and remove them from the buffer | `{captures: {<pattern>: {requests: [...], pending, remaining, dropped, active: true}}}` |
| `stop` | optional (all active patterns if omitted) | stop recording, add still-pending requests as entries (below), then return everything as `read` does | as `read`, with `active: false` and `pending: 0` |

**Errors and empty cases**

- `read` / `stop` naming an inactive pattern → error listing the active patterns.
- `read` / `stop` without a pattern when none is active → success with `{captures: {}}`.
- More than 10 active patterns per session → error (internal constant).

**What is recorded**

- A request is recorded when the route handler for a pattern sees it. A request whose
  `redirected_from` was recorded is recorded too, under the same patterns: Playwright calls the
  route handler only for the first URL of a redirect chain, so each hop is found this way. A
  request that only a redirect brings into a pattern (the chain's first URL didn't match) is NOT
  recorded; the docstring and README MUST say so.
- An entry is added to the buffer only when its request completes (`requestfinished` or
  `requestfailed`), so each request is returned exactly once. `pending` is the number of recorded
  requests still in flight.
- On `stop`, each pending request becomes an entry with `failure: "in flight at stop"`, plus
  `status` / `status_text` / `content_type` if response headers have arrived (no bodies). This
  covers server-sent events, long polling and streaming downloads, which never complete.
- When a tab closes, each of its pending requests becomes an entry with `failure: "tab closed"`
  (Playwright sends no completion event for them), plus response fields if they arrived.
- Not recorded (Playwright limitations; the docstring and README MUST say so): requests handled by a
  service worker (`context.route` doesn't see them) and WebSocket traffic.

**Entry fields**

- `method`; `url` (≤ 2,000 chars); `resource_type`; `status`, `status_text`, `content_type` (from the
  response; `null` if none).
- `tab_id`: the tab of `request.frame.page`; `null` when it can't be determined. `request.frame`
  throws for service-worker requests and early navigations, and that MUST NOT lose the entry.
- `started_at` (ISO 8601) and `duration_ms`: wall-clock time from when the route handler (or, for a
  redirect hop, the `request` event) saw the request to its completion event.
- `failure`: `request.failure` for network failures, `"in flight at stop"` or `"tab closed"`; otherwise `null`. An HTTP 4xx/5xx has a `status` and `failure: null`.
- Headers MUST NOT be recorded. They MAY be read internally to decide body handling.

**Bodies (`capture_bodies=True`)**

- `request_body` is judged by the request's `Content-Type`, `response_body` by the response's.
- Textual types: `text/*`, `application/json`, `application/xml`, `application/javascript`,
  `application/x-www-form-urlencoded`, and any `*+json` or `*+xml` type. A textual body is read
  (`request.post_data_buffer`, `response.body()`), decoded as UTF-8 with replacement, and kept to
  2,000 chars.
- Any other type → `"<binary, N bytes>"`, with N from `await request.sizes()`, including N = 0.
  Non-textual bodies MUST NOT be read. A request or response with no body and no `Content-Type`
  (for example a GET) gives `null`.
- If a body can't be read (redirects, a body the browser has discarded, a failed request), the field
  is `null` and the entry is still recorded.

**Limits**

- Fields kept to 2,000 chars (`url`, bodies) are cut per R20: suffix added and `truncated: true` on
  the entry.
- The buffer holds 200 entries per pattern (internal constant). When it is full, the oldest entry
  is evicted and counted in `dropped`, which resets to 0 once returned.
- Payload size is `len(json.dumps(payload))`, with one budget of `max_content_chars` for the whole
  payload (all patterns together), filled in the order the patterns were started. `None` → no
  budget.
- `read` returns the oldest entries that fit and leaves the rest in the buffer, counted in
  `remaining`. It MUST return at least one entry if any exist, even if that exceeds the budget;
  that entry's bodies are cut per R20 first.
- `stop` returns what fits the same way, then discards the rest and adds it to `dropped`.
- Closing a session discards its buffers, including when a dropped connection closes it (R13).

**Implementation**

- Register with `context.route(pattern, handler)`.
- The handler marks the request as recorded and pending, and MUST call `route.fallback()` in a
  `finally`. It MUST NOT call `fulfill` or `abort`. Any failure while recording (for example
  `request.frame` throwing) MUST NOT stop `fallback()` or lose the entry.
- Completion comes from `requestfinished` / `requestfailed`. Redirect hops come from the `request`
  event (`redirected_from`).
- Handlers and listeners MUST NOT take the session lock.
- All buffer changes run on the driver loop. `read` / `stop` MUST take and clear the entries they
  return with no `await` in between, so an entry is never lost or returned twice.
- `stop` calls `unroute`, limited to 5 s; if that times out, the pattern is still removed from the
  active ones. Session close doesn't call `unroute`: closing the browser removes the routes, and
  `unroute` can wait on a stuck page (R12).
- A `start` that fails or is cancelled after `context.route` MUST remove that route (best-effort,
  limited to 5 s), so no route is left that `stop` can't reach.

**Docstring and README**

They MUST say:
- While any pattern is active, Playwright turns off the browser's HTTP cache and pauses every
  request in the session (not only matching ones), so pages load slower until `stop`.
- What isn't recorded: service-worker requests, WebSockets, and requests that only a redirect
  brings into a pattern.
- Patterns are Playwright globs: `*` doesn't cross `/`, `**` does, and a pattern without wildcards
  matches only that exact URL. Examples: `**/api/**`, `**/*.json`, `https://example.com/**`.

## 7. Packaging and docs

- `pyproject.toml`: add the extra
  `strands-agents-browser = ["strands-agents>=<same minimum as the strands-agents extra>", "playwright>=<lowest version with connect_over_cdp(headers=) and locator.press_sequentially>"]`.
  Add `playwright` to the dev group if tests need it. Run `uv lock`.
- `strands/README.md` MUST cover:
  - install, usage and cleanup
  - sessions and tabs
  - `include` / `exclude`
  - size limits and screenshot saving
  - `network_intercept`: everything §6 says the docstring and README must cover
- Docstrings in Google style, full type hints.

## 8. Tests

Unit tests in `tests/bedrock_agentcore/tools/integrations/{strands,playwright}/` (new directories,
each with `__init__.py`), with `BrowserClient` and Playwright mocked. `asyncio_mode = "auto"` is
already set, so async tests need no marker. Tests that drive an `Agent` use a stub model: a
`strands.models.Model` subclass whose `stream` returns scripted tool calls, then a final text message.
Concurrency tests MUST prove ordering with `asyncio.Event` barriers in the mocks, not with sleeps or
timing.

- T1. Per tool:
  - success has the R17 shape; errors have the R18 shape, and the text starts with `Error: `
  - a dependency raising → error result, no exception
  - validation, including non-positive timeouts and delays → error
  - omitted arguments not passed to Playwright
  - every Behaviour rule in the §5 table, including: `type` uses `fill` with `clear` and no `delay`,
    `press_sequentially` otherwise, and its result doesn't contain the text; `evaluate` retries on
    `Illegal return statement` and adds `wrapped: true`, and returns `repr()` for values that can't
    be serialised; `get_html`'s selector-timeout message; `new_tab` with a duplicate id → error, with
    an empty `tab_id` or `url` → error, and with `url` navigates; a `new_tab` navigation error closes
    the new tab and restores the previous active tab; a pop-up that arrives during `new_tab` and takes
    the requested id stays listed; `switch_tab` with an unknown id lists the ids, and a `bring_to_front`
    failure doesn't fail the call; `close_tab` defaults to the active tab; `list_tabs` per-tab
    errors, and a tab whose `title()` never returns gives `{url, error: "tab is unresponsive"}`
    while the other tabs are listed; `set_cookies` with an empty list → error
  - every tool's function is a coroutine function (R1)
- T2. Two consecutive `asyncio.run(...)` calls and two sync `agent(...)` calls reuse one AgentCore
  session and one CDP connection.
- T3. 5 concurrent calls on a fresh instance create one session. Calls on two sessions overlap;
  calls on one session don't.
- T4. Event loop and threads:
  - boto3 calls run on neither the calling loop's thread nor the driver loop's thread (R3)
  - the loop thread is named `bedrock-agentcore-browser-loop`, is a daemon, and isn't started
    before the first call (R2)
- T5. Sessions:
  - lazy default; R9 close/stop without creating
  - R10 name rules, duplicates
  - unknown session → error
  - creation (R11): `BrowserClient(region, integration_source="strands")`; `start` gets
    `identifier`, `name=<session name>`, `session_timeout_seconds` and `start_options`; the
    WebSocket headers reach `connect_over_cdp`; no contexts → error; an existing first page is reused
    as `main`, and a new page is opened only when there's none
  - closing (R12): the browser is closed before `stop()`; a failing browser close still calls
    `stop()`; the session leaves the registry either way; other sessions are untouched
  - a browser close that never returns still calls `stop()`, within 5 s (R12)
  - `start_session`, `stop_session` and `get_client()` (§2)
  - constructor: `max_content_chars` 0 or negative and `action_timeout_seconds` 0 or negative →
    `ValueError`; `None` accepted for both
- T6. Tabs:
  - `main` exists; ids never repeat
  - pop-ups registered and not activated
  - pages closed externally are removed and the active tab moves
  - closing the last tab → error
  - after all pages close, the next action opens a new `main` page
- T7. Dropped connection (R13):
  - the next action returns the R13 error, closes the browser, calls `BrowserClient.stop()` and
    removes the session; `connect_over_cdp` is not called again
  - named session: later calls get "not found"; default session: the call after the error starts a
    new AgentCore session
  - a drop during an action (the action raises or times out, then `is_connected()` is false) returns
    the R13 error from that same call and closes the session
  - with 3 calls queued on the session lock when the drop is found, all 3 get the R13 error
  - frozen connection: after an action times out and the interrupt times out, a hanging
    `Browser.getVersion` probe closes the session as R13 does and the call returns the R13 error; a
    probe that succeeds keeps the session
  - `network_intercept` buffers are discarded with the session
  - a failing `new_cdp_session` when a tab is added doesn't fail the action
- T8. Navigation:
  - all four tools wait for `networkidle`; a timeout → error
  - `back`/`forward` succeed when `go_back`/`go_forward` return `None` (no history, and
    same-document navigation); `url` is the URL after the call; they pass `wait_until="commit"`
  - each §5.1 code gives its exact message, tested with two `ERR_CERT_` codes
    (`ERR_CERT_AUTHORITY_INVALID`, `ERR_CERT_DATE_INVALID`); any other exception gives
    `Error: <exception text>`
- T9. Screenshots:
  - always saved; no image content in the result; the result has the absolute path
  - generated names don't collide for two screenshots in the same second
  - default `screenshot_dir` is `./screenshots`, created if missing
  - `path` rules: `..`, absolute paths and symlink escapes → error, with nothing written
  - format follows the extension (`.jpg`/`.jpeg` → JPEG, `.png` → PNG, generated names → PNG); any
    other extension → error, with nothing written
- T10. Truncation:
  - `get_text`, `get_html`, `evaluate` and `execute_cdp` over the limit → `truncated: true` and the
    suffix; under it → `truncated: false`
  - for `evaluate` / `execute_cdp`, `result` is the original value when not truncated and the cut
    JSON string when truncated
  - `max_content_chars=None` disables truncation
- T11. `network_intercept`:
  - every row and rule in §6
  - `fallback()` called even when recording raises, including `request.frame` throwing (entry kept,
    `tab_id: null`)
  - overlapping patterns both record
  - no deadlock with `navigate`
  - an in-flight request isn't returned until it completes, then is returned once; `pending` counts it
  - `stop` with a pending request returns it with `failure: "in flight at stop"`
  - closing a tab turns its pending requests into entries with `failure: "tab closed"`; `pending`
    drops accordingly
  - session close doesn't call `unroute`, and finishes when `unroute` would hang; `stop` with a
    hanging `unroute` returns within 5 s and the pattern is no longer active
  - a `start` cancelled (R21) after `context.route` removes the route
  - a zero-byte non-textual body gives `"<binary, 0 bytes>"`; no body and no `Content-Type` gives
    `null`
  - a request whose `redirected_from` was recorded is recorded under the same patterns
  - binary bodies aren't read and show `"<binary, N bytes>"`; the request body is judged by the
    request's content type
  - with `max_content_chars` smaller than one entry, `read` still returns one entry and `remaining`
    counts the rest; the budget covers all patterns together; `stop` over the budget adds the rest to
    `dropped`
  - an unreadable body (redirect, failed request) gives `null` and the entry is kept
  - entries completing during a `read` are neither lost nor returned twice
  - `read` with nothing active returns `{captures: {}}`; `start` without `pattern` gives the §6 error
- T12. `execute_cdp`: sends any method; detaches after success and when `send` raises.
- T13. Naming and subsets:
  - the default 22 names
  - `include` / `exclude` filter `tools`; unknown names or both set → `ValueError`
  - every tool is an attribute even when excluded
  - `BrowserTools("us-west-2", "aws.browser.v1")` → `TypeError` (keyword-only arguments)
  - an agent built from `[browser.navigate, browser.get_text]` calls `navigate` then `get_text`;
    both use the same default session and tab, with one AgentCore session started
- T14. Imports per R6 and R7, each in a subprocess so earlier imports don't hide a failure. R7 is
  simulated by blocking `playwright` in `sys.modules`.
- T15. Logs per R19, with `caplog`: `type`, `get_text`, `get_html`, `evaluate`, `get_cookies`,
  `set_cookies`, `execute_cdp` and `network_intercept` log none of their content, and a failure
  WARNING has the tool name and exception type.
- T16. Lifecycle:
  - `close()`, `aclose()` and both context managers (sync and async) stop every AgentCore session,
    stop Playwright and join the loop thread; each is idempotent (R15)
  - `close()` with three slow `stop()` calls finishes within 10 s (they run in parallel)
  - R16a, each with barriers in the fake `BrowserClient`:
    - a subprocess gets SIGINT while `start()` is running, and another while `connect_over_cdp` is
      running; each stops the started session (marker file)
    - a subprocess exits while a daemon thread is in the first tool call; its session is stopped
    - `close()` called while `close_browser_session` (and, separately, an R13 close) has removed the
      session from the registry but its `stop()` hasn't run yet: `stop()` runs exactly once
    - `close()` while a session finishes creating and its browser close is slow: `stop()` runs
  - garbage collection of an unclosed driver stops its sessions and warns once
  - `close()` followed by garbage collection runs once, with no warning
  - not collected while an `Agent` holds its tools
  - a finalizer triggered on the loop thread itself schedules cleanup and doesn't deadlock
  - a failing step doesn't stop later steps
  - a subprocess exiting without `close()` stops its session within 15 s, observed through a fake
    `BrowserClient` whose `stop()` writes a marker file
- T17. Timeouts (R21), parametrized over all 18 limited tools:
  - an action whose mocked Playwright call never returns fails after `action_timeout_seconds` with
    the R21 message
  - the session lock is released after the interrupt: the next call on that session runs, and a
    queued call doesn't start before `Runtime.terminateExecution` was sent (barrier)
  - `Runtime.terminateExecution` is sent to the tab the action ran on through its kept CDP session,
    including for `new_tab(url=...)` (the new tab, not the previous one); a failing or hanging send
    doesn't change the result or exceed its 5 s limit; a tab without a kept session is skipped
  - the tab and the session stay open; a timed-out `new_tab(url=...)` keeps its tab active and the
    message says so
  - cleanup that hangs during cancellation (for example `page.close()` in `new_tab`, `detach()` in
    `execute_cdp`) doesn't push the call past the limit + 5 s
  - creating the default session isn't counted: a slow `start` followed by a fast action succeeds
  - `init_browser_session`, `list_browser_sessions` and `close_browser_session` aren't limited;
    `close_tab` with a hanging `page.close()` returns its error within 5 s;
    `action_timeout_seconds=None` disables the limit

Integration tests in `tests_integ/tools/integrations/strands/`, following
`tests_integ/payments/integrations/strands/test_payment_tools_integration.py`:
`@pytest.mark.integration`, skipped without AWS credentials, region from `BEDROCK_TEST_REGION`
(default `us-west-2`).
- the §2 usage snippet
- one run exercising every tool against `https://example.com`, including `network_intercept`
  `start` → `navigate` → `read` returning the page request
- afterwards, `BrowserClient.list_sessions()` shows none of the test's sessions still running

CI doesn't run `tests_integ/tools/`, so run them by hand and report the result in the PR, or say
you couldn't.

## 9. Definition of done

- `uv run ruff check .`, `uv run ruff format --check .` and `uv run pytest tests/` pass.
- T1–T17 exist and pass; the integration tests ran, or the PR says why not.
- PR: conventional commit `feat(tools): ...`; the description lists behaviour differences from the reference; link a
  GitHub issue for this work and open one for TypeScript parity. Don't merge.
