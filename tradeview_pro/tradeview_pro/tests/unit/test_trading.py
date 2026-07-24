from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from tradeview_pro.domain.trading import (
    CommissionModel,
    ExecutionModel,
    Order,
    OrderStatus,
    OrderType,
    PortfolioEngine,
    Side,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def engine(cash="10000", commission="0"):
    return PortfolioEngine(
        cash,
        commission=CommissionModel(Decimal(commission)),
        execution=ExecutionModel(Decimal("0"), Decimal("0.10")),
        clock=lambda: NOW,
    )


def test_long_purchase_preserves_equity_before_costs():
    portfolio = engine()
    order = portfolio.submit_order(Order("AAPL", Side.BUY, Decimal("10"), OrderType.MARKET), 100)
    assert order.status is OrderStatus.FILLED
    assert portfolio.cash == Decimal("9000.00")
    assert portfolio.equity({"AAPL": Decimal("100")}) == Decimal("10000.00")
    portfolio.reconcile()


def test_short_sale_uses_liability_in_equity():
    portfolio = engine()
    portfolio.submit_order(Order("AAPL", Side.SELL, Decimal("10"), OrderType.MARKET), 100)
    assert portfolio.cash == Decimal("11000.00")
    assert portfolio.equity({"AAPL": Decimal("100")}) == Decimal("10000.00")
    assert portfolio.positions["AAPL"].quantity == Decimal("-10")


def test_partial_close_allocates_entry_and_exit_fees():
    portfolio = engine(commission="0.01")
    portfolio.submit_order(Order("AAPL", Side.BUY, Decimal("10"), OrderType.MARKET), 100)
    portfolio.submit_order(Order("AAPL", Side.SELL, Decimal("4"), OrderType.MARKET), 110)
    lot = portfolio.closed_lots[0]
    assert lot.gross_pnl == Decimal("40")
    assert lot.entry_commission == Decimal("4.000")
    assert lot.exit_commission == Decimal("4.40")
    assert lot.net_pnl == Decimal("31.600")
    assert portfolio.positions["AAPL"].quantity == Decimal("6")
    assert portfolio.positions["AAPL"].entry_fees_remaining == Decimal("6.000")
    assert portfolio.equity() == Decimal("10085.60")
    portfolio.reconcile()


def test_stop_loss_is_executed_at_adverse_gap_open():
    portfolio = engine()
    portfolio.submit_order(
        Order("AAPL", Side.BUY, Decimal("10"), OrderType.MARKET, stop_loss=Decimal("95")),
        100,
    )
    fills = portfolio.process_bar("AAPL", NOW + timedelta(minutes=5), 90, 92, 88, 91, 10000)
    assert len(fills) == 1
    assert fills[0].side is Side.SELL
    assert fills[0].price == Decimal("90")
    assert "AAPL" not in portfolio.positions
    assert portfolio.closed_lots[0].net_pnl == Decimal("-100")


def test_limit_order_partially_fills_by_volume_and_bar_is_idempotent():
    portfolio = engine()
    order = portfolio.submit_order(
        Order(
            "AAPL",
            Side.BUY,
            Decimal("10"),
            OrderType.LIMIT,
            limit_price=Decimal("99"),
            created_at=NOW,
        )
    )
    fills = portfolio.process_bar("AAPL", NOW + timedelta(minutes=5), 100, 101, 98, 100, 50)
    assert len(fills) == 1
    assert fills[0].quantity == Decimal("5.00")
    assert order.status is OrderStatus.PARTIALLY_FILLED
    duplicate = portfolio.process_bar("AAPL", NOW + timedelta(minutes=5), 100, 101, 98, 100, 50)
    assert duplicate == []
    assert order.filled_quantity == Decimal("5.00")


def test_invalid_ohlc_is_rejected():
    portfolio = engine()
    with pytest.raises(ValueError):
        portfolio.process_bar("AAPL", NOW, 100, 90, 80, 95, 100)
