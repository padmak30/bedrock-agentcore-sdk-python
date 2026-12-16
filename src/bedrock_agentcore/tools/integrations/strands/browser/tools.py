"""``BrowserTools``: Strands tools for AgentCore Browser."""

import os
from typing import Any, Iterable, Optional, Union

import boto3
from strands.types.tools import AgentTool

from ...playwright.browser import PlaywrightBrowser
from .._naming import select_names
from .content_tools import create_content_tools
from .cookie_tools import create_cookie_tools
from .interaction_tools import create_interaction_tools
from .navigation_tools import create_navigation_tools
from .network_tools import create_network_tools
from .session_tools import create_session_tools
from .tab_tools import create_tab_tools

_FACTORIES = (
    create_session_tools,
    create_navigation_tools,
    create_interaction_tools,
    create_content_tools,
    create_tab_tools,
    create_cookie_tools,
    create_network_tools,
)


class BrowserTools:
    """Strands tools backed by AgentCore Browser sessions driven through Playwright.

    Example:
        >>> with BrowserTools(region="us-west-2") as browser:
        ...     agent = Agent(tools=browser.tools)
        ...     agent("Open https://example.com and tell me the title")
    """

    tools: list[AgentTool]
    init_browser_session: AgentTool
    list_browser_sessions: AgentTool
    close_browser_session: AgentTool
    navigate: AgentTool
    back: AgentTool
    forward: AgentTool
    refresh: AgentTool
    click: AgentTool
    type: AgentTool
    press_key: AgentTool
    get_text: AgentTool
    get_html: AgentTool
    screenshot: AgentTool
    evaluate: AgentTool
    new_tab: AgentTool
    switch_tab: AgentTool
    close_tab: AgentTool
    list_tabs: AgentTool
    get_cookies: AgentTool
    set_cookies: AgentTool
    network_intercept: AgentTool
    execute_cdp: AgentTool

    def __init__(
        self,
        region: Optional[str] = None,
        *,
        identifier: str = "aws.browser.v1",
        session_timeout_seconds: int = 3600,
        start_options: Optional[dict[str, Any]] = None,
        max_content_chars: Optional[int] = 20_000,
        screenshot_dir: Union[str, "os.PathLike[str]"] = "screenshots",
        action_timeout_seconds: Optional[float] = 120,
        include: Optional[Iterable[str]] = None,
        exclude: Optional[Iterable[str]] = None,
    ) -> None:
        """Create the tools. No browser session starts until a tool needs one.

        Args:
            region: AWS region; defaults to the boto3 session region, then ``us-west-2``.
            identifier: Browser identifier, ``aws.browser.v1`` or a custom browser id.
            session_timeout_seconds: AgentCore session timeout.
            start_options: Extra keyword arguments for ``BrowserClient.start`` (viewport, proxy, profile, ...).
            max_content_chars: Limit for text returned to the model; ``None`` disables truncation.
            screenshot_dir: Directory screenshots are saved to, relative to the working directory.
            action_timeout_seconds: Time limit for each browser action; ``None`` disables it.
            include: Only expose these tool names.
            exclude: Expose every tool except these names.

        Raises:
            ValueError: If both ``include`` and ``exclude`` are set, or either names an unknown tool.
        """
        self._driver = PlaywrightBrowser(
            region or boto3.Session().region_name or "us-west-2",
            identifier=identifier,
            session_timeout_seconds=session_timeout_seconds,
            start_options=start_options,
            max_content_chars=max_content_chars,
            screenshot_dir=screenshot_dir,
            action_timeout_seconds=action_timeout_seconds,
        )
        all_tools = {t.tool_name: t for factory in _FACTORIES for t in factory(self._driver)}
        for name, agent_tool in all_tools.items():
            setattr(self, name, agent_tool)
        try:
            self.tools = [all_tools[name] for name in select_names(list(all_tools), include, exclude)]
        except ValueError:
            self._driver.close()
            raise

    async def start_session(self, session_name: Optional[str] = None, description: str = "Default session") -> None:
        """Start a browser session ahead of time; ``None`` starts the default session."""
        await self._driver.start_session(session_name, description)

    async def stop_session(self, session_name: Optional[str] = None) -> None:
        """Close a session and stop its AgentCore session; ``None`` means the default session."""
        await self._driver.stop_session(session_name)

    def get_client(self) -> PlaywrightBrowser:
        """Return the Playwright driver behind the tools."""
        return self._driver

    def close(self) -> None:
        """Close every session and stop the browser event loop. Idempotent."""
        self._driver.close()

    async def aclose(self) -> None:
        """Async version of :meth:`close`."""
        await self._driver.aclose()

    def __enter__(self) -> "BrowserTools":
        """Return the tools."""
        return self

    def __exit__(self, *exc: Any) -> None:
        """Close the tools."""
        self.close()

    async def __aenter__(self) -> "BrowserTools":
        """Return the tools."""
        return self

    async def __aexit__(self, *exc: Any) -> None:
        """Close the tools."""
        await self.aclose()
