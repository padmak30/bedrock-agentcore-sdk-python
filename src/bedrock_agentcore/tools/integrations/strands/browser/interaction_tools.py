"""Interaction tools."""

from typing import Any, Optional

from strands import tool
from strands.types.tools import AgentTool

from ...playwright.browser import PlaywrightBrowser
from .._results import run


def create_interaction_tools(driver: PlaywrightBrowser) -> list[AgentTool]:
    """Create the interaction tools bound to ``driver``."""

    @tool
    async def click(selector: str, timeout: Optional[int] = None, session_name: Optional[str] = None) -> dict[str, Any]:
        """Click the element matching a CSS selector in the active tab.

        Args:
            selector: CSS selector of the element to click.
            timeout: Maximum wait for the element, in milliseconds.
            session_name: Session to use; omit for the default session.
        """
        return await run("click", driver.click(selector, timeout=timeout, session_name=session_name))

    @tool
    async def type(
        selector: str,
        text: str,
        clear: bool = True,
        delay: Optional[int] = None,
        timeout: Optional[int] = None,
        session_name: Optional[str] = None,
    ) -> dict[str, Any]:
        """Type text into an input element in the active tab.

        Args:
            selector: CSS selector of the input element.
            text: Text to type.
            clear: Clear the element before typing.
            delay: Delay between key presses, in milliseconds; types key by key when set.
            timeout: Maximum wait for the element, in milliseconds.
            session_name: Session to use; omit for the default session.
        """
        return await run(
            "type",
            driver.type(selector, text, clear=clear, delay=delay, timeout=timeout, session_name=session_name),
        )

    @tool
    async def press_key(key: str, session_name: Optional[str] = None) -> dict[str, Any]:
        """Press a keyboard key in the active tab, for example Enter, Tab, Escape or ArrowDown.

        Args:
            key: Key to press, in Playwright key syntax (e.g. "Enter", "Control+A").
            session_name: Session to use; omit for the default session.
        """
        return await run("press_key", driver.press_key(key, session_name=session_name))

    return [click, type, press_key]
