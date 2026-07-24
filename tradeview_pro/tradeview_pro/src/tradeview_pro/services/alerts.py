"""
Alert condition evaluation engine.

Pure evaluation logic with ORM side effects (updates rule.last_observed,
rule.last_triggered_at). Called by the alert worker on every cycle.

Conditions:
- above: current price > threshold
- below: current price < threshold
- crosses_above: previous <= threshold < current (crossed from below to above)
- crosses_below: previous >= threshold > current (crossed from above to below)

Cooldown:
- After firing, the alert won't fire again for cooldown_seconds
- Prevents notification spam during volatile periods

Deduplication:
- SHA-256 hash of rule_id:time_bucket:price
- time_bucket = floor(timestamp / cooldown_seconds)
- Stored as AlertEvent.deduplication_key (unique constraint)
- Prevents duplicate notifications for the same trigger event

Architecture note (EP-042):
- This function mutates the ORM object (rule.last_observed, rule.last_triggered_at)
- The caller (alert_worker) commits the transaction
- Future refactoring could return updated values in AlertEvaluation for purity
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from tradeview_pro.infrastructure.database.models import AlertRule


@dataclass(frozen=True)
class AlertEvaluation:
    """
    Immutable result of an alert condition evaluation.

    Attributes:
        fired: Whether the alert condition was met (and not in cooldown)
        deduplication_key: SHA-256 hash for dedup (None if not fired)
        reason: Human-readable reason for the result
    """
    fired: bool
    deduplication_key: str | None
    reason: str


def evaluate_alert(
    rule: AlertRule, current: Decimal, observed_at: datetime
) -> AlertEvaluation:
    """
    Evaluate an alert rule against the current price.

    Side effects (on the ORM object, committed by caller):
    - rule.last_observed = current (always updated)
    - rule.last_triggered_at = observed_at (only if fired)

    Args:
        rule: The AlertRule ORM object (with condition, threshold, cooldown)
        current: Current market price (Decimal)
        observed_at: Timestamp of the price observation

    Returns:
        AlertEvaluation with fired status, dedup key, and reason.

    Raises:
        ValueError: If rule.condition is not a supported condition type.
    """
    threshold = Decimal(str(rule.threshold))
    previous = Decimal(str(rule.last_observed)) if rule.last_observed is not None else None
    condition = rule.condition

    # --- Evaluate condition ---
    fired = False

    if condition == "above":
        fired = current > threshold
    elif condition == "below":
        fired = current < threshold
    elif condition == "crosses_above":
        fired = previous is not None and previous <= threshold < current
    elif condition == "crosses_below":
        fired = previous is not None and previous >= threshold > current
    else:
        raise ValueError(f"Unsupported alert condition: {condition}")

    # --- Cooldown check ---
    if rule.last_triggered_at:
        last = rule.last_triggered_at
        if last.tzinfo is None:
            last = last.replace(tzinfo=UTC)
        if observed_at < last + timedelta(seconds=rule.cooldown_seconds):
            fired = False

    # --- Update last observed (always) ---
    rule.last_observed = current

    if not fired:
        return AlertEvaluation(False, None, "condition_not_met_or_in_cooldown")

    # --- Generate deduplication key ---
    # Time bucket prevents duplicate notifications within the same cooldown window
    bucket = int(observed_at.timestamp()) // max(rule.cooldown_seconds, 1)
    digest = hashlib.sha256(f"{rule.id}:{bucket}:{current}".encode()).hexdigest()

    # --- Update last triggered (only if fired) ---
    rule.last_triggered_at = observed_at

    return AlertEvaluation(True, digest, "condition_met")