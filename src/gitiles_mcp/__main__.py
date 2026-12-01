"""Allow `python -m gitiles_mcp` (used by tests and the container image)."""

from .server import main

main()
