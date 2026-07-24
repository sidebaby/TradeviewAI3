"""
Alert router: price alert CRUD and event history.

All endpoints are under /api/v1/alerts. Create/update/delete require CSRF.
List/read require session authentication.

Conversion optimization:
- 403 responses include X-Upgrade-Hint header with contextual upgrade message
- Frontend displays a non-intrusive toast when this header is present
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from apps.api.dependencies import require_csrf, require_session
from tradeview_pro.core.config import get_settings
from tradeview_pro.core.crypto import SecretCipher
from tradeview_pro.core.security import normalize_symbol, validate_public_webhook_url
from tradeview_pro.infrastructure.database.models import AlertEvent, AlertRule
from tradeview_pro.infrastructure.database.session import get_db
from tradeview_pro.services.auth import AuthenticatedSession
from tradeview_pro.services.entitlements import EntitlementService

router = APIRouter(prefix="/alerts", tags=["alerts"])


# ---------------------------------------------------------------------------
# Request Models
# ---------------------------------------------------------------------------

class AlertCreate(BaseModel):
    symbol: str = Field(min_length=1, max_length=20)
    condition: Literal["above", "below", "crosses_above", "crosses_below"]
    threshold: float = Field(gt=0)
    channel: Literal["in_app", "email", "telegram", "webhook"] = "in_app"
    destination: str | None = Field(default=None, max_length=2048)
    cooldown_seconds: int = Field(default=300, ge=30, le=604800)


class AlertUpdate(BaseModel):
    is_active: bool


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _serialize(rule: AlertRule) -> dict[str, object]:
    return {
        "id": rule.id,
        "symbol": rule.symbol,
        "condition": rule.condition,
        "threshold": float(rule.threshold),
        "channel": rule.channel,
        "cooldown_seconds": rule.cooldown_seconds,
        "is_active": rule.is_active,
        "last_observed": float(rule.last_observed) if rule.last_observed is not None else None,
        "last_triggered_at": rule.last_triggered_at,
    }


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@router.post("", status_code=201)
def create_alert(
    payload: AlertCreate,
    session: AuthenticatedSession = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """Create a new price alert."""
    plan = EntitlementService(db, session.organization_id, session.user.id).current()

    # Check active alert limit
    count = int(
        db.scalar(
            select(func.count(AlertRule.id)).where(
                AlertRule.organization_id == session.organization_id,
                AlertRule.is_active.is_(True),
            )
        )
        or 0
    )
    if count >= plan.active_alerts:
        raise HTTPException(
            status_code=403,
            detail=f"Active alert limit reached ({plan.active_alerts}). Upgrade for more.",
            headers={"X-Upgrade-Hint": f"You have {count}/{plan.active_alerts} alerts. Pro gets 50."},
        )

    # Channel-specific validation
    if payload.channel == "webhook":
        if not plan.webhooks:
            raise HTTPException(
                status_code=403,
                detail="Webhook alerts require Pro or Elite",
                headers={"X-Upgrade-Hint": "Upgrade to Pro to unlock webhook alerts"},
            )
        if not payload.destination:
            raise HTTPException(status_code=422, detail="Webhook destination URL is required")
        validate_public_webhook_url(payload.destination)

    if payload.channel in {"email", "telegram"} and not payload.destination:
        raise HTTPException(status_code=422, detail="Channel destination is required")

    # Encrypt destination at rest
    encrypted = None
    if payload.destination:
        encrypted = SecretCipher(get_settings().app_secret.get_secret_value()).encrypt(
            payload.destination
        )

    rule = AlertRule(
        organization_id=session.organization_id,
        owner_user_id=session.user.id,
        symbol=normalize_symbol(payload.symbol),
        condition=payload.condition,
        threshold=payload.threshold,
        channel=payload.channel,
        destination_encrypted=encrypted,
        cooldown_seconds=payload.cooldown_seconds,
    )
    db.add(rule)
    db.flush()
    return _serialize(rule)


@router.get("")
def list_alerts(
    session: AuthenticatedSession = Depends(require_session),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """List all alerts for the organization."""
    items = db.scalars(
        select(AlertRule)
        .where(AlertRule.organization_id == session.organization_id)
        .order_by(AlertRule.created_at.desc())
    )
    return {"items": [_serialize(item) for item in items]}


@router.patch("/{alert_id}")
def update_alert(
    alert_id: str,
    payload: AlertUpdate,
    session: AuthenticatedSession = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """Toggle alert active/inactive."""
    rule = db.scalar(
        select(AlertRule)
        .where(AlertRule.id == alert_id, AlertRule.organization_id == session.organization_id)
        .with_for_update()
    )
    if not rule:
        raise HTTPException(status_code=404, detail="Alert not found")
    rule.is_active = payload.is_active
    return _serialize(rule)


@router.delete("/{alert_id}", status_code=204)
def delete_alert(
    alert_id: str,
    session: AuthenticatedSession = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> None:
    """Delete an alert."""
    rule = db.scalar(
        select(AlertRule).where(
            AlertRule.id == alert_id,
            AlertRule.organization_id == session.organization_id,
        )
    )
    if not rule:
        raise HTTPException(status_code=404, detail="Alert not found")
    db.delete(rule)


@router.get("/events")
def list_events(
    session: AuthenticatedSession = Depends(require_session),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """List recent alert trigger events (last 100)."""
    events = db.execute(
        select(AlertEvent, AlertRule)
        .join(AlertRule, AlertEvent.rule_id == AlertRule.id)
        .where(AlertRule.organization_id == session.organization_id)
        .order_by(AlertEvent.occurred_at.desc())
        .limit(100)
    )
    return {
        "items": [
            {
                "id": event.id,
                "rule_id": event.rule_id,
                "symbol": rule.symbol,
                "observed_value": float(event.observed_value),
                "occurred_at": event.occurred_at,
                "status": event.status,
            }
            for event, rule in events
        ]
    }