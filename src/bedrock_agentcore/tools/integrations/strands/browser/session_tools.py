"""Session tools."""

from typing import Any, Optional

from strands import tool
from strands.types.tools import AgentTool

from ...playwright.browser import PlaywrightBrowser
from .._results import run


def create_session_tools(driver: PlaywrightBrowser) -> list[AgentTool]:
    """Create the session tools bound to ``driver``."""

    @tool
    async def init_browser_session(session_name: str, description: str) -> dict[str, Any]:
        """Create a new named browser session.

        Only needed for extra sessions: every other tool uses a default session, created on first
        use, when session_name is omitted.

        Args:
            session_name: Name for the new session: 10-36 lowercase letters, digits or hyphens.
            description: What this session will be used for.
        """
        return await run("init_browser_session", driver.init_browser_session(session_name, description))

    @tool
    async def list_browser_sessions() -> dict[str, Any]:
        """List the open browser sessions with their tab count and active tab."""
        return await run("list_browser_sessions", driver.list_browser_sessions())

    @tool
    async def close_browser_session(session_name: Optional[str] = None) -> dict[str, Any]:
        """Close a browser session and all its tabs.

        Args:
            session_name: Session to close; omit for the default session.
        """
        return await run("close_browser_session", driver.close_browser_session(session_name))

    return [init_browser_session, list_browser_sessions, close_browser_session]
