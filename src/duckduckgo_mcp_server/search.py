"""DuckDuckGo HTML search: request, block detection, parsing and formatting."""
import sys
import traceback
import urllib.parse
from typing import List, Optional

import httpx
from bs4 import BeautifulSoup
from mcp.server.mcpserver import Context
from duckduckgo_mcp_server.backends import SUPPORTED_FETCH_BACKENDS, _curl_cffi_available
from duckduckgo_mcp_server.links import DEFAULT_REF_URL_THRESHOLD, LinkRegistry, links
from duckduckgo_mcp_server.naming import _pf
from duckduckgo_mcp_server.ratelimit import _sleep_retry_after, make_rate_limiter
from duckduckgo_mcp_server.search_types import SafeSearchMode, SearchResult


def _is_search_block(status: int, html: str) -> bool:
    """Detect a fingerprint-based block on the DuckDuckGo HTML search endpoint.

    html.duckduckgo.com now serves an HTTP 202 with an empty results page to
    clients whose TLS fingerprint it doesn't like (see issue #46). Because 202 is
    a 2xx status, ``raise_for_status()`` never fires and the empty page silently
    parses to zero results. A 403 is the other classic block signal, and a truly
    empty 200 body is treated the same way.
    """
    if status in (202, 403):
        return True
    if status == 200 and not (html or "").strip():
        return True
    return False


class DuckDuckGoSearcher:
    BASE_URL = "https://html.duckduckgo.com/html"
    HEADERS = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate",
        "Connection": "keep-alive",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "Sec-Ch-Ua": '"Not;A=Brand";v="99", "Google Chrome";v="139", "Chromium";v="139"',
        "Sec-Ch-Ua-Mobile": "?0",
        "Sec-Ch-Ua-Platform": '"Windows"',
        "Upgrade-Insecure-Requests": "1",
    }

    def __init__(
        self,
        safe_search: SafeSearchMode = SafeSearchMode.MODERATE,
        default_region: str = "",
        backend: str = "auto",
        ssl_verify=True,
        requests_per_minute: int = 30,
        rate_limit_strategy: str = "sliding",
        ref_url_threshold: int = DEFAULT_REF_URL_THRESHOLD,
        link_registry: Optional[LinkRegistry] = None,
    ):
        """
        Initialize DuckDuckGo searcher

        Args:
            safe_search: SafeSearch filtering mode (STRICT/MODERATE/OFF) - fixed at startup
            default_region: Default region code (e.g., 'us-en', 'cn-zh', 'wt-wt' for no region)
            backend: HTTP client backend for the search request. One of "httpx",
                "curl", or "auto" (default). "auto" tries httpx first and falls back
                to curl_cffi Chrome TLS impersonation when DuckDuckGo returns a
                fingerprint-based block (HTTP 202/403). "curl" and the auto fallback
                require the optional [browser] extra.
            ssl_verify: TLS verification passed to the HTTP clients: True (default
                trust store), a path to a CA bundle (e.g. a TLS-intercepting proxy's
                CA), or False to disable verification.
            requests_per_minute: Search rate-limit cap (default 30).
            rate_limit_strategy: "sliding" (default) or "token_bucket".
            ref_url_threshold: Result URLs longer than this many characters are
                replaced with ref:// tokens in the formatted output. 0 disables.
            link_registry: Registry that backs the ref:// tokens. Defaults to the
                module-level ``links`` shared with the fetcher.
        """
        if backend not in SUPPORTED_FETCH_BACKENDS:
            raise ValueError(
                f"Unknown search backend '{backend}'. Supported: {SUPPORTED_FETCH_BACKENDS}"
            )
        self.rate_limiter = make_rate_limiter(rate_limit_strategy, requests_per_minute)
        self.rate_limit_strategy = rate_limit_strategy
        self.safe_search = safe_search
        self.default_region = default_region
        self.backend = backend
        self.ssl_verify = ssl_verify
        self.ref_url_threshold = max(0, int(ref_url_threshold))
        self.links = link_registry if link_registry is not None else links

    def format_results_for_llm(self, results: List[SearchResult]) -> str:
        """Format results in a natural language style that's easier for LLMs to process"""
        if not results:
            message = (
                "No results were found for your search query. This could be due to "
                "DuckDuckGo's bot detection or the query returned no matches. Please try "
                "rephrasing your search or try again in a few minutes."
            )
            # Only suggest the browser backend when it isn't already installed —
            # if curl_cffi is present the impersonation fallback already ran, so
            # pointing the user at an install they've done would just mislead.
            if not _curl_cffi_available():
                message += (
                    " If this persists, DuckDuckGo may be blocking this server's TLS "
                    "fingerprint; installing the optional browser backend "
                    "(pip install 'duckduckgo-mcp-server[browser]') enables Chrome TLS "
                    "impersonation, which typically resolves it."
                )
            return message

        output = []
        output.append(f"Found {len(results)} search results:\n")

        for result in results:
            output.append(f"{result.position}. {result.title}")
            output.append(f"   URL: {self._display_url(result.link)}")
            output.append(f"   Summary: {result.snippet}")
            output.append("")  # Empty line between results

        return "\n".join(output)

    def _display_url(self, url: str) -> str:
        """Replace an over-long URL with a ref:// token (see LinkRegistry)."""
        if not self.ref_url_threshold or len(url) <= self.ref_url_threshold:
            return url
        token = self.links.shorten(url)
        return _pf(f"{token} (long URL shortened; pass to fetch_content as-is, or call expand_link to get the full URL)")

    async def search(
        self, query: str, ctx: Context, max_results: int = 10, region: str = ""
    ) -> List[SearchResult]:
        """
        Search DuckDuckGo

        Args:
            query: Search query
            ctx: MCP context
            max_results: Maximum results to return
            region: Region code (empty = use default, or specify like 'us-en', 'cn-zh', 'jp-ja')
        """
        try:
            # Apply rate limiting
            await self.rate_limiter.acquire()

            # Use provided region or fall back to default
            effective_region = region if region else self.default_region

            # Create form data for POST request
            data = {
                "q": query,
                "b": "",
                "kl": effective_region,  # Region/language code
                "kp": self.safe_search.value,  # SafeSearch mode (fixed)
            }

            await ctx.info(f"Searching DuckDuckGo for: {query} (SafeSearch: {self.safe_search.name}, Region: {effective_region or 'default'}, backend={self.backend})")

            try:
                html = await self._request(data, ctx)
            except RuntimeError as e:
                # curl backend requested/needed but curl_cffi isn't installed.
                await ctx.error(str(e))
                return []

            # Parse HTML response
            soup = BeautifulSoup(html, "html.parser")
            if not soup:
                await ctx.error("Failed to parse HTML response")
                return []

            results = []
            for result in soup.select(".result"):
                title_elem = result.select_one(".result__title")
                if not title_elem:
                    continue

                link_elem = title_elem.find("a")
                if not link_elem:
                    continue

                title = link_elem.get_text(strip=True)
                link = link_elem.get("href", "")

                # Skip ad results
                if "y.js" in link:
                    continue

                # Clean up DuckDuckGo redirect URLs
                if link.startswith("//duckduckgo.com/l/?uddg="):
                    link = urllib.parse.unquote(link.split("uddg=")[1].split("&")[0])

                snippet_elem = result.select_one(".result__snippet")
                snippet = snippet_elem.get_text(strip=True) if snippet_elem else ""

                results.append(
                    SearchResult(
                        title=title,
                        link=link,
                        snippet=snippet,
                        position=len(results) + 1,
                    )
                )

                if len(results) >= max_results:
                    break

            await ctx.info(f"Successfully found {len(results)} results")
            return results

        except httpx.TimeoutException:
            await ctx.error("Search request timed out")
            return []
        except httpx.HTTPError as e:
            await ctx.error(f"HTTP error occurred: {str(e)}")
            return []
        except Exception as e:
            await ctx.error(f"Unexpected error during search: {str(e)}")
            traceback.print_exc(file=sys.stderr)
            return []

    async def _request(self, data: dict, ctx: Context) -> str:
        """Perform the search POST using the configured backend, returning raw HTML.

        Under "auto", tries httpx first and transparently retries with curl when
        DuckDuckGo returns a fingerprint-based block (HTTP 202/403), which httpx's
        TLS handshake now trips (issue #46).
        """
        if self.backend == "curl":
            return await self._request_curl(data)

        if self.backend == "httpx":
            _status, html = await self._request_httpx(data)
            return html

        # auto: httpx first, fall back to curl on a block signal.
        try:
            status, html = await self._request_httpx(data)
        except httpx.HTTPStatusError as e:
            status = e.response.status_code if e.response is not None else None
            if status == 403:
                await ctx.info("DuckDuckGo returned HTTP 403 to httpx; retrying with curl backend")
                return await self._request_curl(data)
            raise
        except httpx.ConnectError as e:
            # A rejected/reset TLS handshake surfaces as a ConnectError (not an
            # HTTPStatusError), so give curl's impersonated handshake a shot before
            # giving up. curl uses a separate network stack, so on a genuine outage
            # it fails fast rather than masking the real error.
            await ctx.info(
                f"httpx connection error ({type(e).__name__}); retrying with curl backend"
            )
            return await self._request_curl(data)

        if _is_search_block(status, html):
            await ctx.info(
                f"DuckDuckGo returned a block signal (HTTP {status}) to httpx; retrying with curl backend"
            )
            return await self._request_curl(data)

        return html

    async def _request_httpx(self, data: dict) -> tuple[int, str]:
        """POST the search form via httpx. Returns (status_code, body).

        Note: a fingerprint-blocked response is HTTP 202 (a 2xx), so
        ``raise_for_status()`` does not fire — the caller inspects the status.
        """
        async with httpx.AsyncClient(verify=self.ssl_verify) as client:
            response = await client.post(
                self.BASE_URL, data=data, headers=self.HEADERS, timeout=30.0
            )
            if response.status_code == 429:
                await _sleep_retry_after(response.headers)
                response = await client.post(
                    self.BASE_URL, data=data, headers=self.HEADERS, timeout=30.0
                )
            response.raise_for_status()
            return response.status_code, response.text

    async def _request_curl(self, data: dict) -> str:
        """POST the search form via curl_cffi with Chrome 131 TLS impersonation."""
        try:
            from curl_cffi.requests import AsyncSession
        except ImportError as e:
            raise RuntimeError(
                "The 'curl' search backend requires curl_cffi, which is not installed. "
                "Install the optional extra: pip install 'duckduckgo-mcp-server[browser]'"
            ) from e
        # Let curl_cffi supply the impersonated browser headers for a consistent
        # Chrome fingerprint; we only send the search form fields.
        async with AsyncSession(impersonate="chrome131", verify=self.ssl_verify) as client:
            response = await client.get(self.BASE_URL, params=data, timeout=30.0)
            if getattr(response, "status_code", None) == 429:
                await _sleep_retry_after(getattr(response, "headers", None))
                response = await client.get(self.BASE_URL, params=data, timeout=30.0)
            response.raise_for_status()
            return response.text
