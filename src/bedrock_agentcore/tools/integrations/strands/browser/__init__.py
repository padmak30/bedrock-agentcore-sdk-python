"""Strands tools for AgentCore Browser."""

try:
    import strands  # noqa: F401
except ImportError as e:
    raise ImportError(
        "The Strands browser tools need strands-agents. "
        "Install it with: pip install 'bedrock-agentcore[strands-agents-browser]'"
    ) from e

from .tools import BrowserTools  # noqa: E402

__all__ = ["BrowserTools"]
