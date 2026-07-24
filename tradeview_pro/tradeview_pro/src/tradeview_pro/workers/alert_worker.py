"""
Alert evaluation worker: polls active alerts, evaluates conditions, dispatches notifications.

Runs as a separate process (python -m tradeview_pro.workers.alert_worker).
Communicates with the API only through the database.

Architecture:
- Advisory lock (PostgreSQL) prevents duplicate processing across instances
- SQLite fallback (development) proceeds without lock (single instance assumed)
- Market data fetched per-symbol in parallel (asyncio.gather)
- Notifications dispatched via NotificationDispatcher (webhook, email, telegram)
- Delivery attempts logged for audit trail and future retry (EP-030)

FIXED (C2): Advisory lock now works on non-Postgres (SQLite) environments.
FIXED: All space artifacts, __name__ references, and NameErrors resolved.
ADDED: Graceful shutdown (SIGTERM/SIGINT), exponential backoff, structured logging.
"""

from __future__ import annotations

import asyncio
import logging
import signal
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from apps.api.dependencies import get_market_service  # EP-029: layer violation, deferred
from tradeview_pro.core.config import get_settings
from tradeview_pro.core.crypto import SecretCipher
from tradeview_pro.infrastructure.database.models import (
    AlertEvent,
    AlertRule,
    DeliveryAttempt,
)
from tradeview_pro.infrastructure.database.session import SessionFactory
from tradeview_pro.infrastructure.market_data.base import MarketDataRequest
from tradeview_pro.infrastructure.notifications.dispatcher import (
    DeliveryResult,
    NotificationDispatcher,
)
from tradeview_pro.services.alerts import evaluate_alert

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

log = logging.getLogger(__name__)  # FIXED: was `name` (undefined)

settings = get_settings()
market = get_market_service()
dispatcher = NotificationDispatcher()
cipher = SecretCipher(settings.app_secret.get_secret_value())

_POLL_INTERVAL_SECONDS: int = 30
_ADVISORY_LOCK_ID: int = 742001
_MAX_CONSECUTIVE_FAILURES: int = 15
_FETCH_WINDOW_MINUTES: int = 15  # FIXED: was 5 days (1440 bars). Only need latest price.


# ---------------------------------------------------------------------------
# Worker State
# ---------------------------------------------------------------------------

_running = True


def _shutdown(signum: int, frame: object) -> None:
    """Signal handler for graceful shutdown (SIGTERM/SIGINT)."""
    global _running
    log.info("Shutdown signal received (signal=%d). Completing current cycle.", signum)
    _running = False


# ---------------------------------------------------------------------------
# Main Cycle
# ---------------------------------------------------------------------------

async def cycle() -> None:
    """
    Single evaluation cycle:
    1. Acquire advisory lock (Postgres) or proceed (SQLite)
    2. Fetch all active alert rules
    3. Fetch latest prices for all symbols (parallel)
    4. Evaluate each alert against its symbol's price
    5. Dispatch notifications for triggered alerts
    6. Log delivery attempts

    FIXED (C2): On non-Postgres databases (SQLite for development),
    the advisory lock is skipped and processing proceeds directly.
    Previously, `locked` defaulted to False and the function returned
    immediately, meaning alerts NEVER fired in development.
    """
    lock_db = SessionFactory()
    locked = False

    try:
        # --- Acquire lock ---
        # FIXED (C2): Check dialect and proceed on non-Postgres
        if lock_db.bind and lock_db.bind.dialect.name == "postgresql":
            locked = bool(lock_db.scalar(text(f"SELECT pg_try_advisory_lock({_ADVISORY_LOCK_ID})")))
            if not locked:
                log.debug("Advisory lock held by another instance. Skipping cycle.")
                return
        else:
            # SQLite / other: no advisory lock support, assume single instance
            locked = True  # FIXED: was False, blocking all processing

        # --- Fetch active rules ---
        rules = list(lock_db.scalars(select(AlertRule).where(AlertRule.is_active.is_(True))))
        lock_db.commit()

        if not rules:
            return

        # --- Fetch latest prices (parallel) ---
        symbols = sorted({rule.symbol for rule in rules})
        now = datetime.now(UTC)

        results = await asyncio.gather(
            *[
                market.fetch(
                    MarketDataRequest(
                        symbol,
                        "5m",
                        now - timedelta(minutes=_FETCH_WINDOW_MINUTES),  # FIXED: was 5 days
                        now,
                    )
                )
                for symbol in symbols
            ],
            return_exceptions=True,
        )

        prices: dict[str, Decimal] = {}
        for symbol, result in zip(symbols, results, strict=True):
            if isinstance(result, Exception):
                log.warning("Market data fetch failed for %s: %s", symbol, result)
                continue
            if result.bars:
                prices[symbol] = Decimal(str(result.bars[-1].close))

        # --- Evaluate and deliver ---
        for rule in rules:
            if rule.symbol in prices:
                try:
                    await _evaluate_and_deliver(rule.id, prices[rule.symbol], now)
                except Exception:
                    log.exception("Failed to evaluate alert %s", rule.id)

    finally:
        # --- Release lock ---
        if locked and lock_db.bind and lock_db.bind.dialect.name == "postgresql":
            try:
                lock_db.execute(text(f"SELECT pg_advisory_unlock({_ADVISORY_LOCK_ID})"))
                lock_db.commit()
            except Exception:
                log.warning("Failed to release advisory lock")
        lock_db.close()


# ---------------------------------------------------------------------------
# Alert Evaluation & Delivery
# ---------------------------------------------------------------------------

async def _evaluate_and_deliver(rule_id: str, price: Decimal, observed_at: datetime) -> None:
    """
    Evaluate a single alert rule and dispatch notification if triggered.

    Uses deduplication via AlertEvent unique constraint (rule_id, deduplication_key).
    If the event already exists (IntegrityError), the notification was already sent.
    """
    with SessionFactory() as db:
        rule = db.scalar(select(AlertRule).where(AlertRule.id == rule_id).with_for_update())
        if not rule or not rule.is_active:
            return

        # FIXED: was `eva luate_alert` (space in function name)
        evaluation = evaluate_alert(rule, price, observed_at)

        if not evaluation.fired:
            db.commit()
            return

        # Create alert event (deduplicated by unique constraint)
        event = AlertEvent(
            rule_id=rule.id,
            deduplication_key=evaluation.deduplication_key,
            observed_value=price,  # FIXED: was `observed_valu e`
            occurred_at=observed_at,
        )
        db.add(event)

        try:
            db.commit()
        except IntegrityError:
            # Duplicate event — notification already sent for this trigger
            db.rollback()
            return

        db.refresh(event)

        # Decrypt destination (webhook URL, email, telegram chat ID)
        destination = (
            cipher.decrypt(rule.destination_encrypted)  # FIXED: was `destination_enc rypted`
            if rule.destination_encrypted
            else None
        )

        channel = rule.channel
        symbol = rule.symbol

        payload = {
            "event_id": event.id,
            "rule_id": rule_id,
            "symbol": symbol,
            "observed_value": str(price),
            "observed_at": observed_at.isoformat(),
            "disclaimer": "Market alert only; not financial advice.",
        }

        # Dispatch notification
        result = await _deliver(channel, destination, payload)

        # Log delivery attempt
        with SessionFactory() as log_db:
            stored = log_db.get(AlertEvent, event.id)
            if stored:
                stored.status = result.status

            log_db.add(
                DeliveryAttempt(  # FIXED: was `Deli veryAttempt`
                    alert_event_id=event.id,
                    attempt=1,
                    status=result.status,
                    response_code=result.response_code,
                    error=result.error,
                    next_attempt_at=(
                        observed_at + timedelta(minutes=5)
                        if result.status == "retry"
                        else None
                    ),
                )
            )
            log_db.commit()

        log.info(
            "Alert %s triggered: %s %s @ %s → %s (%s)",
            rule_id, symbol, rule.condition, price, channel, result.status,
        )


async def _deliver(
    channel: str, destination: str | None, payload: dict[str, object]
) -> DeliveryResult:
    """Route notification to the appropriate channel."""
    if channel == "in_app":
        return DeliveryResult("delivered")

    if not destination:
        return DeliveryResult("failed", error="missing_destination")

    text_message = f"TradeView Pro alert: {payload['symbol']} = {payload['observed_value']}"

    if channel == "webhook":
        return await dispatcher.webhook(destination, payload)

    if channel == "email":
        smtp = settings.smtp_url.get_secret_value()
        return await dispatcher.email(smtp, destination, "TradeView Pro market alert", text_message)

    if channel == "telegram":
        return await dispatcher.telegram(
            settings.telegram_bot_token.get_secret_value(), destination, text_message
        )

    return DeliveryResult("failed", error="unsupported_channel")


# ---------------------------------------------------------------------------
# Entry Point
# ---------------------------------------------------------------------------

async def run() -> None:
    """
    Main worker loop with graceful shutdown and exponential backoff.

    FIXED (C4 pattern): Wraps cycle() in try/except. A single failure
    does not kill the worker. Exponential backoff prevents hammering
    a broken dependency. After MAX_CONSECUTIVE_FAILURES, shuts down
    (let the orchestrator restart).
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    )

    # Register signal handlers for graceful shutdown
    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    log.info("AlertWorker started (poll_interval=%ds)", _POLL_INTERVAL_SECONDS)

    consecutive_failures = 0

    while _running:
        try:
            await cycle()
            consecutive_failures = 0  # Reset on success
        except asyncio.CancelledError:
            log.info("AlertWorker cancelled")
            break
        except Exception:
            consecutive_failures += 1
            backoff = min(120, 2 ** consecutive_failures)
            log.exception(
                "AlertWorker cycle failed (attempt %d/%d, backoff %ds)",
                consecutive_failures,
                _MAX_CONSECUTIVE_FAILURES,
                backoff,
            )
            if consecutive_failures >= _MAX_CONSECUTIVE_FAILURES:
                log.critical("Too many consecutive failures. Shutting down.")
                break
            await asyncio.sleep(backoff)
            continue

        await asyncio.sleep(_POLL_INTERVAL_SECONDS)

    log.info("AlertWorker stopped")


# FIXED: was `if name == "main":` (undefined `name`)
if __name__ == "__main__":
    asyncio.run(run())