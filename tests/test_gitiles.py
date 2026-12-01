"""Unit and live connectivity tests for gitiles-mcp."""

from __future__ import annotations

import asyncio
import base64
import json

import httpx
import pytest

from gitiles_mcp.cache import TTLCache
from gitiles_mcp.client import (
    DEFAULT_REF,
    DEFAULT_REPO,
    GitilesAuthError,
    GitilesClient,
    GitilesNetworkError,
    GitilesNotFoundError,
    GitilesParseError,
    GitilesRateLimitError,
    GitilesTarget,
    decode_gitiles_text,
    format_file_slice,
    format_search_results,
    parse_gitiles_json,
    resolve_gitiles_target,
    strip_xssi_prefix,
)
from gitiles_mcp.server import mcp


# ---------------------------------------------------------------------------
# 1. XSSI prefix )]}' stripping and JSON parsing
# ---------------------------------------------------------------------------


def test_strip_xssi_prefix_variants() -> None:
    assert strip_xssi_prefix(")]}'\n{\"ok\": true}") == '{"ok": true}'
    assert strip_xssi_prefix(")]}'\r\n{\"ok\": true}") == '{"ok": true}'
    assert strip_xssi_prefix("\ufeff)]}'\n{\"ok\": true}") == '{"ok": true}'
    assert strip_xssi_prefix('{"ok": true}') == '{"ok": true}'


def test_parse_gitiles_json_success() -> None:
    raw = ")]}'\n" + json.dumps({"id": "abc123", "entries": [{"name": "Makefile"}]})
    data = parse_gitiles_json(raw)
    assert data["id"] == "abc123"
    assert data["entries"][0]["name"] == "Makefile"


def test_parse_gitiles_json_rejects_html_and_corrupt_json() -> None:
    with pytest.raises(GitilesParseError, match="HTML"):
        parse_gitiles_json("<!DOCTYPE html><html><body>oops</body></html>")

    with pytest.raises(GitilesParseError, match="Failed to parse Gitiles JSON"):
        parse_gitiles_json(")]}'\n{not valid json")


# ---------------------------------------------------------------------------
# 2. Base64 decoding (?format=TEXT)
# ---------------------------------------------------------------------------


def test_decode_gitiles_text_multiline_and_utf8() -> None:
    original = "// SPDX-License-Identifier: GPL-2.0\n// 内核内存管理\nint main(void) { return 0; }\n"
    encoded = base64.b64encode(original.encode("utf-8")).decode("ascii")
    # Simulate Gitiles 76-char line wrapping in Base64 output.
    wrapped = "\n".join(encoded[i : i + 20] for i in range(0, len(encoded), 20)) + "\n"
    assert decode_gitiles_text(wrapped) == original


def test_decode_gitiles_text_empty_and_non_utf8_bytes() -> None:
    assert decode_gitiles_text("") == ""
    raw_latin1 = b"author: Caf\xe9\n"
    decoded = decode_gitiles_text(base64.b64encode(raw_latin1).decode("ascii"))
    assert "author: Caf" in decoded
    assert "\ufffd" in decoded


def test_decode_gitiles_text_rejects_invalid_and_html() -> None:
    with pytest.raises(GitilesParseError, match="HTML"):
        decode_gitiles_text("<html><body>404</body></html>")

    with pytest.raises(GitilesParseError, match="Base64"):
        decode_gitiles_text("!!!not-valid-base64!!!")


# ---------------------------------------------------------------------------
# 3. URL auto-parsing
# ---------------------------------------------------------------------------


def test_resolve_relative_paths() -> None:
    assert resolve_gitiles_target("") == GitilesTarget(DEFAULT_REPO, DEFAULT_REF, "")
    assert resolve_gitiles_target("mm/page_alloc.c") == GitilesTarget(
        DEFAULT_REPO, DEFAULT_REF, "mm/page_alloc.c"
    )
    assert resolve_gitiles_target("./mm/slub.c/") == GitilesTarget(
        DEFAULT_REPO, DEFAULT_REF, "mm/slub.c"
    )
    assert resolve_gitiles_target("/mm/") == GitilesTarget(
        DEFAULT_REPO, DEFAULT_REF, "mm"
    )


def test_resolve_full_gitiles_urls() -> None:
    file_url = (
        "https://kernel.googlesource.com/pub/scm/linux/kernel/git/akpm/mm"
        "/+/refs/heads/mm-new/mm/page_alloc.c?format=TEXT#120"
    )
    assert resolve_gitiles_target(file_url) == GitilesTarget(
        repo="https://kernel.googlesource.com/pub/scm/linux/kernel/git/akpm/mm",
        ref="refs/heads/mm-new",
        path="mm/page_alloc.c",
    )

    dir_url = (
        "https://kernel.googlesource.com/pub/scm/linux/kernel/git/torvalds/linux"
        "/+/refs/tags/v6.12/mm/"
    )
    assert resolve_gitiles_target(dir_url) == GitilesTarget(
        repo="https://kernel.googlesource.com/pub/scm/linux/kernel/git/torvalds/linux",
        ref="refs/tags/v6.12",
        path="mm",
    )

    sha_url = (
        "https://kernel.googlesource.com/pub/scm/linux/kernel/git/akpm/mm"
        "/+/0bbbdf85abf48b019cb8dd7a6e87f0a8995fdcd2/mm/Makefile"
    )
    assert resolve_gitiles_target(sha_url) == GitilesTarget(
        repo="https://kernel.googlesource.com/pub/scm/linux/kernel/git/akpm/mm",
        ref="0bbbdf85abf48b019cb8dd7a6e87f0a8995fdcd2",
        path="mm/Makefile",
    )

    log_url = (
        "https://kernel.googlesource.com/pub/scm/linux/kernel/git/akpm/mm"
        "/+log/refs/heads/mm-stable/mm"
    )
    assert resolve_gitiles_target(log_url) == GitilesTarget(
        repo="https://kernel.googlesource.com/pub/scm/linux/kernel/git/akpm/mm",
        ref="refs/heads/mm-stable",
        path="mm",
    )

    repo_root_url = (
        "https://kernel.googlesource.com/pub/scm/linux/kernel/git/akpm/mm"
        "/+/refs/heads/mm-new"
    )
    assert resolve_gitiles_target(repo_root_url) == GitilesTarget(
        repo="https://kernel.googlesource.com/pub/scm/linux/kernel/git/akpm/mm",
        ref="refs/heads/mm-new",
        path="",
    )


def test_resolve_rejects_path_traversal() -> None:
    with pytest.raises(ValueError, match="Path traversal"):
        resolve_gitiles_target("mm/../../etc/passwd")

    with pytest.raises(ValueError, match="Path traversal"):
        resolve_gitiles_target(
            "https://kernel.googlesource.com/pub/scm/linux/kernel/git/akpm/mm"
            "/+/refs/heads/mm-new/mm/../secret"
        )


# ---------------------------------------------------------------------------
# 4. Line-number slicing boundaries & search formatting
# ---------------------------------------------------------------------------


def test_format_file_slice_boundaries() -> None:
    content = "\n".join(f"line {i}" for i in range(1, 11)) + "\n"

    # Normal mid-file slice with next-slice hint
    mid = format_file_slice(content, start_line=3, end_line=5, path="mm/foo.c", ref="mm-new")
    assert "Lines: 3-5 of 10" in mid
    assert "3 | line 3" in mid
    assert "5 | line 5" in mid
    assert "5 more lines; total 10 lines" in mid
    assert "start_line=6, end_line=8" in mid

    # start_line < 1 clamped to 1
    clamped_start = format_file_slice(content, start_line=-3, end_line=2, path="mm/foo.c")
    assert "Lines: 1-2 of 10" in clamped_start
    assert "clamped start_line from -3 to 1" in clamped_start
    assert "1 | line 1" in clamped_start

    # end_line > total_lines clamped to EOF
    clamped_end = format_file_slice(content, start_line=9, end_line=500, path="mm/foo.c")
    assert "Lines: 9-10 of 10" in clamped_end
    assert " 9 | line 9" in clamped_end
    assert "10 | line 10" in clamped_end
    assert "(End of file - 10 total lines)" in clamped_end

    # Single-line exact slice
    single = format_file_slice(content, start_line=7, end_line=7, path="mm/foo.c")
    assert "Lines: 7-7 of 10" in single
    assert "7 | line 7" in single

    # start_line beyond EOF
    beyond = format_file_slice(content, start_line=11, end_line=20, path="mm/foo.c")
    assert "out of range" in beyond
    assert "10 total lines" in beyond

    # Empty file
    empty = format_file_slice("", start_line=1, end_line=10, path="mm/empty.c")
    assert "Total lines: 0 (empty file)" in empty

    # Invalid ranges
    with pytest.raises(ValueError, match="end_line"):
        format_file_slice(content, start_line=5, end_line=3)
    with pytest.raises(ValueError, match="end_line"):
        format_file_slice(content, start_line=0, end_line=0)


def test_format_search_results_merging_and_truncation() -> None:
    content = "\n".join(
        [
            "alpha",
            "hit one",
            "beta",
            "hit two",
            "gamma",
            "delta",
            "epsilon",
            "hit three",
            "zeta",
        ]
    )
    res = format_search_results(
        content, pattern=r"hit", context_lines=1, max_matches=2, path="mm/test.c"
    )
    assert "Matches: 2 shown of 3 total (9 file lines)" in res
    assert "> 2 | hit one" in res
    assert "> 4 | hit two" in res
    assert "hit three" not in res
    assert "truncated to max_matches=2" in res

    with pytest.raises(ValueError, match="Invalid regular expression"):
        format_search_results(content, pattern="[unclosed")


# ---------------------------------------------------------------------------
# 5. TTL cache, mocked HTTP client, error handling & MCP tool registration
# ---------------------------------------------------------------------------


def test_ttl_cache_expiry_and_eviction() -> None:
    now = [100.0]
    cache: TTLCache[tuple[str, str, str], str] = TTLCache(
        ttl_seconds=300.0, max_size=2, clock=lambda: now[0]
    )
    k1 = (DEFAULT_REPO, DEFAULT_REF, "a.c")
    k2 = (DEFAULT_REPO, DEFAULT_REF, "b.c")
    k3 = (DEFAULT_REPO, DEFAULT_REF, "c.c")

    cache.set(k1, "A")
    cache.set(k2, "B")
    assert cache.get(k1) == "A"  # bumps k1 as most recently used
    cache.set(k3, "C")  # evicts k2
    assert cache.get(k2) is None
    assert cache.get(k1) == "A"
    assert cache.get(k3) == "C"

    now[0] += 300.0
    assert cache.get(k1) is None
    assert len(cache) == 0


def test_client_caches_file_across_slices_and_search() -> None:
    calls: list[str] = []
    file_text = "\n".join(f"int func_{i}(void);" for i in range(1, 31)) + "\n"
    b64_payload = base64.b64encode(file_text.encode("utf-8")).decode("ascii")

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        assert request.url.params.get("format") == "TEXT"
        return httpx.Response(200, text=b64_payload)

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            client = GitilesClient(http_client=http_client)
            slice1 = await client.read_file("mm/demo.c", start_line=1, end_line=10)
            slice2 = await client.read_file("mm/demo.c", start_line=11, end_line=20)
            found = await client.search_in_file("mm/demo.c", pattern=r"func_25")
            assert "1 | int func_1(void);" in slice1
            assert "11 | int func_11(void);" in slice2
            assert "> 25 | int func_25(void);" in found

    asyncio.run(_run())
    assert len(calls) == 1


def test_client_http_error_messages() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if "missing" in path:
            return httpx.Response(404, text="Not Found")
        if "ratelimit" in path:
            return httpx.Response(429, headers={"Retry-After": "30"}, text="Too Many Requests")
        if "+log" in path:
            return httpx.Response(401, text="403: Forbidden\nPlease sign in to view the history pages.")
        if "timeout" in path:
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(200, text=")]}'\n{}")

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            client = GitilesClient(http_client=http_client)
            with pytest.raises(GitilesNotFoundError, match="404"):
                await client.read_file("missing.c")
            with pytest.raises(GitilesRateLimitError, match="Retry-After: 30s"):
                await client.read_file("ratelimit.c")
            with pytest.raises(GitilesAuthError, match="branch-level history"):
                await client.get_log("mm")
            with pytest.raises(GitilesNetworkError, match="timed out"):
                await client.read_file("timeout.c")

    asyncio.run(_run())


def test_mcp_server_registers_all_five_tools() -> None:
    tools = asyncio.run(mcp.list_tools())
    tool_names = {tool.name for tool in tools}
    assert tool_names == {
        "list_dir",
        "read_file",
        "search_in_file",
        "get_log",
        "list_refs",
    }


# ---------------------------------------------------------------------------
# 6. Live connectivity tests against real kernel.googlesource.com akpm/mm
# ---------------------------------------------------------------------------


def test_live_akpm_mm_new_mm_directory_and_tools() -> None:
    """Verify real connectivity to akpm/mm (refs/heads/mm-new) mm/ directory and caching."""

    async def _run() -> None:
        client = GitilesClient()
        try:
            # 1. list_dir on mm/ via relative path
            mm_listing = await client.list_dir(
                path="mm", ref=DEFAULT_REF, repo=DEFAULT_REPO
            )
            assert "Directory: mm" in mm_listing
            assert "Makefile" in mm_listing
            assert "Kconfig" in mm_listing
            assert "page_alloc.c" in mm_listing

            # 2. list_dir via full Gitiles URL hits same cache key & succeeds
            full_url = f"{DEFAULT_REPO}/+/{DEFAULT_REF}/mm/"
            mm_listing_url = await client.list_dir(path=full_url)
            assert mm_listing_url == mm_listing

            # 3. read_file on mm/Makefile (?format=TEXT + Base64) + cache hit on 2nd slice
            head_slice = await client.read_file(
                path="mm/Makefile", start_line=1, end_line=15
            )
            assert "SPDX-License-Identifier" in head_slice
            assert "Lines: 1-15 of " in head_slice
            assert (DEFAULT_REPO, DEFAULT_REF, "mm/Makefile") in client.file_cache._store

            next_slice = await client.read_file(
                path="mm/Makefile", start_line=16, end_line=30
            )
            assert "Lines: 16-30 of " in next_slice

            # 4. search_in_file reuses cached mm/Makefile content
            search_out = await client.search_in_file(
                path="mm/Makefile", pattern=r"page_alloc\.o", context_lines=1
            )
            assert "page_alloc.o" in search_out

            # 5. list_refs on refs/heads/mm includes refs/heads/mm-new
            refs_out = await client.list_refs(prefix="refs/heads/mm")
            assert "refs/heads/mm-new" in refs_out

            # 6. get_log on refs/heads/mm-new root
            log_out = await client.get_log(path="", limit=3)
            assert "Commits: 3" in log_out
        finally:
            await client.aclose()

    asyncio.run(_run())
