"""SSRF guard: refuse URLs that resolve to non-public addresses."""
import asyncio
import ipaddress
import socket
import urllib.parse



# Maximum number of redirects fetch_content will follow. Each hop is re-validated
# against the SSRF guard, so a public URL can't bounce us into the private network.
_MAX_REDIRECTS = 5

# HTTP status codes that carry a Location header we should follow.
_REDIRECT_STATUSES = (301, 302, 303, 307, 308)


class BlockedURLError(Exception):
    """Raised when a fetch target is not an allowed public http(s) destination."""


async def _validate_public_url(url: str) -> None:
    """Reject non-public fetch targets (SSRF guard).

    Enforces http/https and resolves the host, rejecting any URL that maps to a
    loopback, private (RFC1918), link-local (incl. the 169.254.169.254 cloud
    metadata endpoint), reserved, multicast, or unspecified address. Called on the
    initial URL and on every redirect hop.

    Note: this resolves the host and then lets the HTTP client resolve it again to
    connect, so a determined attacker controlling DNS could rebind between the two
    lookups (TOCTOU). Pinning the connection to the validated IP is out of scope;
    default-deny plus per-hop validation blocks the practical SSRF vectors.
    """
    parsed = urllib.parse.urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise BlockedURLError(
            f"unsupported URL scheme '{parsed.scheme}://' (only http and https are allowed)"
        )

    host = parsed.hostname
    if not host:
        raise BlockedURLError("URL has no host")

    lowered = host.lower()
    if lowered == "localhost" or lowered.endswith(".localhost"):
        raise BlockedURLError(f"refusing to fetch loopback host '{host}'")

    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError as e:
        # urllib raises ValueError for an out-of-range port; treat as blocked
        # rather than letting it surface as a generic unexpected error.
        raise BlockedURLError(f"invalid port in URL '{url}': {e}") from e
    try:
        infos = await asyncio.to_thread(
            socket.getaddrinfo, host, port, 0, socket.SOCK_STREAM
        )
    except socket.gaierror as e:
        raise BlockedURLError(f"could not resolve host '{host}': {e}") from e

    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        # Unwrap IPv4-mapped IPv6 (e.g. ::ffff:127.0.0.1) before classifying.
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        # `not is_global` is the primary catch-all (it also covers ranges the
        # explicit flags miss, e.g. RFC 6598 CGNAT 100.64.0.0/10 used by Tailscale
        # and some k8s/cloud fabrics). The explicit flags stay because a few ranges
        # report is_global=True yet are non-routable (e.g. NAT64 64:ff9b::/96,
        # caught by is_reserved).
        if (
            not ip.is_global
            or ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            raise BlockedURLError(
                f"refusing to fetch '{host}' — it resolves to non-public address {ip}"
            )
