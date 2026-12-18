"""Rate limiters and Retry-After handling for outbound requests."""
import asyncio
import time
import urllib.parse
from datetime import datetime, timedelta
from typing import Optional



SUPPORTED_RATE_STRATEGIES = ("sliding", "token_bucket")


class RateLimiter:
    """Sliding-window limiter (historical default): at most N requests per 60s."""

    def __init__(self, requests_per_minute: int = 30):
        self.requests_per_minute = max(1, int(requests_per_minute))
        self.requests = []
        self._lock = asyncio.Lock()

    async def acquire(self):
        # Wait, then record. Recording before sleep let the window grow past
        # rpm and stamped requests at the pre-wait time (review finding).
        while True:
            wait_time = 0.0
            async with self._lock:
                now = datetime.now()
                self.requests = [
                    req for req in self.requests if now - req < timedelta(minutes=1)
                ]
                if len(self.requests) < self.requests_per_minute:
                    self.requests.append(now)
                    return
                wait_time = 60 - (now - self.requests[0]).total_seconds()
            if wait_time > 0:
                await asyncio.sleep(wait_time)
            else:
                # Oldest entry is at or past the window but still listed
                # (same-timestamp pile-up / clock resolution). Drop it so we
                # cannot spin on sleep(0).
                async with self._lock:
                    if self.requests:
                        self.requests.pop(0)

    def idle(self) -> bool:
        """True when no request falls inside the current 60s window."""
        now = datetime.now()
        return not any(now - req < timedelta(minutes=1) for req in self.requests)


class TokenBucketLimiter:
    """Token-bucket limiter: allows a short burst, then smooths to ``rpm``.

    Compared with the sliding window, this spreads waits instead of blocking
    until the oldest request ages out of a full 60s window.
    """

    def __init__(self, requests_per_minute: int = 30, burst: Optional[int] = None):
        self.requests_per_minute = max(1, int(requests_per_minute))
        self.rate = self.requests_per_minute / 60.0
        self.burst = float(burst if burst is not None else self.requests_per_minute)
        self.tokens = self.burst
        self.updated = time.monotonic()
        self._lock = asyncio.Lock()

    def _refill(self) -> None:
        now = time.monotonic()
        elapsed = now - self.updated
        self.updated = now
        self.tokens = min(self.burst, self.tokens + elapsed * self.rate)

    def idle(self) -> bool:
        """True when the bucket has refilled to its burst capacity."""
        self._refill()
        return self.tokens >= self.burst

    async def acquire(self):
        wait_time = 0.0
        async with self._lock:
            self._refill()
            if self.tokens < 1:
                wait_time = (1 - self.tokens) / self.rate if self.rate > 0 else 1.0
            self.tokens -= 1
        if wait_time > 0:
            await asyncio.sleep(wait_time)


def make_rate_limiter(strategy: str, requests_per_minute: int):
    """Build a limiter with a common ``acquire()`` interface."""
    if strategy == "token_bucket":
        return TokenBucketLimiter(requests_per_minute)
    if strategy == "sliding":
        return RateLimiter(requests_per_minute)
    raise ValueError(
        f"Unknown rate-limit strategy '{strategy}'. Supported: {SUPPORTED_RATE_STRATEGIES}"
    )


class HostRateLimiter:
    """Per-host limiter so fetch_content cannot spend the whole quota on one site."""

    def __init__(self, strategy: str, requests_per_minute: int):
        self.strategy = strategy
        self.requests_per_minute = requests_per_minute
        self._limiters: dict = {}
        self._lock = asyncio.Lock()

    async def acquire(self, url: str) -> None:
        host = (urllib.parse.urlsplit(url).hostname or "").lower() or "unknown"
        async with self._lock:
            # Drop limiters for hosts that have gone quiet so the map does not
            # grow by one entry per distinct host for the life of the server.
            for stale in [h for h, lim in self._limiters.items() if h != host and lim.idle()]:
                del self._limiters[stale]
            limiter = self._limiters.get(host)
            if limiter is None:
                limiter = make_rate_limiter(self.strategy, self.requests_per_minute)
                self._limiters[host] = limiter
        await limiter.acquire()


def _retry_after_seconds(headers) -> Optional[float]:
    """Parse a Retry-After header as seconds. Date-formatted values are ignored."""
    if headers is None:
        return None
    raw = headers.get("retry-after")
    if raw is None:
        return None
    try:
        return max(0.0, float(str(raw).strip()))
    except ValueError:
        return None


async def _sleep_retry_after(headers, default: float = 2.0) -> float:
    """Sleep for Retry-After (capped at 30s) so 429s do not stall the tool."""
    wait = _retry_after_seconds(headers)
    if wait is None:
        wait = default
    wait = min(wait, 30.0)
    if wait > 0:
        await asyncio.sleep(wait)
    return wait
