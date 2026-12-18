"""Command-line argument definitions."""
import argparse

from duckduckgo_mcp_server.backends import SUPPORTED_FETCH_BACKENDS
from duckduckgo_mcp_server.links import DEFAULT_REF_URL_THRESHOLD
from duckduckgo_mcp_server.parsing import SUPPORTED_PARSE_MODES
from duckduckgo_mcp_server.ratelimit import SUPPORTED_RATE_STRATEGIES


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser for the duckduckgo-mcp-server command."""
    parser = argparse.ArgumentParser(description="DuckDuckGo MCP Server")
    parser.add_argument(
        "--transport",
        nargs="+",
        choices=["stdio", "sse", "streamable-http"],
        default=["stdio"],
        help="Transport protocol to use (default: stdio)",
    )
    parser.add_argument(
        "--fetch-backend",
        choices=list(SUPPORTED_FETCH_BACKENDS),
        default="httpx",
        help=(
            "Default HTTP backend for fetch_content. 'httpx' (default) is lightweight. "
            "'curl' uses curl_cffi with Chrome TLS impersonation to bypass bot filters "
            "(Cloudflare Bot Management, etc.) and requires the [browser] extra. "
            "'auto' tries httpx first and falls back to curl on 403 / Cloudflare "
            "challenge. Individual fetch_content calls can override this via their "
            "'backend' argument."
        ),
    )
    parser.add_argument(
        "--allow-private-urls",
        action="store_true",
        help=(
            "Allow fetch_content to reach loopback/private/link-local/metadata "
            "addresses. Off by default (SSRF guard). Enable only for trusted local "
            "deployments. Also settable via DDG_ALLOW_PRIVATE_URLS=1."
        ),
    )
    parser.add_argument(
        "--search-backend",
        choices=list(SUPPORTED_FETCH_BACKENDS),
        default=None,
        help=(
            "HTTP backend for the search tool. Defaults to 'auto' (or the "
            "DDG_SEARCH_BACKEND env var). 'auto' tries httpx first and falls back to "
            "curl (curl_cffi Chrome TLS impersonation) when DuckDuckGo returns a "
            "fingerprint-based block (HTTP 202/403). 'curl' and the auto fallback "
            "require the [browser] extra."
        ),
    )
    parser.add_argument(
        "--ca-certs",
        default=None,
        metavar="PATH",
        help=(
            "Path to a PEM CA bundle used to verify TLS certificates on outbound "
            "requests (search and fetch_content). Needed behind TLS-intercepting "
            "proxies that re-sign traffic with their own CA. Also settable via "
            "DDG_CA_CERTS."
        ),
    )
    parser.add_argument(
        "--no-ssl-verify",
        action="store_true",
        help=(
            "Disable TLS certificate verification on outbound requests entirely. "
            "Insecure; prefer --ca-certs with your proxy's CA bundle. Also settable "
            "via DDG_SSL_VERIFY=0."
        ),
    )
    parser.add_argument(
        "--rate-limit-strategy",
        choices=list(SUPPORTED_RATE_STRATEGIES),
        default=None,
        help=(
            "Rate-limit algorithm: 'sliding' (default, historical 60s window) or "
            "'token_bucket' (burst then smooth). Also DDG_RATE_LIMIT_STRATEGY."
        ),
    )
    parser.add_argument(
        "--search-rpm",
        type=int,
        default=None,
        metavar="N",
        help="Search requests per minute (default: 30, or DDG_SEARCH_RPM).",
    )
    parser.add_argument(
        "--fetch-rpm",
        type=int,
        default=None,
        metavar="N",
        help="Global fetch_content requests per minute (default: 20, or DDG_FETCH_RPM).",
    )
    parser.add_argument(
        "--fetch-host-rpm",
        type=int,
        default=None,
        metavar="N",
        help=(
            "Optional per-host fetch_content cap so one site cannot use the whole "
            "fetch budget (default: 0, off; or DDG_FETCH_HOST_RPM)."
        ),
    )
    parser.add_argument(
        "--cache-ttl",
        type=int,
        default=None,
        metavar="SECONDS",
        help=(
            "TTL in seconds for the in-memory fetch_content cache (default: 300, "
            "or DDG_CACHE_TTL). Paginated reads of the same URL reuse one download. "
            "Set 0 to disable."
        ),
    )
    parser.add_argument(
        "--cache-max-entries",
        type=int,
        default=None,
        metavar="N",
        help=(
            "Maximum pages kept in the fetch_content cache (default: 64, or "
            "DDG_CACHE_MAX_ENTRIES). Least-recently-used eviction. Set 0 to disable."
        ),
    )
    parser.add_argument(
        "--parse-mode",
        choices=list(SUPPORTED_PARSE_MODES),
        default=None,
        help=(
            "Default fetch_content extractor. 'text' (default) is the historical "
            "flattened page. 'main' keeps the primary article. 'markdown' preserves "
            "headings, lists, and links. Per-call parse_mode overrides this. Also "
            "settable via DDG_PARSE_MODE."
        ),
    )
    parser.add_argument(
        "--ref-url-threshold",
        type=int,
        default=None,
        metavar="CHARS",
        help=(
            "Replace search-result URLs longer than this many characters with "
            "short ref:// tokens that fetch_content and expand_link resolve "
            f"(default: {DEFAULT_REF_URL_THRESHOLD}, or DDG_REF_URL_THRESHOLD). "
            "Set 0 to always show full URLs."
        ),
    )
    parser.add_argument(
        "--host",
        default=None,
        help="Bind address for sse / streamable-http transports (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Bind port for sse / streamable-http transports (default: 8000).",
    )
    parser.add_argument(
        "--allowed-hosts",
        nargs="+",
        default=None,
        metavar="HOST",
        help=(
            "Allowed Host header values for sse / streamable-http (DNS rebinding "
            "protection). Accepts 'host', 'host:port', or 'host:*'. Set this (and/or "
            "--allowed-origins) when running behind a reverse proxy or in Docker to "
            "avoid 421 Misdirected Request. Also settable via DDG_ALLOWED_HOSTS "
            "(comma-separated). Only affects HTTP transports."
        ),
    )
    parser.add_argument(
        "--allowed-origins",
        nargs="+",
        default=None,
        metavar="ORIGIN",
        help=(
            "Allowed Origin header values for sse / streamable-http (e.g. "
            "'http://example.com:*'). Also settable via DDG_ALLOWED_ORIGINS "
            "(comma-separated). Only affects HTTP transports."
        ),
    )
    parser.add_argument(
        "--disable-dns-rebinding-protection",
        action="store_true",
        help=(
            "Disable Host/Origin validation for sse / streamable-http entirely. Less "
            "safe than an allow-list; prefer --allowed-hosts / --allowed-origins. Also "
            "settable via DDG_DISABLE_DNS_REBINDING_PROTECTION=1."
        ),
    )
    return parser
