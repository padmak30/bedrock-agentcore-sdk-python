"""Navigation tools."""

from typing import Any, Optional

from strands import tool
from strands.types.tools import AgentTool

from ...playwright.browser import PlaywrightBrowser
from .._results import run


def create_navigation_tools(driver: PlaywrightBrowser) -> list[AgentTool]:
    """Create the navigation tools bound to ``driver``."""

    @tool
    async def navigate(url: str, session_name: Optional[str] = None) -> dict[str, Any]:
        """Navigate the active tab to a URL and wait until the network is idle.

        Args:
            url: URL to open.
            session_name: Session to use; omit for the default session.
        """
        return await run("navigate", driver.navigate(url, session_name=session_name))

    @tool
    async def back(session_name: Optional[str] = None) -> dict[str, Any]:
        """Go back to the previous page in the active tab's history.

        Args:
            session_name: Session to use; omit for the default session.
        """
        return await run("back", driver.back(session_name=session_name))

    @tool
    async def forward(session_name: Optional[str] = None) -> dict[str, Any]:
        """Go forward to the next page in the active tab's history.

        Args:
            session_name: Session to use; omit for the default session.
        """
        return await run("forward", driver.forward(session_name=session_name))

    @tool
    async def refresh(session_name: Optional[str] = None) -> dict[str, Any]:
        """Reload the page in the active tab.

        Args:
            session_name: Session to use; omit for the default session.
        """
        return await run("refresh", driver.refresh(session_name=session_name))

    return [navigate, back, forward, refresh]
