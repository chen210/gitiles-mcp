"""Async Google Gitiles client with XSSI stripping, Base64 decoding, URL parsing, and TTL caching."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import os
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import httpx

from .cache import TTLCache

DEFAULT_REPO = "https://kernel.googlesource.com/pub/scm/linux/kernel/git/akpm/mm"
DEFAULT_REF = "refs/heads/mm-new"
DEFAULT_TIMEOUT = 20.0
DEFAULT_CACHE_TTL = 300.0
XSSI_PREFIX = ")]}'"

_KNOWN_REF_NAMESPACES = ("heads", "tags", "notes", "meta", "remotes", "changes")


class GitilesError(Exception):
    """Base error for Gitiles operations."""


class GitilesParseError(GitilesError):
    """Raised when a Gitiles response cannot be safely parsed."""


class GitilesNotFoundError(GitilesError):
    """Raised when the requested repo, ref, or path does not exist (404)."""


class GitilesRateLimitError(GitilesError):
    """Raised when Gitiles rate-limits the client (429)."""


class GitilesAuthError(GitilesError):
    """Raised when Gitiles rejects an unauthenticated request (401/403)."""


class GitilesNetworkError(GitilesError):
    """Raised on timeouts, DNS, proxy, or connection errors."""


@dataclass(frozen=True, slots=True)
class GitilesTarget:
    """Normalized Gitiles repository, ref, and repository-relative path."""

    repo: str
    ref: str
    path: str


def strip_xssi_prefix(raw_text: str) -> str:
    """Safely strip Google Gitiles' leading XSSI protection line `)]}'`."""
    text = raw_text.lstrip("\ufeff")
    if text.startswith(XSSI_PREFIX):
        text = text[len(XSSI_PREFIX) :]
        if text.startswith("\r\n"):
            text = text[2:]
        elif text.startswith("\n"):
            text = text[1:]
    return text


def _looks_like_html(text: str) -> bool:
    prefix = text.lstrip()[:32].lower()
    return prefix.startswith("<!doctype") or prefix.startswith("<html")


def parse_gitiles_json(raw_text: str) -> Any:
    """Strip Gitiles XSSI prefix and parse JSON without ever scraping HTML."""
    cleaned = strip_xssi_prefix(raw_text)
    if _looks_like_html(cleaned):
        raise GitilesParseError(
            "Received an HTML page instead of Gitiles JSON (HTML scraping is disabled)."
        )
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError as exc:
        preview = cleaned.strip()[:120].replace("\n", " ")
        raise GitilesParseError(
            f"Failed to parse Gitiles JSON response: {exc.msg} (preview: {preview!r})"
        ) from exc


def decode_gitiles_text(raw_b64: str) -> str:
    """Decode a Base64-encoded Gitiles `?format=TEXT` response into UTF-8 text."""
    if not raw_b64:
        return ""
    if _looks_like_html(raw_b64):
        raise GitilesParseError(
            "Received an HTML page instead of Base64 text from `?format=TEXT`."
        )
    compact = "".join(raw_b64.split())
    try:
        raw_bytes = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise GitilesParseError(
            f"Failed to Base64-decode Gitiles `?format=TEXT` payload: {exc}"
        ) from exc
    return raw_bytes.decode("utf-8", errors="replace")


def normalize_repo_url(repo: str) -> str:
    """Normalize a Gitiles repository base URL."""
    cleaned = repo.strip()
    if not cleaned:
        raise ValueError("repo URL must not be empty")
    parsed = urlsplit(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Invalid Gitiles repo URL: {repo!r}")
    path = parsed.path.rstrip("/")
    for marker in ("/+/", "/+log/", "/+show/", "/+refs"):
        idx = path.find(marker)
        if idx != -1:
            path = path[:idx]
            break
    if not path:
        raise ValueError(f"Gitiles repo URL is missing a repository path: {repo!r}")
    return f"{parsed.scheme}://{parsed.netloc}{path}"


# Repository host allowlist: the `repo` tool argument accepts any http(s) URL, which
# would turn a publicly reachable server into an SSRF relay into the home LAN.
DEFAULT_ALLOWED_REPO_HOSTS = "*.googlesource.com"
ALLOWED_REPO_HOSTS_ENV = "GITILES_MCP_ALLOWED_REPO_HOSTS"


def allowed_repo_hosts() -> tuple[str, ...]:
    """Allowed repository host patterns (`$GITILES_MCP_ALLOWED_REPO_HOSTS`, default `*.googlesource.com`)."""
    raw = os.environ.get(ALLOWED_REPO_HOSTS_ENV, "").strip() or DEFAULT_ALLOWED_REPO_HOSTS
    return tuple(item.strip().lower() for item in raw.split(",") if item.strip())


def is_host_allowed(host: str, patterns: Iterable[str]) -> bool:
    """Match a hostname against exact entries, `*.suffix` wildcards, or `*` (any host)."""
    host = host.strip().lower().strip("[]")
    for pattern in patterns:
        pattern = pattern.strip().lower()
        if pattern == "*" or pattern == host:
            return True
        if pattern.startswith("*.") and (host.endswith(pattern[1:]) or host == pattern[2:]):
            return True
    return False


def ensure_repo_host_allowed(repo_url: str, patterns: Iterable[str] | None = None) -> str:
    """Raise `GitilesError` unless the repository host is on the allowlist."""
    if patterns is None:
        patterns = allowed_repo_hosts()
    host = urlsplit(repo_url).hostname or ""
    if not is_host_allowed(host, patterns):
        raise GitilesError(
            f"Repository host {host!r} is not allowed. Allowed hosts: {', '.join(patterns)} "
            f"(override with {ALLOWED_REPO_HOSTS_ENV})."
        )
    return repo_url


def _normalize_relative_path(path: str) -> str:
    cleaned = path.strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.strip("/")
    if not cleaned:
        return ""
    segments = [seg for seg in cleaned.split("/") if seg and seg != "."]
    if any(seg == ".." for seg in segments):
        raise ValueError(f"Path traversal ('..') is not allowed: {path!r}")
    return "/".join(segments)


def _split_ref_and_path(rest: str) -> tuple[str, str]:
    """Split the portion after `/+/` or `/+log/` into `(ref, path)`."""
    segments = [unquote(seg) for seg in rest.strip("/").split("/") if seg]
    if not segments:
        return "", ""

    if segments[0] == "refs":
        if len(segments) >= 2:
            namespace = segments[1]
            if namespace == "remotes" and len(segments) >= 4:
                ref_len = 4
            elif namespace == "changes" and len(segments) >= 5:
                ref_len = 5
            elif len(segments) >= 3:
                ref_len = 3
            else:
                ref_len = len(segments)
        else:
            ref_len = 1
        ref = "/".join(segments[:ref_len])
        rel_path = _normalize_relative_path("/".join(segments[ref_len:]))
        return ref, rel_path

    # Short ref such as HEAD, mm-new, v6.12, or a commit SHA.
    ref = segments[0]
    rel_path = _normalize_relative_path("/".join(segments[1:]))
    return ref, rel_path


def _resolve_target(
    path: str = "",
    ref: str = DEFAULT_REF,
    repo: str = DEFAULT_REPO,
) -> GitilesTarget:
    """Resolve either a relative path or a full Gitiles URL into `(repo, ref, path)` (no host check)."""
    raw_path = path.strip()
    if raw_path.startswith(("http://", "https://")):
        parsed = urlsplit(raw_path)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"Invalid Gitiles URL: {path!r}")
        url_path = parsed.path

        for marker in ("/+/", "/+log/", "/+show/"):
            idx = url_path.find(marker)
            if idx != -1:
                repo_path = url_path[:idx].rstrip("/")
                if not repo_path:
                    raise ValueError(f"Gitiles URL is missing repository path: {path!r}")
                resolved_repo = f"{parsed.scheme}://{parsed.netloc}{repo_path}"
                rest = url_path[idx + len(marker) :]
                parsed_ref, parsed_rel_path = _split_ref_and_path(rest)
                return GitilesTarget(
                    repo=resolved_repo,
                    ref=parsed_ref or ref.strip() or DEFAULT_REF,
                    path=parsed_rel_path,
                )

        if "/+refs" in url_path:
            idx = url_path.find("/+refs")
            repo_path = url_path[:idx].rstrip("/")
            if not repo_path:
                raise ValueError(f"Gitiles URL is missing repository path: {path!r}")
            return GitilesTarget(
                repo=f"{parsed.scheme}://{parsed.netloc}{repo_path}",
                ref=ref.strip() or DEFAULT_REF,
                path="",
            )

        return GitilesTarget(
            repo=normalize_repo_url(raw_path),
            ref=ref.strip() or DEFAULT_REF,
            path="",
        )

    resolved_repo = normalize_repo_url(repo)
    resolved_ref = ref.strip() or DEFAULT_REF
    resolved_path = _normalize_relative_path(raw_path)
    return GitilesTarget(repo=resolved_repo, ref=resolved_ref, path=resolved_path)


def resolve_gitiles_target(
    path: str = "",
    ref: str = DEFAULT_REF,
    repo: str = DEFAULT_REPO,
) -> GitilesTarget:
    """Resolve either a relative path or a full Gitiles URL into `(repo, ref, path)`.

    The resulting repository host must be on the allowlist (see `allowed_repo_hosts`).
    """
    target = _resolve_target(path=path, ref=ref, repo=repo)
    ensure_repo_host_allowed(target.repo)
    return target


def _quote_path(value: str) -> str:
    return "/".join(quote(seg, safe="") for seg in value.split("/") if seg)


def format_file_slice(
    content: str,
    start_line: int = 1,
    end_line: int = 200,
    *,
    path: str = "",
    ref: str = "",
    repo: str = "",
) -> str:
    """Slice file text by 1-based inclusive line numbers and format with line numbers."""
    if end_line < 1:
        raise ValueError(f"end_line must be >= 1 (got {end_line})")
    if end_line < start_line:
        raise ValueError(
            f"end_line ({end_line}) must be greater than or equal to start_line ({start_line})"
        )

    lines = content.splitlines()
    total_lines = len(lines)
    header_target = path or "<file>"
    meta = f"ref={ref}" if ref else ""
    if repo:
        meta = f"{meta}, repo={repo}" if meta else f"repo={repo}"
    meta_suffix = f" ({meta})" if meta else ""

    if total_lines == 0:
        return f"File: {header_target}{meta_suffix}\nTotal lines: 0 (empty file)"

    effective_start = max(1, start_line)
    if effective_start > total_lines:
        return (
            f"File: {header_target}{meta_suffix}\n"
            f"Requested lines {effective_start}-{end_line} are out of range "
            f"(file has {total_lines} total lines; valid range is 1-{total_lines})."
        )

    effective_end = min(total_lines, end_line)
    width = len(str(effective_end))
    numbered = [
        f"{lineno:>{width}} | {lines[lineno - 1]}"
        for lineno in range(effective_start, effective_end + 1)
    ]

    header = (
        f"File: {header_target}{meta_suffix}\n"
        f"Lines: {effective_start}-{effective_end} of {total_lines}"
    )
    if start_line < 1:
        header += f" (clamped start_line from {start_line} to 1)"

    remaining = total_lines - effective_end
    if remaining > 0:
        span = effective_end - effective_start + 1
        next_start = effective_end + 1
        next_end = min(total_lines, effective_end + span)
        footer = (
            f"... ({remaining} more lines; total {total_lines} lines. "
            f"Next slice: start_line={next_start}, end_line={next_end})"
        )
    else:
        footer = f"(End of file - {total_lines} total lines)"

    return "\n".join([header, *numbered, footer])


def format_search_results(
    content: str,
    pattern: str,
    context_lines: int = 2,
    max_matches: int = 30,
    *,
    path: str = "",
    ref: str = "",
) -> str:
    """Search regex `pattern` in file content and render matches with context lines."""
    if not pattern:
        raise ValueError("pattern must not be empty")
    if context_lines < 0:
        raise ValueError(f"context_lines must be >= 0 (got {context_lines})")
    if max_matches < 1:
        raise ValueError(f"max_matches must be >= 1 (got {max_matches})")

    try:
        regex = re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"Invalid regular expression {pattern!r}: {exc}") from exc

    lines = content.splitlines()
    total_lines = len(lines)
    match_linenos = [
        idx + 1 for idx, line in enumerate(lines) if regex.search(line) is not None
    ]

    header_target = path or "<file>"
    ref_part = f" (ref={ref})" if ref else ""
    if not match_linenos:
        return (
            f"Search in {header_target}{ref_part} for /{pattern}/\n"
            f"No matches found ({total_lines} total lines)."
        )

    total_matches = len(match_linenos)
    shown_matches = match_linenos[:max_matches]
    matched_set = set(shown_matches)

    # Merge overlapping or adjacent context windows.
    windows: list[list[int]] = []
    for lineno in shown_matches:
        w_start = max(1, lineno - context_lines)
        w_end = min(total_lines, lineno + context_lines)
        if windows and w_start <= windows[-1][1] + 1:
            windows[-1][1] = max(windows[-1][1], w_end)
        else:
            windows.append([w_start, w_end])

    max_shown_lineno = windows[-1][1]
    width = len(str(max_shown_lineno))

    out = [
        f"Search in {header_target}{ref_part} for /{pattern}/",
        f"Matches: {len(shown_matches)} shown of {total_matches} total ({total_lines} file lines)",
    ]
    for w_idx, (w_start, w_end) in enumerate(windows):
        if w_idx > 0:
            out.append("--")
        for lineno in range(w_start, w_end + 1):
            marker = ">" if lineno in matched_set else " "
            out.append(f"{marker} {lineno:>{width}} | {lines[lineno - 1]}")

    if total_matches > max_matches:
        out.append(
            f"... (truncated to max_matches={max_matches}; "
            f"{total_matches - max_matches} additional matches omitted)"
        )

    return "\n".join(out)


def _describe_httpx_error(exc: BaseException) -> str:
    """`Type: message` of an httpx error, walking the cause chain when a message is empty."""
    parts: list[str] = []
    current: BaseException | None = exc
    while current is not None and len(parts) < 4:
        text = str(current).strip()
        parts.append(f"{type(current).__name__}: {text}" if text else type(current).__name__)
        current = current.__cause__ or current.__context__
    return " <- ".join(parts)


class GitilesClient:
    """Async HTTP client for Google Gitiles JSON and `?format=TEXT` endpoints."""

    def __init__(
        self,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        cache_ttl: float = DEFAULT_CACHE_TTL,
        cache_max_size: int = 256,
        http_client: httpx.AsyncClient | None = None,
        clock: Callable[[], float] | None = None,
        transport_retries: int = 4,
        retry_delay: float = 0.5,
    ) -> None:
        self.timeout = timeout
        self.transport_retries = transport_retries
        self.retry_delay = retry_delay  # base delay; doubles on every retry (0.5, 1, 2, 4s)
        self.cache_ttl = cache_ttl
        cache_kwargs: dict[str, Any] = {
            "ttl_seconds": cache_ttl,
            "max_size": cache_max_size,
        }
        if clock is not None:
            cache_kwargs["clock"] = clock

        # File content cache strictly keyed by (repo, ref, path) to avoid 429s across slices/searches.
        self.file_cache: TTLCache[tuple[str, str, str], str] = TTLCache(**cache_kwargs)
        # Metadata cache for directory listings, logs, and refs.
        self.meta_cache: TTLCache[tuple[Any, ...], Any] = TTLCache(**cache_kwargs)

        self._external_client = http_client is not None
        self._client: httpx.AsyncClient | None = http_client

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            # trust_env=True inherits HTTP_PROXY / HTTPS_PROXY / ALL_PROXY / NO_PROXY automatically.
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout),
                trust_env=True,
                follow_redirects=True,
                headers={"User-Agent": "gitiles-mcp/0.1.0"},
            )
        return self._client

    async def _get_with_transport_retry(
        self,
        client: httpx.AsyncClient,
        url: str,
        params: dict[str, str] | None,
    ) -> httpx.Response:
        """GET with retries on transient transport errors (timeouts/proxy errors are not retried).

        Through a home router's transparent proxy roughly one in eight fresh TLS handshakes is
        cut (`SSL: UNEXPECTED_EOF_WHILE_READING`), in bursts from 0.2s up to a few seconds, so
        the request is retried with exponential backoff (0.5, 1, 2, 4s).
        """
        for attempt in range(1, self.transport_retries + 2):
            try:
                return await client.get(url, params=params)
            except httpx.TimeoutException as exc:
                raise GitilesNetworkError(
                    f"Gitiles request timed out after {self.timeout:.0f}s for {url}. "
                    "Check network connectivity or HTTP_PROXY/HTTPS_PROXY settings."
                ) from exc
            except httpx.ProxyError as exc:
                raise GitilesNetworkError(
                    f"Proxy error while requesting {url}: {exc}. "
                    "Verify HTTP_PROXY/HTTPS_PROXY environment variables."
                ) from exc
            except httpx.TransportError as exc:
                # Resets and dropped connections happen on home networks; every request is an
                # idempotent GET, so retry once before giving up.
                if attempt <= self.transport_retries:
                    await asyncio.sleep(min(self.retry_delay * (2 ** (attempt - 1)), 8.0))
                    continue
                raise GitilesNetworkError(
                    f"Network error while requesting {url}: {_describe_httpx_error(exc)}"
                ) from exc
            except httpx.HTTPError as exc:
                raise GitilesNetworkError(
                    f"Network error while requesting {url}: {_describe_httpx_error(exc)}"
                ) from exc
        raise AssertionError("unreachable")  # pragma: no cover

    async def aclose(self) -> None:
        """Close the internally managed httpx.AsyncClient."""
        if self._client is not None and not self._external_client:
            await self._client.aclose()
            self._client = None

    async def _request_text(
        self,
        url: str,
        *,
        params: dict[str, str] | None = None,
        context: str = "",
    ) -> httpx.Response:
        client = self._get_client()
        response = await self._get_with_transport_retry(client, url, params)

        status = response.status_code
        if status == 200:
            return response

        body_preview = response.text.strip()
        if _looks_like_html(body_preview):
            body_preview = "(HTML error page omitted)"
        else:
            body_preview = " ".join(body_preview.split())[:200]

        if status == 429:
            retry_after = response.headers.get("Retry-After")
            hint = f" Retry-After: {retry_after}s." if retry_after else ""
            raise GitilesRateLimitError(
                f"Gitiles rate limit exceeded (HTTP 429) for {url}.{hint} "
                "Wait briefly before retrying; cached files remain available."
            )
        if status == 404:
            detail = f" ({context})" if context else ""
            raise GitilesNotFoundError(
                f"Gitiles resource not found (HTTP 404){detail}: {url}"
            )
        if status in (401, 403):
            extra = ""
            if "/+log/" in url:
                extra = (
                    " Note: Google Gitiles restricts anonymous path-filtered `+log` requests "
                    "on some hosts; try calling get_log with path='' for branch-level history."
                )
            raise GitilesAuthError(
                f"Gitiles access denied (HTTP {status}) for {url}: {body_preview}.{extra}"
            )

        raise GitilesError(
            f"Gitiles request failed with HTTP {status} for {url}: {body_preview}"
        )

    async def fetch_file_text(
        self,
        path: str,
        ref: str = DEFAULT_REF,
        repo: str = DEFAULT_REPO,
    ) -> tuple[GitilesTarget, str]:
        """Fetch and Base64-decode a file via `?format=TEXT`, using the `(repo, ref, path)` TTL cache."""
        target = resolve_gitiles_target(path=path, ref=ref, repo=repo)
        if not target.path:
            raise ValueError(
                "A file path is required for read_file/search_in_file (received repository root)."
            )

        cache_key = (target.repo, target.ref, target.path)
        cached = self.file_cache.get(cache_key)
        if cached is not None:
            return target, cached

        url = f"{target.repo}/+/{_quote_path(target.ref)}/{_quote_path(target.path)}"
        response = await self._request_text(
            url,
            params={"format": "TEXT"},
            context=f"ref={target.ref}, path={target.path}",
        )
        obj_type = response.headers.get("x-gitiles-object-type", "").lower()
        if obj_type == "tree":
            raise GitilesError(
                f"Path {target.path!r} is a directory (tree), not a file. Use list_dir instead."
            )

        decoded = decode_gitiles_text(response.text)
        self.file_cache.set(cache_key, decoded)
        return target, decoded

    async def list_dir(
        self,
        path: str = "",
        ref: str = DEFAULT_REF,
        repo: str = DEFAULT_REPO,
    ) -> str:
        """List entries in a Gitiles directory via `?format=JSON`."""
        target = resolve_gitiles_target(path=path, ref=ref, repo=repo)
        cache_key = ("dir", target.repo, target.ref, target.path)
        data = self.meta_cache.get(cache_key)

        if data is None:
            if target.path:
                url = f"{target.repo}/+/{_quote_path(target.ref)}/{_quote_path(target.path)}/"
            else:
                url = f"{target.repo}/+/{_quote_path(target.ref)}/"
            response = await self._request_text(
                url,
                params={"format": "JSON"},
                context=f"ref={target.ref}, path={target.path or '/'}",
            )
            data = parse_gitiles_json(response.text)
            if not isinstance(data, dict) or "entries" not in data:
                raise GitilesError(
                    f"Path {target.path or '/'!r} did not return a directory listing "
                    "(it may be a file; try read_file instead)."
                )
            self.meta_cache.set(cache_key, data)

        entries = data.get("entries", [])
        # Sort directories (trees) first, then blobs/others alphabetically.
        sorted_entries = sorted(
            entries,
            key=lambda e: (0 if e.get("type") == "tree" else 1, e.get("name", "")),
        )

        display_path = target.path or "/"
        lines = [
            f"Directory: {display_path} (ref={target.ref}, repo={target.repo})",
            f"Entries: {len(sorted_entries)}",
        ]
        for entry in sorted_entries:
            entry_type = entry.get("type", "unknown")
            name = entry.get("name", "")
            short_id = str(entry.get("id", ""))[:12]
            suffix = "/" if entry_type == "tree" else ""
            lines.append(f"  [{entry_type:<4}] {name}{suffix}  ({short_id})")
        return "\n".join(lines)

    async def read_file(
        self,
        path: str,
        start_line: int = 1,
        end_line: int = 200,
        ref: str = DEFAULT_REF,
        repo: str = DEFAULT_REPO,
    ) -> str:
        """Read a line-numbered slice of a file from Gitiles."""
        if end_line < 1:
            raise ValueError(f"end_line must be >= 1 (got {end_line})")
        if end_line < start_line:
            raise ValueError(
                f"end_line ({end_line}) must be greater than or equal to start_line ({start_line})"
            )
        target, content = await self.fetch_file_text(path=path, ref=ref, repo=repo)
        return format_file_slice(
            content,
            start_line=start_line,
            end_line=end_line,
            path=target.path,
            ref=target.ref,
            repo=target.repo,
        )

    async def search_in_file(
        self,
        path: str,
        pattern: str,
        context_lines: int = 2,
        max_matches: int = 30,
        ref: str = DEFAULT_REF,
        repo: str = DEFAULT_REPO,
    ) -> str:
        """Search a regex pattern within a Gitiles file (reusing cached file contents)."""
        # Validate regex/params before making any HTTP call.
        if not pattern:
            raise ValueError("pattern must not be empty")
        if context_lines < 0:
            raise ValueError(f"context_lines must be >= 0 (got {context_lines})")
        if max_matches < 1:
            raise ValueError(f"max_matches must be >= 1 (got {max_matches})")
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ValueError(f"Invalid regular expression {pattern!r}: {exc}") from exc

        target, content = await self.fetch_file_text(path=path, ref=ref, repo=repo)
        return format_search_results(
            content,
            pattern=pattern,
            context_lines=context_lines,
            max_matches=max_matches,
            path=target.path,
            ref=target.ref,
        )

    async def get_log(
        self,
        path: str = "",
        limit: int = 15,
        ref: str = DEFAULT_REF,
        repo: str = DEFAULT_REPO,
    ) -> str:
        """Fetch commit log entries from Gitiles `+log` JSON endpoint."""
        if limit < 1:
            raise ValueError(f"limit must be >= 1 (got {limit})")
        effective_limit = min(limit, 100)

        target = resolve_gitiles_target(path=path, ref=ref, repo=repo)
        cache_key = ("log", target.repo, target.ref, target.path, effective_limit)
        data = self.meta_cache.get(cache_key)

        if data is None:
            if target.path:
                url = f"{target.repo}/+log/{_quote_path(target.ref)}/{_quote_path(target.path)}"
            else:
                url = f"{target.repo}/+log/{_quote_path(target.ref)}"
            response = await self._request_text(
                url,
                params={"format": "JSON", "n": str(effective_limit)},
                context=f"log ref={target.ref}, path={target.path or '/'}",
            )
            data = parse_gitiles_json(response.text)
            if not isinstance(data, dict) or "log" not in data:
                raise GitilesParseError(
                    "Unexpected Gitiles `+log` JSON response (missing 'log' field)."
                )
            self.meta_cache.set(cache_key, data)

        commits = data.get("log", [])
        display_path = target.path or "/"
        lines = [
            f"Log: {display_path} (ref={target.ref}, repo={target.repo})",
            f"Commits: {len(commits)}",
        ]
        for commit in commits:
            sha = str(commit.get("commit", ""))[:12]
            author = commit.get("author") or {}
            author_name = author.get("name", "unknown")
            author_time = author.get("time", "")
            message = str(commit.get("message", "")).strip()
            subject = message.splitlines()[0] if message else "(no commit message)"
            lines.append(f"  {sha} | {author_time} | {author_name} | {subject}")
        return "\n".join(lines)

    async def list_refs(
        self,
        prefix: str = "refs/heads/mm",
        repo: str = DEFAULT_REPO,
    ) -> str:
        """List repository refs matching `prefix` using Gitiles `+refs` JSON endpoint."""
        resolved_repo = ensure_repo_host_allowed(normalize_repo_url(repo))
        clean_prefix = prefix.strip()

        # Use the narrowest Gitiles ref namespace (e.g. `/+refs/heads`) to avoid
        # downloading thousands of unrelated tags when filtering branches.
        namespace: str | None = None
        parts = clean_prefix.split("/")
        if len(parts) >= 2 and parts[0] == "refs" and parts[1] in _KNOWN_REF_NAMESPACES:
            if len(parts) >= 3 or clean_prefix == f"refs/{parts[1]}":
                namespace = parts[1]

        cache_key = ("refs", resolved_repo, namespace or "")
        refs_map: dict[str, dict[str, Any]] | None = self.meta_cache.get(cache_key)

        if refs_map is None:
            if namespace is not None:
                url = f"{resolved_repo}/+refs/{quote(namespace, safe='')}"
                key_prefix = f"refs/{namespace}/"
            else:
                url = f"{resolved_repo}/+refs"
                key_prefix = ""

            response = await self._request_text(
                url,
                params={"format": "JSON"},
                context=f"refs prefix={clean_prefix!r}",
            )
            raw_data = parse_gitiles_json(response.text)
            if not isinstance(raw_data, dict):
                raise GitilesParseError(
                    "Unexpected Gitiles `+refs` JSON response (expected JSON object)."
                )
            refs_map = {
                f"{key_prefix}{name}": info
                for name, info in raw_data.items()
                if isinstance(info, dict)
            }
            self.meta_cache.set(cache_key, refs_map)

        matched = sorted(
            (name, info)
            for name, info in refs_map.items()
            if name.startswith(clean_prefix)
        )

        lines = [
            f"Refs in {resolved_repo} (prefix={clean_prefix!r})",
            f"Matched: {len(matched)}",
        ]
        for name, info in matched:
            sha = str(info.get("value", ""))[:12]
            target_ref = info.get("target")
            target_str = f" -> {target_ref}" if target_ref else ""
            lines.append(f"  {name}  ({sha}){target_str}")
        return "\n".join(lines)
