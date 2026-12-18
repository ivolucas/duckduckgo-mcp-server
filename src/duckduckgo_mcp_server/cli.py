"""Command-line entry point: parse flags, configure the server, pick a transport."""
import os
import sys

from duckduckgo_mcp_server.cli_args import build_parser
from duckduckgo_mcp_server.config import (
    ALLOW_PRIVATE_URLS,
    ALLOWED_HOSTS,
    ALLOWED_ORIGINS,
    CA_CERTS,
    CACHE_MAX_ENTRIES,
    CACHE_TTL,
    DISABLE_DNS_REBINDING,
    FETCH_HOST_RPM,
    FETCH_RPM,
    PARSE_MODE,
    RATE_LIMIT_STRATEGY,
    REF_URL_THRESHOLD,
    REGION_CODE,
    SEARCH_RPM,
    SSE_PATH,
    SSL_VERIFY_ENABLED,
    STREAMABLE_HTTP_PATH,
    _build_transport_security,
    _resolve_ssl_verify,
    safe_search,
)
from duckduckgo_mcp_server.fetcher import WebContentFetcher
from duckduckgo_mcp_server.search import DuckDuckGoSearcher
from duckduckgo_mcp_server.http_app import build_http_app


def main():
    # Imported here: server.py imports this module lazily from its own main().
    from duckduckgo_mcp_server import server as srv
    import uvicorn

    parser = build_parser()
    fetcher, searcher = srv.fetcher, srv.searcher
    args = parser.parse_args()

    transports = set(args.transport)

    if "stdio" in transports and len(transports) > 1:
        parser.error("Cannot mix stdio with HTTP transports")

    if transports == {"stdio"} and (args.host is not None or args.port is not None):
        parser.error("--host / --port are only valid with --transport sse or streamable-http")

    if args.ca_certs is not None and not os.path.isfile(args.ca_certs):
        parser.error(f"--ca-certs path '{args.ca_certs}' does not exist")

    if args.search_rpm is not None and args.search_rpm < 1:
        parser.error("--search-rpm must be >= 1")
    if args.fetch_rpm is not None and args.fetch_rpm < 1:
        parser.error("--fetch-rpm must be >= 1")
    if args.fetch_host_rpm is not None and args.fetch_host_rpm < 0:
        parser.error("--fetch-host-rpm must be >= 0")

    if args.cache_ttl is not None and args.cache_ttl < 0:
        parser.error("--cache-ttl must be >= 0")
    if args.cache_max_entries is not None and args.cache_max_entries < 0:
        parser.error("--cache-max-entries must be >= 0")
    if args.ref_url_threshold is not None and args.ref_url_threshold < 0:
        parser.error("--ref-url-threshold must be >= 0")

    # CLI flags override the env-derived SSL settings.
    ca_certs = args.ca_certs if args.ca_certs is not None else CA_CERTS
    ssl_verify = _resolve_ssl_verify(ca_certs, SSL_VERIFY_ENABLED and not args.no_ssl_verify)
    rate_strategy = args.rate_limit_strategy or RATE_LIMIT_STRATEGY
    search_rpm = args.search_rpm if args.search_rpm is not None else SEARCH_RPM
    fetch_rpm = args.fetch_rpm if args.fetch_rpm is not None else FETCH_RPM
    fetch_host_rpm = args.fetch_host_rpm if args.fetch_host_rpm is not None else FETCH_HOST_RPM
    cache_ttl = args.cache_ttl if args.cache_ttl is not None else CACHE_TTL
    cache_max_entries = (
        args.cache_max_entries if args.cache_max_entries is not None else CACHE_MAX_ENTRIES
    )
    parse_mode = args.parse_mode if args.parse_mode is not None else PARSE_MODE
    ref_url_threshold = (
        args.ref_url_threshold if args.ref_url_threshold is not None else REF_URL_THRESHOLD
    )

    # Reconfigure the module-level fetcher with the chosen backend. Private-URL
    # access is enabled if either the env var or the CLI flag is set.
    allow_private = ALLOW_PRIVATE_URLS or args.allow_private_urls
    srv.fetcher = fetcher = WebContentFetcher(
        backend=args.fetch_backend,
        allow_private_urls=allow_private,
        ssl_verify=ssl_verify,
        requests_per_minute=fetch_rpm,
        host_requests_per_minute=fetch_host_rpm,
        rate_limit_strategy=rate_strategy,
        cache_ttl=cache_ttl,
        cache_max_entries=cache_max_entries,
        parse_mode=parse_mode,
    )
    print(f"  Fetch backend: {fetcher.default_backend}", file=sys.stderr)
    print(f"  Allow private URLs: {fetcher.allow_private_urls}", file=sys.stderr)
    print(
        f"  Rate limit: strategy={rate_strategy} search={search_rpm}/min "
        f"fetch={fetch_rpm}/min host={fetch_host_rpm}/min",
        file=sys.stderr,
    )
    print(
        f"  Content cache: ttl={cache_ttl}s max_entries={cache_max_entries}",
        file=sys.stderr,
    )
    print(f"  Parse mode: {parse_mode}", file=sys.stderr)
    if ssl_verify is not True:
        print(f"  SSL verify: {ssl_verify}", file=sys.stderr)

    # Reconfigure the module-level searcher if a backend, SSL, or rate-limit
    # setting was given on the CLI (otherwise it keeps the env-derived defaults).
    rebuild_searcher = (
        args.search_backend is not None
        or ssl_verify != searcher.ssl_verify
        or args.search_rpm is not None
        or args.rate_limit_strategy is not None
        or args.ref_url_threshold is not None
    )
    if rebuild_searcher:
        srv.searcher = searcher = DuckDuckGoSearcher(
            safe_search=safe_search,
            default_region=REGION_CODE,
            backend=args.search_backend or searcher.backend,
            ssl_verify=ssl_verify,
            requests_per_minute=search_rpm,
            rate_limit_strategy=rate_strategy,
            ref_url_threshold=ref_url_threshold,
        )
        print(f"  Search backend: {searcher.backend}", file=sys.stderr)
        print(
            f"  Long URL shortening: {'off' if not ref_url_threshold else f'>{ref_url_threshold} chars -> ref:// tokens'}",
            file=sys.stderr,
        )

    if transports == {"stdio"}:
        srv.mcp.run(transport="stdio")
    elif transports.issubset({"sse", "streamable-http"}):
        host = args.host or "127.0.0.1"
        port = args.port or 8000

        # Configure DNS-rebinding protection. By default the SDK only allows
        # localhost Host/Origin headers, which yields 421 Misdirected Request behind
        # a reverse proxy / in Docker (issue #45). An allow-list (or an explicit
        # disable) is passed to the app factories below; None keeps the default.
        allowed_hosts = args.allowed_hosts if args.allowed_hosts is not None else ALLOWED_HOSTS
        allowed_origins = args.allowed_origins if args.allowed_origins is not None else ALLOWED_ORIGINS
        disable_dns = args.disable_dns_rebinding_protection or DISABLE_DNS_REBINDING
        transport_security = _build_transport_security(allowed_hosts, allowed_origins, disable_dns)
        if transport_security is not None:
            print(
                f"  Transport security: dns_rebinding_protection={not disable_dns}, "
                f"allowed_hosts={allowed_hosts or '[]'}, allowed_origins={allowed_origins or '[]'}",
                file=sys.stderr,
            )

        app = build_http_app(srv.mcp, transports, host, transport_security)

        print(
            f"Starting DuckDuckGo MCP Server with {' and '.join(transports)} transport"
        )
        if "sse" in transports:
            print(
                f"SSE endpoint: http://{host}:{port}{SSE_PATH}"
            )
        if "streamable-http" in transports:
            print(
                f"Streamable HTTP endpoint: http://{host}:{port}{STREAMABLE_HTTP_PATH}"
            )

        uvicorn.run(app, host=host, port=port)
