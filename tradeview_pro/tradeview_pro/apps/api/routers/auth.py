"""
Authentication router: registration, login, logout, MFA, password reset, profile.

All endpoints are under /api/v1/auth. State-changing endpoints require CSRF.
Read endpoints require session authentication.

Security:
- Debug tokens gated behind settings.debug_tokens (never exposed in staging/production)
- X-Forwarded-For respected for rate limiting behind reverse proxies
- Password validation at both request level (Pydantic) and service level (bcrypt)
- Email enumeration prevented (password reset returns 202 regardless)
"""

from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy.orm import Session

from apps.api.dependencies import auth_service, require_csrf, require_session
from tradeview_pro.core.config import get_settings
from tradeview_pro.infrastructure.database.session import get_db
from tradeview_pro.services.auth import (
    AuthenticatedSession,
    AuthenticationError,
    AuthService,
    RateLimitError,
)
from tradeview_pro.services.email import send_email
from tradeview_pro.services.entitlements import EntitlementService

router = APIRouter(prefix="/auth", tags=["auth"])


# ---------------------------------------------------------------------------
# Request Models
# ---------------------------------------------------------------------------

class RegisterRequest(BaseModel):
    username: str = Field(min_length=3, max_length=50, pattern=r"^[a-zA-Z0-9_]+$")
    email: EmailStr
    password: str = Field(min_length=12, max_length=128)


class LoginRequest(BaseModel):
    username: str
    password: str
    mfa_code: str | None = Field(default=None, pattern=r"^\d{6}$")


class TokenRequest(BaseModel):
    token: str = Field(min_length=20, max_length=200)


class ResetRequest(BaseModel):
    email: EmailStr


class ResetConsumeRequest(TokenRequest):
    new_password: str = Field(min_length=12, max_length=128)


class MFACodeRequest(BaseModel):
    code: str = Field(pattern=r"^\d{6}$")


class MFADisableRequest(MFACodeRequest):
    password: str


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _client_ip(request: Request) -> str:
    """
    Extract client IP, respecting X-Forwarded-For behind reverse proxies.

    In production, the reverse proxy (nginx, ALB, Cloudflare) sets X-Forwarded-For
    to the real client IP and overwrites any client-supplied value.

    Security note: Without a trusted proxy, X-Forwarded-For can be spoofed.
    Ensure your deployment overwrites this header at the proxy level.
    """
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _send_account_email(recipient: str, subject: str, path: str, token: str) -> None:
    """Send account-related email (verification, reset). Best-effort via BackgroundTasks."""
    settings = get_settings()
    smtp = settings.smtp_url.get_secret_value()
    if smtp:
        send_email(smtp, recipient, subject, f"{settings.web_origin}{path}?token={token}")


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@router.post("/register", status_code=status.HTTP_201_CREATED)
def register(
    payload: RegisterRequest,
    background: BackgroundTasks,
    service: AuthService = Depends(auth_service),
) -> dict[str, object]:
    """Register a new user account."""
    try:
        user, token = service.register(payload.username, str(payload.email), payload.password)
    except AuthenticationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    background.add_task(
        _send_account_email,
        user.email,
        "Verify your TradeView Pro email",
        "/verify-email",
        token,
    )

    response: dict[str, object] = {
        "id": user.id,
        "username": user.username,
        "verification_required": True,
    }

    # Only expose token in explicit debug mode (never in staging/production)
    settings = get_settings()
    if settings.app_env in {"development", "test"} and settings.debug_tokens:
        response["development_verification_token"] = token

    return response


@router.post("/login")
def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    service: AuthService = Depends(auth_service),
) -> dict[str, object]:
    """Authenticate and create session."""
    try:
        result = service.login(
            payload.username,
            payload.password,
            ip=_client_ip(request),
            user_agent=request.headers.get("user-agent", ""),
            mfa_code=payload.mfa_code,
        )
    except RateLimitError as exc:
        raise HTTPException(
            status_code=429,
            detail=str(exc),
            headers={"Retry-After": "900"},
        ) from exc
    except AuthenticationError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc

    settings = get_settings()
    response.set_cookie(
        settings.cookie_name,
        result.token,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        max_age=settings.session_hours * 3600,
        path="/",
    )

    return {
        "csrf_token": result.csrf,
        "user": {
            "id": result.authenticated.user.id,
            "username": result.authenticated.user.username,
        },
        "organization_id": result.authenticated.organization_id,
    }


@router.post("/logout", status_code=204)
def logout(
    response: Response,
    session: AuthenticatedSession = Depends(require_csrf),
    service: AuthService = Depends(auth_service),
) -> None:
    """Destroy current session."""
    service.logout(session.session)
    response.delete_cookie(get_settings().cookie_name, path="/")


@router.get("/me")
def me(
    session: AuthenticatedSession = Depends(require_session),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """Get current user profile and entitlements."""
    entitlements = EntitlementService(db, session.organization_id, session.user.id).current()
    return {
        "id": session.user.id,
        "username": session.user.username,
        "email": session.user.email,
        "email_verified": session.user.email_verified_at is not None,
        "mfa_enabled": session.user.mfa_enabled,
        "organization_id": session.organization_id,
        "tier": entitlements.tier.value,
        "entitlements": entitlements.model_dump(),
    }


@router.post("/verify-email", status_code=204)
def verify_email(payload: TokenRequest, service: AuthService = Depends(auth_service)) -> None:
    """Verify email address with token."""
    try:
        service.verify_email(payload.token)
    except AuthenticationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/password-reset/request", status_code=202)
def request_reset(
    payload: ResetRequest,
    background: BackgroundTasks,
    service: AuthService = Depends(auth_service),
) -> dict[str, object]:
    """Request password reset email. Always returns 202 (prevents email enumeration)."""
    token = service.request_password_reset(str(payload.email))

    if token:
        background.add_task(
            _send_account_email,
            str(payload.email),
            "Reset your TradeView Pro password",
            "/reset-password",
            token,
        )

    response: dict[str, object] = {"accepted": True}

    settings = get_settings()
    if token and settings.app_env in {"development", "test"} and settings.debug_tokens:
        response["development_reset_token"] = token

    return response


@router.post("/password-reset/consume", status_code=204)
def consume_reset(
    payload: ResetConsumeRequest,
    service: AuthService = Depends(auth_service),
) -> None:
    """Consume reset token and set new password. Revokes all active sessions."""
    try:
        service.consume_password_reset(payload.token, payload.new_password)
    except AuthenticationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/mfa/setup")
def begin_mfa(
    session: AuthenticatedSession = Depends(require_csrf),
    service: AuthService = Depends(auth_service),
) -> dict[str, str]:
    """Begin MFA setup, return TOTP secret and provisioning URI for QR code."""
    secret, uri = service.begin_mfa(session.user)
    return {"secret": secret, "provisioning_uri": uri}


@router.post("/mfa/confirm", status_code=204)
def confirm_mfa(
    payload: MFACodeRequest,
    session: AuthenticatedSession = Depends(require_csrf),
    service: AuthService = Depends(auth_service),
) -> None:
    """Confirm MFA setup with a valid TOTP code."""
    try:
        service.confirm_mfa(session.user, payload.code)
    except AuthenticationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/mfa/disable", status_code=204)
def disable_mfa(
    payload: MFADisableRequest,
    session: AuthenticatedSession = Depends(require_csrf),
    service: AuthService = Depends(auth_service),
) -> None:
    """Disable MFA (requires password + current TOTP code)."""
    try:
        service.disable_mfa(session.user, payload.password, payload.code)
    except AuthenticationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc