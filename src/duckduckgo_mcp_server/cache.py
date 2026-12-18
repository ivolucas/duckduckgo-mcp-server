"""In-memory TTL/LRU cache for fetched pages and its key helpers."""
import time
import urllib.parse



class TTLCache:
    """In-memory TTL cache with LRU eviction.

    Used by ``fetch_content`` so paginated reads of the same URL
    (``start_index`` / ``max_length``) reuse one download and parse. A TTL of 0
    or ``max_entries`` of 0 disables the cache. No external dependencies.
    """

    def __init__(self, ttl_seconds: float = 300.0, max_entries: int = 64):
        self.ttl_seconds = max(0.0, float(ttl_seconds))
        self.max_entries = max(0, int(max_entries))
        # key -> (expires_at_monotonic, value). Insertion order is LRU order.
        self._store: dict = {}

    @property
    def enabled(self) -> bool:
        return self.ttl_seconds > 0 and self.max_entries > 0

    def __len__(self) -> int:
        return len(self._store)

    def get(self, key):
        if not self.enabled:
            return None
        entry = self._store.get(key)
        if entry is None:
            return None
        expires_at, value = entry
        if time.monotonic() >= expires_at:
            self._store.pop(key, None)
            return None
        # Mark as most recently used
        self._store.pop(key)
        self._store[key] = entry
        return value

    def set(self, key, value) -> None:
        if not self.enabled:
            return
        now = time.monotonic()
        expired = [k for k, (exp, _) in self._store.items() if now >= exp]
        for k in expired:
            self._store.pop(k, None)
        if key in self._store:
            self._store.pop(key)
        elif len(self._store) >= self.max_entries:
            self._store.pop(next(iter(self._store)))
        self._store[key] = (now + self.ttl_seconds, value)


def _normalize_cache_url(url: str) -> str:
    """Canonicalize a URL for use as a cache key (drop fragment, lowercase host)."""
    parsed = urllib.parse.urlsplit(url)
    scheme = (parsed.scheme or "http").lower()
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port and not (
        (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    ):
        netloc = f"{host}:{port}"
    else:
        netloc = host
    path = parsed.path or "/"
    return urllib.parse.urlunsplit((scheme, netloc, path, parsed.query, ""))


def _content_cache_key(url: str, backend: str, parse_mode: str = "text") -> tuple:
    """Cache key for a fetched page: URL, backend, and extractor mode."""
    return (_normalize_cache_url(url), backend, parse_mode)
