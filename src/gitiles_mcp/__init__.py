"""gitiles-mcp: MCP server (stdio or Streamable HTTP) for browsing Google Gitiles repositories."""

from .client import DEFAULT_REF, DEFAULT_REPO, GitilesClient
from .server import main, mcp

__all__ = [
    "DEFAULT_REF",
    "DEFAULT_REPO",
    "GitilesClient",
    "main",
    "mcp",
]
