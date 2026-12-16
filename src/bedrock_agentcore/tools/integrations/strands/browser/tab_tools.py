"""Tab tools."""

from typing import Any, Optional

from strands import tool
from strands.types.tools import AgentTool

from ...playwright.browser import PlaywrightBrowser
from .._results import run


def create_tab_tools(driver: PlaywrightBrowser) -> list[AgentTool]:
    """Create the tab tools bound to ``driver``."""

    @tool
    async def new_tab(
        tab_id: Optional[str] = None, url: Optional[str] = None, session_name: Optional[str] = None
    ) -> dict[str, Any]:
        """Open a new tab, make it active and optionally navigate it to a URL.

        Args:
            tab_id: Id for the new tab; omit for a generated id.
            url: URL to open in the new tab.
            session_name: Session to use; omit for the default session.
        """
        return await run("new_tab", driver.new_tab(tab_id, url, session_name=session_name))

    @tool
    async def switch_tab(tab_id: str, session_name: Optional[str] = None) -> dict[str, Any]:
        """Make another tab the active tab.

        Args:
            tab_id: Id of the tab to switch to, as returned by list_tabs.
            session_name: Session to use; omit for the default session.
        """
        return await run("switch_tab", driver.switch_tab(tab_id, session_name=session_name))

    @tool
    async def close_tab(tab_id: Optional[str] = None, session_name: Optional[str] = None) -> dict[str, Any]:
        """Close a tab. The last remaining tab can't be closed.

        Args:
            tab_id: Id of the tab to close; omit for the active tab.
            session_name: Session to use; omit for the default session.
        """
        return await run("close_tab", driver.close_tab(tab_id, session_name=session_name))

    @tool
    async def list_tabs(session_name: Optional[str] = None) -> dict[str, Any]:
        """List the tabs of a session with their URL, title and which one is active.

        Args:
            session_name: Session to use; omit for the default session.
        """
        return await run("list_tabs", driver.list_tabs(session_name=session_name))

    return [new_tab, switch_tab, close_tab, list_tabs]
