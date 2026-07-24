"""
Database engine and session management.

Provides:
- Synchronous engine + SessionFactory (for workers, scripts, migrations)
- Asynchronous engine + get_async_db() (for FastAPI endpoints — non-blocking)
- get_db() (legacy sync dependency — kept for backward compatibility)
- create_schema_for_test_or_development() (dev/test only)

Architecture:
- Sync engine: used by workers (alert_worker, paper_worker) and background tasks
- Async engine: used by FastAPI routers (prevents event loop blocking)
- Both share the same database URL (async driver appended automatically)
- Connection pooling configured for production workloads

Migration path (EP-005):
- Batch 6 will migrate all routers from get_db() → get_async_db()
- Workers continue using SessionFactory (sync is correct for background processing)
- After Batch 6, get_db() can be deprecated

FIXED (C3): Async session factory added. Sync-in-async blocking resolved
for new code. Legacy get_db() preserved for backward compatibility.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator, Generator
from contextlib import contextmanager

from sqlalchemy import create_engine, event
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import QueuePool

from tradeview_pro.core.config import get_settings
from tradeview_pro.infrastructure.database.models import Base

logger = logging.getLogger("tradeview.database")


# ---------------------------------------------------------------------------
# Synchronous Engine (workers, scripts, migrations)
# ---------------------------------------------------------------------------

def _build_sync_url(url: str) -> str:
    """Ensure URL uses a sync driver."""
    return url.replace("+asyncpg", "").replace("+aiosqlite", "")


def _build_async_url(url: str) -> str:
    """Ensure URL uses an async driver."""
    if "postgresql" in url and "+asyncpg" not in url:
        return url.replace("postgresql://", "postgresql+asyncpg://")
    if "sqlite" in url and "+aiosqlite" not in url:
        return url.replace("sqlite:///", "sqlite+aiosqlite:///")
    return url


_settings = get_settings()
_sync_url = _build_sync_url(_settings.database_url)

# Connection pooling: sized for worker concurrency
_sync_connect_args = {"check_same_thread": False} if "sqlite" in _sync_url else {}

engine = create_engine(
    _sync_url,
    poolclass=QueuePool,
    pool_size=10,
    max_overflow=20,
    pool_pre_ping=True,
    pool_recycle=3600,
    echo=_settings.database_echo,
    connect_args=_sync_connect_args,
)

# SQLite WAL mode for better concurrency
if "sqlite" in _sync_url:
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_conn, connection_record):  # noqa: ANN001
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()

SessionFactory = sessionmaker(
    bind=engine,
    expire_on_commit=False,
    autoflush=False,
)


# ---------------------------------------------------------------------------
# Async Engine (FastAPI endpoints) — FIXED (C3)
# ---------------------------------------------------------------------------

_async_url = _build_async_url(_settings.database_url)

async_engine = create_async_engine(
    _async_url,
    pool_size=20,
    max_overflow=40,
    pool_pre_ping=True,
    pool_recycle=3600,
    echo=_settings.database_echo,
)

AsyncSessionFactory = async_sessionmaker(
    bind=async_engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)


# ---------------------------------------------------------------------------
# FastAPI Dependencies
# ---------------------------------------------------------------------------

def get_db() -> Generator[Session, None, None]:
    """
    Synchronous database session (legacy).

    Used by: workers, routers/ai.py (SessionFactory context), and any
    router not yet migrated to async.

    WARNING: Blocks the event loop when used in async endpoints.
    Migration to get_async_db() is scheduled for Batch 6 (EP-005).
    """
    session = SessionFactory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


async def get_async_db() -> AsyncGenerator[AsyncSession, None]:
    """
    Asynchronous database session (preferred for FastAPI endpoints).

    FIXED (C3): Non-blocking database access. Prevents event loop stalls
    under concurrent load.

    Usage in routers:
        from sqlalchemy.ext.asyncio import AsyncSession
        from sqlalchemy import select

        @router.get("/items")
        async def list_items(db: AsyncSession = Depends(get_async_db)):
            result = await db.execute(select(Item))
            return result.scalars().all()

    Migration from get_db():
        - Change `db: Session = Depends(get_db)` → `db: AsyncSession = Depends(get_async_db)`
        - Change `db.scalar(...)` → `(await db.execute(...)).scalar()`
        - Change `db.scalars(...)` → `(await db.execute(...)).scalars()`
        - Change `db.add(obj)` → `db.add(obj)` (same)
        - Commit/rollback handled by the generator (same as sync)
    """
    session = AsyncSessionFactory()
    try:
        yield session
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    finally:
        await session.close()


# ---------------------------------------------------------------------------
# Context Manager (for services and workers)
# ---------------------------------------------------------------------------

@contextmanager
def session_scope() -> Generator[Session, None, None]:
    """
    Context manager for sync sessions with automatic commit/rollback.

    Usage:
        with session_scope() as db:
            db.add(obj)
            # auto-commits on exit, rolls back on exception
    """
    session = SessionFactory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Schema Management
# ---------------------------------------------------------------------------

def create_schema_for_test_or_development() -> None:
    """
    Create all tables via metadata.create_all().

    SAFETY: Only works in development/test environments.
    Production uses Alembic migrations (EP-006).
    """
    settings = get_settings()
    if settings.app_env not in {"development", "test"}:
        raise RuntimeError(
            "Automatic schema creation is disabled outside development/test. "
            "Use Alembic migrations for production schema management."
        )
    Base.metadata.create_all(engine)
    logger.info("Schema created (development/test mode)")


# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------

def dispose_engines() -> None:
    """Dispose all engine connections. Call on application shutdown."""
    engine.dispose()
    logger.info("Sync engine disposed")


async def dispose_async_engine() -> None:
    """Dispose async engine. Call on application shutdown."""
    await async_engine.dispose()
    logger.info("Async engine disposed")