"""
Plan entitlements: tier definitions and feature limits.

This module defines the commercial structure of the platform.
Every gated feature checks entitlements through this layer.

Architecture:
- Pure data definitions (no I/O, no database)
- Immutable frozen dataclasses
- Tier enum is the single source of truth for plan names
- PLAN_ENTITLEMENTS is the authoritative limit table

Business logic:
- Free: Accessibility tier. Enough to experience value, limited enough to convert.
- Pro: Active trader tier. Real-time data, webhooks, optimization.
- Elite: Power user tier. API access, maximum limits, all features.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class Tier(StrEnum):
    """Subscription tier. String enum for JSON serialization compatibility."""
    FREE = "free"
    PRO = "pro"
    ELITE = "elite"


class PlanLimitError(PermissionError):
    """
    Raised when a user exceeds their plan's feature limit.

    Inherits from PermissionError for backward compatibility with existing
    `except PermissionError` handlers in routers. Provides structured context
    for upgrade prompts.

    Usage:
        try:
            require_limit(current=5, maximum=5, feature="Active alerts")
        except PlanLimitError as exc:
            # exc.feature → "Active alerts"
            # exc.current → 5
            # exc.maximum → 5
            # exc.upgrade_hint → "Upgrade to Pro for 50 active alerts"
    """

    def __init__(self, feature: str, current: int, maximum: int, upgrade_hint: str = "") -> None:
        self.feature = feature
        self.current = current
        self.maximum = maximum
        self.upgrade_hint = upgrade_hint or f"Upgrade for more {feature.lower()}"
        super().__init__(f"{feature} limit reached ({current}/{maximum})")


@dataclass(frozen=True, slots=True)
class Entitlements:
    """
    Immutable feature limits for a subscription tier.

    All integer fields are maximums (inclusive).
    Boolean fields are feature flags (True = unlocked).
    """
    tier: Tier
    workspaces: int
    active_alerts: int
    watchlist_symbols: int
    ai_questions_daily: int
    backtests_daily: int
    paper_accounts: int
    collaborators: int
    webhooks: bool
    optimization: bool
    api_access: bool
    real_time_data: bool


# ---------------------------------------------------------------------------
# Plan Definitions (Authoritative Limit Table)
# ---------------------------------------------------------------------------

PLAN_ENTITLEMENTS: dict[Tier, Entitlements] = {
    Tier.FREE: Entitlements(
        tier=Tier.FREE,
        workspaces=1,
        active_alerts=3,
        watchlist_symbols=20,
        ai_questions_daily=5,
        backtests_daily=5,
        paper_accounts=1,
        collaborators=0,
        webhooks=False,
        optimization=False,
        api_access=False,
        real_time_data=False,
    ),
    Tier.PRO: Entitlements(
        tier=Tier.PRO,
        workspaces=25,
        active_alerts=50,
        watchlist_symbols=250,
        ai_questions_daily=200,
        backtests_daily=100,
        paper_accounts=5,
        collaborators=3,
        webhooks=True,
        optimization=True,
        api_access=False,
        real_time_data=True,
    ),
    Tier.ELITE: Entitlements(
        tier=Tier.ELITE,
        workspaces=500,
        active_alerts=250,
        watchlist_symbols=2_000,
        ai_questions_daily=2_000,
        backtests_daily=1_000,
        paper_accounts=25,
        collaborators=25,
        webhooks=True,
        optimization=True,
        api_access=True,
        real_time_data=True,
    ),
}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def entitlements_for(tier: Tier | str) -> Entitlements:
    """
    Look up entitlements for a tier.

    Accepts Tier enum or string ("free", "pro", "elite").
    Raises KeyError if tier is unknown.
    """
    return PLAN_ENTITLEMENTS[Tier(tier)]


def require_limit(current: int, maximum: int, feature: str) -> None:
    """
    Assert that current usage is below the plan maximum.

    Raises:
        PlanLimitError: If current >= maximum.

    Backward compatible: PlanLimitError inherits from PermissionError,
    so existing `except PermissionError` handlers still catch it.
    """
    if current >= maximum:
        raise PlanLimitError(feature=feature, current=current, maximum=maximum)