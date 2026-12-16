# Strands tools for AgentCore

## Browser tools

`BrowserTools` gives a [Strands](https://strandsagents.com) agent 22 tools backed by an
[AgentCore Browser](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/browser-tool.html)
session, driven through Playwright.

### Install

```bash
pip install 'bedrock-agentcore[strands-agents-browser]'
```

Playwright connects to the remote AgentCore browser over CDP, so `playwright install` isn't needed.

### Usage and cleanup

```python
from strands import Agent
from bedrock_agentcore.tools.integrations.strands import BrowserTools

with BrowserTools(region="us-west-2") as browser:
    agent = Agent(tools=browser.tools)
    agent("Open https://example.com and tell me the title")
    agent("Open https://example.org in a new tab, then list the tabs")
```

Leaving the `with` block (or calling `close()`, or `await aclose()` / `async with`) closes every
browser session, stops the AgentCore sessions and stops the background event loop. If you forget,
the same cleanup runs when the object is garbage collected or the interpreter exits (including after
Ctrl-C), with a warning. A `SIGTERM` (for example from a container runtime) ends the process without
running that cleanup, so the AgentCore sessions keep running until their timeout. If your process can
be stopped that way, close the tools from a handler:

```python
import signal
import sys

def stop(signum, frame):
    browser.close()
    sys.exit(0)

signal.signal(signal.SIGTERM, stop)
```

Inside `async` code, use `async with` or `await browser.aclose()`: a plain `close()` blocks the event
loop while it waits, and logs a warning saying so.

`region` defaults to the boto3 session region, then `us-west-2`. Other options:

| Option | Default | Meaning |
|---|---|---|
| `identifier` | `aws.browser.v1` | Browser to start: the default browser or a custom browser id |
| `session_timeout_seconds` | `3600` | AgentCore session timeout |
| `start_options` | `None` | Extra keyword arguments for `BrowserClient.start`: `viewport`, `proxy_configuration`, `profile_configuration`, ... |
| `max_content_chars` | `20000` | Size limit for text returned to the model; `None` disables it |
| `screenshot_dir` | `screenshots` | Where screenshots are saved, relative to the working directory |
| `action_timeout_seconds` | `120` | Time limit for each action, see below; `None` disables it |
| `include` / `exclude` | `None` | Tool subset, see below |

The tools work from sync `agent(...)` calls, from async code, and with Strands' concurrent tool
calls: Playwright runs on its own event loop thread, actions on one session run one at a time, and
actions on different sessions can run in parallel.

### Sessions and tabs

Every tool except `list_browser_sessions` takes `session_name`; it's required for
`init_browser_session` and optional elsewhere. Without it, a tool uses a session named `default`,
created on first use. `init_browser_session` creates more named sessions (10-36 lowercase letters,
digits or hyphens), `list_browser_sessions` lists them and `close_browser_session` closes one.
From code, `await browser.start_session()` starts a session ahead of time, `await
browser.stop_session()` stops one, and `browser.get_client()` returns the underlying
`PlaywrightBrowser` driver, which has one async method per tool.

Each session starts with a tab named `main`. `new_tab` opens a tab and makes it active;
`switch_tab`, `close_tab` and `list_tabs` manage them. Pages opened by the site (pop-ups,
`target=_blank` links) appear as new tabs but don't become active. There is no reconnect: if a
session's connection to the browser drops, the next action closes that session (stopping the
AgentCore session) and returns an error. For the default session, the call after that starts a new
default session; a named session has to be created again with `init_browser_session`.

Every action except `init_browser_session`, `list_browser_sessions`, `close_browser_session` and
`close_tab` fails after `action_timeout_seconds`, for example when a script keeps the page busy. The
tools then stop the script running in the tab the action was using; the tab and the session stay
open. A pop-up that opens in its own renderer and is already stuck when it appears can't be
stopped this way; close it with `close_tab`.

| Group | Tools |
|---|---|
| Sessions | `init_browser_session`, `list_browser_sessions`, `close_browser_session` |
| Navigation | `navigate`, `back`, `forward`, `refresh` |
| Interaction | `click`, `type`, `press_key` |
| Content | `get_text`, `get_html`, `screenshot`, `evaluate` |
| Tabs | `new_tab`, `switch_tab`, `close_tab`, `list_tabs` |
| Cookies | `get_cookies`, `set_cookies` |
| Network and CDP | `network_intercept`, `execute_cdp` |

### Choosing tools

```python
BrowserTools(include=["navigate", "get_text"])   # only these
BrowserTools(exclude=["evaluate", "execute_cdp"])  # everything else
Agent(tools=[browser.navigate, browser.get_text])  # or pick attributes
```

Unknown names, or passing both `include` and `exclude`, raise `ValueError`. Every tool is an
attribute of `BrowserTools` even when it's excluded from `tools`.

### Size limits and screenshots

`get_text`, `get_html`, `evaluate` and `execute_cdp` cut output longer than `max_content_chars`,
add `... [truncated <n> chars]` and return `"truncated": true`. `network_intercept` doesn't cut its
output: a `read` returns the entries that fit in `max_content_chars` and leaves the rest for the next
`read` (see below). Only a single entry too large to fit has its bodies shortened, with the same
suffix and `"truncated": true` on that entry.

`screenshot` always saves the image to disk and returns its absolute path; the image is never sent
to the model. Without `path`, it's named `screenshot_<UTC timestamp>_<random>.png`. A `path` must
be relative, stay inside `screenshot_dir`, and end in `.png`, `.jpg` or `.jpeg`, which also sets
the format. The directory is created if missing.

### Recording network requests

`network_intercept` records requests whose URL matches a pattern, in every tab of the session:

- `action="start", pattern=...` starts recording. `capture_bodies=True` also records textual
  request and response bodies (up to 2,000 chars each; other types show as `<binary, N bytes>`).
- `action="read"` returns completed requests, oldest first, and removes them from the buffer.
- `action="stop"` stops recording and returns what's left, including requests still in flight
  (`failure: "in flight at stop"`). Requests of a tab that closes mid-flight come back with
  `failure: "tab closed"`.

Patterns are Playwright URL globs: `*` doesn't cross `/`, `**` does, and a pattern without
wildcards matches only that exact URL. Examples: `**/api/**`, `**/*.json`, `https://example.com/**`.

Each entry has `method`, `url`, `resource_type`, `status`, `status_text`, `content_type`, `tab_id`,
`started_at`, `duration_ms` and `failure`; headers are never recorded. Each pattern buffers up to
200 entries (older ones are counted in `dropped`), and a `read` returns what fits in
`max_content_chars`, leaving the rest for the next `read` (`remaining`).

While any pattern is active, Playwright turns off the browser's HTTP cache and pauses every request
in the session (not only matching ones), so pages load slower until `stop`. Not recorded: requests
handled by a service worker, WebSocket traffic, and requests that only a redirect brings into a
pattern (the first URL of the redirect chain has to match; later hops of a matching chain are
recorded).
