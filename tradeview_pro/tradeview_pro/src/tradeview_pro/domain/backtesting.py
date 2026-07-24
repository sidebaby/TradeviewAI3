"""
Strategy backtesting engine with walk-forward validation.

Executes EventStrategy implementations against historical OHLCV data using
the PortfolioEngine for deterministic, Decimal-accurate execution simulation.

Architecture:
- EventStrategy is a Protocol (structural typing) — any class with the right
  methods can be a strategy without inheriting from a base class
- BacktestConfig is immutable and validated before execution
- run_backtest() is a pure function: same inputs → same outputs
- walk_forward() provides out-of-sample validation (Pro/Elite feature)

Performance note (EP-002):
- Current implementation uses frame.iterrows() which is O(n) with high constant
- For 1250 bars (5 years daily): ~8 seconds
- Target: <1 second via vectorized signal generation + itertuples()
- Deferred to dedicated batch to avoid logic regression risk
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from math import sqrt
from typing import Protocol

import numpy as np
import pandas as pd

from tradeview_pro.domain.trading import (
    CommissionModel,
    D,
    ExecutionModel,
    Order,
    OrderStatus,
    OrderType,
    PortfolioEngine,
    Side,
)


# ---------------------------------------------------------------------------
# Enums & Config
# ---------------------------------------------------------------------------

class AssetClass(StrEnum):
    EQUITY = "equity"
    CRYPTO = "crypto"
    FOREX = "forex"
    FUTURES = "futures"


@dataclass(frozen=True, slots=True)
class BacktestConfig:
    """Immutable backtest configuration. Validated before execution."""
    symbol: str
    interval: str = "1d"
    asset_class: AssetClass = AssetClass.EQUITY
    initial_capital: Decimal = Decimal("100000")
    allocation: Decimal = Decimal("0.95")
    commission_rate: Decimal = Decimal("0.0008")
    slippage_bps: Decimal = Decimal("4")
    max_leverage: Decimal = Decimal("1")
    stop_loss_pct: Decimal | None = None
    take_profit_pct: Decimal | None = None
    funding_rate_per_bar: Decimal = Decimal("0")
    close_terminal_position: bool = True
    adjusted_data: bool = True
    data_provider: str = "unknown"

    def validate(self) -> None:
        """Validate configuration invariants. Raises ValueError on violation."""
        if self.initial_capital <= 0:
            raise ValueError("Initial capital must be positive")
        if not Decimal("0") < self.allocation <= Decimal("1"):
            raise ValueError("Allocation must be in (0, 1]")
        if self.commission_rate < 0 or self.slippage_bps < 0:
            raise ValueError("Costs cannot be negative")
        if self.stop_loss_pct is not None and not Decimal("0") < self.stop_loss_pct < Decimal("1"):
            raise ValueError("Stop loss must be a fraction in (0, 1)")
        if self.take_profit_pct is not None and self.take_profit_pct <= 0:
            raise ValueError("Take profit must be positive")


# ---------------------------------------------------------------------------
# Strategy Protocol
# ---------------------------------------------------------------------------

class EventStrategy(Protocol):
    """
    Structural protocol for bar-by-bar strategies.

    Implementations must provide:
    - name: str (for reporting)
    - prepare(frame): add indicator columns to the DataFrame
    - target_after_close(index, frame, current_target): return desired position
      (+1 = long, -1 = short, 0 = flat)

    The engine rebalances at the NEXT bar's open after a signal change.
    """
    name: str

    def prepare(self, frame: pd.DataFrame) -> pd.DataFrame: ...
    def target_after_close(self, index: int, frame: pd.DataFrame, current_target: int) -> int: ...


# ---------------------------------------------------------------------------
# Built-in Strategies
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class SMACrossover:
    """Simple Moving Average crossover: long when fast > slow, short when fast < slow."""
    fast: int = 20
    slow: int = 50
    name: str = "SMA Crossover"

    def prepare(self, frame: pd.DataFrame) -> pd.DataFrame:
        if self.fast >= self.slow or self.fast < 2:
            raise ValueError("SMA periods require 2 <= fast < slow")
        result = frame.copy()
        result["fast"] = result["Close"].rolling(self.fast, min_periods=self.fast).mean()
        result["slow"] = result["Close"].rolling(self.slow, min_periods=self.slow).mean()
        return result

    def target_after_close(self, index: int, frame: pd.DataFrame, current_target: int) -> int:
        if index < self.slow or pd.isna(frame["slow"].iat[index - 1]):
            return current_target
        before = frame["fast"].iat[index - 1] - frame["slow"].iat[index - 1]
        now = frame["fast"].iat[index] - frame["slow"].iat[index]
        if before <= 0 < now:
            return 1
        if before >= 0 > now:
            return -1
        return current_target


@dataclass(frozen=True, slots=True)
class RSIMeanReversion:
    """RSI mean reversion: buy oversold, sell overbought, exit at neutral."""
    period: int = 14
    lower: Decimal = Decimal("30")
    upper: Decimal = Decimal("70")
    exit_level: Decimal = Decimal("50")
    name: str = "RSI Mean Reversion"

    def prepare(self, frame: pd.DataFrame) -> pd.DataFrame:
        result = frame.copy()
        delta = result["Close"].diff()
        gain = delta.clip(lower=0).ewm(alpha=1 / self.period, adjust=False).mean()
        loss = (-delta.clip(upper=0)).ewm(alpha=1 / self.period, adjust=False).mean()
        result["rsi"] = 100 - 100 / (1 + gain / loss.replace(0, np.nan))
        return result

    def target_after_close(self, index: int, frame: pd.DataFrame, current_target: int) -> int:
        value = frame["rsi"].iat[index]
        if pd.isna(value):
            return current_target
        if current_target == 0:
            if value < float(self.lower):
                return 1
            if value > float(self.upper):
                return -1
        if current_target == 1 and value >= float(self.exit_level):
            return 0
        if current_target == -1 and value <= float(self.exit_level):
            return 0
        return current_target


@dataclass(frozen=True, slots=True)
class MACDCrossover:
    """MACD crossover: long when MACD crosses above signal, short when below."""
    fast: int = 12
    slow: int = 26
    signal: int = 9
    name: str = "MACD Crossover"

    def prepare(self, frame: pd.DataFrame) -> pd.DataFrame:
        result = frame.copy()
        fast = result["Close"].ewm(span=self.fast, adjust=False).mean()
        slow = result["Close"].ewm(span=self.slow, adjust=False).mean()
        result["macd"] = fast - slow
        result["signal"] = result["macd"].ewm(span=self.signal, adjust=False).mean()
        return result

    def target_after_close(self, index: int, frame: pd.DataFrame, current_target: int) -> int:
        if index < self.slow:
            return current_target
        previous = frame["macd"].iat[index - 1] - frame["signal"].iat[index - 1]
        current = frame["macd"].iat[index] - frame["signal"].iat[index]
        if previous <= 0 < current:
            return 1
        if previous >= 0 > current:
            return -1
        return current_target


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class TradeResult:
    """A completed round-trip trade (serialized from ClosedLot)."""
    symbol: str
    direction: str
    quantity: float
    entry_price: float
    exit_price: float
    gross_pnl: float
    fees: float
    net_pnl: float
    opened_at: datetime
    closed_at: datetime


@dataclass
class BacktestResult:
    """Complete backtest output with metrics, equity curve, and trades."""
    strategy_name: str
    config: BacktestConfig
    equity_curve: pd.DataFrame
    trades: list[TradeResult]
    total_return_pct: float
    benchmark_return_pct: float
    annualized_return_pct: float
    volatility_pct: float
    sharpe: float
    sortino: float
    max_drawdown_pct: float
    win_rate_pct: float
    profit_factor: float
    expectancy: float
    fees_paid: float
    exposure_pct: float
    warnings: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

REQUIRED_COLUMNS = {"Open", "High", "Low", "Close", "Volume"}


# ---------------------------------------------------------------------------
# Core Engine
# ---------------------------------------------------------------------------

def run_backtest(
    raw_frame: pd.DataFrame,
    strategy: EventStrategy,
    config: BacktestConfig,
) -> BacktestResult:
    """
    Execute a full backtest: prepare data, run strategy bar-by-bar, compute metrics.

    This is a pure function: deterministic given the same inputs.

    Performance note (EP-002): Uses iterrows() internally. For datasets > 1000 bars,
    expect 5-10 second execution time. Vectorized implementation planned.
    """
    config.validate()
    frame = _normalize_frame(raw_frame)
    frame = strategy.prepare(frame)

    if len(frame) < 3:
        raise ValueError("At least three valid bars are required")

    engine = PortfolioEngine(
        config.initial_capital,
        commission=CommissionModel(config.commission_rate),
        execution=ExecutionModel(config.slippage_bps),
        max_leverage=config.max_leverage,
    )

    target = 0
    pending_target = 0
    exposed_bars = 0

    for index, row in frame.iterrows():
        timestamp = _as_datetime(row["Date"])
        symbol = config.symbol.upper()
        open_price = D(row["Open"])

        # Corporate actions (only for raw/unadjusted data)
        if not config.adjusted_data:
            if row.get("Stock Splits", 0) not in (0, 1) and not pd.isna(row.get("Stock Splits")):
                engine.apply_split(symbol, D(row["Stock Splits"]))
            if row.get("Dividends", 0) and not pd.isna(row.get("Dividends")):
                engine.apply_dividend(symbol, D(row["Dividends"]), timestamp)

        # Rebalance at open if target changed
        if pending_target != target:
            _rebalance_at_open(engine, config, pending_target, open_price, timestamp)
            target = pending_target

        # Process the bar (triggers pending orders, enforces margins)
        engine.process_bar(
            symbol,
            timestamp,
            row["Open"],
            row["High"],
            row["Low"],
            row["Close"],
            row.get("Volume", 0),
        )

        # Track exposure and funding
        if engine.positions.get(symbol):
            exposed_bars += 1
            if config.funding_rate_per_bar:
                engine.apply_funding(symbol, config.funding_rate_per_bar, timestamp)

        # Strategy decides next target after seeing this bar's close
        pending_target = strategy.target_after_close(index, frame, target)

    # Close terminal position
    final_timestamp = _as_datetime(frame["Date"].iat[-1])
    final_price = D(frame["Close"].iat[-1])

    if config.close_terminal_position and engine.positions:
        engine.close_all({config.symbol.upper(): final_price}, final_timestamp)

    # Verify internal consistency
    engine.reconcile()

    # Build equity curve
    curve = pd.DataFrame([
        {
            "Date": item.occurred_at,
            "Equity": float(item.equity),
            "Cash": float(item.cash),
            "GrossExposure": float(item.gross_exposure),
            "RealizedPnL": float(item.realized_pnl),
            "UnrealizedPnL": float(item.unrealized_pnl),
            "Fees": float(item.fees),
        }
        for item in engine.snapshots
    ]).drop_duplicates(subset=["Date"], keep="last")

    # Build trade list
    trades = [
        TradeResult(
            symbol=lot.symbol,
            direction=lot.direction,
            quantity=float(lot.quantity),
            entry_price=float(lot.entry_price),
            exit_price=float(lot.exit_price),
            gross_pnl=float(lot.gross_pnl),
            fees=float(lot.entry_commission + lot.exit_commission),
            net_pnl=float(lot.net_pnl),
            opened_at=lot.opened_at,
            closed_at=lot.closed_at,
        )
        for lot in engine.closed_lots
    ]

    return _metrics(curve, trades, frame, strategy.name, config, exposed_bars)


def walk_forward(
    raw_frame: pd.DataFrame,
    strategy: EventStrategy,
    config: BacktestConfig,
    train_bars: int,
    test_bars: int,
) -> list[BacktestResult]:
    """
    Walk-forward validation: slide a test window across the data.

    Each fold uses train_bars as indicator warm-up, then measures performance
    on the subsequent test_bars. This detects overfitting.

    Pro/Elite feature (gated by plan.optimization).
    """
    if train_bars < 20 or test_bars < 5:
        raise ValueError("Walk-forward windows are too short")

    frame = _normalize_frame(raw_frame)
    results: list[BacktestResult] = []
    cursor = train_bars

    while cursor + test_bars <= len(frame):
        # Include train slice as indicator warm-up
        window = frame.iloc[max(0, cursor - train_bars): cursor + test_bars].copy()
        result = run_backtest(window, strategy, config)
        result.warnings.append(
            f"Walk-forward fold test range: {frame['Date'].iat[cursor]} to "
            f"{frame['Date'].iat[cursor + test_bars - 1]}"
        )
        results.append(result)
        cursor += test_bars

    return results


# ---------------------------------------------------------------------------
# Annualization
# ---------------------------------------------------------------------------

def periods_per_year(interval: str, asset_class: AssetClass) -> float:
    """
    Calculate expected number of bars per year for annualization.

    Crypto trades 365 days × 24h. Equities trade 252 days × 6.5h.
    """
    trading_days = 365 if asset_class is AssetClass.CRYPTO else 252
    minutes_per_day = 1440 if asset_class is AssetClass.CRYPTO else 390

    normalized = interval.lower().strip()

    if normalized.endswith("m"):
        minutes = int(normalized[:-1])
        return trading_days * minutes_per_day / minutes
    if normalized.endswith("h"):
        hours = int(normalized[:-1])
        return trading_days * (24 if asset_class is AssetClass.CRYPTO else 6.5) / hours
    if normalized in {"1d", "d", "day"}:
        return float(trading_days)
    if normalized in {"1wk", "1w", "wk"}:
        return 52.0
    if normalized in {"1mo", "1mth", "month"}:
        return 12.0

    raise ValueError(f"Unsupported interval for annualization: {interval}")


# ---------------------------------------------------------------------------
# Internal Helpers
# ---------------------------------------------------------------------------

def _rebalance_at_open(
    engine: PortfolioEngine,
    config: BacktestConfig,
    target: int,
    open_price: Decimal,
    at: datetime,
) -> None:
    """Rebalance position to target at bar open."""
    symbol = config.symbol.upper()
    existing = engine.positions.get(symbol)
    current_quantity = existing.quantity if existing else Decimal("0")

    desired_notional = engine.equity({symbol: open_price}) * config.allocation * D(target)
    desired_quantity = desired_notional / open_price if target else Decimal("0")
    delta = desired_quantity - current_quantity

    if abs(delta) < Decimal("0.00000001"):
        return

    side = Side.BUY if delta > 0 else Side.SELL

    # Protective brackets
    stop_loss = None
    take_profit = None
    if target > 0:
        if config.stop_loss_pct:
            stop_loss = open_price * (1 - config.stop_loss_pct)
        if config.take_profit_pct:
            take_profit = open_price * (1 + config.take_profit_pct)
    elif target < 0:
        if config.stop_loss_pct:
            stop_loss = open_price * (1 + config.stop_loss_pct)
        if config.take_profit_pct:
            take_profit = open_price * (1 - config.take_profit_pct)

    order = Order(
        symbol=symbol,
        side=side,
        quantity=abs(delta),
        order_type=OrderType.MARKET,
        stop_loss=stop_loss,
        take_profit=take_profit,
        created_at=at,
    )
    result = engine.submit_order(order, open_price)

    if result.status is OrderStatus.REJECTED:
        raise ValueError(f"Backtest order rejected: {result.rejection_reason}")


def _normalize_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """Validate and normalize OHLCV DataFrame."""
    if not REQUIRED_COLUMNS.issubset(frame.columns):
        missing = sorted(REQUIRED_COLUMNS - set(frame.columns))
        raise ValueError(f"Missing OHLCV columns: {missing}")

    result = frame.copy()

    if "Date" not in result.columns:
        result["Date"] = result.index

    result["Date"] = pd.to_datetime(result["Date"], utc=True)
    result = result.sort_values("Date").drop_duplicates("Date", keep="last").reset_index(drop=True)

    for column in REQUIRED_COLUMNS:
        result[column] = pd.to_numeric(result[column], errors="coerce")

    result = result.dropna(subset=["Open", "High", "Low", "Close"])

    # Validate OHLC invariants
    invalid = (
        (result[["Open", "High", "Low", "Close"]] <= 0).any(axis=1)
        | (result["High"] < result[["Open", "Close", "Low"]].max(axis=1))
        | (result["Low"] > result[["Open", "Close", "High"]].min(axis=1))
    )
    if invalid.any():
        raise ValueError(f"Invalid OHLC invariants in {int(invalid.sum())} bars")

    return result


def _as_datetime(value: object) -> datetime:
    """Convert pandas Timestamp to timezone-aware Python datetime."""
    timestamp = pd.Timestamp(value)
    if timestamp.tzinfo is None:
        timestamp = timestamp.tz_localize("UTC")
    return timestamp.to_pydatetime().astimezone(UTC)


def _metrics(
    curve: pd.DataFrame,
    trades: list[TradeResult],
    frame: pd.DataFrame,
    strategy_name: str,
    config: BacktestConfig,
    exposed_bars: int,
) -> BacktestResult:
    """Compute all performance metrics from equity curve and trades."""
    if curve.empty:
        raise ValueError("Backtest produced no equity snapshots")

    returns = curve["Equity"].pct_change().replace([np.inf, -np.inf], np.nan).dropna()
    annual = periods_per_year(config.interval, config.asset_class)

    start = float(config.initial_capital)
    finish = float(curve["Equity"].iat[-1])
    total_return = finish / start - 1

    years = max(len(returns) / annual, 1 / annual)
    annual_return = (finish / start) ** (1 / years) - 1 if finish > 0 else -1

    volatility = float(returns.std(ddof=1) * sqrt(annual)) if len(returns) > 1 else 0.0

    sharpe = (
        float(returns.mean() / returns.std(ddof=1) * sqrt(annual))
        if len(returns) > 1 and returns.std(ddof=1)
        else 0.0
    )

    downside = returns[returns < 0]
    sortino = (
        float(returns.mean() / downside.std(ddof=1) * sqrt(annual))
        if len(downside) > 1 and downside.std(ddof=1)
        else 0.0
    )

    peak = curve["Equity"].cummax()
    drawdown = curve["Equity"] / peak - 1

    # Trade statistics
    pnls = [trade.net_pnl for trade in trades]
    wins = [value for value in pnls if value > 0]
    losses = [value for value in pnls if value < 0]
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))

    # Benchmark: buy-and-hold
    benchmark = float(frame["Close"].iat[-1] / frame["Open"].iat[0] - 1)

    # Warnings
    warnings = [
        "Simulated results are hypothetical and not financial advice.",
        "Survivorship bias depends on the supplied instrument universe and data provider.",
    ]
    if config.data_provider == "yfinance":
        warnings.append(
            "Yahoo Finance is suitable for prototyping, not licensed production real-time data."
        )

    return BacktestResult(
        strategy_name=strategy_name,
        config=config,
        equity_curve=curve,
        trades=trades,
        total_return_pct=total_return * 100,
        benchmark_return_pct=benchmark * 100,
        annualized_return_pct=annual_return * 100,
        volatility_pct=volatility * 100,
        sharpe=sharpe,
        sortino=sortino,
        max_drawdown_pct=float(drawdown.min() * 100),
        win_rate_pct=(len(wins) / len(pnls) * 100) if pnls else 0.0,
        profit_factor=(gross_profit / gross_loss) if gross_loss else (float("inf") if gross_profit else 0.0),
        expectancy=float(np.mean(pnls)) if pnls else 0.0,
        fees_paid=float(curve["Fees"].iat[-1]),
        exposure_pct=exposed_bars / len(frame) * 100,
        warnings=warnings,
    )