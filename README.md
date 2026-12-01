# gitiles-mcp

MCP server for browsing Google Gitiles-hosted Linux kernel repositories (default: `akpm/mm` @ `refs/heads/mm-new`) via Gitiles JSON and `?format=TEXT` APIs.

Runs over **stdio** for local clients (default) or **Streamable HTTP** (`--transport http`) behind a reverse proxy.

## Features

- Safely strips Gitiles' leading `)]}'` XSSI prefix before parsing JSON (never scrapes HTML).
- Fetches file contents via `?format=TEXT` and Base64-decodes them.
- Built-in in-memory TTL cache (default 300s, keyed by `(repo, ref, path)`) so repeated line slices and searches do not hit Gitiles rate limits (HTTP 429).
- Automatically inherits `HTTP_PROXY` / `HTTPS_PROXY` with a 20s timeout and actionable error messages.
- Supports both repository-relative paths and full `kernel.googlesource.com` URLs across tools.
- Repository host allowlist (`*.googlesource.com` by default) so a publicly reachable instance cannot be used to fetch from arbitrary/internal hosts.
- Transient transport failures (reset TLS handshakes) are retried; timeouts and proxy errors are reported immediately with the exception type.

## Tools

- `list_dir(path="", ref="refs/heads/mm-new", repo=DEFAULT_REPO)`
- `read_file(path, start_line=1, end_line=200, ref="refs/heads/mm-new", repo=DEFAULT_REPO)`
- `search_in_file(path, pattern, context_lines=2, max_matches=30, ref="refs/heads/mm-new", repo=DEFAULT_REPO)`
- `get_log(path="", limit=15, ref="refs/heads/mm-new", repo=DEFAULT_REPO)`
- `list_refs(prefix="refs/heads/mm", repo=DEFAULT_REPO)`

## Usage

Local, over stdio:

```bash
uv run gitiles-mcp
```

MCP client configuration (stdio):

```json
{
  "mcpServers": {
    "gitiles-mcp": {
      "command": "uv",
      "args": ["--directory", "/home/chenxy/ai/mcp", "run", "gitiles-mcp"]
    }
  }
}
```

### Streamable HTTP mode (reverse proxy / hosted clients)

```bash
GITILES_MCP_PATH=/<secret>/mcp uv run gitiles-mcp --transport http --host 0.0.0.0 --port 8000
```

- `--transport http` (or `GITILES_MCP_TRANSPORT=http`): serve Streamable HTTP with uvicorn. Stateful sessions are kept (SSE `GET` stream for clients that open one; `GET` without `Accept: text/event-stream` answers `405`).
- `--path` / `GITILES_MCP_PATH`: endpoint path. Hosted clients that cannot send headers (ChatGPT connector) are authenticated by an unguessable **capability URL** — use `openssl rand -hex 16` as the path segment. `/mcp` on a non-loopback bind prints a warning.
- `GITILES_MCP_ALLOWED_HOSTS`: comma-separated allowed `Host` header patterns (DNS-rebinding guard). Defaults to loopback patterns plus `<bind address>:*`; behind a reverse proxy add the public name, e.g. `gitiles.example.xyz:*`.
- `GITILES_MCP_ALLOWED_ORIGINS`: comma-separated allowed `Origin` values (default: ChatGPT, Gemini, Claude). Add your public origin (`https://gitiles.example.xyz:98`) for browser-based clients.
- `GITILES_MCP_ALLOWED_REPO_HOSTS`: comma-separated repository host patterns the `repo` argument may target (default `*.googlesource.com`; `*` disables the guard).
- `GET /health` returns `{"status": "ok", "service": "gitiles-mcp"}` (service healthcheck).

### Always-on (systemd user service)

`deploy/gitiles-mcp.service` serves on `0.0.0.0:8765` for a reverse proxy and other LAN clients. It needs lingering (`loginctl enable-linger`) to survive logout; the settings live in `~/.hermes/data/gitiles-mcp.env` (mode 600):

```bash
GITILES_MCP_PATH=/<secret>/mcp
GITILES_MCP_ALLOWED_HOSTS=gitiles.example.xyz:*,192.168.10.131:*
GITILES_MCP_ALLOWED_ORIGINS=https://chatgpt.com,https://gemini.google.com,https://aistudio.google.com,https://claude.ai,https://gitiles.example.xyz:98
```

```bash
ln -s ~/ai/mcp/deploy/gitiles-mcp.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now gitiles-mcp
journalctl --user -u gitiles-mcp -f
```

## Tests

```bash
uv run pytest
```

Includes unit tests, mock-transport tests, a live Streamable HTTP handshake with the official client, and live connectivity tests against `kernel.googlesource.com`.
