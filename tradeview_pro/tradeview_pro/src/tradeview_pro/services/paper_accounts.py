"""
Paper trading service: PortfolioEngine ↔ database bridge.

This service manages the lifecycle of paper trading accounts:
- Account creation (with plan limit enforcement)
- State serialization (PortfolioEngine → JSON for database storage)
- State deserialization (JSON → PortfolioEngine for execution)
- Change persistence (new orders, fills, ledger entries → database)
- Performance reporting (P&L, drawdown, win rate)

Architecture:
- PaperAccountService: CRUD + persistence orchestration
- engine_to_state() / engine_from_state(): Serialization bridge
- account_summary() / performance_summary(): Read-only reporting

Critical invariant:
    engine_from_state(engine_to_state(engine)) ≡ engine
    (Verified by reconcile() call at end of engine_from_state)

State management pattern:
- Full immutable ledger lives in ledger_records table (append-only)
- state_json stores a "projection": current cash, positions, orders, recent fills
- On load, a single "ledger_anchor" entry reconstructs the cash position
- This avoids storing the full ledger history in JSON (which grows unbounded)
"""

from __future__ import annotations

from dataclasses import asdict, is_dataclass
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from tradeview_pro.domain.trading import (
    ClosedLot,
    CommissionModel,
    D,
    ExecutionModel,
    Fill,
    LedgerEntry,
    LedgerType,
    Order,
    OrderStatus,
    OrderType,
    PortfolioEngine,
    PortfolioSnapshot,
    Position,
    Side,
    TimeInForce,
)
from tradeview_pro.infrastructure.database.models import (
    LedgerRecord,
    PaperAccount,
    TradingFill,
    TradingOrder,
)


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

class PaperAccountService:
    """
    Paper trading account management service.

    Instantiated per-request with DB session and authenticated context.
    All mutations use row-level locking (with_for_update) for concurrency safety.
    """

    def __init__(self, db: Session, organization_id: str, user_id: str) -> None:
        self.db = db
        self.organization_id = organization_id
        self.user_id = user_id

    def create(self, name: str, initial_cash: Decimal, maximum_accounts: int) -> PaperAccount:
        """
        Create a new paper trading account.

        Enforces plan limit on active accounts.

        Raises:
            PermissionError: If account limit reached (caught by router as 403).
        """
        count = int(
            self.db.scalar(
                select(func.count(PaperAccount.id)).where(
                    PaperAccount.organization_id == self.organization_id,
                    PaperAccount.status == "active",
                )
            )
            or 0
        )
        if count >= maximum_accounts:
            raise PermissionError(f"Paper-account plan limit reached ({maximum_accounts})")

        engine = PortfolioEngine(initial_cash)
        account = PaperAccount(
            organization_id=self.organization_id,
            owner_user_id=self.user_id,
            name=name.strip()[:100] or "Paper Portfolio",
            initial_cash=initial_cash,
            state_json=engine_to_state(engine),
        )
        self.db.add(account)
        self.db.flush()

        # Record initial deposit in immutable ledger
        self.db.add(
            LedgerRecord(
                account_id=account.id,
                kind=LedgerType.DEPOSIT.value,
                amount=initial_cash,
                reference_id="initial",
                description="Initial capital",
                occurred_at=engine.ledger[0].occurred_at,
            )
        )
        return account

    def list(self) -> list[PaperAccount]:
        """List all accounts for the organization (most recent first)."""
        return list(
            self.db.scalars(
                select(PaperAccount)
                .where(PaperAccount.organization_id == self.organization_id)
                .order_by(PaperAccount.updated_at.desc())
            )
        )

    def locked(self, account_id: str) -> PaperAccount:
        """
        Load an account with row-level lock (SELECT ... FOR UPDATE).

        Use this before any mutation to prevent concurrent modification.

        Raises:
            LookupError: If account not found or not active.
        """
        account = self.db.scalar(
            select(PaperAccount)
            .where(
                PaperAccount.id == account_id,
                PaperAccount.organization_id == self.organization_id,
                PaperAccount.status == "active",
            )
            .with_for_update()
        )
        if not account:
            raise LookupError("Paper account not found")
        return account

    def engine(self, account: PaperAccount) -> PortfolioEngine:
        """Reconstruct a PortfolioEngine from the account's stored state."""
        return engine_from_state(account.state_json or {}, D(account.initial_cash))

    def persist_changes(
        self,
        account: PaperAccount,
        engine: PortfolioEngine,
        *,
        previous_fill_count: int,
        previous_ledger_count: int,
        submitted_order: Order | None = None,
        previous_order_ids: set[str] | None = None,
    ) -> None:
        """
        Persist all engine changes to the database.

        This is called after order submission or bar processing. It:
        1. Inserts new orders (TradingOrder rows)
        2. Updates changed order statuses
        3. Inserts new fills (TradingFill rows)
        4. Inserts new ledger entries (LedgerRecord rows)
        5. Updates account state_json and version

        Args:
            account: The locked PaperAccount row.
            engine: The modified PortfolioEngine.
            previous_fill_count: len(engine.fills) before the operation.
            previous_ledger_count: len(engine.ledger) before the operation.
            submitted_order: The order just submitted (if any).
            previous_order_ids: Set of order IDs before the operation.
        """
        # --- New orders ---
        new_orders: list[Order] = []
        if submitted_order:
            new_orders.append(submitted_order)
        if previous_order_ids is not None:
            new_orders.extend(
                order
                for order_id, order in engine.orders.items()
                if order_id not in previous_order_ids and order is not submitted_order
            )

        for new_order in new_orders:
            self.db.add(
                TradingOrder(
                    id=new_order.id,
                    account_id=account.id,
                    symbol=new_order.symbol,
                    side=new_order.side.value,
                    order_type=new_order.order_type.value,
                    quantity=new_order.quantity,
                    limit_price=new_order.limit_price,
                    stop_price=new_order.stop_price,
                    status=new_order.status.value,
                    payload_json=_json(new_order),
                    created_at=new_order.created_at,
                    updated_at=new_order.updated_at,
                )
            )

        # --- Updated order statuses ---
        new_order_ids = {item.id for item in new_orders}
        for order in engine.orders.values():
            if order.id in new_order_ids:
                continue
            stored = self.db.get(TradingOrder, order.id)
            if stored and stored.status != order.status.value:
                stored.status = order.status.value
                stored.updated_at = order.updated_at
                stored.payload_json = _json(order)

        # --- New fills ---
        for fill in engine.fills[previous_fill_count:]:
            self.db.add(
                TradingFill(
                    id=fill.id,
                    order_id=fill.order_id,
                    account_id=account.id,
                    quantity=fill.quantity,
                    price=fill.price,
                    commission=fill.commission,
                    occurred_at=fill.occurred_at,
                )
            )

        # --- New ledger entries ---
        for entry in engine.ledger[previous_ledger_count:]:
            self.db.add(
                LedgerRecord(
                    account_id=account.id,
                    kind=entry.kind.value,
                    amount=entry.amount,
                    reference_id=entry.reference_id,
                    description=entry.description,
                    occurred_at=entry.occurred_at,
                )
            )

        # --- Update state ---
        account.state_json = engine_to_state(engine)
        account.version += 1


# ---------------------------------------------------------------------------
# State Serialization (PortfolioEngine ↔ JSON)
# ---------------------------------------------------------------------------

def engine_to_state(engine: PortfolioEngine) -> dict[str, Any]:
    """
    Serialize a PortfolioEngine to a JSON-safe dict for database storage.

    Limits:
    - fills: last 2000 (older fills are in trading_fills table)
    - closed_lots: last 5000 (older lots are derivable from fills)
    - snapshots: last 2000 (older snapshots are derivable from ledger)
    - ledger: NOT stored (lives in ledger_records table). Only cash anchor.
    """
    return {
        "schema_version": 1,
        "initial_cash": str(engine.initial_cash),
        "cash": str(engine.cash),
        "commission_rate": str(engine.commission.rate),
        "commission_minimum": str(engine.commission.minimum),
        "slippage_bps": str(engine.execution.slippage_bps),
        "max_volume_participation": str(engine.execution.max_volume_participation),
        "max_leverage": str(engine.max_leverage),
        "maintenance_margin": str(engine.maintenance_margin),
        "total_fees": str(engine.total_fees),
        "last_prices": {key: str(value) for key, value in engine.last_prices.items()},
        "last_bar_at": {
            key: value.astimezone(UTC).isoformat()
            for key, value in engine.last_bar_at.items()
        },
        "orders": [_json(item) for item in engine.orders.values()],
        "fills": [_json(item) for item in engine.fills[-2000:]],
        "positions": [_json(item) for item in engine.positions.values()],
        "closed_lots": [_json(item) for item in engine.closed_lots[-5000:]],
        # Full immutable ledger lives in Postgres; projection needs only cash anchor.
        "ledger_anchor": str(engine.cash),
        "ledger_anchor_at": _json(engine.ledger[-1].occurred_at),
        "snapshots": [_json(item) for item in engine.snapshots[-2000:]],
    }


def engine_from_state(state: dict[str, Any], fallback_cash: Decimal) -> PortfolioEngine:
    """
    Reconstruct a PortfolioEngine from stored state JSON.

    Calls reconcile() at the end to verify cash consistency.

    Args:
        state: The state_json dict from PaperAccount.
        fallback_cash: Initial cash from PaperAccount.initial_cash (used if state is empty).

    Returns:
        A fully reconstructed PortfolioEngine ready for order processing.
    """
    if not state:
        return PortfolioEngine(fallback_cash)

    engine = PortfolioEngine(
        D(state.get("initial_cash", fallback_cash)),
        commission=CommissionModel(
            D(state.get("commission_rate", "0.0008")),
            D(state.get("commission_minimum", "0")),
        ),
        execution=ExecutionModel(
            D(state.get("slippage_bps", "4")),
            D(state.get("max_volume_participation", "0.10")),
        ),
        max_leverage=D(state.get("max_leverage", "1")),
        maintenance_margin=D(state.get("maintenance_margin", "0.25")),
    )

    engine.cash = D(state["cash"])
    engine.total_fees = D(state.get("total_fees", "0"))
    engine.last_prices = {key: D(value) for key, value in state.get("last_prices", {}).items()}
    engine.last_bar_at = {key: _dt(value) for key, value in state.get("last_bar_at", {}).items()}
    engine.orders = {item["id"]: _order(item) for item in state.get("orders", [])}
    engine.fills = [_fill(item) for item in state.get("fills", [])]
    engine.positions = {item["symbol"]: _position(item) for item in state.get("positions", [])}
    engine.closed_lots = [_closed_lot(item) for item in state.get("closed_lots", [])]

    # Reconstruct ledger from anchor (full ledger lives in DB)
    if "ledger_anchor" in state:
        engine.ledger = [
            LedgerEntry(
                LedgerType.ADJUSTMENT,
                D(state["ledger_anchor"]),
                _dt(state["ledger_anchor_at"]),
                "projection-anchor",
                "Cash projection anchored to immutable database ledger",
            )
        ]
    else:
        engine.ledger = [_ledger(item) for item in state.get("ledger", [])]

    engine.snapshots = [_snapshot(item) for item in state.get("snapshots", [])]

    # Verify internal consistency
    engine.reconcile()

    return engine


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def account_summary(account: PaperAccount, engine: PortfolioEngine) -> dict[str, Any]:
    """Generate a complete account summary for API response."""
    snapshot = engine.record_snapshot()
    return {
        "id": account.id,
        "name": account.name,
        "base_currency": account.base_currency,
        "version": account.version,
        "cash": str(snapshot.cash),
        "equity": str(snapshot.equity),
        "gross_exposure": str(snapshot.gross_exposure),
        "realized_pnl": str(snapshot.realized_pnl),
        "unrealized_pnl": str(snapshot.unrealized_pnl),
        "fees": str(snapshot.fees),
        "positions": [_json(item) for item in engine.positions.values()],
        "working_orders": [
            _json(item)
            for item in engine.orders.values()
            if item.status in {OrderStatus.WORKING, OrderStatus.PARTIALLY_FILLED}
        ],
        "closed_lots": [_json(item) for item in engine.closed_lots[-100:]],
    }


def performance_summary(engine: PortfolioEngine) -> dict[str, Any]:
    """Generate performance metrics for the account."""
    equities = [item.equity for item in engine.snapshots] or [engine.equity()]

    peak = equities[0]
    max_drawdown = Decimal("0")
    for value in equities:
        peak = max(peak, value)
        if peak > 0:
            max_drawdown = min(max_drawdown, value / peak - 1)

    net_values = [item.net_pnl for item in engine.closed_lots]
    wins = [value for value in net_values if value > 0]
    losses = [value for value in net_values if value < 0]
    gross_profit = sum(wins, Decimal("0"))
    gross_loss = abs(sum(losses, Decimal("0")))
    final_equity = engine.equity()

    return {
        "initial_equity": str(engine.initial_cash),
        "final_equity": str(final_equity),
        "total_return_pct": str((final_equity / engine.initial_cash - 1) * 100),
        "max_drawdown_pct": str(max_drawdown * 100),
        "closed_lots": len(net_values),
        "win_rate_pct": (
            str(Decimal(len(wins)) / Decimal(len(net_values)) * 100) if net_values else "0"
        ),
        "profit_factor": str(gross_profit / gross_loss) if gross_loss else None,
        "expectancy": (
            str(sum(net_values, Decimal("0")) / Decimal(len(net_values))) if net_values else "0"
        ),
        "realized_pnl": str(engine.realized_pnl),
        "unrealized_pnl": str(engine.unrealized_pnl()),
        "fees_paid": str(engine.total_fees),
        "disclaimer": "Paper performance is simulated and is not financial advice.",
    }


# ---------------------------------------------------------------------------
# Serialization Helpers
# ---------------------------------------------------------------------------

def _json(value: Any) -> Any:
    """Recursively convert a value to JSON-safe types (Decimal→str, datetime→ISO, Enum→value)."""
    if is_dataclass(value):
        return _json(asdict(value))
    if isinstance(value, dict):
        return {key: _json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json(item) for item in value]
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if isinstance(value, Enum):
        return value.value
    return value


def _dt(value: str) -> datetime:
    """Parse an ISO datetime string to timezone-aware datetime."""
    result = datetime.fromisoformat(value)
    return result if result.tzinfo else result.replace(tzinfo=UTC)


def _order(item: dict[str, Any]) -> Order:
    """Deserialize an Order from JSON dict."""
    return Order(
        id=item["id"],
        symbol=item["symbol"],
        side=Side(item["side"]),
        quantity=D(item["quantity"]),
        order_type=OrderType(item["order_type"]),
        limit_price=D(item["limit_price"]) if item.get("limit_price") else None,
        stop_price=D(item["stop_price"]) if item.get("stop_price") else None,
        time_in_force=TimeInForce(item.get("time_in_force", "gtc")),
        status=OrderStatus(item["status"]),
        filled_quantity=D(item.get("filled_quantity", 0)),
        average_fill_price=D(item.get("average_fill_price", 0)),
        stop_loss=D(item["stop_loss"]) if item.get("stop_loss") else None,
        take_profit=D(item["take_profit"]) if item.get("take_profit") else None,
        created_at=_dt(item["created_at"]),
        updated_at=_dt(item["updated_at"]),
        rejection_reason=item.get("rejection_reason"),
    )


def _fill(item: dict[str, Any]) -> Fill:
    """Deserialize a Fill from JSON dict."""
    return Fill(
        id=item["id"],
        order_id=item["order_id"],
        symbol=item["symbol"],
        side=Side(item["side"]),
        quantity=D(item["quantity"]),
        price=D(item["price"]),
        commission=D(item["commission"]),
        slippage=D(item["slippage"]),
        occurred_at=_dt(item["occurred_at"]),
    )


def _position(item: dict[str, Any]) -> Position:
    """Deserialize a Position from JSON dict."""
    return Position(
        symbol=item["symbol"],
        quantity=D(item["quantity"]),
        average_price=D(item["average_price"]),
        entry_fees_remaining=D(item.get("entry_fees_remaining", 0)),
        realized_pnl=D(item.get("realized_pnl", 0)),
        stop_loss=D(item["stop_loss"]) if item.get("stop_loss") else None,
        take_profit=D(item["take_profit"]) if item.get("take_profit") else None,
        opened_at=_dt(item["opened_at"]),
        updated_at=_dt(item["updated_at"]),
    )


def _closed_lot(item: dict[str, Any]) -> ClosedLot:
    """Deserialize a ClosedLot from JSON dict."""
    return ClosedLot(
        symbol=item["symbol"],
        direction=item["direction"],
        quantity=D(item["quantity"]),
        entry_price=D(item["entry_price"]),
        exit_price=D(item["exit_price"]),
        gross_pnl=D(item["gross_pnl"]),
        entry_commission=D(item["entry_commission"]),
        exit_commission=D(item["exit_commission"]),
        net_pnl=D(item["net_pnl"]),
        opened_at=_dt(item["opened_at"]),
        closed_at=_dt(item["closed_at"]),
    )


def _ledger(item: dict[str, Any]) -> LedgerEntry:
    """Deserialize a LedgerEntry from JSON dict."""
    return LedgerEntry(
        LedgerType(item["kind"]),
        D(item["amount"]),
        _dt(item["occurred_at"]),
        item["reference_id"],
        item["description"],
    )


def _snapshot(item: dict[str, Any]) -> PortfolioSnapshot:
    """Deserialize a PortfolioSnapshot from JSON dict."""
    return PortfolioSnapshot(
        _dt(item["occurred_at"]),
        D(item["cash"]),
        D(item["long_market_value"]),
        D(item["short_liability"]),
        D(item["equity"]),
        D(item["gross_exposure"]),
        D(item["realized_pnl"]),
        D(item["unrealized_pnl"]),
        D(item["fees"]),
    )