"""Cookie tools."""

from typing import Any, Optional

from strands import tool
from strands.types.tools import AgentTool

from ...playwright.browser import PlaywrightBrowser
from .._results import run


def create_cookie_tools(driver: PlaywrightBrowser) -> list[AgentTool]:
    """Create the cookie tools bound to ``driver``."""

    @tool
    async def get_cookies(urls: Optional[list[str]] = None, session_name: Optional[str] = None) -> dict[str, Any]:
        """Get the cookies of the browser session.

        Args:
            urls: Only return cookies for these URLs; omit for all cookies.
            session_name: Session to use; omit for the default session.
        """
        return await run("get_cookies", driver.get_cookies(urls, session_name=session_name))

    @tool
    async def set_cookies(cookies: list[dict[str, Any]], session_name: Optional[str] = None) -> dict[str, Any]:
        """Set cookies in the browser session.

        Each cookie needs "name", "value", and either "url" or both "domain" and "path".
        Optional fields: "expires" (Unix time in seconds), "httpOnly", "secure", "sameSite"
        ("Strict", "Lax" or "None").

        Args:
            cookies: Cookies to set (at least one). Each needs name, value, and either url or both
                domain and path; optional: expires, httpOnly, secure, sameSite.
            session_name: Session to use; omit for the default session.
        """
        return await run("set_cookies", driver.set_cookies(cookies, session_name=session_name))

    return [get_cookies, set_cookies]
