"""Tests for the HTTP deployment mode: repo-host allowlist, capability path, header guards."""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver.exceptions import ToolError

from gitiles_mcp.client import (
    DEFAULT_REPO,
    GitilesClient,
    GitilesError,
    GitilesNetworkError,
    allowed_repo_hosts,
    ensure_repo_host_allowed,
    is_host_allowed,
    resolve_gitiles_target,
)
from gitiles_mcp.server import HttpSettings, build_http_app, is_valid_mcp_path, mcp, parse_args

SECRET = "0123456789abcdef0123456789abcdef"

INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "pytest", "version": "0"},
    },
}
MCP_HEADERS = {"content-type": "application/json", "accept": "application/json, text/event-stream"}


# ---------------------------------------------------------------------------
# 1. Repository host allowlist (closes the SSRF hole of a public `repo=` argument)
# ---------------------------------------------------------------------------


def test_repo_host_allowlist_defaults_and_env_override(monkeypatch) -> None:
    monkeypatch.delenv("GITILES_MCP_ALLOWED_REPO_HOSTS", raising=False)
    assert allowed_repo_hosts() == ("*.googlesource.com",)
    assert is_host_allowed("kernel.googlesource.com", allowed_repo_hosts())
    assert is_host_allowed("Android.googlesource.com", allowed_repo_hosts())
    assert not is_host_allowed("192.168.10.147", allowed_repo_hosts())
    assert not is_host_allowed("googlesource.com.evil.example", allowed_repo_hosts())
    assert ensure_repo_host_allowed(DEFAULT_REPO) == DEFAULT_REPO
    with pytest.raises(GitilesError, match="not allowed"):
        resolve_gitiles_target("", repo="http://192.168.10.147:8888/internal")
    with pytest.raises(GitilesError, match="not allowed"):
        resolve_gitiles_target("http://127.0.0.1:8000/pub/scm/x/+/refs/heads/main/README")
    monkeypatch.setenv("GITILES_MCP_ALLOWED_REPO_HOSTS", "gitiles.example.org, *")
    assert allowed_repo_hosts() == ("gitiles.example.org", "*")
    target = resolve_gitiles_target("", repo="http://192.168.10.147:8888/internal")
    assert target.repo == "http://192.168.10.147:8888/internal"


def test_list_refs_rejects_disallowed_host_before_any_request(monkeypatch) -> None:
    monkeypatch.delenv("GITILES_MCP_ALLOWED_REPO_HOSTS", raising=False)

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"network must not be reached: {request.url}")

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            client = GitilesClient(http_client=http_client)
            with pytest.raises(GitilesError, match="not allowed"):
                await client.list_refs(repo="http://192.168.10.147:8888/internal")

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. HTTP settings / CLI
# ---------------------------------------------------------------------------


def test_http_settings_come_from_args_and_env(monkeypatch) -> None:
    monkeypatch.setenv("GITILES_MCP_PATH", "/abc/mcp")
    monkeypatch.setenv("GITILES_MCP_ALLOWED_HOSTS", "gitiles.example.xyz:98, 192.168.10.147:*")
    monkeypatch.setenv("GITILES_MCP_ALLOWED_ORIGINS", "https://chatgpt.com, https://gitiles.example.xyz:98")
    settings = HttpSettings.from_args(parse_args(["--transport", "http", "--host", "0.0.0.0", "--port", "8765"]))
    assert (settings.host, settings.port, settings.path) == ("0.0.0.0", 8765, "/abc/mcp")
    assert settings.allowed_hosts == ("gitiles.example.xyz:98", "192.168.10.147:*")
    assert settings.allowed_origins == ("https://chatgpt.com", "https://gitiles.example.xyz:98")
    assert settings.is_exposed_without_secret() is False


def test_http_settings_defaults_and_validation(monkeypatch) -> None:
    for name in ("GITILES_MCP_PATH", "GITILES_MCP_ALLOWED_HOSTS", "GITILES_MCP_ALLOWED_ORIGINS"):
        monkeypatch.delenv(name, raising=False)
    settings = HttpSettings.from_args(
        parse_args(["--transport", "http", "--path", "/mcp", "--host", "192.168.10.147"])
    )
    assert settings.path == "/mcp"
    assert settings.allowed_hosts == ("127.0.0.1:*", "localhost:*", "[::1]:*", "192.168.10.147:*")
    assert "https://chatgpt.com" in settings.allowed_origins
    assert settings.is_exposed_without_secret() is True
    for bad in ("mcp", "/mcp/", "/", "/m cp", "/mcp?x=1", "/health"):
        assert not is_valid_mcp_path(bad)
    with pytest.raises(ValueError, match="Invalid MCP path"):
        HttpSettings.from_args(parse_args(["--transport", "http", "--path", "nope"]))


# ---------------------------------------------------------------------------
# 3. Live Streamable HTTP server (subprocess): official client handshake + header guards
# ---------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def http_server(tmp_path: Path):
    port = _free_port()
    env = {
        **os.environ,
        "GITILES_MCP_PATH": f"/{SECRET}/mcp",
        "GITILES_MCP_ALLOWED_HOSTS": f"127.0.0.1:{port},127.0.0.1:*,localhost:*,gitiles.example.xyz:98",
    }
    log = open(tmp_path / "server.log", "wb")
    proc = subprocess.Popen(
        [sys.executable, "-m", "gitiles_mcp", "--transport", "http", "--host", "127.0.0.1", "--port", str(port)],
        env=env,
        stdout=log,
        stderr=log,
        cwd=tmp_path,
    )
    base = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 20
    while True:
        try:
            if httpx.get(f"{base}/health", timeout=2).status_code == 200:
                break
        except httpx.HTTPError:
            pass
        if proc.poll() is not None or time.monotonic() > deadline:
            log.flush()
            raise RuntimeError(f"server failed to start:\n{(tmp_path / 'server.log').read_text()}")
        time.sleep(0.2)
    yield base
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
    log.close()


def test_http_mode_handshake_with_official_client(http_server: str) -> None:
    async def _run() -> None:
        async with streamable_http_client(f"{http_server}/{SECRET}/mcp") as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                init = await session.initialize()
                assert init.server_info.name == "gitiles-mcp"
                tools = await session.list_tools()
                assert sorted(tool.name for tool in tools.tools) == [
                    "get_log",
                    "list_dir",
                    "list_refs",
                    "read_file",
                    "search_in_file",
                ]
                # Public mode must not relay to arbitrary (internal) hosts.
                blocked = await session.call_tool(
                    "list_refs", {"prefix": "refs/heads/main", "repo": "http://192.168.10.147:8888/internal"}
                )
                assert blocked.is_error is True
                assert "not allowed" in blocked.content[0].text
                refs = await session.call_tool("list_refs", {"prefix": "refs/heads/mm-new"})
                assert refs.is_error is False
                assert "mm-new" in refs.content[0].text

    asyncio.run(_run())


def test_tool_errors_reach_the_model_as_tool_error() -> None:
    """Gitiles/URL errors must be reported as `ToolError`, not masked as a tool crash."""

    # `MCPServer.call_tool()` raises ToolError in-process; the transport boundary turns it
    # into an `is_error` result for the model (covered by the live HTTP test above).
    async def _run() -> None:
        with pytest.raises(ToolError, match="not allowed"):
            await mcp.call_tool("list_refs", {"repo": "http://192.168.10.147:8888/internal"})
        with pytest.raises(ToolError, match="Invalid Gitiles repo URL"):
            await mcp.call_tool("list_dir", {"repo": "not-a-url"})

    asyncio.run(_run())


def test_http_mode_header_guards(http_server: str) -> None:
    url = f"{http_server}/{SECRET}/mcp"
    # The capability path is required; the health probe is public.
    assert httpx.get(f"{http_server}/mcp", timeout=5).status_code == 404
    assert httpx.get(f"{http_server}/health", timeout=5).status_code == 200
    # GET without SSE Accept -> 405 (Streamable HTTP; Gemini treats 406 as failure).
    resp = httpx.get(url, timeout=5)
    assert resp.status_code == 405
    assert "POST" in resp.headers.get("allow", "")
    # DNS-rebinding / cross-origin guards.
    resp = httpx.post(url, json=INIT, headers=MCP_HEADERS | {"host": "evil.example"}, timeout=5)
    assert resp.status_code == 421
    resp = httpx.post(url, json=INIT, headers=MCP_HEADERS | {"origin": "https://evil.example"}, timeout=5)
    assert resp.status_code == 403
    resp = httpx.post(url, json=INIT, headers=MCP_HEADERS | {"host": "gitiles.example.xyz:98"}, timeout=5)
    assert resp.status_code == 200
    resp = httpx.post(url, json=INIT, headers=MCP_HEADERS | {"origin": "https://chatgpt.com"}, timeout=5)
    assert resp.status_code == 200


# ---------------------------------------------------------------------------
# 4. Transient transport errors (seen once on the NAS right after a restart)
# ---------------------------------------------------------------------------


def test_transient_transport_errors_are_retried() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if len(calls) <= 4:  # a multi-second burst of reset connections (empty messages)
            raise httpx.ConnectError("")
        return httpx.Response(200, text=")]}'\n{}")

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            client = GitilesClient(http_client=http_client, retry_delay=0)  # default: 4 retries
            assert isinstance(await client.list_refs(prefix="refs/heads"), str)
            assert len(calls) == 5
            calls.clear()
            strict = GitilesClient(http_client=http_client, transport_retries=0, retry_delay=0)
            with pytest.raises(GitilesNetworkError, match="ConnectError"):
                await strict.list_refs(prefix="refs/heads")
            assert len(calls) == 1

    asyncio.run(_run())


def test_persistent_transport_error_reports_exception_type() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("")

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            client = GitilesClient(http_client=http_client, retry_delay=0)
            with pytest.raises(GitilesNetworkError, match="ConnectError"):
                await client.list_refs(prefix="refs/heads")

    asyncio.run(_run())


def test_timeouts_are_not_retried() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        raise httpx.ConnectTimeout("")

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            client = GitilesClient(http_client=http_client, retry_delay=0)
            with pytest.raises(GitilesNetworkError, match="timed out"):
                await client.list_refs(prefix="refs/heads")
            assert len(calls) == 1

    asyncio.run(_run())
