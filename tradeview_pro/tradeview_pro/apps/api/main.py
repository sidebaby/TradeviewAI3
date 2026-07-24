"""
FastAPI application factory.

This is the entry point for the entire backend API. It:
1. Configures logging
2. Creates the FastAPI app with lifespan management
3. Registers middleware (security headers, CORS)
4. Registers all 10 API routers
5. Mounts Prometheus metrics
6. Provides health check endpoints (liveness + readiness)

Architecture:
- Pure wiring. No business logic.
- All configuration from get_settings() (environment-driven).
- Schema auto-creation in dev/test only (production uses Alembic).
- CORS restricted to configured origins (security).
- Docs disabled in production (security).
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from prometheus_client import make_asgi_app

from apps.api.middleware import SecurityHeadersMiddleware
from apps.api.routers import (
    ai,
    alerts,
    auth,
    backtests,
    billing,
    market,
    paper,
    social,
    teams,
    workspaces,
)
from tradeview_pro.core.config import get_settings
from tradeview_pro.infrastructure.database.session import create_schema_for_test_or_development

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

settings = get_settings()

# Configurable log level (was hardcoded INFO)
logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("tradeview.api")

# Version: try package import, fallback to settings
try:
    from tradeview_pro import version as _version
except ImportError:
    _version = settings.app_version


# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Application lifespan: startup and shutdown hooks.

    Startup:
    - Auto-create schema in dev/test (production uses Alembic migrations)

    Shutdown:
    - (Future: dispose DB engines, close Redis, flush metrics)
    """
    if settings.app_env in {"development", "test"}:
        create_schema_for_test_or_development()
        logger.info("Schema auto-created (development/test mode)")

    logger.info(
        "TradeView Pro API v%s starting (env=%s)", _version, settings.app_env
    )
    yield
    logger.info("TradeView Pro API shutting down")


# ---------------------------------------------------------------------------
# Application Factory
# ---------------------------------------------------------------------------

app = FastAPI(
    title=settings.app_name,
    version=_version,
    docs_url="/docs" if settings.app_env != "production" else None,
    redoc_url=None,
    lifespan=lifespan,
)

# --- Middleware (order matters: last added = first executed) ---

# Security headers (outermost — applies to all responses including errors)
app.add_middleware(SecurityHeadersMiddleware)

# CORS (must be after security headers to add CORS headers to preflight responses)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,  # Config-driven (supports multiple dev origins)
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=["Content-Type", "X-CSRF-Token", "X-Request-ID"],
)

# --- Routers ---

for router in (
    auth.router,
    market.router,
    backtests.router,
    paper.router,
    alerts.router,
    workspaces.router,
    ai.router,
    billing.router,
    social.router,
    teams.router,
):
    app.include_router(router, prefix=settings.api_prefix)

# --- Observability ---

# Prometheus metrics (EP-019: add auth in production)
app.mount("/metrics", make_asgi_app())


# ---------------------------------------------------------------------------
# Health Checks
# ---------------------------------------------------------------------------

@app.get("/health/live", tags=["health"])
def live() -> dict[str, str]:
    """
    Liveness probe: is the process running?

    Always returns 200 if the Python process is alive.
    Kubernetes uses this to detect deadlocks / infinite loops.
    """
    return {"status": "ok", "version": _version}


@app.get("/health/ready", tags=["health"])
def ready() -> dict[str, str]:
    """
    Readiness probe: can this instance serve traffic?

    Checks:
    1. Database connectivity (simple SELECT 1)
    2. Redis connectivity (if configured)

    Returns 503 if any dependency is unavailable.
    Kubernetes uses this to remove unhealthy pods from the load balancer.
    """
    from tradeview_pro.infrastructure.database.session import SessionFactory

    # Check database
    try:
        with SessionFactory() as db:
            db.execute(__import__("sqlalchemy").text("SELECT 1"))
    except Exception:
        from fastapi.responses import JSONResponse
        return JSONResponse(
            status_code=503,
            content={"status": "not_ready", "reason": "database_unavailable"},
        )

    # Check Redis (optional in dev)
    from apps.api.dependencies import get_cache
    try:
        cache = get_cache()
        if cache is not None:
            cache.ping()
    except Exception:
        from fastapi.responses import JSONResponse
        return JSONResponse(
            status_code=503,
            content={"status": "not_ready", "reason": "redis_unavailable"},
        )

    return {"status": "ready", "version": _version}