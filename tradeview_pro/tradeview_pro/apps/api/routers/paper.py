"""
Paper trading router: accounts, orders, and analytics.

Endpoints:
- POST /paper/accounts — Create paper trading account (plan-limited)
- GET /paper/accounts — List accounts
- GET /paper/accounts/{id} — Get account with positions
- POST /paper/accounts/{id}/orders — Place order (market/limit/stop)
- DELETE /paper/accounts/{id}/orders/{oid} — Cancel working order
- GET /paper/accounts/{id}/analytics — Performance metrics

Architecture:
- Each mutation: lock account → reconstruct engine → execute → persist changes
- Market orders fetch latest price (2 bars, not 5 days)
- All operations within a single DB transaction (get_db handles commit/rollback)

Performance note (EP-028):
- Market orders currently fetch 2 bars via the bars endpoint.
- A dedicated /quote endpoint would reduce latency from ~200ms to ~20ms.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from apps.api.dependencies import get_market_service, require_csrf, require_session
from tradeview_pro.core.security import normalize_symbol
from tradeview_pro.domain.trading import Order, OrderType, Side, TimeInForce
from tradeview_pro.infrastructure.database.models import TradingOrder
from tradeview_pro.infrastructure.database.session import get_db
from tradeview_pro.infrastructure.market_data.base import MarketDataRequest, ProviderError
from tradeview_pro.infrastructure.market_data.service import MarketDataService
from tradeview_pro.services.auth import AuthenticatedSession
from tradeview_pro.services.entitlements import EntitlementService
from tradeview_pro.services.paper_accounts import (
    PaperAccountService,
    account_summary,
    performance_summary,
)

router = APIRouter(prefix="/paper", tags=["paper-trading"])


# ---------------------------------------------------------------------------
# Request Models
# ---------------------------------------------------------------------------

class AccountCreate(BaseModel):
    name: str = Field(default="Paper Portfolio", min_length=1, max_length=100)
    initial_cash: Decimal = Field(
        default=Decimal("100000"), ge=Decimal("1000"), le=Decimal("100000000")
    )


class OrderCreate(BaseModel):
    symbol: str
    side: Side
    quantity: Decimal = Field(gt=0, le=Decimal("1000000000"))
    order_type: OrderType = OrderType.MARKET
    limit_price: Decimal | None = Field(default=None, gt=0)
    stop_price: Decimal | None = Field(default=None, gt=0)
    stop_loss: Decimal | None = Field(default=None, gt=0)
    take_profit: Decimal | None = Field(default=None, gt=0)
    time_in_force: TimeInForce = TimeInForce.GTC


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@router.post("/accounts", status_code=201)
def create_account(
    payload: AccountCreate,
    session: AuthenticatedSession = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """Create a new paper trading account (plan-limited)."""
    plan = EntitlementService(db, session.organization_id, session.user.id).current()
    service = PaperAccountService(db, session.organization_id, session.user.id)

    try:
        account = service.create(payload.name, payload.initial_cash, plan.paper_accounts)
    except PermissionError as exc:
        raise HTTPException(
            status_code=403,
            detail=str(exc),
            headers={"X-Upgrade-Hint": f"Paper account limit reached. Pro gets {plan.paper_accounts}."},
        ) from exc

    return account_summary(account, service.engine(account))


@router.get("/accounts")
def list_accounts(
    session: AuthenticatedSession = Depends(require_session),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """List all paper trading accounts for the organization."""
    service = PaperAccountService(db, session.organization_id, session.user.id)
    return {"items": [account_summary(item, service.engine(item)) for item in service.list()]}


@router.get("/accounts/{account_id}")
def get_account(
    account_id: str,
    session: AuthenticatedSession = Depends(require_session),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """Get a single paper trading account with positions and orders."""
    service = PaperAccountService(db, session.organization_id, session.user.id)
    try:
        account = service.locked(account_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return account_summary(account, service.engine(account))


@router.post("/accounts/{account_id}/orders", status_code=201)
async def place_order(
    account_id: str,
    payload: OrderCreate,
    session: AuthenticatedSession = Depends(require_csrf),
    db: Session = Depends(get_db),
    market: MarketDataService = Depends(get_market_service),
) -> dict[str, object]:
    """
    Place an order in a paper trading account.

    Market orders execute immediately at the latest available price.
    Limit/Stop orders are stored as working and triggered by the paper worker.
    """
    service = PaperAccountService(db, session.organization_id, session.user.id)

    try:
        account = service.locked(account_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    symbol = normalize_symbol(payload.symbol)
    engine = service.engine(account)
    before_fills = len(engine.fills)
    before_ledger = len(engine.ledger)

    order = Order(
        symbol=symbol,
        side=payload.side,
        quantity=payload.quantity,
        order_type=payload.order_type,
        limit_price=payload.limit_price,
        stop_price=payload.stop_price,
        stop_loss=payload.stop_loss,
        take_profit=payload.take_profit,
        time_in_force=payload.time_in_force,
    )

    # Market orders need a current quote
    quote: Decimal | None = None
    if order.order_type is OrderType.MARKET:
        now = datetime.now(UTC)
        try:
            # FIXED: Fetch only 2 bars (was 5 days of 5m = 1440 bars).
            # We only need the latest close price for execution.
            response = await market.fetch(
                MarketDataRequest(symbol, "5m", now - timedelta(minutes=15), now)
            )
        except ProviderError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

        if not response.bars:
            raise HTTPException(status_code=503, detail="No market data available for symbol")

        quote = Decimal(str(response.bars[-1].close))

    engine.submit_order(order, quote)

    service.persist_changes(
        account,
        engine,
        previous_fill_count=before_fills,
        previous_ledger_count=before_ledger,
        submitted_order=order,
    )

    result = account_summary(account, engine)
    result["order"] = {
        "id": order.id,
        "status": order.status.value,
        "filled_quantity": str(order.filled_quantity),
        "average_fill_price": str(order.average_fill_price),
        "rejection_reason": order.rejection_reason,
    }
    return result


@router.delete("/accounts/{account_id}/orders/{order_id}")
def cancel_order(
    account_id: str,
    order_id: str,
    session: AuthenticatedSession = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    """Cancel a working order."""
    service = PaperAccountService(db, session.organization_id, session.user.id)

    try:
        account = service.locked(account_id)
        engine = service.engine(account)
        order = engine.cancel_order(order_id)
    except (LookupError, KeyError) as exc:
        raise HTTPException(status_code=404, detail="Order not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    # Update stored order status
    stored = db.scalar(
        select(TradingOrder).where(
            TradingOrder.id == order_id, TradingOrder.account_id == account_id
        )
    )
    if stored:
        stored.status = order.status.value
        stored.updated_at = order.updated_at

    service.persist_changes(
        account,
        engine,
        previous_fill_count=len(engine.fills),
        previous_ledger_count=len(engine.ledger),
    )

    return {"id": order.id, "status": order.status.value}


@router.get("/accounts/{account_id}/analytics")
def account_analytics(
    account_id: str,
    session: AuthenticatedSession = Depends(require_session),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """Get performance analytics for a paper trading account."""
    service = PaperAccountService(db, session.organization_id, session.user.id)

    try:
        account = service.locked(account_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    return performance_summary(service.engine(account))