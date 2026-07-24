"""
Authentication service: user lifecycle, session management, MFA, password reset.

This is the security boundary of the platform. Every authenticated request
flows through this service (via the require_session / require_csrf dependencies).

Architecture:
- Stateless orchestrator with injected DB session, settings, and rate limiter
- All secrets (MFA TOTP keys) encrypted at rest via Fernet
- Session tokens stored as HMAC-SHA256 digests (never plaintext)
- CSRF tokens use double-submit pattern with constant-time comparison
- Rate limiting prevents brute-force attacks on login and password reset

Security invariants:
- Passwords: bcrypt (cost 12) + validation (12+ chars, 3+ classes)
- Sessions: HttpOnly cookie + CSRF token, server-side revocation
- MFA: TOTP (RFC 6238) with encrypted secret storage
- Password reset: single-use tokens, 30-minute expiry, revokes all sessions
- Account lockout: 8 failed attempts → 15-minute lock
- IP addresses: pseudonymized via HMAC (GDPR-friendly)
"""

from __future__ import annotations

import base64
import hashlib
import hmac
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

import pyotp
from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.orm import Session

from tradeview_pro.core.config import Settings
from tradeview_pro.core.security import (
    SessionSecrets,
    hash_password,
    new_token,
    normalize_username,
    redact_ip,
    token_digest,
    verify_password,
)
from tradeview_pro.infrastructure.database.models import (
    AuthSession,
    Membership,
    OneTimeToken,
    Organization,
    Subscription,
    User,
)


# ---------------------------------------------------------------------------
# Protocols
# ---------------------------------------------------------------------------

class LimiterProtocol(Protocol):
    """
    Structural protocol for rate limiters.

    Any object with an `allow(key, max_calls, window_seconds) -> bool` method
    satisfies this protocol. Enables type-safe injection without coupling to
    a specific Redis/in-memory implementation.
    """

    def allow(self, key: str, max_calls: int, window_seconds: int) -> bool: ...


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class AuthenticationError(ValueError):
    """Raised when authentication or authorization fails."""
    pass


class RateLimitError(AuthenticationError):
    """Raised when rate limit is exceeded (login attempts, password resets)."""
    pass


# ---------------------------------------------------------------------------
# Data Transfer Objects
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class AuthenticatedSession:
    """Immutable snapshot of an authenticated request context."""
    user: User
    organization_id: str
    session: AuthSession


@dataclass(frozen=True, slots=True)
class NewSession:
    """Result of a successful login: authenticated context + raw secrets."""
    authenticated: AuthenticatedSession
    token: str
    csrf: str


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def aware(value: datetime) -> datetime:
    """Ensure datetime is timezone-aware (UTC). Handles legacy naive datetimes."""
    return value if value.tzinfo else value.replace(tzinfo=UTC)


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

class AuthService:
    """
    Authentication and session management service.

    Instantiated per-request via the auth_service dependency factory.
    Holds a DB session, application settings, and a rate limiter.

    Thread safety: Not thread-safe (holds a DB session). One instance per request.
    """

    def __init__(self, db: Session, settings: Settings, limiter: LimiterProtocol) -> None:
        """
        Initialize with request-scoped dependencies.

        Args:
            db: Active database session.
            settings: Application settings (for secrets, cookie config).
            limiter: Rate limiter implementation (Redis-backed in production).
        """
        self.db = db
        self.settings = settings
        self.limiter = limiter

        # Derive Fernet key from app secret for MFA secret encryption.
        # Note (EP-008): This creates a new cipher per request. Cheap (~2μs)
        # but could be extracted to a singleton in a future optimization.
        secret = hashlib.sha256(settings.app_secret.get_secret_value().encode()).digest()
        self.cipher = Fernet(base64.urlsafe_b64encode(secret))

    # --- Registration ---

    def register(self, username: str, email: str, password: str) -> tuple[User, str]:
        """
        Register a new user with organization and free subscription.

        Creates (in one transaction):
        1. User account (with bcrypt-hashed password)
        2. Organization (personal workspace)
        3. Membership (owner role)
        4. Subscription (free tier, active)
        5. Email verification token (24-hour expiry)

        Args:
            username: Desired username (3-32 chars, alphanumeric + . _ -)
            email: Valid email address
            password: Plaintext password (validated by hash_password)

        Returns:
            Tuple of (User, raw_verification_token)

        Raises:
            AuthenticationError: If username or email already exists.
            SecurityValidationError: If password fails strength requirements.
        """
        username = normalize_username(username)
        email = email.strip().lower()

        if not email or len(email) > 320 or "@" not in email:
            raise AuthenticationError("A valid email is required")

        exists = self.db.scalar(
            select(User.id).where((User.username == username) | (User.email == email))
        )
        if exists:
            raise AuthenticationError("Username or email is already registered")

        user = User(username=username, email=email, password_hash=hash_password(password))
        self.db.add(user)
        self.db.flush()

        organization = Organization(
            name=f"{username}'s workspace",
            slug=f"{username}-{user.id[:8]}",
            owner_user_id=user.id,
        )
        self.db.add(organization)
        self.db.flush()

        self.db.add(Membership(organization_id=organization.id, user_id=user.id, role="owner"))
        self.db.add(Subscription(organization_id=organization.id, tier="free", status="active"))

        raw = self._new_one_time_token(user.id, "verify_email", minutes=60 * 24)
        self.db.flush()

        return user, raw

    # --- Login / Logout ---

    def login(
        self,
        username: str,
        password: str,
        *,
        ip: str,
        user_agent: str,
        mfa_code: str | None = None,
    ) -> NewSession:
        """
        Authenticate user and create a new session.

        Security flow:
        1. Rate limit check (8 attempts per 15 minutes per IP+username)
        2. Account lockout check (8 failed attempts → 15-minute lock)
        3. Password verification (bcrypt)
        4. MFA verification (if enabled)
        5. Session creation (token + CSRF, stored as HMAC digests)

        Args:
            username: Username (case-insensitive)
            password: Plaintext password
            ip: Client IP address (for rate limiting and audit)
            user_agent: Client user agent (for session display)
            mfa_code: 6-digit TOTP code (required if MFA enabled)

        Returns:
            NewSession with authenticated context and raw token/CSRF

        Raises:
            RateLimitError: If too many login attempts.
            AuthenticationError: If credentials invalid, account locked/disabled, or MFA failed.
        """
        normalized = username.strip().lower()

        if not self.limiter.allow(f"auth:login:{ip}:{normalized}", 8, 900):
            raise RateLimitError("Too many login attempts; retry later")

        user = self.db.scalar(select(User).where(User.username == normalized))
        now = datetime.now(UTC)

        if user and user.locked_until and aware(user.locked_until) > now:
            raise AuthenticationError("Account is temporarily locked")

        if not user or not verify_password(password, user.password_hash):
            if user:
                user.failed_logins += 1
                if user.failed_logins >= 8:
                    user.locked_until = now + timedelta(minutes=15)
            raise AuthenticationError("Invalid credentials")

        if not user.is_active:
            raise AuthenticationError("Account is disabled")

        if user.mfa_enabled and (
            not mfa_code
            or not pyotp.TOTP(self._decrypt(user.mfa_secret_encrypted)).verify(
                mfa_code, valid_window=1
            )
        ):
            raise AuthenticationError("A valid MFA code is required")

        # Reset failed login counter on success
        user.failed_logins = 0
        user.locked_until = None

        # Create session
        secrets = SessionSecrets.create()
        pepper = self.settings.app_secret.get_secret_value()

        auth_session = AuthSession(
            user_id=user.id,
            token_hash=token_digest(secrets.token, pepper),
            csrf_hash=token_digest(secrets.csrf, pepper),
            ip_hash=redact_ip(ip, pepper),
            user_agent=user_agent[:512],
            expires_at=now + timedelta(hours=self.settings.session_hours),
        )
        self.db.add(auth_session)
        self.db.flush()

        organization_id = self._primary_organization(user.id)

        return NewSession(
            AuthenticatedSession(user, organization_id, auth_session),
            secrets.token,
            secrets.csrf,
        )

    def authenticate(self, raw_token: str) -> AuthenticatedSession:
        """
        Validate a session token and return the authenticated context.

        Called by the require_session dependency on every authenticated request.
        Uses SELECT ... FOR UPDATE to prevent session fixation races.

        Args:
            raw_token: The raw session token from the HttpOnly cookie.

        Returns:
            AuthenticatedSession with user, org, and session data.

        Raises:
            AuthenticationError: If session is missing, expired, revoked, or user disabled.
        """
        digest = token_digest(raw_token, self.settings.app_secret.get_secret_value())

        auth_session = self.db.scalar(
            select(AuthSession).where(AuthSession.token_hash == digest).with_for_update()
        )
        now = datetime.now(UTC)

        if (
            not auth_session
            or auth_session.revoked_at is not None
            or aware(auth_session.expires_at) <= now
        ):
            raise AuthenticationError("Session is missing or expired")

        user = self.db.get(User, auth_session.user_id)
        if not user or not user.is_active:
            raise AuthenticationError("Account is disabled")

        auth_session.last_seen_at = now
        return AuthenticatedSession(user, self._primary_organization(user.id), auth_session)

    def verify_csrf(self, auth_session: AuthSession, raw_csrf: str) -> None:
        """
        Verify CSRF token using constant-time comparison.

        Implements double-submit pattern: the CSRF token in the request header
        must match the digest stored in the session row.

        Args:
            auth_session: The authenticated session row.
            raw_csrf: The raw CSRF token from the X-CSRF-Token header.

        Raises:
            AuthenticationError: If CSRF validation fails.
        """
        expected = token_digest(raw_csrf, self.settings.app_secret.get_secret_value())
        if not hmac.compare_digest(expected, auth_session.csrf_hash):
            raise AuthenticationError("CSRF validation failed")

    def logout(self, auth_session: AuthSession) -> None:
        """Revoke the current session (server-side)."""
        auth_session.revoked_at = datetime.now(UTC)

    def revoke_all(self, user_id: str) -> None:
        """Revoke all active sessions for a user (used after password change)."""
        now = datetime.now(UTC)
        sessions = self.db.scalars(
            select(AuthSession).where(
                AuthSession.user_id == user_id,
                AuthSession.revoked_at.is_(None),
            )
        )
        for item in sessions:
            item.revoked_at = now

    # --- Password Reset ---

    def request_password_reset(self, email: str) -> str | None:
        """
        Generate a password reset token (if user exists).

        Security: Returns None if user not found (prevents email enumeration).
        Rate limited: 3 requests per hour per email.

        Args:
            email: User's email address.

        Returns:
            Raw reset token (to be emailed) or None if user not found.
        """
        if not self.limiter.allow(f"auth:reset:{email.lower().strip()}", 3, 3600):
            return None

        user = self.db.scalar(select(User).where(User.email == email.lower().strip()))
        return self._new_one_time_token(user.id, "password_reset", 30) if user else None

    def consume_password_reset(self, raw_token: str, new_password: str) -> None:
        """
        Consume a reset token and set a new password.

        Security: Revokes ALL active sessions after password change.
        This ensures that if the account was compromised, the attacker's
        sessions are invalidated.

        Args:
            raw_token: The raw reset token from the email link.
            new_password: New plaintext password (validated by hash_password).

        Raises:
            AuthenticationError: If token is invalid or expired.
            SecurityValidationError: If new password fails strength requirements.
        """
        token = self._consume_one_time_token(raw_token, "password_reset")
        user = self.db.get(User, token.user_id)
        if not user:
            raise AuthenticationError("Invalid reset token")

        user.password_hash = hash_password(new_password)
        self.revoke_all(user.id)

    # --- Email Verification ---

    def verify_email(self, raw_token: str) -> None:
        """
        Verify email address with a single-use token.

        Args:
            raw_token: The raw verification token from the email link.

        Raises:
            AuthenticationError: If token is invalid or expired.
        """
        token = self._consume_one_time_token(raw_token, "verify_email")
        user = self.db.get(User, token.user_id)
        if not user:
            raise AuthenticationError("Invalid verification token")
        user.email_verified_at = datetime.now(UTC)

    # --- MFA (TOTP) ---

    def begin_mfa(self, user: User) -> tuple[str, str]:
        """
        Begin MFA setup: generate TOTP secret and provisioning URI.

        The secret is encrypted and stored, but MFA is NOT enabled until
        confirm_mfa() is called with a valid code. This prevents lockout
        if the user loses their authenticator app before confirming.

        Args:
            user: The authenticated user.

        Returns:
            Tuple of (raw_secret, provisioning_uri) for QR code generation.
        """
        secret = pyotp.random_base32()
        user.mfa_secret_encrypted = self._encrypt(secret)
        user.mfa_enabled = False
        uri = pyotp.TOTP(secret).provisioning_uri(user.email, issuer_name=self.settings.app_name)
        return secret, uri

    def confirm_mfa(self, user: User, code: str) -> None:
        """
        Confirm MFA setup with a valid TOTP code.

        Args:
            user: The authenticated user.
            code: 6-digit TOTP code from authenticator app.

        Raises:
            AuthenticationError: If code is invalid.
        """
        secret = self._decrypt(user.mfa_secret_encrypted)
        if not pyotp.TOTP(secret).verify(code, valid_window=1):
            raise AuthenticationError("Invalid MFA code")
        user.mfa_enabled = True

    def disable_mfa(self, user: User, password: str, code: str) -> None:
        """
        Disable MFA (requires both password and current TOTP code).

        Double-factor requirement prevents an attacker with only the password
        from disabling MFA.

        Args:
            user: The authenticated user.
            password: Current password (re-verification).
            code: Current 6-digit TOTP code.

        Raises:
            AuthenticationError: If password or code is invalid.
        """
        if not verify_password(password, user.password_hash):
            raise AuthenticationError("Invalid password")
        if not pyotp.TOTP(self._decrypt(user.mfa_secret_encrypted)).verify(code, valid_window=1):
            raise AuthenticationError("Invalid MFA code")
        user.mfa_enabled = False
        user.mfa_secret_encrypted = None

    # --- Internal Helpers ---

    def _new_one_time_token(self, user_id: str, purpose: str, minutes: int) -> str:
        """Create a single-use token (verification, reset). Returns raw token."""
        raw = new_token()
        self.db.add(
            OneTimeToken(
                user_id=user_id,
                purpose=purpose,
                token_hash=token_digest(raw, self.settings.app_secret.get_secret_value()),
                expires_at=datetime.now(UTC) + timedelta(minutes=minutes),
            )
        )
        return raw

    def _consume_one_time_token(self, raw: str, purpose: str) -> OneTimeToken:
        """
        Validate and consume a single-use token.

        Uses SELECT ... FOR UPDATE to prevent double-consumption races.

        Raises:
            AuthenticationError: If token is invalid, expired, or already consumed.
        """
        digest = token_digest(raw, self.settings.app_secret.get_secret_value())
        token = self.db.scalar(
            select(OneTimeToken)
            .where(
                OneTimeToken.token_hash == digest,
                OneTimeToken.purpose == purpose,
            )
            .with_for_update()
        )
        now = datetime.now(UTC)

        if not token or token.consumed_at or aware(token.expires_at) <= now:
            raise AuthenticationError("Token is invalid or expired")

        token.consumed_at = now
        return token

    def _primary_organization(self, user_id: str) -> str:
        """Get the user's first (primary) organization ID."""
        organization_id = self.db.scalar(
            select(Membership.organization_id)
            .where(Membership.user_id == user_id)
            .order_by(Membership.created_at)
        )
        if not organization_id:
            raise AuthenticationError("User has no organization")
        return organization_id

    def _encrypt(self, value: str) -> str:
        """Encrypt a secret for storage (MFA TOTP key)."""
        return self.cipher.encrypt(value.encode()).decode()

    def _decrypt(self, value: str | None) -> str:
        """Decrypt a stored secret. Raises if MFA setup is incomplete."""
        if not value:
            raise AuthenticationError("MFA setup is incomplete")
        return self.cipher.decrypt(value.encode()).decode()