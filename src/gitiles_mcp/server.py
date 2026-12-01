"""MCP server (stdio or Streamable HTTP) for browsing Google Gitiles repositories."""

from __future__ import annotations

import argparse
import logging
import os
import re
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

try:
    # Official mcp SDK v2.x renamed FastMCP -> MCPServer with the same high-level API.
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:  # pragma: no cover - fallback for official mcp SDK v1.x
    from mcp.server.fastmcp import FastMCP  # type: ignore[no-redef]

from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

from .client import DEFAULT_REF, DEFAULT_REPO, GitilesClient, GitilesError

logger = logging.getLogger(__name__)

DEFAULT_HTTP_HOST = "127.0.0.1"
DEFAULT_HTTP_PORT = 8000
DEFAULT_HTTP_PATH = "/mcp"
DEFAULT_LOOPBACK_HOSTS = ("127.0.0.1:*", "localhost:*", "[::1]:*")
DEFAULT_ALLOWED_ORIGINS = (
    "https://chatgpt.com",
    "https://gemini.google.com",
    "https://aistudio.google.com",
    "https://claude.ai",
)

_LOOPBACK_BIND_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_WILDCARD_BIND_HOSTS = frozenset({"0.0.0.0", "::", ""})
_VALID_MCP_PATH_RE = re.compile(r"^/(?:[A-Za-z0-9._~-]+/)*[A-Za-z0-9._~-]+$")

_client = GitilesClient()


@asynccontextmanager
async def _lifespan(_server: FastMCP) -> AsyncIterator[None]:
    try:
        yield
    finally:
        await _client.aclose()


mcp = FastMCP(
    name="gitiles-mcp",
    instructions=(
        "Browse Google Gitiles-hosted Linux kernel repositories (default: akpm/mm @ refs/heads/mm-new) "
        "via Gitiles JSON and ?format=TEXT APIs with built-in TTL caching. "
        "Tool `path` arguments accept either repository-relative paths or full kernel.googlesource.com URLs."
    ),
    lifespan=_lifespan,
)


@mcp.custom_route("/health", methods=["GET"])
async def health(_request: Request) -> JSONResponse:
    """Lightweight healthcheck endpoint for reverse proxies and systemd probes."""
    return JSONResponse({"status": "ok", "service": "gitiles-mcp"})


@mcp.tool()
async def list_dir(
    path: str = "",
    ref: str = DEFAULT_REF,
    repo: str = DEFAULT_REPO,
) -> str:
    """List files and subdirectories in a Gitiles directory.

    Args:
        path: Relative directory path (e.g. "mm", "") or a full Gitiles URL.
        ref: Git ref (branch, tag, or commit SHA). Ignored if `path` is a full Gitiles URL with a ref.
        repo: Gitiles repository base URL. Ignored if `path` is a full Gitiles URL.
    """
    try:
        return await _client.list_dir(path=path, ref=ref, repo=repo)
    except (GitilesError, ValueError) as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool()
async def read_file(
    path: str,
    start_line: int = 1,
    end_line: int = 200,
    ref: str = DEFAULT_REF,
    repo: str = DEFAULT_REPO,
) -> str:
    """Read a line-numbered slice of a file from Gitiles (`?format=TEXT`, Base64-decoded, cached).

    Args:
        path: Relative file path (e.g. "mm/Makefile") or a full Gitiles file URL.
        start_line: 1-based inclusive start line number (default: 1).
        end_line: 1-based inclusive end line number (default: 200).
        ref: Git ref (branch, tag, or commit SHA). Ignored if `path` is a full Gitiles URL with a ref.
        repo: Gitiles repository base URL. Ignored if `path` is a full Gitiles URL.
    """
    try:
        return await _client.read_file(
            path=path,
            start_line=start_line,
            end_line=end_line,
            ref=ref,
            repo=repo,
        )
    except (GitilesError, ValueError) as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool()
async def search_in_file(
    path: str,
    pattern: str,
    context_lines: int = 2,
    max_matches: int = 30,
    ref: str = DEFAULT_REF,
    repo: str = DEFAULT_REPO,
) -> str:
    """Search a regular expression inside a Gitiles file, returning matching lines with context.

    Args:
        path: Relative file path (e.g. "mm/page_alloc.c") or a full Gitiles file URL.
        pattern: Python regular expression to search for on each line.
        context_lines: Number of surrounding context lines to include (default: 2).
        max_matches: Maximum number of matching lines to display (default: 30).
        ref: Git ref (branch, tag, or commit SHA). Ignored if `path` is a full Gitiles URL with a ref.
        repo: Gitiles repository base URL. Ignored if `path` is a full Gitiles URL.
    """
    try:
        return await _client.search_in_file(
            path=path,
            pattern=pattern,
            context_lines=context_lines,
            max_matches=max_matches,
            ref=ref,
            repo=repo,
        )
    except (GitilesError, ValueError) as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool()
async def get_log(
    path: str = "",
    limit: int = 15,
    ref: str = DEFAULT_REF,
    repo: str = DEFAULT_REPO,
) -> str:
    """Fetch recent commit history from Gitiles (`+log`).

    Args:
        path: Optional relative path or full Gitiles URL. Leave empty for branch-level log.
        limit: Maximum number of commits to return (default: 15, capped at 100).
        ref: Git ref (branch, tag, or commit SHA). Ignored if `path` is a full Gitiles URL with a ref.
        repo: Gitiles repository base URL. Ignored if `path` is a full Gitiles URL.
    """
    try:
        return await _client.get_log(path=path, limit=limit, ref=ref, repo=repo)
    except (GitilesError, ValueError) as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool()
async def list_refs(
    prefix: str = "refs/heads/mm",
    repo: str = DEFAULT_REPO,
) -> str:
    """List Gitiles repository refs matching a prefix (e.g. `refs/heads/mm`).

    Args:
        prefix: Ref name prefix to filter by (default: "refs/heads/mm").
        repo: Gitiles repository base URL.
    """
    try:
        return await _client.list_refs(prefix=prefix, repo=repo)
    except (GitilesError, ValueError) as exc:
        raise ToolError(str(exc)) from exc


def is_valid_mcp_path(path: str) -> bool:
    """Validate that `path` is a clean absolute URL path and not `/health`."""
    if not path or path == "/health":
        return False
    if ".." in path.split("/"):
        return False
    return bool(_VALID_MCP_PATH_RE.match(path))


def _parse_csv(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _default_allowed_hosts(host: str) -> tuple[str, ...]:
    hosts = list(DEFAULT_LOOPBACK_HOSTS)
    cleaned = host.strip()
    if cleaned and cleaned not in _LOOPBACK_BIND_HOSTS and cleaned not in _WILDCARD_BIND_HOSTS:
        pattern = f"[{cleaned}]:*" if ":" in cleaned and not cleaned.startswith("[") else f"{cleaned}:*"
        if pattern not in hosts:
            hosts.append(pattern)
    return tuple(hosts)


@dataclass(frozen=True, slots=True)
class HttpSettings:
    """Resolved settings for Streamable HTTP deployment mode."""

    host: str = DEFAULT_HTTP_HOST
    port: int = DEFAULT_HTTP_PORT
    path: str = DEFAULT_HTTP_PATH
    allowed_hosts: tuple[str, ...] = DEFAULT_LOOPBACK_HOSTS
    allowed_origins: tuple[str, ...] = DEFAULT_ALLOWED_ORIGINS

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> HttpSettings:
        host = (args.host or DEFAULT_HTTP_HOST).strip()
        port = int(args.port)
        raw_path = args.path if args.path is not None else os.environ.get("GITILES_MCP_PATH", DEFAULT_HTTP_PATH)
        if not is_valid_mcp_path(raw_path):
            raise ValueError(f"Invalid MCP path: {raw_path!r}")

        hosts_raw = args.allowed_hosts if args.allowed_hosts is not None else os.environ.get("GITILES_MCP_ALLOWED_HOSTS")
        allowed_hosts = _parse_csv(hosts_raw) or _default_allowed_hosts(host)

        origins_raw = (
            args.allowed_origins if args.allowed_origins is not None else os.environ.get("GITILES_MCP_ALLOWED_ORIGINS")
        )
        allowed_origins = _parse_csv(origins_raw) or DEFAULT_ALLOWED_ORIGINS

        return cls(
            host=host,
            port=port,
            path=raw_path,
            allowed_hosts=allowed_hosts,
            allowed_origins=allowed_origins,
        )

    def is_exposed_without_secret(self) -> bool:
        """Return True when bound to a non-loopback address on the default `/mcp` path."""
        return self.host not in _LOOPBACK_BIND_HOSTS and self.path == DEFAULT_HTTP_PATH


class _GetWithoutSse405Middleware:
    """Return 405 Method Not Allowed on GET without `Accept: text/event-stream`."""

    def __init__(self, app: ASGIApp, mcp_path: str) -> None:
        self.app = app
        self._mcp_path = mcp_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and scope.get("method") == "GET"
            and scope.get("path") == self._mcp_path
        ):
            accept = ""
            for key, value in scope.get("headers", ()):
                if key.lower() == b"accept":
                    accept = value.decode("latin-1").lower()
                    break
            if "text/event-stream" not in accept:
                response = Response(
                    content="Method Not Allowed: use POST for Streamable HTTP or include Accept: text/event-stream",
                    status_code=405,
                    headers={"Allow": "POST, DELETE"},
                    media_type="text/plain",
                )
                await response(scope, receive, send)
                return

        await self.app(scope, receive, send)


def build_http_app(settings: HttpSettings) -> ASGIApp:
    """Build the Starlette/ASGI application for Streamable HTTP mode."""
    transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=list(settings.allowed_hosts),
        allowed_origins=list(settings.allowed_origins),
    )
    app = mcp.streamable_http_app(
        streamable_http_path=settings.path,
        transport_security=transport_security,
        host=settings.host,
    )
    return _GetWithoutSse405Middleware(app, mcp_path=settings.path)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for stdio or Streamable HTTP mode."""
    parser = argparse.ArgumentParser(
        prog="gitiles-mcp",
        description="MCP server for browsing Google Gitiles repositories.",
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "http"),
        default=os.environ.get("GITILES_MCP_TRANSPORT", "stdio"),
        help="Transport protocol: stdio (default) or http (Streamable HTTP).",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("GITILES_MCP_HOST", DEFAULT_HTTP_HOST),
        help="Bind host for HTTP mode (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("GITILES_MCP_PORT", str(DEFAULT_HTTP_PORT))),
        help="Bind port for HTTP mode (default: 8000).",
    )
    parser.add_argument(
        "--path",
        default=None,
        help="HTTP endpoint path (default: env GITILES_MCP_PATH or /mcp).",
    )
    parser.add_argument(
        "--allowed-hosts",
        default=None,
        help="Comma-separated allowed Host header patterns (default: env GITILES_MCP_ALLOWED_HOSTS).",
    )
    parser.add_argument(
        "--allowed-origins",
        default=None,
        help="Comma-separated allowed Origin headers (default: env GITILES_MCP_ALLOWED_ORIGINS).",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> None:
    """Run the gitiles-mcp server over stdio (default) or Streamable HTTP."""
    args = parse_args(argv)
    if args.transport == "stdio":
        mcp.run(transport="stdio")
        return

    import uvicorn

    settings = HttpSettings.from_args(args)
    if settings.is_exposed_without_secret():
        logger.warning(
            "gitiles-mcp is bound to %s:%d on default path %s without a secret path segment.",
            settings.host,
            settings.port,
            settings.path,
        )

    app = build_http_app(settings)
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        proxy_headers=True,
        forwarded_allow_ips="*",
    )


if __name__ == "__main__":
    main()
