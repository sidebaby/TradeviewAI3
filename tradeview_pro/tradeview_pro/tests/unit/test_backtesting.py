from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pandas as pd
import pytest

from tradeview_pro.domain.backtesting import (
    AssetClass,
    BacktestConfig,
    SMACrossover,
    periods_per_year,
    run_backtest,
)


def frame_with_jump() -> pd.DataFrame:
    dates = [datetime(2025, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(80)]
    closes = [100.0] * 60 + [120.0, 130.0] + [130.0] * 18
    opens = closes.copy()
    opens[61] = 130.0
    return pd.DataFrame(
        {
            "Date": dates,
            "Open": opens,
            "High": [max(o, c) + 1 for o, c in zip(opens, closes, strict=True)],
            "Low": [min(o, c) - 1 for o, c in zip(opens, closes, strict=True)],
            "Close": closes,
            "Volume": [1_000_000] * 80,
        }
    )


def test_crossover_executes_on_next_bar_not_signal_close():
    result = run_backtest(
        frame_with_jump(),
        SMACrossover(2, 3),
        BacktestConfig(
            symbol="AAPL",
            commission_rate=Decimal("0"),
            slippage_bps=Decimal("0"),
            allocation=Decimal("0.5"),
        ),
    )
    assert result.trades
    assert result.trades[0].entry_price == 130.0
    assert result.trades[0].closed_at == frame_with_jump()["Date"].iat[-1]


def test_crypto_and_intraday_annualization_are_calendar_aware():
    assert periods_per_year("1d", AssetClass.EQUITY) == 252
    assert periods_per_year("1d", AssetClass.CRYPTO) == 365
    assert periods_per_year("5m", AssetClass.CRYPTO) == 365 * 1440 / 5
    assert periods_per_year("5m", AssetClass.EQUITY) == 252 * 390 / 5


def test_invalid_ohlc_and_parameters_fail_closed():
    frame = frame_with_jump()
    frame.loc[5, "High"] = 1
    with pytest.raises(ValueError):
        run_backtest(frame, SMACrossover(2, 3), BacktestConfig(symbol="AAPL"))
    with pytest.raises(ValueError):
        BacktestConfig(symbol="AAPL", allocation=Decimal("2")).validate()
