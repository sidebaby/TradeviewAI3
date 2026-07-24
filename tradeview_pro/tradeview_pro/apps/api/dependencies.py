"""
FastAPI dependency injection factories.

This module provides the DI graph for all routers:
- get_cache(): Redis connection (singleton, graceful degradation in dev)
- get_limiter(): Rate limiter (Redis-backed or in-memory fallback)
- get_market_service(): Multi-provider market data service (singleton)
- auth_service(): Per-request AuthService factory
- require_session(): Authentication dependency (cookie → session → user)
- require_csrf(): CSRF validation dependency (header → session comparison)

Architecture:
- Singletons via @lru_cache: cache, limiter, market service
  (Python's lru_cache does NOT cache exceptions — if Redis is down in
  production, the RuntimeError propagates and crashes the app. This is
  intentional fail-fast behavior.)
- Per-request factories: auth_service (holds DB session)
- Security: require_session uses SELECT ... FOR UPDATE (via AuthService.authenticate)
"""

from __future__ import annotations

from functools import lru_cache

from fastapi import Cookie, Depends, Header, HTTPException, Request, status
from sqlalchemy.orm import Session

from tradeview_pro.core.config import get_settings
from tradeview_pro.infrastructure.cache import DevelopmentRateLimiter, RedisCache
from tradeview_pro.infrastructure.database.session import get_db
from tradeview_pro.infrastructure.market_data.providers import (
    PolygonProvider,
    TwelveDataProvider,
    YFinanceProvider,
)
from tradeview_pro.infrastructure.market_data.service import MarketDataService
from tradeview_pro.services.auth import AuthenticatedSession, AuthenticationError, AuthService


# ---------------------------------------------------------------------------
# Singletons (process-lifetime)
# ---------------------------------------------------------------------------

@lru_cache
def get_cache() -> RedisCache | None:
    """
    Redis connection singleton.

    Behavior:
    - Production/Staging: Redis is REQUIRED. If unavailable, raises RuntimeError
      (crashes the app at startup — fail-fast).
    - Development/Test: Redis is optional. Returns None if unavailable
      (graceful degradation — rate limiting falls back to in-memory).

    Note: @lru_cache does NOT cache exceptions. If Redis is down in production,
    the RuntimeError propagates on every call until the app is restarted.
    This is correct: a production instance without Redis should not serve traffic.
    """
    settings = get_settings()
    try:
        cache = RedisCache(settings.redis_url)
        cache.ping()
        return cache
    except Exception as exc:
        if settings.app_env in {"staging", "production"}:
            raise RuntimeError("Redis is required outside development/test") from exc
        return None


@lru_cache
def get_limiter() -> object:
    """
    Rate limiter singleton.

    Uses Redis if available (distributed rate limiting across workers).
    Falls back to in-memory DevelopmentRateLimiter (single-process only).

    Satisfies LimiterProtocol: allow(key, max_calls, window_seconds) -> bool
    """
    return get_cache() or DevelopmentRateLimiter()


@lru_cache
def get_market_service() -> MarketDataService:
    """
    Market data service singleton.

    Builds provider chain from settings.market_data_providers:
    - "polygon" → PolygonProvider (requires POLYGON_API_KEY)
    - "twelvedata" → TwelveDataProvider (requires TWELVEDATA_API_KEY)
    - "yfinance" → YFinanceProvider (no key, development only)

    Providers are tried in order. First successful response wins.
    Results are cached in Redis (if available) for market_cache_seconds.

    Raises:
        RuntimeError: If no provider is configured or available.
    """
    settings = get_settings()
    providers = []

    for name in settings.providers:
        if name == "polygon" and settings.polygon_api_key.get_secret_value():
            providers.append(PolygonProvider(settings.polygon_api_key.get_secret_value()))
        elif name == "twelvedata" and settings.twelvedata_api_key.get_secret_value():
            providers.append(TwelveDataProvider(settings.twelvedata_api_key.get_secret_value()))
        elif name == "yfinance":
            providers.append(YFinanceProvider())

    if not providers:
        raise RuntimeError("No configured market-data provider is available")

    return MarketDataService(providers, get_cache(), settings.market_cache_seconds)


# ---------------------------------------------------------------------------
# Per-Request Factories
# ---------------------------------------------------------------------------

def auth_service(db: Session = Depends(get_db)) -> AuthService:
    """
    Create a per-request AuthService.

    Injected into routers via: service: AuthService = Depends(auth_service)
    """
    return AuthService(db, get_settings(), get_limiter())


# ---------------------------------------------------------------------------
# Authentication Dependencies
# ---------------------------------------------------------------------------

def require_session(
    request: Request,
    db: Session = Depends(get_db),
    raw_token: str | None = Cookie(default=None, alias="tvp_session"),
) -> AuthenticatedSession:
    """
    Authenticate the current request via session cookie.

    Flow:
    1. Read session token from cookie (configurable name via settings.cookie_name)
    2. Look up session by HMAC digest (constant-time comparison in AuthService)
    3. Verify session is not expired or revoked
    4. Verify user is active
    5. Return AuthenticatedSession (user + org + session row)

    Raises:
        HTTPException 401: If no token, session expired/revoked, or user disabled.
    """
    settings = get_settings()
    token = request.cookies.get(settings.cookie_name) or raw_token

    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
        )

    try:
        return AuthService(db, settings, get_limiter()).authenticate(token)
    except AuthenticationError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
        ) from exc


def require_csrf(
    session: AuthenticatedSession = Depends(require_session),
    db: Session = Depends(get_db),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> AuthenticatedSession:
    """
    Validate CSRF token for state-changing requests (POST, PATCH, DELETE).

    Implements double-submit pattern:
    - Client stores CSRF token (from login response) in JavaScript memory
    - Client sends it in X-CSRF-Token header on every mutation
    - Server compares against stored digest (constant-time)

    This prevents CSRF attacks because:
    - The HttpOnly cookie cannot be read by JavaScript (attacker can't extract token)
    - The attacker's forged request won't include the X-CSRF-Token header
    - CORS prevents cross-origin reads of the login response

    Raises:
        HTTPException 403: If CSRF token is missing or invalid.
    """
    if not csrf:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="CSRF token required",
        )

    try:
        AuthService(db, get_settings(), get_limiter()).verify_csrf(session.session, csrf)
    except AuthenticationError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        ) from exc

    return session