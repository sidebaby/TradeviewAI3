"""
Community router: public trade ideas and indicator marketplace.

Endpoints:
- POST /community/ideas — Submit a trade idea (requires verified email)
- GET /community/ideas — List approved public ideas (no auth required — SEO/viral)
- POST /community/marketplace — Submit indicator/strategy (Pro/Elite only)
- GET /community/marketplace — List approved marketplace items (no auth — discovery)

Architecture:
- Public GET endpoints enable SEO indexing and viral sharing
- Submission requires auth + email verification (spam prevention)
- Marketplace requires Pro/Elite (quality gate)
- All submissions start as "pending" moderation (EP-027: admin queue)
- Manifest digest computed with canonical JSON (sort_keys, compact separators)
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from apps.api.dependencies import require_csrf
from tradeview_pro.core.security import normalize_symbol
from tradeview_pro.domain.entitlements import Tier
from tradeview_pro.infrastructure.database.models import MarketplaceItem, PublicIdea
from tradeview_pro.infrastructure.database.session import get_db
from tradeview_pro.services.auth import AuthenticatedSession
from tradeview_pro.services.entitlements import EntitlementService

router = APIRouter(prefix="/community", tags=["community"])


# ---------------------------------------------------------------------------
# Request Models
# ---------------------------------------------------------------------------

class IdeaCreate(BaseModel):
    title: str = Field(min_length=5, max_length=180)
    body: str = Field(min_length=20, max_length=20000)
    symbol: str
    workspace_id: str | None = None


class MarketplaceSubmit(BaseModel):
    name: str = Field(min_length=3, max_length=120)
    version: str = Field(pattern=r"^\d+\.\d+\.\d+$")
    manifest: dict[str, Any]
    source_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    price_cents: int = Field(default=0, ge=0, le=1_000_000)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@router.post("/ideas", status_code=201)
def submit_idea(
    payload: IdeaCreate,
    session: AuthenticatedSession = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """Submit a trade idea for community review. Requires verified email."""
    if not session.user.email_verified_at:
        raise HTTPException(status_code=403, detail="Verified email required to publish")

    item = PublicIdea(
        organization_id=session.organization_id,
        author_user_id=session.user.id,
        workspace_id=payload.workspace_id,
        title=payload.title,
        body=payload.body,
        symbol=normalize_symbol(payload.symbol),
        moderation_status="pending",
        simulation_disclosure=True,
    )
    db.add(item)
    db.flush()
    return {"id": item.id, "moderation_status": item.moderation_status}


@router.get("/ideas")
def ideas(db: Session = Depends(get_db)) -> dict[str, object]:
    """
    List approved public ideas. No authentication required.

    This endpoint is public for SEO indexing and viral sharing.
    Returns most recent 100 approved ideas.
    """
    items = db.scalars(
        select(PublicIdea)
        .where(
            PublicIdea.moderation_status == "approved",
            PublicIdea.visibility == "public",
        )
        .order_by(PublicIdea.created_at.desc())
        .limit(100)
    )
    return {
        "items": [
            {
                "id": item.id,
                "title": item.title,
                "body": item.body,
                "symbol": item.symbol,
                "author_user_id": item.author_user_id,
                "created_at": item.created_at,
                "simulation_disclosure": item.simulation_disclosure,
            }
            for item in items
        ]
    }


@router.post("/marketplace", status_code=201)
def submit_marketplace_item(
    payload: MarketplaceSubmit,
    session: AuthenticatedSession = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """
    Submit an indicator/strategy to the marketplace. Requires Pro or Elite.

    The manifest is hashed with canonical JSON (sorted keys, compact separators)
    to produce a verifiable digest. This ensures the published manifest matches
    what was submitted.
    """
    tier = EntitlementService(db, session.organization_id, session.user.id).current().tier
    if tier is Tier.FREE:
        raise HTTPException(
            status_code=403,
            detail="Pro or Elite is required to publish",
            headers={"X-Upgrade-Hint": "Upgrade to Pro to publish on the marketplace"},
        )

    # Canonical JSON digest (sorted keys, no whitespace)
    canonical = json.dumps(payload.manifest, sort_keys=True, separators=(",", ":"))
    manifest_digest = hashlib.sha256(canonical.encode()).hexdigest()

    item = MarketplaceItem(
        publisher_user_id=session.user.id,
        name=payload.name,
        version=payload.version,
        manifest_json={**payload.manifest, "manifest_digest": manifest_digest},
        source_digest=payload.source_digest,
        price_cents=payload.price_cents,
        review_status="pending",
        is_active=False,
    )
    db.add(item)
    db.flush()
    return {"id": item.id, "review_status": item.review_status}


@router.get("/marketplace")
def marketplace(db: Session = Depends(get_db)) -> dict[str, object]:
    """
    List approved marketplace items. No authentication required.

    Public for discovery and SEO. Returns most recent 100 approved items.
    """
    items = db.scalars(
        select(MarketplaceItem)
        .where(
            MarketplaceItem.review_status == "approved",
            MarketplaceItem.is_active.is_(True),
        )
        .order_by(MarketplaceItem.created_at.desc())
        .limit(100)
    )
    return {
        "items": [
            {
                "id": item.id,
                "name": item.name,
                "version": item.version,
                "manifest": item.manifest_json,
                "source_digest": item.source_digest,
                "price_cents": item.price_cents,
            }
            for item in items
        ]
    }