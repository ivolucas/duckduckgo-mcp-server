"""WebContentFetcher: fetch pages, paginate, cache and grep them."""
import asyncio
import re
import urllib.parse
from typing import Optional

import httpx
from mcp.server.mcpserver import Context
from duckduckgo_mcp_server.backends import SUPPORTED_FETCH_BACKENDS, _is_cloudflare_challenge_body
from duckduckgo_mcp_server.cache import TTLCache, _content_cache_key
from duckduckgo_mcp_server.links import LinkRegistry, _unknown_ref_error, is_ref_token, links
from duckduckgo_mcp_server.naming import _pf
from duckduckgo_mcp_server.parsing import SUPPORTED_PARSE_MODES, _html_to_text
from duckduckgo_mcp_server.ratelimit import HostRateLimiter, _sleep_retry_after, make_rate_limiter
from duckduckgo_mcp_server.security import BlockedURLError, _MAX_REDIRECTS, _REDIRECT_STATUSES, _validate_public_url


class WebContentFetcher:
    def __init__(
        self,
        backend: str = "httpx",
        allow_private_urls: bool = False,
        ssl_verify=True,
        requests_per_minute: int = 20,
        host_requests_per_minute: int = 0,
        rate_limit_strategy: str = "sliding",
        cache_ttl: float = 300.0,
        cache_max_entries: int = 64,
        parse_mode: str = "text",
        link_registry: Optional[LinkRegistry] = None,
    ):
        """
        Initialize the web content fetcher.

        Args:
            backend: HTTP client backend used for fetch_content. One of:
              - "httpx" (default): lightweight async HTTP client. Works for most sites.
              - "curl": uses curl_cffi with Chrome 131 TLS impersonation to bypass
                TLS-fingerprint-based bot filters (Cloudflare Bot Management, Wikipedia,
                etc.). Requires the optional [browser] extra:
                `pip install 'duckduckgo-mcp-server[browser]'`.
              - "auto": try httpx first; if the response looks like a 403 or a
                Cloudflare challenge, transparently retry with curl.
            allow_private_urls: When False (default), fetch_content refuses URLs that
                resolve to loopback/private/link-local/metadata addresses (SSRF guard).
                Set True only for trusted local deployments that intentionally fetch
                internal hosts.
            ssl_verify: TLS verification passed to the HTTP clients: True (default
                trust store), a path to a CA bundle (e.g. a TLS-intercepting proxy's
                CA), or False to disable verification.
            requests_per_minute: Global fetch rate-limit cap (default 20).
            host_requests_per_minute: Optional per-host cap. 0 (default) disables it.
            rate_limit_strategy: "sliding" (default) or "token_bucket".
            cache_ttl: Seconds to keep a parsed page in memory so paginated
                ``fetch_content`` calls reuse one download. 0 disables the cache.
            cache_max_entries: LRU cap on cached pages. 0 disables the cache.
            parse_mode: Default extractor for fetch_content. One of "text"
                (default, historical), "main" (primary article), or "markdown".
            link_registry: Registry used to resolve ref:// tokens passed as the
                URL. Defaults to the module-level ``links`` shared with the searcher.
        """
        if backend not in SUPPORTED_FETCH_BACKENDS:
            raise ValueError(
                f"Unknown fetch backend '{backend}'. Supported: {SUPPORTED_FETCH_BACKENDS}"
            )
        if parse_mode not in SUPPORTED_PARSE_MODES:
            raise ValueError(
                f"Unknown parse mode '{parse_mode}'. Supported: {SUPPORTED_PARSE_MODES}"
            )
        self.default_backend = backend
        self.allow_private_urls = allow_private_urls
        self.ssl_verify = ssl_verify
        self.rate_limit_strategy = rate_limit_strategy
        self.rate_limiter = make_rate_limiter(rate_limit_strategy, requests_per_minute)
        self.host_limiter = (
            HostRateLimiter(rate_limit_strategy, host_requests_per_minute)
            if host_requests_per_minute > 0
            else None
        )
        self.cache = TTLCache(ttl_seconds=cache_ttl, max_entries=cache_max_entries)
        # Ranges already returned to the model, to flag identical repeat requests.
        self._served = TTLCache(ttl_seconds=cache_ttl, max_entries=cache_max_entries * 8)
        self.default_parse_mode = parse_mode
        self.links = link_registry if link_registry is not None else links

    async def _guard_url(self, url: str) -> None:
        """Apply the SSRF guard unless private URLs are explicitly allowed."""
        if not self.allow_private_urls:
            await _validate_public_url(url)

    async def _fetch_httpx(self, url: str) -> str:
        """Fetch URL via httpx, validating the target and every redirect hop.

        Redirects are followed manually (not via follow_redirects=True) so the SSRF
        guard runs on each hop. Raises httpx.HTTPStatusError on non-2xx.
        """
        async with httpx.AsyncClient(follow_redirects=False, verify=self.ssl_verify) as client:
            current = url
            for _ in range(_MAX_REDIRECTS + 1):
                await self._guard_url(current)
                response = await client.get(
                    current,
                    headers={
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
                    },
                    timeout=30.0,
                )
                if response.status_code == 429:
                    await _sleep_retry_after(response.headers)
                    response = await client.get(
                        current,
                        headers={
                            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
                        },
                        timeout=30.0,
                    )
                location = response.headers.get("location")
                if response.status_code in _REDIRECT_STATUSES and location:
                    current = str(httpx.URL(current).join(location))
                    continue
                response.raise_for_status()
                return response.text
            raise httpx.HTTPError(f"too many redirects (>{_MAX_REDIRECTS})")

    async def _fetch_curl(self, url: str) -> str:
        """Fetch URL via curl_cffi with Chrome 131 TLS impersonation.

        Redirects are followed manually so the SSRF guard runs on each hop.
        """
        try:
            from curl_cffi.requests import AsyncSession
        except ImportError as e:
            raise RuntimeError(
                "The 'curl' fetch backend requires curl_cffi, which is not installed. "
                "Install the optional extra: pip install 'duckduckgo-mcp-server[browser]'"
            ) from e
        async with AsyncSession(impersonate="chrome131", verify=self.ssl_verify) as client:
            current = url
            for _ in range(_MAX_REDIRECTS + 1):
                await self._guard_url(current)
                response = await client.get(current, allow_redirects=False, timeout=30.0)
                if getattr(response, "status_code", None) == 429:
                    await _sleep_retry_after(getattr(response, "headers", None))
                    response = await client.get(current, allow_redirects=False, timeout=30.0)
                location = response.headers.get("location")
                if response.status_code in _REDIRECT_STATUSES and location:
                    current = urllib.parse.urljoin(current, location)
                    continue
                response.raise_for_status()
                return response.text
            raise httpx.HTTPError(f"too many redirects (>{_MAX_REDIRECTS})")

    async def _fetch_auto(self, url: str, ctx: Context) -> str:
        """
        Try httpx first. On signals that usually indicate TLS-fingerprint blocking
        (403, or a Cloudflare challenge body at 200), fall back to curl.
        """
        try:
            html = await self._fetch_httpx(url)
        except httpx.HTTPStatusError as e:
            status = e.response.status_code if e.response is not None else None
            if status == 403:
                await ctx.info(f"httpx got 403 for {url}; retrying with curl backend")
                return await self._fetch_curl(url)
            raise

        if _is_cloudflare_challenge_body(html):
            await ctx.info(f"httpx got Cloudflare challenge for {url}; retrying with curl backend")
            return await self._fetch_curl(url)

        return html

    async def fetch_and_parse(
        self,
        url: str,
        ctx: Context,
        start_index: int = 0,
        max_length: int = 8000,
        backend: Optional[str] = None,
        parse_mode: Optional[str] = None,
    ) -> str:
        """Fetch and parse content from a webpage.

        Args:
            url: Target URL, or a ref:// token from search results.
            ctx: MCP context for logging.
            start_index: Pagination offset in characters.
            max_length: Max characters to return.
            backend: Optional per-call override of the default backend. One of
                "httpx", "curl", "auto". When None, uses the server's default_backend.
            parse_mode: Optional per-call extractor. One of "text", "main",
                "markdown". When None, uses the server's default_parse_mode.
        """
        # Resolve ref:// tokens before anything else so the SSRF guard, cache
        # key, and rate limiters all see the real URL.
        if is_ref_token(url):
            resolved = self.links.resolve(url)
            if resolved is None:
                return _unknown_ref_error(url)
            url = resolved

        effective_backend = backend if backend is not None else self.default_backend
        if effective_backend not in SUPPORTED_FETCH_BACKENDS:
            return (
                f"Error: Unknown fetch backend '{effective_backend}'. "
                f"Supported: {SUPPORTED_FETCH_BACKENDS}"
            )
        effective_mode = (parse_mode if parse_mode is not None else self.default_parse_mode).lower()
        if effective_mode not in SUPPORTED_PARSE_MODES:
            return (
                f"Error: Unknown parse_mode '{effective_mode}'. "
                f"Supported: {SUPPORTED_PARSE_MODES}"
            )

        try:
            cache_key = (
                _content_cache_key(url, effective_backend, effective_mode)
                if self.cache.enabled
                else None
            )
            # A cache hit skips _guard_url on purpose: an entry only exists after
            # a guarded fetch of the same normalized URL succeeded under this
            # fetcher's allow_private_urls setting, and no request is made.
            text = self.cache.get(cache_key) if cache_key is not None else None
            cache_hit = text is not None

            if not cache_hit:
                if self.host_limiter is not None:
                    await self.host_limiter.acquire(url)
                await self.rate_limiter.acquire()

                await ctx.info(
                    f"Fetching content from: {url} "
                    f"(backend={effective_backend}, parse_mode={effective_mode})"
                )

                if effective_backend == "httpx":
                    html = await self._fetch_httpx(url)
                elif effective_backend == "curl":
                    html = await self._fetch_curl(url)
                else:  # auto
                    html = await self._fetch_auto(url, ctx)

                # readabilipy may start a Node subprocess; keep it off the event loop.
                text = await asyncio.to_thread(_html_to_text, html, effective_mode)
                if cache_key is not None:
                    self.cache.set(cache_key, text)
            else:
                await ctx.info(
                    f"Cache hit for {url} "
                    f"(backend={effective_backend}, parse_mode={effective_mode}); "
                    "skipping download"
                )

            total_length = len(text)

            # Apply pagination
            text = text[start_index:start_index + max_length]
            is_truncated = start_index + max_length < total_length
            next_start = start_index + max_length

            # Notices go at the top: models reliably read the start of a result
            # but often miss a trailer after thousands of characters.
            notices = []
            if max_length > 0 and cache_key is not None:
                served_key = (cache_key, start_index, max_length)
                if self._served.get(served_key) is not None:
                    notices.append(
                        f"[Repeat request: you already received characters "
                        f"{start_index}-{start_index + len(text)} of this page and it has "
                        "not changed. "
                        + (
                            f"Continue with start_index={next_start} instead."
                            if is_truncated
                            else "That was the end of the page; there is nothing more to read."
                        )
                        + "]"
                    )
                self._served.set(served_key, True)
            if max_length > 0 and total_length and start_index >= total_length:
                notices.append(
                    f"[start_index {start_index} is past the end of the page "
                    f"({total_length} characters). Use start_index=0 to read from the "
                    "start, or grep_content to search the page.]"
                )
            elif is_truncated and max_length > 0:
                notices.append(
                    f"[Page truncated: showing characters {start_index}-"
                    f"{start_index + len(text)} of {total_length}. To read the next part "
                    f"call fetch_content again with start_index={next_start}; to find a "
                    "specific term use grep_content.]"
                )

            # Add metadata
            cache_note = "hit" if cache_hit else "miss"
            metadata = (
                f"\n\n---\n[Content info: Showing characters {start_index}-"
                f"{start_index + len(text)} of {total_length} total"
            )
            if is_truncated:
                metadata += f". Use start_index={next_start} to see more"
            if self.cache.enabled:
                metadata += f" | cache={cache_note}"
            if effective_mode != "text":
                metadata += f" | parse={effective_mode}"
            metadata += "]"
            text += metadata
            if notices:
                text = _pf("\n".join(notices)) + "\n\n" + text

            await ctx.info(
                f"Successfully fetched and parsed content ({len(text)} characters)"
            )
            return text

        except BlockedURLError as e:
            await ctx.error(f"Blocked fetch for {url}: {e}")
            return (
                f"Error: Refusing to fetch {url} ({e}). This server blocks requests to "
                "private/internal addresses to prevent SSRF. If this is a trusted local "
                "deployment, set DDG_ALLOW_PRIVATE_URLS=1 (or pass --allow-private-urls)."
            )
        except httpx.TimeoutException:
            await ctx.error(f"Request timed out for URL: {url}")
            return "Error: The request timed out while trying to fetch the webpage."
        except httpx.HTTPError as e:
            await ctx.error(f"HTTP error occurred while fetching {url}: {str(e)}")
            return f"Error: Could not access the webpage ({str(e)})"
        except RuntimeError as e:
            # Raised when curl backend is requested but curl_cffi isn't installed.
            await ctx.error(str(e))
            return f"Error: {str(e)}"
        except Exception as e:
            # curl_cffi raises its own exception types; treat anything from the
            # curl path as a generic fetch error so we don't leak a stack trace
            # into the tool response.
            err_type = type(e).__name__
            if "curl_cffi" in f"{type(e).__module__}" or err_type.lower().startswith(("curl", "timeout")):
                await ctx.error(f"curl fetch error for {url}: {err_type}: {str(e)}")
                return f"Error: Could not access the webpage ({err_type}: {str(e)})"
            await ctx.error(f"Error fetching content from {url}: {str(e)}")
            return f"Error: An unexpected error occurred while fetching the webpage ({str(e)})"


    async def grep_content(
        self,
        url: str,
        pattern: str,
        ctx: Context,
        regex: bool = False,
        case_sensitive: bool = False,
        context: int = 150,
        max_matches: int = 10,
        parse_mode: Optional[str] = None,
    ) -> str:
        """Search a page's text for a pattern, returning snippets with offsets.

        Uses the same in-memory cache as fetch_and_parse, so a page that was
        already fetched is searched without a new download, and a page that was
        not is downloaded once and cached for later fetch_content calls.
        """
        if not self.cache.enabled:
            return _pf(
                "Error: grep_content needs the in-memory content cache, which is "
                "disabled (DDG_CACHE_TTL or DDG_CACHE_MAX_ENTRIES is 0)."
            )
        if not pattern:
            return "Error: pattern must not be empty."

        if is_ref_token(url):
            resolved = self.links.resolve(url)
            if resolved is None:
                return _unknown_ref_error(url)
            url = resolved
        effective_mode = (parse_mode if parse_mode is not None else self.default_parse_mode).lower()

        words = pattern.split()
        if not words:
            return "Error: pattern must not be empty."
        flags = 0 if case_sensitive else re.IGNORECASE
        try:
            # Literal mode ignores differences in whitespace between words.
            rx = re.compile(
                pattern if regex else r"\s+".join(re.escape(w) for w in words), flags
            )
        except re.error as e:
            return f"Error: invalid regex ({e})"
        context = max(0, min(int(context), 1000))
        max_matches = max(1, min(int(max_matches), 50))

        # Populate (or hit) the cache without returning any page text, then read
        # the full parsed text back out of it.
        result = await self.fetch_and_parse(
            url, ctx, 0, 0, parse_mode=parse_mode
        )
        text = self.cache.get(
            _content_cache_key(url, self.default_backend, effective_mode)
        )
        if text is None:
            return result  # fetch_and_parse reported an error

        def scan(compiled):
            total = 0
            windows: list = []  # [start, end, matches_in_window]
            for m in compiled.finditer(text):
                if m.end() == m.start():
                    continue
                total += 1
                start = max(0, m.start() - context)
                end = min(len(text), m.end() + context)
                if windows and start <= windows[-1][1]:
                    windows[-1][1] = max(windows[-1][1], end)
                    windows[-1][2] += 1
                elif len(windows) < max_matches:
                    windows.append([start, end, 1])
            return total, windows

        total, windows = scan(rx)
        note = ""
        if total == 0 and not regex and re.search(r"[|\\\[\]()^$+?*]", pattern):
            # Models often send regex syntax (a|b, \d+) without setting regex=true.
            try:
                total, windows = scan(re.compile(pattern, flags))
                if total:
                    note = " (the literal text was not found, so the pattern was used as a regular expression)"
            except re.error:
                pass

        if total == 0:
            return (
                f"No matches for {pattern!r} in {len(text)} characters of page text. "
                f"Matching is {'case-sensitive' if case_sensitive else 'case-insensitive'} "
                "and whitespace-flexible; use regex=true for patterns like a|b. "
                f"The page text begins: {text[:200]!r}"
            )

        parts = [
            _pf(
                f"{total} match(es) for {pattern!r}{note} in {len(text)} characters; "
                f"showing {len(windows)} snippet(s). Use fetch_content with "
                "start_index set to a snippet's start offset to read more around it."
            )
        ]
        for start, end, n in windows:
            parts.append(f"--- characters {start}-{end} ({n} match(es)) ---\n{text[start:end]}")
        return "\n\n".join(parts)
