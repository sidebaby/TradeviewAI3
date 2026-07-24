from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from tradeview_pro.core.security import (
    SecurityValidationError,
    normalize_symbol,
    normalize_username,
    token_digest,
    validate_password,
)
from tradeview_pro.domain.entitlements import Tier, entitlements_for
from tradeview_pro.services.alerts import evaluate_alert


def test_no_launch_bypass_and_explicit_plan_limits():
    free = entitlements_for(Tier.FREE)
    pro = entitlements_for(Tier.PRO)
    elite = entitlements_for(Tier.ELITE)
    assert free.active_alerts < pro.active_alerts < elite.active_alerts
    assert not free.webhooks and pro.webhooks and elite.api_access


def test_password_username_and_symbol_validation():
    validate_password("Correct-Horse-7-Battery")
    assert normalize_username(" Alice_9 ") == "alice_9"
    assert normalize_symbol(" btc-usd ") == "BTC-USD"
    for value in ("../../etc/passwd", "AAPL<script>", ""):
        with pytest.raises(SecurityValidationError):
            normalize_symbol(value)
    with pytest.raises(SecurityValidationError):
        validate_password("demo123")


def test_tokens_are_peppered_and_not_stored_raw():
    assert token_digest("same", "pepper-a") != token_digest("same", "pepper-b")
    assert token_digest("secret", "pepper") != "secret"


def test_crossing_alert_fires_once_on_transition():
    rule = SimpleNamespace(
        id="r1",
        condition="crosses_above",
        threshold=100,
        last_observed=99,
        last_triggered_at=None,
        cooldown_seconds=300,
    )
    now = datetime(2026, 1, 1, tzinfo=UTC)
    result = evaluate_alert(rule, Decimal("101"), now)
    assert result.fired and result.deduplication_key
    assert not evaluate_alert(rule, Decimal("102"), now).fired
