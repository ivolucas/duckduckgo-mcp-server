"""Environment-driven configuration and CLI/transport helpers."""
import os
import sys

from duckduckgo_mcp_server.search_types import SafeSearchMode
from duckduckgo_mcp_server.links import DEFAULT_REF_URL_THRESHOLD
from duckduckgo_mcp_server.ratelimit import SUPPORTED_RATE_STRATEGIES
from duckduckgo_mcp_server.backends import SUPPORTED_FETCH_BACKENDS
from duckduckgo_mcp_server.parsing import SUPPORTED_PARSE_MODES


# Endpoint paths for the HTTP transports (the SDK defaults, made explicit so the
# startup banner and the mounted apps cannot drift apart).
SSE_PATH = "/sse"
STREAMABLE_HTTP_PATH = "/mcp"

def _env_flag(name: str) -> bool:
    """True when the named env var is set to a truthy string (1/true/yes/on)."""
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    """Parse an integer env var, falling back to default on bad or too-small input."""
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(str(raw).strip())
    except ValueError:
        print(f"Warning: Invalid {name} value '{raw}', using {default}", file=sys.stderr)
        return default
    if value < minimum:
        print(f"Warning: {name} must be >= {minimum}, using {default}", file=sys.stderr)
        return default
    return value


def _split_env_list(name: str) -> list:
    """Parse a comma-separated env var into a list of trimmed, non-empty items."""
    return [item.strip() for item in os.getenv(name, "").split(",") if item.strip()]


def _resolve_ssl_verify(ca_certs: str, verify_enabled: bool = True):
    """Return the value to pass as ``verify=`` to the outbound HTTP clients.

    False disables certificate verification entirely (insecure escape hatch); a CA
    bundle path makes the clients trust that bundle — needed behind TLS-intercepting
    proxies with a self-signed CA, which httpx otherwise rejects since it no longer
    reads SSL_CERT_FILE (issue #54); True keeps each client's default trust store.
    """
    if not verify_enabled:
        return False
    if ca_certs:
        return ca_certs
    return True


def _build_transport_security(allowed_hosts, allowed_origins, disable):
    """Build TransportSecuritySettings for HTTP transports, or None to keep defaults.

    Returns None when nothing is configured (so the SDK's secure localhost default is
    preserved). When an allow-list is given, DNS rebinding protection stays on but the
    supplied Host/Origin values are permitted — the fix for 421 Misdirected Request
    behind a reverse proxy / in Docker (issue #45). `disable` turns the protection off
    entirely (less safe; prefer an allow-list).
    """
    if not (allowed_hosts or allowed_origins or disable):
        return None
    from mcp.server.transport_security import TransportSecuritySettings

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=not disable,
        allowed_hosts=list(allowed_hosts or []),
        allowed_origins=list(allowed_origins or []),
    )


# Read configuration from environment variables
SAFE_SEARCH_MODE = os.getenv("DDG_SAFE_SEARCH", "MODERATE").upper()
REGION_CODE = os.getenv("DDG_REGION", "")
ALLOW_PRIVATE_URLS = _env_flag("DDG_ALLOW_PRIVATE_URLS")
SEARCH_BACKEND = os.getenv("DDG_SEARCH_BACKEND", "auto").lower()
ALLOWED_HOSTS = _split_env_list("DDG_ALLOWED_HOSTS")
ALLOWED_ORIGINS = _split_env_list("DDG_ALLOWED_ORIGINS")
DISABLE_DNS_REBINDING = _env_flag("DDG_DISABLE_DNS_REBINDING_PROTECTION")
CA_CERTS = os.getenv("DDG_CA_CERTS", "").strip()
SSL_VERIFY_ENABLED = os.getenv("DDG_SSL_VERIFY", "1").strip().lower() not in ("0", "false", "no", "off")
SSL_VERIFY = _resolve_ssl_verify(CA_CERTS, SSL_VERIFY_ENABLED)
SEARCH_RPM = _env_int("DDG_SEARCH_RPM", 30, minimum=1)
FETCH_RPM = _env_int("DDG_FETCH_RPM", 20, minimum=1)
FETCH_HOST_RPM = _env_int("DDG_FETCH_HOST_RPM", 0, minimum=0)
RATE_LIMIT_STRATEGY = os.getenv("DDG_RATE_LIMIT_STRATEGY", "sliding").strip().lower() or "sliding"
CACHE_TTL = _env_int("DDG_CACHE_TTL", 300, minimum=0)
CACHE_MAX_ENTRIES = _env_int("DDG_CACHE_MAX_ENTRIES", 64, minimum=0)
PARSE_MODE = os.getenv("DDG_PARSE_MODE", "text").strip().lower() or "text"
REF_URL_THRESHOLD = _env_int("DDG_REF_URL_THRESHOLD", DEFAULT_REF_URL_THRESHOLD, minimum=0)

if CA_CERTS and not os.path.isfile(CA_CERTS):
    print(f"Warning: DDG_CA_CERTS path '{CA_CERTS}' does not exist; TLS requests will fail", file=sys.stderr)

# Validate and set SafeSearch mode
try:
    safe_search = SafeSearchMode[SAFE_SEARCH_MODE]
except KeyError:
    print(f"Warning: Invalid DDG_SAFE_SEARCH value '{SAFE_SEARCH_MODE}', using MODERATE", file=sys.stderr)
    safe_search = SafeSearchMode.MODERATE

# Validate search backend
if SEARCH_BACKEND not in SUPPORTED_FETCH_BACKENDS:
    print(f"Warning: Invalid DDG_SEARCH_BACKEND value '{SEARCH_BACKEND}', using auto", file=sys.stderr)
    SEARCH_BACKEND = "auto"

if RATE_LIMIT_STRATEGY not in SUPPORTED_RATE_STRATEGIES:
    print(
        f"Warning: Invalid DDG_RATE_LIMIT_STRATEGY value '{RATE_LIMIT_STRATEGY}', using sliding",
        file=sys.stderr,
    )
    RATE_LIMIT_STRATEGY = "sliding"

if PARSE_MODE not in SUPPORTED_PARSE_MODES:
    print(f"Warning: Invalid DDG_PARSE_MODE value '{PARSE_MODE}', using text", file=sys.stderr)
    PARSE_MODE = "text"
