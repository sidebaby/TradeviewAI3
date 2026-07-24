"""
Market data service: provider orchestration with failover, caching, and health tracking.

This is the single entry point for all market data access in the system.
Routers, workers, and services call MarketDataService.fetch() — never providers directly.

Architecture:
- Provider chain: tries each provider in order until one succeeds
- Cache layer: optional Redis-backed response cache (graceful degradation if unavailable)
- Health tracking: per-provider success/failure counters for observability
- Serialization: Bar ↔ JSON for cache storage

FIXED: logging.getLogger(name) → logging.getLogger(__name__) (CRITICAL — NameError)
FIXED: def init → def __init__ (CRITICAL — missing constructor)
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from tradeview_pro.infrastructure.market_data.base import (
    Bar,
    MarketDataProvider,
    MarketDataRequest,
    MarketDataResponse,
    ProviderError,
)

# FIXED: was `logging.getLogger(name)` — `name` is undefined, causes NameError at import
log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Health Tracking
# ---------------------------------------------------------------------------

@dataclass
class ProviderHealth:
    """
    Mutable health counters for a single provider.

    Updated on every fetch attempt. Exposed via /market/providers/status endpoint.
    """
    successes: int = 0
    failures: int = 0
    last_error: str | None = None
    last_success_at: datetime | None = None


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

class MarketDataService:
    """
    Market data orchestration service.

    Instantiated once as a singleton via get_market_service() in dependencies.py.
    Thread-safe: health counters are updated atomically (GIL-protected for simple ints).
    Cache access is wrapped in try/except for graceful degradation.

    Provider failover:
    - Providers are tried in the order they were registered
    - On failure, the next provider is tried
    - If ALL providers fail, ProviderError is raised with all error details
    - Health counters are updated regardless of success/failure

    Cache behavior:
    - Cache key = SHA-256(symbol|interval|start|end|adjusted)
    - TTL = cache_seconds (default 30s, configurable)
    - Cache miss → provider fetch → cache set
    - Cache hit → return cached response (no provider call)
    - Cache error → log warning, proceed without cache (graceful degradation)
    """

    # FIXED: was `def init(self, ...)` — missing __dunder__, no constructor
    def __init__(
        self,
        providers: list[MarketDataProvider],
        cache: object | None,
        cache_seconds: int = 30,
    ) -> None:
        """
        Initialize with provider chain and optional cache.

        Args:
            providers: Ordered list of providers (first = highest priority).
            cache: Cache implementation with get_json/set_json methods, or None.
            cache_seconds: Cache TTL in seconds.

        Raises:
            ValueError: If no providers are configured.
        """
        if not providers:
            raise ValueError("At least one real market-data provider is required")

        self.providers = providers
        self.cache = cache
        self.cache_seconds = cache_seconds
        self.health: dict[str, ProviderHealth] = {
            provider.name: ProviderHealth() for provider in providers
        }

    async def fetch(self, request: MarketDataRequest) -> MarketDataResponse:
        """
        Fetch market data with caching and provider failover.

        Flow:
        1. Check cache → return if hit
        2. Try each provider in order
        3. On success: update health, cache response, return
        4. On failure: update health, try next provider
        5. If all fail: raise ProviderError with all error details

        Args:
            request: Market data query (symbol, interval, range).

        Returns:
            MarketDataResponse with validated bars.

        Raises:
            ProviderError: If all providers fail.
        """
        key = self._cache_key(request)

        # Cache lookup
        cached = self._cache_get(key)
        if cached:
            return self._deserialize(cached)

        # Provider failover
        errors: list[str] = []

        for provider in self.providers:
            try:
                result = await provider.fetch(request)

                # Update health
                health = self.health[provider.name]
                health.successes += 1
                health.last_success_at = datetime.now(UTC)
                health.last_error = None

                # Cache the successful response
                self._cache_set(key, self._serialize(result))

                return result

            except Exception as exc:
                # Update health
                health = self.health[provider.name]
                health.failures += 1
                health.last_error = type(exc).__name__
                errors.append(f"{provider.name}: {type(exc).__name__}")

                log.warning(
                    "market_provider_failed",
                    extra={"provider": provider.name, "error": type(exc).__name__},
                )

        raise ProviderError("All market-data providers failed (" + ", ".join(errors) + ")")

    def status(self) -> dict[str, dict[str, object]]:
        """
        Return health status for all providers.

        Exposed via GET /market/providers/status endpoint.
        Used for monitoring and debugging provider issues.
        """
        return {
            name: {
                "successes": item.successes,
                "failures": item.failures,
                "last_error": item.last_error,
                "last_success_at": (
                    item.last_success_at.isoformat() if item.last_success_at else None
                ),
            }
            for name, item in self.health.items()
        }

    # --- Cache Helpers ---

    def _cache_key(self, request: MarketDataRequest) -> str:
        """Generate a deterministic cache key from request parameters."""
        raw = "|".join(
            [
                request.symbol,
                request.interval,
                request.start.isoformat(),
                request.end.isoformat(),
                str(request.adjusted),
            ]
        )
        return "market:" + hashlib.sha256(raw.encode()).hexdigest()

    def _cache_get(self, key: str) -> dict[str, object] | None:
        """Read from cache. Returns None on miss or error (graceful degradation)."""
        if not self.cache:
            return None
        try:
            return self.cache.get_json(key)  # type: ignore[union-attr]
        except Exception:
            log.warning("market_cache_read_failed")
            return None

    def _cache_set(self, key: str, payload: dict[str, object]) -> None:
        """Write to cache. Silently ignores errors (graceful degradation)."""
        if not self.cache:
            return
        try:
            self.cache.set_json(key, payload, self.cache_seconds)  # type: ignore[union-attr]
        except Exception:
            log.warning("market_cache_write_failed")

    # --- Serialization ---

    @staticmethod
    def _serialize(result: MarketDataResponse) -> dict[str, object]:
        """Serialize MarketDataResponse to JSON-safe dict for cache storage."""
        return {
            "symbol": result.symbol,
            "interval": result.interval,
            "provider": result.provider,
            "fetched_at": result.fetched_at.isoformat(),
            "is_delayed": result.is_delayed,
            "license_notice": result.license_notice,
            "bars": [bar.as_json() for bar in result.bars],
        }

    @staticmethod
    def _deserialize(payload: dict[str, object]) -> MarketDataResponse:
        """Reconstruct MarketDataResponse from cached JSON dict."""
        bars = tuple(
            Bar(
                timestamp=datetime.fromisoformat(str(item["timestamp"])),
                open=float(item["open"]),  # type: ignore[arg-type]
                high=float(item["high"]),  # type: ignore[arg-type]
                low=float(item["low"]),  # type: ignore[arg-type]
                close=float(item["close"]),  # type: ignore[arg-type]
                volume=float(item["volume"]),  # type: ignore[arg-type]
                dividends=float(item.get("dividends", 0)),  # type: ignore[arg-type]
                stock_splits=float(item.get("stock_splits", 0)),  # type: ignore[arg-type]
            )
            for item in payload["bars"]  # type: ignore[union-attr]
        )

        return MarketDataResponse(
            symbol=str(payload["symbol"]),
            interval=str(payload["interval"]),
            provider=str(payload["provider"]),
            bars=bars,
            fetched_at=datetime.fromisoformat(str(payload["fetched_at"])),
            is_delayed=bool(payload["is_delayed"]),
            license_notice=str(payload["license_notice"]),
        )