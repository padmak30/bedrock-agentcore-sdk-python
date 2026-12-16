"""Network and CDP tools."""

from typing import Any, Literal, Optional

from strands import tool
from strands.types.tools import AgentTool

from ...playwright.browser import PlaywrightBrowser
from .._results import run


def create_network_tools(driver: PlaywrightBrowser) -> list[AgentTool]:
    """Create the network and CDP tools bound to ``driver``."""

    @tool
    async def network_intercept(
        action: Literal["start", "read", "stop"] = "start",
        pattern: Optional[str] = None,
        capture_bodies: bool = False,
        session_name: Optional[str] = None,
    ) -> dict[str, Any]:
        """Record network requests whose URL matches a pattern, in every tab of the session.

        "start" begins recording a pattern; "read" returns the completed requests recorded since
        the last read (oldest first); "stop" stops recording and returns what's left, including
        requests still in flight. Requests are recorded, never modified or blocked.

        Patterns are Playwright URL globs: "*" doesn't cross "/", "**" does, and a pattern without
        wildcards matches only that exact URL. Examples: "**/api/**", "**/*.json",
        "https://example.com/**".

        While any pattern is active, the browser's HTTP cache is off and every request in the
        session (not only matching ones) is paused briefly, so pages load slower until "stop".
        Not recorded: requests handled by a service worker, WebSocket traffic, and requests that
        only a redirect brings into a pattern (the chain's first URL has to match).

        Args:
            action: "start", "read" or "stop".
            pattern: URL glob. Required for "start"; for "read" and "stop", omit for all active
                patterns.
            capture_bodies: With "start", also record textual request and response bodies.
            session_name: Session to use; omit for the default session.
        """
        return await run(
            "network_intercept",
            driver.network_intercept(action, pattern, capture_bodies, session_name=session_name),
        )

    @tool
    async def execute_cdp(
        method: str, params: Optional[dict[str, Any]] = None, session_name: Optional[str] = None
    ) -> dict[str, Any]:
        """Send a Chrome DevTools Protocol command for the active tab and return its result.

        Args:
            method: CDP method, for example "Page.getLayoutMetrics" or "Network.getCookies".
            params: Parameters for the method.
            session_name: Session to use; omit for the default session.
        """
        return await run("execute_cdp", driver.execute_cdp(method, params, session_name=session_name))

    return [network_intercept, execute_cdp]
