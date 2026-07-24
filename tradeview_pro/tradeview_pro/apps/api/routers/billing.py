"""
Billing router: Stripe Checkout, Customer Portal, and webhook processing.

Endpoints:
- POST /billing/checkout — Create Stripe Checkout session (requires CSRF)
- POST /billing/portal — Create Stripe Customer Portal session (requires CSRF)
- POST /billing/webhook — Stripe webhook receiver (no auth, signature-verified)

Security:
- Webhook signature verified by Stripe SDK
- Body size limited to 1MB
- Idempotent processing (duplicate events safely ignored)
- Checkout/portal require authenticated session + CSRF
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from apps.api.dependencies import require_csrf
from tradeview_pro.core.config import get_settings
from tradeview_pro.domain.entitlements import Tier
from tradeview_pro.infrastructure.database.session import get_db
from tradeview_pro.services.auth import AuthenticatedSession
from tradeview_pro.services.billing import BillingService, BillingUnavailable

router = APIRouter(prefix="/billing", tags=["billing"])


# ---------------------------------------------------------------------------
# Request Models
# ---------------------------------------------------------------------------

class CheckoutRequest(BaseModel):
    tier: Tier


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@router.post("/checkout")
def checkout(
    payload: CheckoutRequest,
    session: AuthenticatedSession = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    """Create a Stripe Checkout session for plan upgrade."""
    try:
        url = BillingService(db, get_settings()).create_checkout(
            session.organization_id,
            session.user.email,
            payload.tier,
        )
    except BillingUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return {"checkout_url": url}


@router.post("/portal")
def portal(
    session: AuthenticatedSession = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    """Create a Stripe Customer Portal session (manage subscription)."""
    try:
        portal_url = BillingService(db, get_settings()).create_portal(session.organization_id)
        return {"portal_url": portal_url}
    except BillingUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/webhook", include_in_schema=False)
async def webhook(
    request: Request,
    stripe_signature: str = Header(alias="Stripe-Signature"),
    db: Session = Depends(get_db),
) -> dict[str, bool]:
    """
    Stripe webhook endpoint.

    Security:
    - Signature verification via Stripe SDK
    - Body size limit (1MB)
    - Idempotent processing (duplicate events are safe)
    """
    payload = await request.body()

    # Body size guard
    if len(payload) > 1_000_000:
        raise HTTPException(status_code=413, detail="Webhook payload too large")

    try:
        processed = BillingService(db, get_settings()).process_webhook(payload, stripe_signature)
    except BillingUnavailable as exc:
        raise HTTPException(status_code=503, detail="Billing service unavailable") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid billing webhook") from exc

    return {"processed": processed}