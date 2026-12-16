"""Content tools."""

from typing import Any, Optional

from strands import tool
from strands.types.tools import AgentTool

from ...playwright.browser import PlaywrightBrowser
from .._results import run


def create_content_tools(driver: PlaywrightBrowser) -> list[AgentTool]:
    """Create the content tools bound to ``driver``."""

    @tool
    async def get_text(selector: Optional[str] = None, session_name: Optional[str] = None) -> dict[str, Any]:
        """Get the text content of an element, or of the whole page.

        Args:
            selector: CSS selector of the element; omit for the page body.
            session_name: Session to use; omit for the default session.
        """
        return await run("get_text", driver.get_text(selector, session_name=session_name))

    @tool
    async def get_html(selector: Optional[str] = None, session_name: Optional[str] = None) -> dict[str, Any]:
        """Get the HTML of the page, or the inner HTML of an element.

        Args:
            selector: CSS selector of the element; omit for the full page.
            session_name: Session to use; omit for the default session.
        """
        return await run("get_html", driver.get_html(selector, session_name=session_name))

    @tool
    async def screenshot(
        path: Optional[str] = None, full_page: bool = False, session_name: Optional[str] = None
    ) -> dict[str, Any]:
        """Save a screenshot of the active tab to disk and return the file path (not the image).

        Args:
            path: File name relative to the screenshot directory, ending in .png, .jpg or .jpeg;
                omit for a generated .png name.
            full_page: Capture the full scrollable page instead of the viewport.
            session_name: Session to use; omit for the default session.
        """
        return await run("screenshot", driver.screenshot(path, full_page=full_page, session_name=session_name))

    @tool
    async def evaluate(script: str, arg: Optional[Any] = None, session_name: Optional[str] = None) -> dict[str, Any]:
        """Evaluate JavaScript in the active tab and return the result.

        Args:
            script: JavaScript expression or function to evaluate.
            arg: Optional argument passed to the function.
            session_name: Session to use; omit for the default session.
        """
        return await run("evaluate", driver.evaluate(script, arg, session_name=session_name))

    return [get_text, get_html, screenshot, evaluate]
