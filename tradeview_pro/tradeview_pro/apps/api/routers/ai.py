"""
AI research router: governed market research with citation enforcement.

Single endpoint: POST /api/v1/ai/research

Rate limiting:
- Single authoritative check via EntitlementService.consume_daily() (calendar day)
- REMOVED: Duplicate Redis limiter that used a 90000s (~25h) window
  (inconsistent with calendar-day semantics, caused user confusion)

Architecture:
- Market data fetched async (non-blocking)
- LLM call runs in thread pool (blocking SDK call → asyncio.to_thread)
- AI generation uses a fresh DB session (thread-safe, independent of request session)
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from apps.api.dependencies import get_market_service, require_csrf
from tradeview_pro.core.config import get_settings
from tradeview_pro.core.security import normalize_symbol
from tradeview_pro.infrastructure.database.session import SessionFactory, get_db
from tradeview_pro.infrastructure.market_data.base import MarketDataRequest, ProviderError
from tradeview_pro.infrastructure.market_data.service import MarketDataService
from tradeview_pro.services.ai_governance import (
    AIUnavailable,
    GovernedAIService,
    ResearchSource,
    UnsafePrompt,
)
from tradeview_pro.services.auth import AuthenticatedSession
from tradeview_pro.services.entitlements import EntitlementService

router = APIRouter(prefix="/ai", tags=["ai-research"])


# ---------------------------------------------------------------------------
# Request Models
# ---------------------------------------------------------------------------

class ResearchRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    symbol: str = Field(min_length=1, max_length=20)
    interval: str = Field(default="1d", max_length=12)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@router.post("/research")
async def research(
    payload: ResearchRequest,
    session: AuthenticatedSession = Depends(require_csrf),
    db: Session = Depends(get_db),
    market: MarketDataService = Depends(get_market_service),
) -> dict[str, object]:
    """
    AI-powered market research with citation enforcement.

    Rate limited by plan (single authoritative check):
    - Free: 5/day
    - Pro: 200/day
    - Elite: 2000/day
    """
    entitlements = EntitlementService(db, session.organization_id, session.user.id)
    plan = entitlements.current()

    # Single authoritative rate limit check (DB-based, calendar day)
    try:
        entitlements.consume_daily("ai_research", plan.ai_questions_daily)
    except PermissionError as exc:
        raise HTTPException(
            status_code=429,
            detail=str(exc),
            headers={
                "X-Upgrade-Hint": f"Daily AI limit reached ({plan.ai_questions_daily}). Pro gets 200/day.",
                "Retry-After": "3600",
            },
        ) from exc

    # Fetch market data
    symbol = normalize_symbol(payload.symbol)
    now = datetime.now(UTC)

    try:
        data = await market.fetch(
            MarketDataRequest(symbol, payload.interval, now - timedelta(days=365), now)
        )
    except ProviderError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    # Prepare source for AI context (last 80 bars)
    bars = data.bars[-80:]
    source_id = f"market:{data.provider}:{symbol}:{int(data.fetched_at.timestamp())}"
    source = ResearchSource(
        source_id=source_id,
        label=f"{symbol} OHLCV from {data.provider}",
        payload={
            "provider": data.provider,
            "fetched_at": data.fetched_at.isoformat(),
            "is_delayed": data.is_delayed,
            "license_notice": data.license_notice,
            "bars": [item.as_json() for item in bars],
        },
    )

    # Generate AI response in thread (blocking LLM call)
    try:
        result = await asyncio.to_thread(
            _generate_with_fresh_session,
            session.organization_id,
            session.user.id,
            payload.question,
            [source],
        )
    except UnsafePrompt as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AIUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    return result.model_dump(mode="json")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _generate_with_fresh_session(
    organization_id: str,
    user_id: str,
    question: str,
    sources: list[ResearchSource],
):
    """Run AI generation with a dedicated DB session (thread-safe)."""
    with SessionFactory() as db:
        try:
            result = GovernedAIService(db, get_settings()).research(
                organization_id=organization_id,
                user_id=user_id,
                question=question,
                sources=sources,
            )
            db.commit()
            return result
        except Exception:
            db.rollback()
            raise