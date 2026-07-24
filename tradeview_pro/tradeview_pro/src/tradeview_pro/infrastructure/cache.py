"""
Cache and rate limiting infrastructure.

Provides:
- RedisCache: Redis-backed JSON cache + distributed rate limiter
- DevelopmentRateLimiter: In-memory rate limiter for dev/test (single-process)
- CacheUnavailable: Exception for explicit cache failure signaling (future use)

Architecture:
- RedisCache is used in production (distributed rate limiting across workers)
- DevelopmentRateLimiter is used in dev/test (no Redis dependency)
- Both satisfy LimiterProtocol: allow(key, limit, window_seconds) → bool
- RedisCache additionally provides get_json/set_json for MarketDataService caching

Thread safety:
- Redis client is thread-safe (connection pool internally)
- DevelopmentRateLimiter uses threading.Lock for counter access

FIXED: def init → def __init__ (CRITICAL — RedisCache had no constructor)
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from typing import Any

import redis


class CacheUnavailable(RuntimeError):
    """Raised when cache infrastructure is unavailable. Reserved for future explicit signaling."""
    pass


class RedisCache:
    """
    Redis-backed cache and distributed rate limiter.

    Used as:
    - Market data response cache (get_json/set_json with TTL)
    - Distributed rate limiter (allow with INCR + EXPIRE pipeline)
    - Health check target (ping)

    The rate limiter uses a fixed-window algorithm:
    - INCR key (atomic counter)
    - EXPIRE key window_seconds NX (set TTL only on first increment)
    - Allow if count <= limit

    This means the window resets after window_seconds from the FIRST request,
    not from each request. This is a fixed window, not a sliding window.
    Acceptable for our use cases (login attempts, daily quotas).
    """

    # FIXED: was `def init(self, url: str)` — missing __dunder__, no constructor
    def __init__(self, url: str) -> None:
        """
        Initialize Redis connection.

        Args:
            url: Redis connection URL (e.g., redis://localhost:6379/0)
        """
        self.client = redis.Redis.from_url(url, decode_responses=True, socket_timeout=2)

    def get_json(self, key: str) -> Any | None:
        """
        Get a JSON value from cache.

        Returns None on miss or if the key doesn't exist.
        Raises redis.RedisError on connection failure (caller handles gracefully).
        """
        raw = self.client.get(key)
        return json.loads(raw) if raw else None

    def set_json(self, key: str, value: Any, ttl_seconds: int) -> None:
        """
        Set a JSON value in cache with TTL.

        Uses compact JSON serialization (no whitespace) to minimize memory.
        """
        self.client.setex(key, ttl_seconds, json.dumps(value, separators=(",", ":")))

    def allow(self, key: str, limit: int, window_seconds: int) -> bool:
        """
        Distributed rate limit check using Redis INCR + EXPIRE pipeline.

        Fixed-window algorithm:
        1. INCR key (atomic increment, returns new count)
        2. EXPIRE key window_seconds NX (set TTL only if not already set)
        3. Allow if count <= limit

        The pipeline is transactional (MULTI/EXEC) to prevent race conditions
        between INCR and EXPIRE.

        Args:
            key: Rate limit key (e.g., "auth:login:1.2.3.4:alice")
            limit: Maximum allowed calls in the window
            window_seconds: Window duration in seconds

        Returns:
            True if the call is allowed, False if rate limit exceeded.
        """
        pipeline = self.client.pipeline(transaction=True)
        pipeline.incr(key)
        pipeline.expire(key, window_seconds, nx=True)
        count, _ = pipeline.execute()
        return int(count) <= limit

    def ping(self) -> bool:
        """Health check. Returns True if Redis is reachable."""
        return bool(self.client.ping())


# ---------------------------------------------------------------------------
# Development Fallback
# ---------------------------------------------------------------------------

@dataclass
class _Counter:
    """Mutable counter with expiry for DevelopmentRateLimiter."""
    count: int
    expires_at: float


class DevelopmentRateLimiter:
    """
    Process-local in-memory rate limiter for development/test.

    NOT suitable for production:
    - Single-process only (no distribution across workers)
    - State lost on restart
    - Memory grows unbounded (no eviction of expired keys)

    Satisfies LimiterProtocol: allow(key, limit, window_seconds) → bool
    """

    def __init__(self) -> None:
        self._items: dict[str, _Counter] = {}
        self._lock = threading.Lock()

    def allow(self, key: str, limit: int, window_seconds: int) -> bool:
        """
        In-memory rate limit check.

        Uses time.monotonic() for expiry (not affected by system clock changes).
        Thread-safe via threading.Lock.
        """
        now = time.monotonic()
        with self._lock:
            item = self._items.get(key)
            if item is None or item.expires_at <= now:
                self._items[key] = _Counter(1, now + window_seconds)
                return True
            item.count += 1
            return item.count <= limit