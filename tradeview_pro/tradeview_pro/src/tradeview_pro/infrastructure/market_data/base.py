"""
Market data contracts: request, response, bar, provider interface.

This module defines the pure data contracts for the market data subsystem.
No I/O. No business logic. No external dependencies beyond stdlib.

Architecture:
- MarketDataRequest: Immutable query parameters (symbol, interval, range)
- Bar: Immutable OHLCV + corporate action data point
- MarketDataResponse: Immutable provider response with metadata
- MarketDataProvider: ABC that all data providers must implement
- ProviderError: Single exception type for all provider failures

These contracts are imported by 8+ modules across the system.
Any change here cascades everywhere. Treat as a public API.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any


@dataclass(frozen=True)
class MarketDataRequest:
    """
    Immutable market data query.

    Attributes:
        symbol: Normalized market symbol (e.g., "AAPL", "BTC-USD")
        interval: Bar interval (e.g., "1m", "5m", "1h", "1d", "1wk", "1mo")
        start: Range start (timezone-aware)
        end: Range end (timezone-aware)
        adjusted: Whether to apply corporate action adjustments (splits, dividends)
    """
    symbol: str
    interval: str
    start: datetime
    end: datetime
    adjusted: bool = True


@dataclass(frozen=True)
class Bar:
    """
    Immutable OHLCV bar with corporate action data.

    All prices are floats (not Decimal) because:
    - Market data providers return floats
    - Decimal conversion at this layer would add overhead with no precision benefit
    - The trading engine (domain/trading.py) converts to Decimal at the boundary

    The `as_json()` method serializes timestamp to ISO 8601 for API responses
    and cache storage.
    """
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    dividends: float = 0.0
    stock_splits: float = 0.0

    def as_json(self) -> dict[str, Any]:
        """Serialize to JSON-safe dict. Timestamp → ISO 8601 UTC string."""
        item = asdict(self)
        item["timestamp"] = self.timestamp.astimezone(UTC).isoformat()
        return item


@dataclass(frozen=True)
class MarketDataResponse:
    """
    Immutable provider response with metadata.

    Attributes:
        symbol: The queried symbol
        interval: The queried interval
        provider: Which provider served this data (for attribution/licensing)
        bars: Tuple of Bar objects (immutable sequence)
        fetched_at: When the data was fetched (for cache freshness)
        is_delayed: Whether the data is delayed (vs real-time)
        license_notice: Licensing terms for this data source
    """
    symbol: str
    interval: str
    provider: str
    bars: tuple[Bar, ...]
    fetched_at: datetime
    is_delayed: bool
    license_notice: str


class MarketDataProvider(ABC):
    """
    Abstract base class for market data providers.

    All providers must implement:
    - name: str (unique identifier, e.g., "yfinance", "polygon", "twelvedata")
    - production_realtime: bool (whether this provider is licensed for production)
    - fetch(request) -> MarketDataResponse (async data fetch)

    To add a new provider:
    1. Subclass MarketDataProvider
    2. Implement fetch()
    3. Register in apps/api/dependencies.py get_market_service()
    """
    name: str
    production_realtime: bool = False

    @abstractmethod
    async def fetch(self, request: MarketDataRequest) -> MarketDataResponse:
        """Fetch OHLCV bars for the given request. Raises ProviderError on failure."""
        raise NotImplementedError


class ProviderError(RuntimeError):
    """
    Raised when a market data provider fails to serve a request.

    This is the single exception type for all provider failures:
    - Network errors (timeout, connection refused)
    - HTTP errors (4xx, 5xx)
    - Data validation errors (no bars, invalid OHLC)
    - API quota exhaustion (429)

    The MarketDataService catches this and tries the next provider.
    Only if ALL providers fail does ProviderError propagate to the caller.
    """
    pass