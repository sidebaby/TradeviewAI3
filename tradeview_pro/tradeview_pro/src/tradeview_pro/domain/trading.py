"""
Deterministic portfolio execution engine for paper trading and backtesting.

This is the quantitative core of the platform. Every paper trade and every
backtest flows through PortfolioEngine.

Design invariants:
- All monetary values use Decimal (never float) to prevent drift
- Cash changes are immutable ledger events (double-entry compatible)
- Positions are projections of fills (not independently mutated)
- Equity = cash + long_market_value - short_liability (always)
- Every partial exit produces a ClosedLot with exact fee attribution
- The engine is deterministic: same inputs → same outputs (injectable clock)

Architecture:
- No I/O, no database, no HTTP
- Injectable clock for testability
- Injectable commission/execution models for configurability
- TradingValidationError is the single exception hierarchy
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import ROUND_HALF_EVEN, Decimal
from enum import StrEnum
from uuid import uuid4

# ---------------------------------------------------------------------------
# Decimal Helpers
# ---------------------------------------------------------------------------

ZERO = Decimal("0")
CENT = Decimal("0.01")


def D(value: Decimal | str | int | float) -> Decimal:
    """Create deterministic decimals without binary-float surprises."""
    return value if isinstance(value, Decimal) else Decimal(str(value))


def money(value: Decimal) -> Decimal:
    """Quantize to 2 decimal places using banker's rounding."""
    return value.quantize(CENT, rounding=ROUND_HALF_EVEN)


def utc_now() -> datetime:
    """Current UTC time (timezone-aware)."""
    return datetime.now(UTC)


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------

class Side(StrEnum):
    BUY = "buy"
    SELL = "sell"


class OrderType(StrEnum):
    MARKET = "market"
    LIMIT = "limit"
    STOP = "stop"
    STOP_LIMIT = "stop_limit"


class OrderStatus(StrEnum):
    NEW = "new"
    WORKING = "working"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    CANCELED = "canceled"
    REJECTED = "rejected"
    EXPIRED = "expired"


class TimeInForce(StrEnum):
    DAY = "day"
    GTC = "gtc"
    IOC = "ioc"


class LedgerType(StrEnum):
    DEPOSIT = "deposit"
    WITHDRAWAL = "withdrawal"
    TRADE_CASH = "trade_cash"
    COMMISSION = "commission"
    FUNDING = "funding"
    DIVIDEND = "dividend"
    ADJUSTMENT = "adjustment"


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class CommissionModel:
    """Commission calculation: max(notional × rate, minimum)."""
    rate: Decimal = Decimal("0.0008")
    minimum: Decimal = Decimal("0")

    def calculate(self, notional: Decimal) -> Decimal:
        return money(max(abs(notional) * self.rate, self.minimum))


@dataclass(frozen=True, slots=True)
class ExecutionModel:
    """
    Execution simulation: slippage + volume participation.

    slippage_bps: adverse price movement per fill (4 bps = 0.04%)
    max_volume_participation: max fraction of bar volume the engine can fill
    conservative_brackets: if both SL and TP trigger in same bar, assume SL fills first
    """
    slippage_bps: Decimal = Decimal("4")
    max_volume_participation: Decimal = Decimal("0.10")
    conservative_brackets: bool = True

    def adverse_price(self, raw_price: Decimal, side: Side) -> Decimal:
        """Apply slippage: buys fill higher, sells fill lower."""
        move = raw_price * self.slippage_bps / Decimal("10000")
        return raw_price + move if side is Side.BUY else raw_price - move


@dataclass(slots=True)
class Fill:
    """A single execution (partial or full fill of an order)."""
    id: str
    order_id: str
    symbol: str
    side: Side
    quantity: Decimal
    price: Decimal
    commission: Decimal
    slippage: Decimal
    occurred_at: datetime

    @property
    def notional(self) -> Decimal:
        return self.quantity * self.price


@dataclass(slots=True)
class Order:
    """An order submitted to the engine."""
    symbol: str
    side: Side
    quantity: Decimal
    order_type: OrderType
    id: str = field(default_factory=lambda: uuid4().hex)
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None
    time_in_force: TimeInForce = TimeInForce.GTC
    status: OrderStatus = OrderStatus.NEW
    filled_quantity: Decimal = ZERO
    average_fill_price: Decimal = ZERO
    stop_loss: Decimal | None = None
    take_profit: Decimal | None = None
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)
    rejection_reason: str | None = None

    @property
    def remaining_quantity(self) -> Decimal:
        return max(ZERO, self.quantity - self.filled_quantity)


@dataclass(slots=True)
class Position:
    """An open position (positive = long, negative = short)."""
    symbol: str
    quantity: Decimal = ZERO
    average_price: Decimal = ZERO
    entry_fees_remaining: Decimal = ZERO
    realized_pnl: Decimal = ZERO
    stop_loss: Decimal | None = None
    take_profit: Decimal | None = None
    opened_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)

    def market_value(self, price: Decimal) -> Decimal:
        return self.quantity * price

    def unrealized_pnl(self, price: Decimal) -> Decimal:
        if self.quantity >= ZERO:
            return (price - self.average_price) * self.quantity
        return (self.average_price - price) * abs(self.quantity)


@dataclass(frozen=True, slots=True)
class ClosedLot:
    """A completed round-trip trade with exact fee attribution."""
    symbol: str
    direction: str  # "long" or "short"
    quantity: Decimal
    entry_price: Decimal
    exit_price: Decimal
    gross_pnl: Decimal
    entry_commission: Decimal
    exit_commission: Decimal
    net_pnl: Decimal
    opened_at: datetime
    closed_at: datetime


@dataclass(frozen=True, slots=True)
class LedgerEntry:
    """An immutable cash ledger event."""
    kind: LedgerType
    amount: Decimal
    occurred_at: datetime
    reference_id: str
    description: str


@dataclass(frozen=True, slots=True)
class PortfolioSnapshot:
    """Point-in-time portfolio state."""
    occurred_at: datetime
    cash: Decimal
    long_market_value: Decimal
    short_liability: Decimal
    equity: Decimal
    gross_exposure: Decimal
    realized_pnl: Decimal
    unrealized_pnl: Decimal
    fees: Decimal


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class TradingValidationError(ValueError):
    """Raised when an order or operation violates trading rules."""
    pass


class InsufficientBuyingPower(TradingValidationError):
    """Raised when an order exceeds available buying power."""
    pass


# ---------------------------------------------------------------------------
# Portfolio Engine
# ---------------------------------------------------------------------------

class PortfolioEngine:
    """
    Deterministic event-driven execution and double-entry-compatible cash ledger.

    Cash changes are immutable ledger events. Positions are projections of fills.
    Equity is always cash + long market value - short liability, which keeps
    long and short accounting correct. All calculations use Decimal and every
    partial exit becomes a ClosedLot.
    """

    def __init__(
        self,
        initial_cash: Decimal | str | float = Decimal("100000"),
        *,
        commission: CommissionModel | None = None,
        execution: ExecutionModel | None = None,
        max_leverage: Decimal | str | float = Decimal("1"),
        maintenance_margin: Decimal | str | float = Decimal("0.25"),
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        initial = D(initial_cash)
        if initial <= ZERO:
            raise TradingValidationError("Initial cash must be positive")

        self.initial_cash = initial
        self.cash = initial
        self.commission = commission or CommissionModel()
        self.execution = execution or ExecutionModel()
        self.max_leverage = D(max_leverage)
        self.maintenance_margin = D(maintenance_margin)

        if self.max_leverage < Decimal("1"):
            raise TradingValidationError("Maximum leverage cannot be below 1")

        self.clock = clock
        self.orders: dict[str, Order] = {}
        self.fills: list[Fill] = []
        self.positions: dict[str, Position] = {}
        self.closed_lots: list[ClosedLot] = []
        self.ledger: list[LedgerEntry] = [
            LedgerEntry(LedgerType.DEPOSIT, initial, clock(), "initial", "Initial capital")
        ]
        self.last_prices: dict[str, Decimal] = {}
        self.last_bar_at: dict[str, datetime] = {}
        self.snapshots: list[PortfolioSnapshot] = []
        self.total_fees = ZERO

    # --- Public API ---

    def submit_order(self, order: Order, quote: Decimal | str | float | None = None) -> Order:
        """Submit an order. Market orders execute immediately if quote is provided."""
        order.symbol = order.symbol.strip().upper()
        order.quantity = D(order.quantity)
        order.limit_price = D(order.limit_price) if order.limit_price is not None else None
        order.stop_price = D(order.stop_price) if order.stop_price is not None else None

        self._validate_order(order)
        self.orders[order.id] = order

        if order.order_type is OrderType.MARKET:
            if quote is None:
                return self._reject(order, "Market order requires a current quote")
            raw_price = D(quote)
            try:
                self._execute(order, order.remaining_quantity, raw_price, self.clock())
            except TradingValidationError as exc:
                return self._reject(order, str(exc))
        else:
            order.status = OrderStatus.WORKING
            order.updated_at = self.clock()

        return order

    def cancel_order(self, order_id: str) -> Order:
        """Cancel an active order."""
        order = self.orders[order_id]
        if order.status not in {OrderStatus.NEW, OrderStatus.WORKING, OrderStatus.PARTIALLY_FILLED}:
            raise TradingValidationError("Only active orders can be canceled")
        order.status = OrderStatus.CANCELED
        order.updated_at = self.clock()
        return order

    def process_bar(
        self,
        symbol: str,
        occurred_at: datetime,
        open_price: Decimal | str | float,
        high: Decimal | str | float,
        low: Decimal | str | float,
        close: Decimal | str | float,
        volume: Decimal | str | float | None = None,
    ) -> list[Fill]:
        """
        Process a single OHLCV bar: trigger pending orders, enforce margins,
        record snapshot.

        Returns fills generated during this bar.
        """
        symbol = symbol.strip().upper()

        if occurred_at.tzinfo is None:
            raise TradingValidationError("Bar timestamps must be timezone-aware")

        previous_bar = self.last_bar_at.get(symbol)
        if previous_bar is not None and occurred_at <= previous_bar:
            return []

        o, h, lo, c = map(D, (open_price, high, low, close))

        if min(o, h, lo, c) <= ZERO or h < max(o, lo, c) or lo > min(o, h, c):
            raise TradingValidationError("Invalid OHLC bar")

        before = len(self.fills)
        self.last_prices[symbol] = c

        # Protective orders (stop-loss / take-profit) execute first
        self._process_protective_orders(symbol, occurred_at, o, h, lo)

        # Volume participation limit
        available = D(volume) * self.execution.max_volume_participation if volume else None

        # Process working orders in submission order
        for order in sorted(self.orders.values(), key=lambda item: (item.created_at, item.id)):
            if order.symbol != symbol or order.status not in {
                OrderStatus.WORKING,
                OrderStatus.PARTIALLY_FILLED,
            }:
                continue

            # An order can only participate in bars that begin after it was created
            if order.created_at >= occurred_at:
                continue

            raw = self._trigger_price(order, o, h, lo)
            if raw is None:
                continue

            quantity = order.remaining_quantity
            if available is not None:
                quantity = min(quantity, max(ZERO, available))
            if quantity <= ZERO:
                continue

            try:
                self._execute(order, quantity, raw, occurred_at)
            except TradingValidationError as exc:
                self._reject(order, str(exc))
                continue

            if available is not None:
                available -= quantity

            if order.time_in_force is TimeInForce.IOC and order.remaining_quantity > ZERO:
                order.status = OrderStatus.CANCELED

        # Margin enforcement
        self._enforce_margin(symbol, c, occurred_at)

        self.last_bar_at[symbol] = occurred_at
        self.record_snapshot(occurred_at)
        return self.fills[before:]

    def apply_funding(self, symbol: str, rate: Decimal | str | float, at: datetime) -> Decimal:
        """Apply perpetual futures funding payment."""
        position = self.positions.get(symbol.upper())
        if not position or position.quantity == ZERO:
            return ZERO

        price = self.last_prices.get(position.symbol, position.average_price)
        signed_payment = -(position.quantity * price * D(rate))
        self.cash += signed_payment
        self.ledger.append(
            LedgerEntry(LedgerType.FUNDING, signed_payment, at, symbol, "Funding payment")
        )
        return signed_payment

    def apply_dividend(
        self, symbol: str, amount_per_share: Decimal | str | float, at: datetime
    ) -> Decimal:
        """Apply cash dividend to position."""
        position = self.positions.get(symbol.upper())
        if not position:
            return ZERO

        amount = position.quantity * D(amount_per_share)
        self.cash += amount
        self.ledger.append(LedgerEntry(LedgerType.DIVIDEND, amount, at, symbol, "Dividend"))
        return amount

    def apply_split(self, symbol: str, ratio: Decimal | str | float) -> None:
        """Apply stock split (adjusts quantity and average price)."""
        position = self.positions.get(symbol.upper())
        split = D(ratio)
        if not position or split <= ZERO:
            return
        position.quantity *= split
        position.average_price /= split

    def equity(self, prices: dict[str, Decimal] | None = None) -> Decimal:
        """Total equity = cash + long value - short liability."""
        marks = prices or self.last_prices
        long_value = ZERO
        short_liability = ZERO

        for symbol, position in self.positions.items():
            price = marks.get(symbol, position.average_price)
            value = position.quantity * price
            if value >= ZERO:
                long_value += value
            else:
                short_liability += abs(value)

        return self.cash + long_value - short_liability

    def gross_exposure(self, prices: dict[str, Decimal] | None = None) -> Decimal:
        """Sum of absolute position values."""
        marks = prices or self.last_prices
        return sum(
            (
                abs(position.quantity) * marks.get(symbol, position.average_price)
                for symbol, position in self.positions.items()
            ),
            ZERO,
        )

    def unrealized_pnl(self, prices: dict[str, Decimal] | None = None) -> Decimal:
        """Sum of unrealized P&L across all positions."""
        marks = prices or self.last_prices
        return sum(
            (
                position.unrealized_pnl(marks.get(symbol, position.average_price))
                for symbol, position in self.positions.items()
            ),
            ZERO,
        )

    @property
    def realized_pnl(self) -> Decimal:
        """Sum of net P&L from all closed lots."""
        return sum((lot.net_pnl for lot in self.closed_lots), ZERO)

    def record_snapshot(self, at: datetime | None = None) -> PortfolioSnapshot:
        """Record a point-in-time portfolio snapshot."""
        long_value = ZERO
        short_liability = ZERO

        for symbol, position in self.positions.items():
            value = position.quantity * self.last_prices.get(symbol, position.average_price)
            if value >= ZERO:
                long_value += value
            else:
                short_liability += abs(value)

        snapshot = PortfolioSnapshot(
            occurred_at=at or self.clock(),
            cash=self.cash,
            long_market_value=long_value,
            short_liability=short_liability,
            equity=self.cash + long_value - short_liability,
            gross_exposure=long_value + short_liability,
            realized_pnl=self.realized_pnl,
            unrealized_pnl=self.unrealized_pnl(),
            fees=self.total_fees,
        )
        self.snapshots.append(snapshot)
        return snapshot

    def reconcile(self) -> None:
        """
        Verify internal consistency: ledger sum == cash, positions valid.

        Call after backtest completion to detect arithmetic bugs.
        Raises AssertionError on inconsistency.
        """
        projected_cash = sum((entry.amount for entry in self.ledger), ZERO)
        if abs(projected_cash - self.cash) > CENT:
            raise AssertionError(f"Cash ledger mismatch: {projected_cash} != {self.cash}")

        for position in self.positions.values():
            if position.quantity == ZERO or position.average_price <= ZERO:
                raise AssertionError("Invalid open position projection")

    def close_all(self, prices: dict[str, Decimal], at: datetime | None = None) -> None:
        """Force-close all positions at given prices (end of backtest)."""
        timestamp = at or self.clock()

        for symbol, position in list(self.positions.items()):
            side = Side.SELL if position.quantity > ZERO else Side.BUY
            order = Order(
                symbol=symbol,
                side=side,
                quantity=abs(position.quantity),
                order_type=OrderType.MARKET,
            )
            self.orders[order.id] = order
            self._execute(order, order.quantity, prices[symbol], timestamp)

        self.record_snapshot(timestamp)

    # --- Internal ---

    def _validate_order(self, order: Order) -> None:
        if not order.symbol or order.quantity <= ZERO:
            raise TradingValidationError("Order symbol and positive quantity are required")
        if order.order_type in {OrderType.LIMIT, OrderType.STOP_LIMIT} and not order.limit_price:
            raise TradingValidationError("Limit price is required")
        if order.order_type in {OrderType.STOP, OrderType.STOP_LIMIT} and not order.stop_price:
            raise TradingValidationError("Stop price is required")
        for price in (order.limit_price, order.stop_price, order.stop_loss, order.take_profit):
            if price is not None and D(price) <= ZERO:
                raise TradingValidationError("Order prices must be positive")

    def _trigger_price(self, order: Order, o: Decimal, h: Decimal, lo: Decimal) -> Decimal | None:
        """Determine if an order triggers within this bar's range."""
        if order.order_type is OrderType.LIMIT:
            if order.side is Side.BUY and lo <= D(order.limit_price):
                return min(o, D(order.limit_price))
            if order.side is Side.SELL and h >= D(order.limit_price):
                return max(o, D(order.limit_price))
        elif order.order_type is OrderType.STOP:
            if order.side is Side.BUY and h >= D(order.stop_price):
                return max(o, D(order.stop_price))
            if order.side is Side.SELL and lo <= D(order.stop_price):
                return min(o, D(order.stop_price))
        elif order.order_type is OrderType.STOP_LIMIT:
            stop_hit = (order.side is Side.BUY and h >= D(order.stop_price)) or (
                order.side is Side.SELL and lo <= D(order.stop_price)
            )
            limit_hit = (order.side is Side.BUY and lo <= D(order.limit_price)) or (
                order.side is Side.SELL and h >= D(order.limit_price)
            )
            if stop_hit and limit_hit:
                return D(order.limit_price)
        return None

    def _process_protective_orders(
        self,
        symbol: str,
        at: datetime,
        o: Decimal,
        h: Decimal,
        lo: Decimal,
    ) -> None:
        """Check and execute stop-loss / take-profit for open position."""
        position = self.positions.get(symbol)
        if not position or position.opened_at >= at:
            return

        is_long = position.quantity > ZERO

        stop_hit = position.stop_loss is not None and (
            (is_long and lo <= position.stop_loss) or (not is_long and h >= position.stop_loss)
        )
        target_hit = position.take_profit is not None and (
            (is_long and h >= position.take_profit) or (not is_long and lo <= position.take_profit)
        )

        if not stop_hit and not target_hit:
            return

        # Conservative brackets: if both trigger, assume stop-loss fills first
        choose_stop = stop_hit and (self.execution.conservative_brackets or not target_hit)
        chosen = position.stop_loss if choose_stop else position.take_profit

        if chosen is None:
            raise TradingValidationError("Triggered protective order has no price")

        if is_long:
            raw = min(o, chosen) if choose_stop else max(o, chosen)
            side = Side.SELL
        else:
            raw = max(o, chosen) if choose_stop else min(o, chosen)
            side = Side.BUY

        order = Order(
            symbol=symbol, side=side, quantity=abs(position.quantity), order_type=OrderType.MARKET
        )
        self.orders[order.id] = order
        self._execute(order, order.quantity, raw, at)

    def _check_buying_power(
        self, symbol: str, delta: Decimal, price: Decimal, fee: Decimal
    ) -> None:
        """Verify order doesn't exceed leverage or cash constraints."""
        current = self.positions.get(symbol)
        current_quantity = current.quantity if current else ZERO
        resulting = current_quantity + delta

        current_symbol_exposure = abs(current_quantity) * price
        resulting_exposure = abs(resulting) * price

        projected_gross = (
            self.gross_exposure({**self.last_prices, symbol: price})
            - current_symbol_exposure
            + resulting_exposure
        )

        if (
            projected_gross
            > max(ZERO, self.equity({**self.last_prices, symbol: price})) * self.max_leverage
        ):
            raise InsufficientBuyingPower("Order exceeds maximum buying power")

        # For unleveraged accounts: must have settled cash
        if self.max_leverage == Decimal("1") and delta > ZERO and resulting > current_quantity:
            opening_quantity = max(ZERO, resulting - max(current_quantity, ZERO))
            if opening_quantity * price + fee > self.cash + CENT:
                raise InsufficientBuyingPower("Insufficient settled cash")

    def _execute(self, order: Order, quantity: Decimal, raw_price: Decimal, at: datetime) -> Fill:
        """Execute a fill: apply slippage, commission, update position and ledger."""
        raw_price, quantity = D(raw_price), D(quantity)

        if raw_price <= ZERO or quantity <= ZERO:
            raise TradingValidationError("Fill price and quantity must be positive")

        price = self.execution.adverse_price(raw_price, order.side)
        fee = self.commission.calculate(price * quantity)
        signed_delta = quantity if order.side is Side.BUY else -quantity

        self._check_buying_power(order.symbol, signed_delta, price, fee)

        fill = Fill(
            id=uuid4().hex,
            order_id=order.id,
            symbol=order.symbol,
            side=order.side,
            quantity=quantity,
            price=price,
            commission=fee,
            slippage=abs(price - raw_price),
            occurred_at=at,
        )

        self._apply_fill(fill, order)

        # Update order state
        previous_notional = order.average_fill_price * order.filled_quantity
        order.filled_quantity += quantity
        order.average_fill_price = (previous_notional + quantity * price) / order.filled_quantity
        order.updated_at = at
        order.status = (
            OrderStatus.FILLED if order.remaining_quantity == ZERO else OrderStatus.PARTIALLY_FILLED
        )

        self.fills.append(fill)
        self.last_prices[order.symbol] = raw_price
        return fill

    def _apply_fill(self, fill: Fill, order: Order) -> None:
        """Apply fill to positions and ledger. Handles open, close, and reversal."""
        symbol = fill.symbol
        old = self.positions.get(symbol)
        old_quantity = old.quantity if old else ZERO
        delta = fill.quantity if fill.side is Side.BUY else -fill.quantity
        new_quantity = old_quantity + delta

        # Cash and ledger
        cash_trade = -fill.notional if fill.side is Side.BUY else fill.notional
        self.cash += cash_trade - fill.commission
        self.total_fees += fill.commission

        self.ledger.extend([
            LedgerEntry(
                LedgerType.TRADE_CASH, cash_trade, fill.occurred_at, fill.id,
                f"{fill.side.value} {symbol}",
            ),
            LedgerEntry(
                LedgerType.COMMISSION, -fill.commission, fill.occurred_at, fill.id,
                "Execution fee",
            ),
        ])

        # Same direction: open or add to position
        same_direction = old_quantity == ZERO or (old_quantity > ZERO) == (delta > ZERO)

        if same_direction:
            absolute_old = abs(old_quantity)
            absolute_new = abs(new_quantity)
            average = (
                (absolute_old * old.average_price if old else ZERO) + fill.quantity * fill.price
            ) / absolute_new

            position = old or Position(symbol=symbol, opened_at=fill.occurred_at)
            position.quantity = new_quantity
            position.average_price = average
            position.entry_fees_remaining += fill.commission
            position.stop_loss = order.stop_loss or position.stop_loss
            position.take_profit = order.take_profit or position.take_profit
            position.updated_at = fill.occurred_at
            self.positions[symbol] = position
            return

        # Opposite direction: close (partially or fully)
        if old is None:
            raise TradingValidationError("Position projection missing during close")

        closed_quantity = min(abs(old_quantity), fill.quantity)
        entry_fee = old.entry_fees_remaining * (closed_quantity / abs(old_quantity))
        exit_fee = fill.commission * (closed_quantity / fill.quantity)

        if old_quantity > ZERO:
            gross = (fill.price - old.average_price) * closed_quantity
            direction = "long"
        else:
            gross = (old.average_price - fill.price) * closed_quantity
            direction = "short"

        net = gross - entry_fee - exit_fee

        self.closed_lots.append(ClosedLot(
            symbol=symbol,
            direction=direction,
            quantity=closed_quantity,
            entry_price=old.average_price,
            exit_price=fill.price,
            gross_pnl=gross,
            entry_commission=entry_fee,
            exit_commission=exit_fee,
            net_pnl=net,
            opened_at=old.opened_at,
            closed_at=fill.occurred_at,
        ))

        old.realized_pnl += net
        old.entry_fees_remaining -= entry_fee

        if new_quantity == ZERO:
            del self.positions[symbol]
        elif (new_quantity > ZERO) == (old_quantity > ZERO):
            # Partial close, same direction remains
            old.quantity = new_quantity
            old.updated_at = fill.occurred_at
        else:
            # Full reversal: close old, open new in opposite direction
            reversal_fee = fill.commission - exit_fee
            self.positions[symbol] = Position(
                symbol=symbol,
                quantity=new_quantity,
                average_price=fill.price,
                entry_fees_remaining=reversal_fee,
                stop_loss=order.stop_loss,
                take_profit=order.take_profit,
                opened_at=fill.occurred_at,
                updated_at=fill.occurred_at,
            )

    def _enforce_margin(self, symbol: str, price: Decimal, at: datetime) -> None:
        """Liquidate position if equity/exposure falls below maintenance margin."""
        exposure = self.gross_exposure({**self.last_prices, symbol: price})
        if exposure <= ZERO or self.max_leverage == Decimal("1"):
            return

        if self.equity({**self.last_prices, symbol: price}) / exposure >= self.maintenance_margin:
            return

        position = self.positions.get(symbol)
        if position:
            side = Side.SELL if position.quantity > ZERO else Side.BUY
            order = Order(
                symbol=symbol,
                side=side,
                quantity=abs(position.quantity),
                order_type=OrderType.MARKET,
            )
            self.orders[order.id] = order
            self._execute(order, order.quantity, price, at)

    def _reject(self, order: Order, reason: str) -> Order:
        order.status = OrderStatus.REJECTED
        order.rejection_reason = reason
        order.updated_at = self.clock()
        return order


# ---------------------------------------------------------------------------
# Serialization
# ---------------------------------------------------------------------------

def snapshots_to_dicts(items: Iterable[PortfolioSnapshot]) -> list[dict[str, str]]:
    """Serialize snapshots to JSON-safe dicts (all values as strings for Decimal precision)."""
    return [
        {
            "occurred_at": item.occurred_at.isoformat(),
            "cash": str(item.cash),
            "equity": str(item.equity),
            "gross_exposure": str(item.gross_exposure),
            "realized_pnl": str(item.realized_pnl),
            "unrealized_pnl": str(item.unrealized_pnl),
            "fees": str(item.fees),
        }
        for item in items
    ]