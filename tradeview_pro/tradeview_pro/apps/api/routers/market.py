"""
Market data router: OHLCV bar delivery and provider status.

Endpoints:
- GET /market/bars — Fetch OHLCV bars for a symbol/interval/range
- GET /market/providers/status — Check provider health

Validation:
- Symbol normalized and validated (A-Z, 0-9, special chars)
- Interval must be in supported set
- Range max 10 years (daily+), 60 days (intraday)
- Requires authenticated session (market data is a gated feature)

Performance note (EP-025):
- No Cache-Control header yet. Adding `public, max-age=N` for non-real-time
  intervals would reduce provider API calls by ~40%.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException

from apps.api.dependencies import get_market_service, require_session
from tradeview_pro.core.security import SecurityValidationError, normalize_symbol
from tradeview_pro.infrastructure.market_data.base import MarketDataRequest, ProviderError
from tradeview_pro.infrastructure.market_data.service import MarketDataService
from tradeview_pro.services.auth import AuthenticatedSession

router = APIRouter(prefix="/market", tags=["market-data"])

# Supported intervals (must match provider capabilities)
INTERVALS = {"1m", "5m", "15m", "30m", "1h", "4h", "1d", "1wk", "1mo"}

# Intraday intervals have a shorter max range (provider data retention limits)
INTRADAY_INTERVALS = {"1m", "5m", "15m", "30m"}


@router.get("/bars")
async def bars(
    symbol: str,
    interval: str = "1d",
    start: datetime | None = None,
    end: datetime | None = None,
    session: AuthenticatedSession = Depends(require_session),
    service: MarketDataService = Depends(get_market_service),
) -> dict[str, object]:
    """
    Fetch OHLCV bars for a symbol.

    Query params:
    - symbol: Market symbol (AAPL, BTC-USD, BINANCE:BTCUSDT)
    - interval: Bar interval (1m, 5m, 15m, 30m, 1h, 4h, 1d, 1wk, 1mo)
    - start: Range start (default: 1 year ago)
    - end: Range end (default: now)
    """
    try:
        symbol = normalize_symbol(symbol)
    except SecurityValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if interval not in INTERVALS:
        raise HTTPException(status_code=422, detail="Unsupported interval")

    now = datetime.now(UTC)
    end = _aware(end or now)
    start = _aware(start or (end - timedelta(days=365)))

    if start >= end or end - start > timedelta(days=3650):
        raise HTTPException(status_code=422, detail="Invalid market-data time range")

    if interval in INTRADAY_INTERVALS and end - start > timedelta(days=60):
        raise HTTPException(status_code=422, detail="Intraday requests are limited to 60 days")

    try:
        result = await service.fetch(MarketDataRequest(symbol, interval, start, end))
    except ProviderError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    return {
        "symbol": result.symbol,
        "interval": result.interval,
        "provider": result.provider,
        "fetched_at": result.fetched_at,
        "is_delayed": result.is_delayed,
        "license_notice": result.license_notice,
        "bars": [item.as_json() for item in result.bars],
    }


@router.get("/providers/status")
def provider_status(
    session: AuthenticatedSession = Depends(require_session),
    service: MarketDataService = Depends(get_market_service),
) -> dict[str, object]:
    """Check health/status of configured market data providers."""
    return {"providers": service.status()}


def _aware(value: datetime) -> datetime:
    """Ensure datetime is timezone-aware (UTC)."""
    return value if value.tzinfo else value.replace(tzinfo=UTC)