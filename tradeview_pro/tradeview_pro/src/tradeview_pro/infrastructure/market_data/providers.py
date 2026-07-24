"""
Market data provider implementations: Yahoo Finance, Polygon, TwelveData.

Architecture:
- YFinanceProvider: Free, development-only. Wraps sync yfinance in asyncio.to_thread.
- PolygonProvider: Licensed, production. Async HTTP via httpx. US equities + crypto.
- TwelveDataProvider: Licensed, production. Async HTTP via httpx. Multi-asset global.

All providers:
- Return MarketDataResponse with validated bars (_validate_bars)
- Raise ProviderError on any failure (network, HTTP, data validation)
- Are stateless (no internal cache — caching is handled by MarketDataService)

Security:
- API keys passed via constructor, never logged
- httpx clients created per-request (no persistent connections to leak)
- Timeouts enforced (15s HTTP, 20s yfinance wrapper)
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import httpx
import pandas as pd
import yfinance as yf

from tradeview_pro.infrastructure.market_data.base import (
    Bar,
    MarketDataProvider,
    MarketDataRequest,
    MarketDataResponse,
    ProviderError,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _utc(value: Any) -> datetime:
    """Convert a pandas Timestamp (or compatible) to timezone-aware UTC datetime."""
    timestamp = pd.Timestamp(value)
    if timestamp.tzinfo is None:
        timestamp = timestamp.tz_localize("UTC")
    return timestamp.to_pydatetime().astimezone(UTC)


def _validate_bars(items: list[Bar]) -> tuple[Bar, ...]:
    """
    Validate and deduplicate OHLCV bars.

    Removes:
    - Duplicate timestamps (keeps first occurrence)
    - Bars with non-positive prices
    - Bars violating OHLC invariants (high < max(open,close,low), low > min(open,close,high))

    Raises:
        ProviderError: If no valid bars remain after filtering.
    """
    result: list[Bar] = []
    seen: set[datetime] = set()

    for bar in sorted(items, key=lambda item: item.timestamp):
        if bar.timestamp in seen:
            continue
        if min(bar.open, bar.high, bar.low, bar.close) <= 0:
            continue
        if bar.high < max(bar.open, bar.close, bar.low) or bar.low > min(
            bar.open, bar.close, bar.high
        ):
            continue
        seen.add(bar.timestamp)
        result.append(bar)

    if not result:
        raise ProviderError("Provider returned no valid OHLC bars")

    return tuple(result)


# ---------------------------------------------------------------------------
# Yahoo Finance (Development Only)
# ---------------------------------------------------------------------------

class YFinanceProvider(MarketDataProvider):
    """
    Yahoo Finance provider via yfinance SDK.

    Development/research use only. NOT licensed for production redistribution.
    Data is delayed. Subject to Yahoo's terms of service.

    Implementation notes:
    - yfinance is synchronous → wrapped in asyncio.to_thread
    - threads=False prevents yfinance's internal threading (not thread-safe)
    - 20s timeout on the entire download (15s internal + 5s margin)
    - MultiIndex columns flattened (yfinance returns MultiIndex for single symbols)
    """
    name = "yfinance"
    production_realtime = False

    async def fetch(self, request: MarketDataRequest) -> MarketDataResponse:
        def download() -> pd.DataFrame:
            return yf.download(
                request.symbol,
                start=request.start,
                end=request.end,
                interval=request.interval,
                auto_adjust=request.adjusted,
                actions=True,
                progress=False,
                threads=False,
                timeout=15,
            )

        frame = await asyncio.wait_for(asyncio.to_thread(download), timeout=20)

        if frame.empty:
            raise ProviderError(f"No Yahoo Finance data for {request.symbol}")

        # yfinance returns MultiIndex columns for single symbols in some versions
        if isinstance(frame.columns, pd.MultiIndex):
            frame.columns = frame.columns.get_level_values(0)

        frame = frame.reset_index()
        date_column = "Datetime" if "Datetime" in frame.columns else "Date"

        bars = [
            Bar(
                timestamp=_utc(row[date_column]),
                open=float(row["Open"]),
                high=float(row["High"]),
                low=float(row["Low"]),
                close=float(row["Close"]),
                volume=float(row.get("Volume", 0) or 0),
                dividends=float(row.get("Dividends", 0) or 0),
                stock_splits=float(row.get("Stock Splits", 0) or 0),
            )
            for _, row in frame.iterrows()
        ]

        return MarketDataResponse(
            request.symbol,
            request.interval,
            self.name,
            _validate_bars(bars),
            datetime.now(UTC),
            True,
            "Yahoo Finance is for prototype/research use; verify redistribution licensing.",
        )


# ---------------------------------------------------------------------------
# Polygon.io (Production — US Equities + Crypto)
# ---------------------------------------------------------------------------

class PolygonProvider(MarketDataProvider):
    """
    Polygon.io provider via REST API.

    Licensed for production use. Requires POLYGON_API_KEY.
    Supports: US equities, options, forex, crypto.
    Data: Real-time (with appropriate subscription) or delayed.

    API docs: https://polygon.io/docs/stocks/get_v2_aggs_ticker__stocksticker__range__multiplier___timespan___from___to
    """
    name = "polygon"
    production_realtime = True

    def __init__(self, api_key: str) -> None:
        if not api_key:
            raise ValueError("Polygon API key is required")
        self.api_key = api_key

    async def fetch(self, request: MarketDataRequest) -> MarketDataResponse:
        multiplier, timespan = _polygon_interval(request.interval)

        url = (
            f"https://api.polygon.io/v2/aggs/ticker/{request.symbol}/range/"
            f"{multiplier}/{timespan}/{request.start.date()}/{request.end.date()}"
        )
        params = {
            "adjusted": str(request.adjusted).lower(),
            "sort": "asc",
            "limit": 50000,
            "apiKey": self.api_key,
        }

        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(url, params=params)

        if response.status_code != 200:
            raise ProviderError(f"Polygon request failed with HTTP {response.status_code}")

        payload = response.json()

        bars = [
            Bar(
                datetime.fromtimestamp(item["t"] / 1000, tz=UTC),
                float(item["o"]),
                float(item["h"]),
                float(item["l"]),
                float(item["c"]),
                float(item.get("v", 0)),
            )
            for item in payload.get("results", [])
        ]

        return MarketDataResponse(
            request.symbol,
            request.interval,
            self.name,
            _validate_bars(bars),
            datetime.now(UTC),
            False,
            "Market data subject to Polygon and exchange subscription entitlements.",
        )


# ---------------------------------------------------------------------------
# Twelve Data (Production — Multi-Asset Global)
# ---------------------------------------------------------------------------

class TwelveDataProvider(MarketDataProvider):
    """
    Twelve Data provider via REST API.

    Licensed for production use. Requires TWELVEDATA_API_KEY.
    Supports: Global equities, forex, crypto, ETFs, indices.
    Data: Real-time (with appropriate subscription) or delayed.

    API docs: https://twelvedata.com/docs#time-series
    """
    name = "twelvedata"
    production_realtime = True

    def __init__(self, api_key: str) -> None:
        if not api_key:
            raise ValueError("Twelve Data API key is required")
        self.api_key = api_key

    async def fetch(self, request: MarketDataRequest) -> MarketDataResponse:
        params = {
            "symbol": request.symbol,
            "interval": request.interval,
            "start_date": request.start.astimezone(UTC).isoformat(),
            "end_date": request.end.astimezone(UTC).isoformat(),
            "order": "ASC",
            "outputsize": 5000,
            "apikey": self.api_key,
        }

        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get("https://api.twelvedata.com/time_series", params=params)

        if response.status_code != 200:
            raise ProviderError(f"Twelve Data request failed with HTTP {response.status_code}")

        payload = response.json()

        if payload.get("status") == "error":
            raise ProviderError(str(payload.get("message", "Twelve Data error")))

        bars = [
            Bar(
                _utc(item["datetime"]),
                float(item["open"]),
                float(item["high"]),
                float(item["low"]),
                float(item["close"]),
                float(item.get("volume") or 0),
            )
            for item in payload.get("values", [])
        ]

        return MarketDataResponse(
            request.symbol,
            request.interval,
            self.name,
            _validate_bars(bars),
            datetime.now(UTC),
            False,
            "Market data subject to Twelve Data and exchange subscription entitlements.",
        )


# ---------------------------------------------------------------------------
# Interval Mapping
# ---------------------------------------------------------------------------

def _polygon_interval(interval: str) -> tuple[int, str]:
    """
    Map platform interval to Polygon API multiplier + timespan.

    Polygon API format: /range/{multiplier}/{timespan}/{from}/{to}
    Example: /range/5/minute/2024-01-01/2024-01-31

    Raises:
        ProviderError: If interval is not supported by Polygon.
    """
    aliases: dict[str, tuple[int, str]] = {
        "1m": (1, "minute"),
        "5m": (5, "minute"),
        "15m": (15, "minute"),
        "30m": (30, "minute"),
        "1h": (1, "hour"),
        "4h": (4, "hour"),
        "1d": (1, "day"),
        "1wk": (1, "week"),
        "1mo": (1, "month"),
    }

    if interval not in aliases:
        raise ProviderError(f"Polygon does not support interval {interval}")

    return aliases[interval]