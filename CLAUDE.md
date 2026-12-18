# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

A Model Context Protocol (MCP) server providing DuckDuckGo web search and webpage content fetching. Built with Python on the MCP Python SDK's `MCPServer` (formerly FastMCP). Published to PyPI as `duckduckgo-mcp-server`.

## Commands

```bash
# Install dependencies
uv sync

# Run the server
uv run duckduckgo-mcp-server

# Run with MCP Inspector (for interactive testing)
mcp dev src/duckduckgo_mcp_server/server.py

# Run all tests (unit + e2e)
uv run python -m pytest src/duckduckgo_mcp_server/ -v

# Run only unit tests
uv run python -m pytest src/duckduckgo_mcp_server/test_server.py -v

# Run only e2e MCP protocol tests
uv run python -m pytest src/duckduckgo_mcp_server/test_e2e.py -v

# Run a single test
uv run python -m pytest src/duckduckgo_mcp_server/test_server.py::TestRateLimiter::test_acquire_removes_expired_entries

# Build package
uv build

# Lint (ruff) — matches the CI `quality` job
uv run ruff check .

# Audit dependencies for known vulnerabilities (informational)
uv run --with pip-audit pip-audit --desc
```

## Architecture

The server is split into focused modules under `src/duckduckgo_mcp_server/`. `server.py` holds only the MCP tool definitions, the module-level `searcher` / `fetcher` instances and a thin `main()` that delegates to `cli.py`. Tests import from the real modules (`from duckduckgo_mcp_server.fetcher import WebContentFetcher`), and patches must target the module where a name is *used* (for example `duckduckgo_mcp_server.search._curl_cffi_available`, `duckduckgo_mcp_server.naming.TOOL_PREFIX`, `duckduckgo_mcp_server.parsing._readable_markdown`).

- **`search.py`** — **`DuckDuckGoSearcher`**: scrapes DuckDuckGo's HTML endpoint (`html.duckduckgo.com/html`) via POST requests (the curl backend uses GET, see below). Parses results with BeautifulSoup. Handles SafeSearch (`kp` param) and region (`kl` param). `search_types.py` has `SearchResult` and `SafeSearchMode`.
- **`fetcher.py`** — **`WebContentFetcher`**: fetches URLs, extracts text, returns pages in `max_length` chunks. Parsed pages live in an in-memory `TTLCache`. Output carries guidance for small models: a truncation notice at the top naming the next `start_index`, a flag for identical repeat requests (`_served` cache), and an explanation for an out-of-range `start_index`. `grep_content` searches the cached text (literal and whitespace-flexible by default, regex fallback) and returns snippets with offsets.
- **`parsing.py`** — HTML to `text` / `main` / `markdown`. Markdown goes through `_readable_markdown`: `trafilatura` first, then Readability (`readabilipy` + `markdownify`, optional `[readability]` extra, only if Node.js is on PATH), then the built-in converter; extractor output always passes `_sanitize_markdown_links` (drops non-http(s) link schemes).
- **`security.py`** — SSRF guard (`_validate_public_url`) and redirect limits.
- **`ratelimit.py`** — `RateLimiter` (sliding window, default), `TokenBucketLimiter`, `HostRateLimiter`; HTTP 429 honors `Retry-After` and retries once. Cache hits skip the fetch limiter.
- **`cache.py`** — `TTLCache` (TTL + LRU) and cache-key helpers.
- **`links.py`** — `LinkRegistry` behind `ref://<id>` tokens (issue #43). Shared module-level instance `links`.
- **`naming.py`** — `DDG_TOOL_PREFIX` handling (`_pf`): text shown to the model that names another tool is prefixed so it matches the name the host exposes.
- **`backends.py`** — shared backend helpers (`SUPPORTED_FETCH_BACKENDS`, curl_cffi availability, Cloudflare challenge detection).
- **`config.py`** — environment variables and SSL / transport-security helpers; **`cli_args.py`**, **`cli.py`**, **`http_app.py`** — argument parsing, startup and the combined SSE / Streamable HTTP app.

Fork notes: the curl search backend uses GET because DuckDuckGo answers POST with an empty HTTP 202 for some IPs. Tool descriptions are the docstrings (via the `tool()` decorator in `server.py`, which applies `DDG_TOOL_PREFIX`), so keep them short: models pay for them on every request.

Four MCP tools are exposed: `search`, `fetch_content`, `grep_content` (regex/literal search over the cached page text, returning snippets with character offsets), and `expand_link`.

## Configuration

Environment variables read at startup (not per-request):
- `DDG_SAFE_SEARCH`: `STRICT` | `MODERATE` (default) | `OFF`
- `DDG_REGION`: Region code like `us-en`, `cn-zh`, `jp-ja`, `wt-wt`
- `DDG_ALLOW_PRIVATE_URLS`: `1`/`true` to let `fetch_content` reach loopback/private/link-local/metadata addresses (default off — SSRF guard). Also settable via `--allow-private-urls`.
- `DDG_SEARCH_BACKEND`: `auto` (default) | `httpx` | `curl` — HTTP backend for the search tool. `auto` falls back to curl_cffi Chrome TLS impersonation when DuckDuckGo returns a fingerprint block (HTTP 202/403); `curl`/fallback need the `[browser]` extra. Also settable via `--search-backend`.
- `DDG_ALLOWED_HOSTS` / `DDG_ALLOWED_ORIGINS`: comma-separated Host/Origin allow-lists for the HTTP transports (DNS-rebinding protection). Needed behind a reverse proxy / in Docker to avoid `421 Misdirected Request`. Also `--allowed-hosts` / `--allowed-origins`, or `--disable-dns-rebinding-protection` (`DDG_DISABLE_DNS_REBINDING_PROTECTION`).
- `DDG_CA_CERTS`: path to a PEM CA bundle for verifying TLS on outbound requests (needed behind TLS-intercepting proxies — httpx no longer reads `SSL_CERT_FILE`). `DDG_SSL_VERIFY=0` disables verification entirely (discouraged). Also `--ca-certs` / `--no-ssl-verify`. Applies to all four client sites (httpx + curl_cffi, search + fetch).
- `DDG_RATE_LIMIT_STRATEGY`: `sliding` (default) or `token_bucket`. Also `--rate-limit-strategy`.
- `DDG_SEARCH_RPM` / `DDG_FETCH_RPM` / `DDG_FETCH_HOST_RPM`: rate-limit caps (defaults 30 / 20 / 0; the per-host cap is opt-in). Also `--search-rpm` / `--fetch-rpm` / `--fetch-host-rpm`.
- `DDG_CACHE_TTL` / `DDG_CACHE_MAX_ENTRIES`: in-memory `fetch_content` cache (default 300s / 64 entries). `0` disables. Also `--cache-ttl` / `--cache-max-entries`.
- `DDG_PARSE_MODE`: default `fetch_content` extractor (`text` / `main` / `markdown`). Also `--parse-mode`. Per-call `parse_mode` overrides it. Cache keys include the mode.
- `DDG_TOOL_PREFIX`: prefix hosts add to tool names (e.g. `web_` under llama-server), applied to tool names mentioned in descriptions and notices.
- `DDG_REF_URL_THRESHOLD`: result URLs longer than this are shown as `ref://` tokens (default 120, `0` disables). Also `--ref-url-threshold`.

## Testing

- **Unit tests** (`test_server.py`): 150+ tests using `unittest` style with `unittest.mock.patch` to mock httpx. Covers rate limiter, search parsing, content fetching errors, and configuration.
- **E2E tests** (`test_e2e.py`): 8 tests using `pytest-asyncio` with the MCP SDK's in-memory `mcp.client.Client(server)` for MCP client/server testing.
- **CI**: GitHub Actions (`.github/workflows/test.yml`) runs a `test` job (pytest on Python 3.10–3.14) and a `quality` job (`ruff check` — blocking — plus a non-blocking `pip-audit` dependency scan), all using `astral-sh/setup-uv`.

## Key Dependencies

- `mcp[cli]>=2.1.1,<3` (`MCPServer` API; v1's `mcp.server.fastmcp` no longer exists)
- `httpx>=0.28.1` + `httpcore>=1.0.8` (async HTTP client; httpcore 1.0.8+ required for Python 3.14)
- `beautifulsoup4` (HTML parsing)
- `trafilatura` (`parse_mode=markdown` main-content extraction; pure Python). Optional `[readability]` extra: `readabilipy` + `markdownify` (needs Node.js). Falls back to the built-in converter if nothing useful is extracted
- Dev: `pytest`, `pytest-asyncio`, `anyio`
- Build system: `hatchling`
- Package manager: `uv`
- Python: `>=3.10`, tested through `3.14`
