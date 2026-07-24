"""
Entitlement service: plan lookup, usage tracking, and limit enforcement.

This service is the commercial gate of the platform. Every gated feature
(alerts, AI queries, backtests, paper accounts) checks entitlements through
this service before allowing the operation.

Architecture:
- Stateless orchestrator: receives a DB session, performs queries, returns
- No business rules (those live in domain/entitlements.py)
- No HTTP concerns (those live in routers)
- Commit/rollback handled by the get_db() dependency

Usage pattern (in routers):
    entitlements = EntitlementService(db, session.organization_id, session.user.id)
    plan = entitlements.current()
    entitlements.consume_daily("backtest", plan.backtests_daily)  # raises PlanLimitError
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from tradeview_pro.domain.entitlements import (
    Entitlements,
    PlanLimitError,
    Tier,
    entitlements_for,
    require_limit,
)
from tradeview_pro.infrastructure.database.models import Subscription, UsageEvent


class EntitlementService:
    """
    Plan lookup and usage tracking service.

    Instantiated per-request with the current DB session and authenticated
    user/org context. All methods operate within the request's transaction.

    Thread safety: Not thread-safe (holds a DB session). One instance per request.
    """

    def __init__(self, db: Session, organization_id: str, user_id: str) -> None:
        """
        Initialize with request-scoped context.

        Args:
            db: Active database session (from get_db() dependency).
            organization_id: The authenticated user's organization.
            user_id: The authenticated user's ID (for usage attribution).
        """
        self.db = db
        self.organization_id = organization_id
        self.user_id = user_id

    def current(self) -> Entitlements:
        """
        Look up the organization's current plan entitlements.

        Logic:
        1. Find the organization's subscription row
        2. If subscription exists and status is active/trialing → use its tier
        3. Otherwise → default to FREE

        Returns:
            Entitlements dataclass with all plan limits.

        Note:
            This does NOT check expiration (current_period_end). Stripe webhooks
            handle status transitions. If a payment fails, Stripe sends
            customer.subscription.updated with status="past_due" or "canceled",
            which downgrades the tier.
        """
        subscription = self.db.scalar(
            select(Subscription).where(
                Subscription.organization_id == self.organization_id
            )
        )
        tier = Tier.FREE
        if subscription and subscription.status in {"active", "trialing"}:
            tier = Tier(subscription.tier)
        return entitlements_for(tier)

    def daily_usage(self, feature: str) -> int:
        """
        Count today's usage of a feature for this organization.

        Uses calendar-day window (UTC midnight to now). This means:
        - A user at 23:59 UTC has 1 minute left in their daily quota
        - A user at 00:01 UTC has a fresh quota

        Args:
            feature: Feature identifier (e.g., "ai_research", "backtest", "alert")

        Returns:
            Total quantity consumed today (sum of UsageEvent.quantity).
        """
        start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        return int(
            self.db.scalar(
                select(func.coalesce(func.sum(UsageEvent.quantity), 0)).where(
                    UsageEvent.organization_id == self.organization_id,
                    UsageEvent.feature == feature,
                    UsageEvent.created_at >= start,
                )
            )
            or 0
        )

    def consume_daily(self, feature: str, maximum: int, quantity: int = 1) -> None:
        """
        Check limit and record usage atomically.

        This is the primary gating method. Call BEFORE performing the gated operation.

        Args:
            feature: Feature identifier.
            maximum: Plan limit (from Entitlements).
            quantity: Units to consume (default 1).

        Raises:
            PlanLimitError: If current usage >= maximum.
                Inherits from PermissionError for backward compatibility with
                existing `except PermissionError` handlers in routers.

        Side effect:
            Adds a UsageEvent row (committed by get_db() on request success).
            If the request fails after this call, the rollback removes the event.
        """
        require_limit(self.daily_usage(feature), maximum, feature)
        self.db.add(
            UsageEvent(
                organization_id=self.organization_id,
                user_id=self.user_id,
                feature=feature,
                quantity=quantity,
            )
        )