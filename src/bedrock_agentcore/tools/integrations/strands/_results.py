"""Tool result helpers shared by the Strands integrations."""

import logging
from typing import Any, Awaitable

logger = logging.getLogger(__name__)


def success(payload: Any) -> dict[str, Any]:
    """Wrap ``payload`` as a successful tool result."""
    return {"status": "success", "content": [{"json": payload}]}


def error(message: str) -> dict[str, Any]:
    """Build an error tool result."""
    return {"status": "error", "content": [{"text": f"Error: {message}"}]}


async def run(tool_name: str, action: Awaitable[Any]) -> dict[str, Any]:
    """Await ``action`` and turn its payload or exception into a tool result; never raises ``Exception``."""
    try:
        return success(await action)
    except Exception as e:
        logger.warning("Tool %s failed: %s", tool_name, type(e).__name__)
        return error(str(e) or type(e).__name__)
