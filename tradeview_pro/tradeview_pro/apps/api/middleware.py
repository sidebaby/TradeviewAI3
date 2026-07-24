"""
Security headers and request tracing middleware.

Applies to every request/response:
- X-Request-ID: Distributed tracing (client-provided or generated)
- X-Content-Type-Options: Prevents MIME sniffing
- X-Frame-Options: Prevents clickjacking
- Referrer-Policy: Controls referrer leakage
- Permissions-Policy: Disables camera/mic/geo
- Content-Security-Policy: Restrictive (API-only, no inline scripts)
- Cache-Control: no-store for auth endpoints, private for others
- Strict-Transport-Security: HSTS (HTTPS only, 2 years)
- Server-Timing: Response duration for performance monitoring

Architecture:
- Pure ASGI middleware (via BaseHTTPMiddleware)
- No business logic
- No database access
- No external I/O
"""

from __future__ import annotations

import secrets
import time
from collections.abc import Awaitable, Callable

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """
    Applies OWASP-recommended security headers to every response.

    Note (EP-017): BaseHTTPMiddleware has known limitations with streaming
    responses. When AI streaming is implemented, migrate to pure ASGI middleware.
    """

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        # Request ID: use client-provided (for distributed tracing) or generate
        request_id = request.headers.get("X-Request-ID", secrets.token_hex(12))[:64]
        started = time.perf_counter()

        response = await call_next(request)

        # Tracing
        response.headers["X-Request-ID"] = request_id
        response.headers["Server-Timing"] = (
            f"app;dur={(time.perf_counter() - started) * 1000:.1f}"
        )

        # OWASP security headers
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"

        # CSP: restrictive for API-only backend (no HTML served)
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )

        # Cache control: auth endpoints must never be cached
        response.headers["Cache-Control"] = (
            "no-store"
            if request.url.path.startswith("/api/v1/auth")
            else "private, max-age=0"
        )

        # HSTS: only on HTTPS (prevents downgrade attacks)
        if request.url.scheme == "https":
            response.headers["Strict-Transport-Security"] = (
                "max-age=63072000; includeSubDomains"
            )

        return response