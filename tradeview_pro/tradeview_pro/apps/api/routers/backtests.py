"""
Backtest router: strategy backtesting with walk-forward validation.

Single endpoint: POST /api/v1/backtests

Rate limited by plan:
- Free: 5/day
- Pro: 100/day + walk-forward optimization
- Elite: 1000/day + walk-forward + all features

Architecture:
- Market data fetched async (non-blocking)
- Backtest execution runs in thread pool (CPU-bound → asyncio.to_thread)
- Results persisted to BacktestRun table for history
- Equity curve included in response (EP-022: add ?include_curve=false option)
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Literal

import pandas as pd
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from apps.api.dependencies import get_market_service, require_csrf
from tradeview_pro.core.security import normalize_symbol
from tradeview_pro.domain.backtesting import (
    AssetClass,
    BacktestConfig,
    MACDCrossover,
    RSIMeanReversion,
    SMACrossover,
    TradeResult,
    run_backtest,
    walk_forward,
)
from tradeview_pro.infrastructure.database.models import BacktestRun
from tradeview_pro.infrastructure.database.session import get_db
from tradeview_pro.infrastructure.market_data.base import MarketDataRequest, ProviderError
from tradeview_pro.infrastructure.market_data.service import MarketDataService
from tradeview_pro.services.auth import AuthenticatedSession
from tradeview_pro.services.entitlements import EntitlementService

router = APIRouter(prefix="/backtests", tags=["backtesting"])


# ---------------------------------------------------------------------------
# Request Models
# ---------------------------------------------------------------------------

class BacktestRequest(BaseModel):
    symbol: str = Field(min_length=1, max_length=20)
    interval: str = "1d"
    asset_class: AssetClass = AssetClass.EQUITY
    start: datetime = Field(default_factory=lambda: datetime.now(UTC) - timedelta(days=730))
    end: datetime = Field(default_factory=lambda: datetime.now(UTC))
    strategy: Literal["sma_crossover", "rsi_mean_reversion", "macd_crossover"] = "sma_crossover"

    # Strategy parameters
    fast: int = Field(default=20, ge=2, le=500)
    slow: int = Field(default=50, ge=3, le=1000)
    rsi_period: int = Field(default=14, ge=2, le=100)

    # Execution parameters
    initial_capital: Decimal = Field(default=Decimal("100000"), gt=0, le=Decimal("1000000000"))
    allocation: Decimal = Field(default=Decimal("0.95"), gt=0, le=1)
    commission_rate: Decimal = Field(default=Decimal("0.0008"), ge=0, le=Decimal("0.05"))
    slippage_bps: Decimal = Field(default=Decimal("4"), ge=0, le=500)
    max_leverage: Decimal = Field(default=Decimal("1"), ge=1, le=10)
    stop_loss_pct: Decimal | None = Field(default=None, gt=0, lt=1)
    take_profit_pct: Decimal | None = Field(default=None, gt=0, le=10)

    # Walk-forward (Pro/Elite only)
    walk_forward_train_bars: int | None = Field(default=None, ge=20, le=10000)
    walk_forward_test_bars: int | None = Field(default=None, ge=5, le=5000)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@router.post("")
async def create_backtest(
    payload: BacktestRequest,
    session: AuthenticatedSession = Depends(require_csrf),
    market: MarketDataService = Depends(get_market_service),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """
    Run a strategy backtest.

    Rate limited by plan:
    - Free: 5/day
    - Pro: 100/day, walk-forward enabled
    - Elite: 1000/day, walk-forward + all features
    """
    symbol = normalize_symbol(payload.symbol)
    start = _aware(payload.start)
    end = _aware(payload.end)

    if start >= end or end - start > timedelta(days=3650):
        raise HTTPException(status_code=422, detail="Invalid backtest range (max 10 years)")

    # Check entitlements
    entitlements = EntitlementService(db, session.organization_id, session.user.id)
    plan = entitlements.current()

    try:
        entitlements.consume_daily("backtest", plan.backtests_daily)
    except PermissionError as exc:
        raise HTTPException(
            status_code=403,
            detail=str(exc),
            headers={"X-Upgrade-Hint": "Daily backtest limit reached. Pro gets 100/day."},
        ) from exc

    # Fetch market data
    try:
        data = await market.fetch(MarketDataRequest(symbol, payload.interval, start, end))
    except ProviderError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    # Build DataFrame
    frame = pd.DataFrame(
        [
            {
                "Date": bar.timestamp,
                "Open": bar.open,
                "High": bar.high,
                "Low": bar.low,
                "Close": bar.close,
                "Volume": bar.volume,
                "Dividends": bar.dividends,
                "Stock Splits": bar.stock_splits,
            }
            for bar in data.bars
        ]
    )

    # Build strategy
    strategy = _build_strategy(payload)

    # Build config
    config = BacktestConfig(
        symbol=symbol,
        interval=payload.interval,
        asset_class=payload.asset_class,
        initial_capital=payload.initial_capital,
        allocation=payload.allocation,
        commission_rate=payload.commission_rate,
        slippage_bps=payload.slippage_bps,
        max_leverage=payload.max_leverage,
        stop_loss_pct=payload.stop_loss_pct,
        take_profit_pct=payload.take_profit_pct,
        data_provider=data.provider,
    )

    # Walk-forward analysis (Pro/Elite only)
    if payload.walk_forward_train_bars and payload.walk_forward_test_bars:
        if not plan.optimization:
            raise HTTPException(
                status_code=403,
                detail="Walk-forward analysis requires Pro or Elite",
                headers={"X-Upgrade-Hint": "Upgrade to Pro to unlock walk-forward optimization"},
            )
        folds = await asyncio.to_thread(
            walk_forward,
            frame,
            strategy,
            config,
            payload.walk_forward_train_bars,
            payload.walk_forward_test_bars,
        )
        return {"folds": [_serialize(item, include_curve=False) for item in folds]}

    # Standard backtest
    result = await asyncio.to_thread(run_backtest, frame, strategy, config)
    serialized = _serialize(result, include_curve=True)

    # Persist result
    db.add(
        BacktestRun(
            organization_id=session.organization_id,
            user_id=session.user.id,
            strategy_name=result.strategy_name,
            config_json=payload.model_dump(mode="json"),
            metrics_json=serialized["metrics"],
        )
    )

    return serialized


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _build_strategy(payload: BacktestRequest):
    """Instantiate the selected strategy with parameters."""
    if payload.strategy == "sma_crossover":
        return SMACrossover(payload.fast, payload.slow)
    if payload.strategy == "rsi_mean_reversion":
        return RSIMeanReversion(payload.rsi_period)
    if payload.strategy == "macd_crossover":
        return MACDCrossover(payload.fast, payload.slow)
    raise ValueError(f"Unknown strategy: {payload.strategy}")


def _trade_to_dict(trade: TradeResult) -> dict[str, object]:
    """
    Serialize a TradeResult to a JSON-safe dict.

    FIXED (Critical): TradeResult is a frozen dataclass with slots=True.
    It has no .dict property. Using dataclasses.asdict() which works
    with frozen+slots dataclasses. FastAPI handles datetime → ISO string.
    """
    return asdict(trade)


def _serialize(result, include_curve: bool) -> dict[str, object]:
    """Serialize backtest result to JSON-safe dict."""
    profit_factor = result.profit_factor
    if profit_factor == float("inf"):
        profit_factor = None

    output: dict[str, object] = {
        "strategy": result.strategy_name,
        "metrics": {
            "total_return_pct": result.total_return_pct,
            "benchmark_return_pct": result.benchmark_return_pct,
            "annualized_return_pct": result.annualized_return_pct,
            "volatility_pct": result.volatility_pct,
            "sharpe": result.sharpe,
            "sortino": result.sortino,
            "max_drawdown_pct": result.max_drawdown_pct,
            "win_rate_pct": result.win_rate_pct,
            "profit_factor": profit_factor,
            "expectancy": result.expectancy,
            "fees_paid": result.fees_paid,
            "exposure_pct": result.exposure_pct,
        },
        "trades": [_trade_to_dict(item) for item in result.trades],
        "warnings": result.warnings,
    }

    if include_curve:
        output["equity_curve"] = result.equity_curve.to_dict(orient="records")

    return output


def _aware(value: datetime) -> datetime:
    """Ensure datetime is timezone-aware (UTC)."""
    return value if value.tzinfo else value.replace(tzinfo=UTC)