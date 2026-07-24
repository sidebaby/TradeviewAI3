"""
Paper trading worker: processes pending orders, updates positions, calculates P&L.

Runs as a separate process (python -m tradeview_pro.workers.paper_worker).
Communicates with the API only through the database.

Architecture:
- Discovers symbols WITHOUT holding a DB transaction (prevents lock during I/O)
- Fetches market data in parallel (asyncio.gather)
- Re-locks the account row before applying changes (prevents race conditions)
- Watermark pattern: only processes bars newer than the last processed bar
- Persists all engine changes (orders, fills, ledger, state) atomically

FIXED (C4): Added comprehensive exception handling with exponential backoff.
Previously, any unhandled exception crashed the worker permanently and silently.
ADDED: Graceful shutdown (SIGTERM/SIGINT), per-account error isolation.
"""

from __future__ import annotations

import asyncio
import logging
import signal
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from apps.api.dependencies import get_market_service  # EP-029: layer violation, deferred
from tradeview_pro.domain.trading import OrderStatus
from tradeview_pro.infrastructure.database.models import PaperAccount
from tradeview_pro.infrastructure.database.session import SessionFactory
from tradeview_pro.infrastructure.market_data.base import MarketDataRequest
from tradeview_pro.services.paper_accounts import PaperAccountService

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

log = logging.getLogger(__name__)  # FIXED: was `name` (undefined)

market = get_market_service()

_POLL_INTERVAL_SECONDS: int = 30
_MAX_CONSECUTIVE_FAILURES: int = 15
_FETCH_WINDOW_MINUTES: int = 15  # FIXED: was 5 days. Watermark filters old bars anyway.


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
    Single processing cycle:
    1. Discover all active paper account IDs
    2. Process each account independently (error isolation)
    """
    with SessionFactory() as db:
        account_ids = list(
            db.scalars(select(PaperAccount.id).where(PaperAccount.status == "active"))
        )

    for account_id in account_ids:
        if not _running:
            break  # Graceful shutdown: stop processing new accounts
        try:
            await _process_account(account_id)
        except Exception:
            # FIXED (C4): Per-account error isolation.
            # One bad account does not kill the worker or block other accounts.
            log.exception("Paper account processing failed", extra={"account_id": account_id})


async def _process_account(account_id: str) -> None:
    """
    Process a single paper trading account:
    1. Discover symbols (positions + working orders) WITHOUT holding a lock
    2. Fetch market data for all symbols (parallel, no DB lock held)
    3. Re-lock the account row (SELECT ... FOR UPDATE)
    4. Reconstruct PortfolioEngine from stored state
    5. Process new bars through the engine (watermark-filtered)
    6. Persist all changes atomically

    This two-phase pattern (discover → fetch → lock → process) prevents
    holding a database lock during network I/O, which would block other
    workers and API requests.
    """
    # Phase 1: Discover symbols without holding a transaction across I/O
    with SessionFactory() as discovery_db:
        account = discovery_db.get(PaperAccount, account_id)
        if not account:
            return

        discovery = PaperAccountService(
            discovery_db, account.organization_id, account.owner_user_id
        ).engine(account)

        symbols = set(discovery.positions)
        symbols.update(
            order.symbol
            for order in discovery.orders.values()
            if order.status in {OrderStatus.WORKING, OrderStatus.PARTIALLY_FILLED}
        )

    if not symbols:
        return

    # Phase 2: Fetch market data (parallel, no DB lock held)
    now = datetime.now(UTC)
    sorted_symbols = sorted(symbols)

    responses = await asyncio.gather(
        *[
            market.fetch(
                MarketDataRequest(
                    symbol,
                    "5m",
                    now - timedelta(minutes=_FETCH_WINDOW_MINUTES),  # FIXED: was 5 days
                    now,
                )
            )
            for symbol in sorted_symbols
        ],
        return_exceptions=True,
    )

    # Phase 3: Re-lock and process
    with SessionFactory() as db:
        account = db.scalar(
            select(PaperAccount).where(PaperAccount.id == account_id).with_for_update()
        )
        if not account:
            return

        service = PaperAccountService(db, account.organization_id, account.owner_user_id)
        engine = service.engine(account)

        before_fills = len(engine.fills)
        before_ledger = len(engine.ledger)
        before_orders = set(engine.orders)

        # Phase 4: Process new bars (watermark-filtered)
        for symbol, response in zip(sorted_symbols, responses, strict=True):
            if isinstance(response, Exception):
                log.warning(
                    "Market data fetch failed for %s (account %s): %s",
                    symbol, account_id, response,
                )
                continue

            watermark = engine.last_bar_at.get(symbol)
            for bar in response.bars:
                if watermark is None or bar.timestamp > watermark:
                    engine.process_bar(
                        symbol, bar.timestamp, bar.open, bar.high, bar.low, bar.close, bar.volume
                    )

        # Phase 5: Persist all changes atomically
        service.persist_changes(
            account,
            engine,
            previous_fill_count=before_fills,
            previous_ledger_count=before_ledger,
            previous_order_ids=before_orders,
        )
        db.commit()


# ---------------------------------------------------------------------------
# Entry Point
# ---------------------------------------------------------------------------

async def run() -> None:
    """
    Main worker loop with graceful shutdown and exponential backoff.

    FIXED (C4): Previously, any exception in cycle() crashed the worker
    permanently and silently. Now:
    - Each cycle is wrapped in try/except
    - Exponential backoff on failures (2s, 4s, 8s, ... up to 120s)
    - After MAX_CONSECUTIVE_FAILURES, shuts down (orchestrator restarts)
    - SIGTERM/SIGINT trigger graceful shutdown (complete current cycle)
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    )

    # Register signal handlers for graceful shutdown
    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    log.info("PaperWorker started (poll_interval=%ds)", _POLL_INTERVAL_SECONDS)

    consecutive_failures = 0

    while _running:
        try:
            await cycle()
            consecutive_failures = 0  # Reset on success
        except asyncio.CancelledError:
            log.info("PaperWorker cancelled")
            break
        except Exception:
            # FIXED (C4): Log, backoff, and continue instead of crashing
            consecutive_failures += 1
            backoff = min(120, 2 ** consecutive_failures)
            log.exception(
                "PaperWorker cycle FAILED (attempt %d/%d, backoff %ds)",
                consecutive_failures,
                _MAX_CONSECUTIVE_FAILURES,
                backoff,
            )
            if consecutive_failures >= _MAX_CONSECUTIVE_FAILURES:
                log.critical(
                    "PaperWorker: %d consecutive failures. Shutting down.",
                    consecutive_failures,
                )
                break
            await asyncio.sleep(backoff)
            continue

        await asyncio.sleep(_POLL_INTERVAL_SECONDS)

    log.info("PaperWorker stopped")


# FIXED: was `if name == "main":` (undefined `name`)
if __name__ == "__main__":
    asyncio.run(run())