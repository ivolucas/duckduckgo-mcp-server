"""HTTP backend selection helpers shared by search and fetch."""



# Backends shared by both search and fetch_content. "auto" tries httpx first and
# falls back to curl (curl_cffi Chrome TLS impersonation) when the response looks
# like a fingerprint-based block.
SUPPORTED_FETCH_BACKENDS = ("httpx", "curl", "auto")


def _curl_cffi_available() -> bool:
    """Return True if the optional curl_cffi (Chrome TLS impersonation) is installed."""
    try:
        import curl_cffi  # noqa: F401
    except ImportError:
        return False
    return True


# Cloudflare / bot-filter challenge signals that appear in response bodies even
# when the HTTP status is 200. If we see these on an httpx fetch under `auto`,
# we retry with curl (Chrome TLS impersonation) which typically passes.
_CLOUDFLARE_BODY_SIGNALS = (
    "cf-mitigated",
    "Just a moment...",
    "Enable JavaScript and cookies to continue",
    "Checking your browser before accessing",
)


def _is_cloudflare_challenge_body(html: str) -> bool:
    if not html:
        return False
    sample = html[:4096]
    return any(sig in sample for sig in _CLOUDFLARE_BODY_SIGNALS)
