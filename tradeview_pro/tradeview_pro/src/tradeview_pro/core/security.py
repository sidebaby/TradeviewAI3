"""
Security primitives: password hashing, validation, token generation, SSRF prevention.

This module contains pure security functions with no external I/O dependencies
(except DNS resolution in webhook validation, which is intentional for SSRF prevention).

Architecture:
- No database access
- No HTTP calls
- No state mutation
- All functions are deterministic (given same input → same output)
- SecurityValidationError is the single exception type for all validation failures

Security invariants:
- Passwords: 12-128 chars, ≥3 character classes, not in breach list
- Symbols: uppercase alphanumeric with limited special chars (max 32)
- Usernames: lowercase alphanumeric with . _ - (3-32 chars)
- Webhooks: HTTPS only, no credentials, must resolve to public IPs only
- Tokens: cryptographically random, stored as HMAC-SHA256 digests
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import re
import secrets
import socket
from dataclasses import dataclass
from urllib.parse import urlparse

import bcrypt

# ---------------------------------------------------------------------------
# Patterns
# ---------------------------------------------------------------------------

# Market symbols: AAPL, BTC-USD, BINANCE:BTCUSDT, BRK.B, ES=F
SYMBOL_RE: re.Pattern[str] = re.compile(r"^[A-Z0-9][A-Z0-9.=_^:/-]{0,31}$")

# Usernames: alice, bob_42, charlie.dev
USERNAME_RE: re.Pattern[str] = re.compile(r"^[a-zA-Z0-9_.-]{3,32}$")

# Password character class patterns
_LOWERCASE_RE: re.Pattern[str] = re.compile(r"[a-z]")
_UPPERCASE_RE: re.Pattern[str] = re.compile(r"[A-Z]")
_DIGIT_RE: re.Pattern[str] = re.compile(r"\d")
_SPECIAL_RE: re.Pattern[str] = re.compile(r"[^\w\s]")  # non-word, non-space

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_BCRYPT_ROUNDS: int = 12
_MIN_PASSWORD_LENGTH: int = 12
_MAX_PASSWORD_LENGTH: int = 128
_MIN_CHARACTER_CLASSES: int = 3
_TOKEN_BYTES: int = 32
_CSRF_TOKEN_BYTES: int = 24

# Top breached passwords (subset — extend with HaveIBeenPwned k-anonymity in production)
_COMMON_PASSWORDS: frozenset[str] = frozenset({
    "password123456", "password1234!", "qwerty123456!", "letmein12345!",
    "admin12345678!", "welcome12345!", "monkey1234567!", "dragon123456!",
    "master1234567!", "login12345678!", "princess12345!", "football12345!",
    "shadow1234567!", "sunshine12345!", "trustno123456!", "iloveyou12345!",
    "batman1234567!", "access1234567!", "hello12345678!", "charlie12345!",
    "password123!", "qwerty123!", "demo12345678!",
})


# ---------------------------------------------------------------------------
# Exception
# ---------------------------------------------------------------------------

class SecurityValidationError(ValueError):
    """
    Raised when a security validation check fails.

    Inherits from ValueError so callers can catch broadly if needed,
    but the specific type allows precise error handling.
    """
    pass


# ---------------------------------------------------------------------------
# Password Hashing
# ---------------------------------------------------------------------------

def hash_password(password: str) -> str:
    """
    Hash a password using bcrypt (cost factor 12).

    Validates password strength before hashing.
    Returns the bcrypt hash as a string suitable for database storage.

    Raises:
        SecurityValidationError: If password fails strength requirements.
    """
    validate_password(password)
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=_BCRYPT_ROUNDS)).decode("utf-8")


def verify_password(password: str, encoded: str) -> bool:
    """
    Verify a plaintext password against a stored bcrypt hash.

    Returns False (never raises) on any mismatch or malformed hash.
    This prevents timing attacks and information leakage.
    """
    try:
        return bcrypt.checkpw(password.encode("utf-8"), encoded.encode("utf-8"))
    except (ValueError, TypeError):
        return False


# ---------------------------------------------------------------------------
# Password Validation
# ---------------------------------------------------------------------------

def validate_password(password: str) -> None:
    """
    Validate password strength.

    Requirements:
    - 12 to 128 characters
    - At least 3 of 4 character classes: lowercase, uppercase, digit, special
    - Not in the known-breached password list

    Raises:
        SecurityValidationError: With a specific message for each violation.
    """
    if len(password) < _MIN_PASSWORD_LENGTH:
        raise SecurityValidationError(
            f"Password must be at least {_MIN_PASSWORD_LENGTH} characters"
        )
    if len(password) > _MAX_PASSWORD_LENGTH:
        raise SecurityValidationError(
            f"Password must be at most {_MAX_PASSWORD_LENGTH} characters"
        )

    # Count character classes present
    classes = sum((
        bool(_LOWERCASE_RE.search(password)),
        bool(_UPPERCASE_RE.search(password)),
        bool(_DIGIT_RE.search(password)),
        bool(_SPECIAL_RE.search(password)),
    ))
    if classes < _MIN_CHARACTER_CLASSES:
        raise SecurityValidationError(
            f"Password must contain at least {_MIN_CHARACTER_CLASSES} of: "
            "lowercase, uppercase, digits, special characters"
        )

    if password.lower() in _COMMON_PASSWORDS:
        raise SecurityValidationError(
            "This password is too common. Please choose a more unique password."
        )


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------

def normalize_username(value: str) -> str:
    """
    Normalize and validate a username.

    - Strips whitespace
    - Lowercases
    - Validates against USERNAME_RE (3-32 chars, alphanumeric + . _ -)

    Raises:
        SecurityValidationError: If username is invalid.
    """
    value = value.strip().lower()
    if not USERNAME_RE.fullmatch(value):
        raise SecurityValidationError(
            "Username must be 3-32 characters: letters, digits, dots, underscores, hyphens"
        )
    return value


def normalize_symbol(value: str) -> str:
    """
    Normalize and validate a market symbol.

    - Strips whitespace
    - Uppercases
    - Validates against SYMBOL_RE (1-32 chars, alphanumeric + . = _ ^ : / -)

    Supports: AAPL, BTC-USD, BINANCE:BTCUSDT, BRK.B, ES=F, ^GSPC

    Raises:
        SecurityValidationError: If symbol is invalid.
    """
    value = value.strip().upper()
    if not SYMBOL_RE.fullmatch(value):
        raise SecurityValidationError(
            f"Invalid market symbol: '{value}'. "
            "Use formats like AAPL, BTC-USD, BINANCE:BTCUSDT"
        )
    return value


# ---------------------------------------------------------------------------
# Token Generation & Hashing
# ---------------------------------------------------------------------------

def new_token(bytes_count: int = _TOKEN_BYTES) -> str:
    """
    Generate a cryptographically secure URL-safe token.

    Default 32 bytes → 43 characters. Used for session tokens, reset tokens, etc.
    """
    return secrets.token_urlsafe(bytes_count)


def token_digest(token: str, pepper: str) -> str:
    """
    Compute HMAC-SHA256 digest of a token for secure storage.

    The pepper is a server-side secret (not stored in DB).
    Store only the digest; compare via constant-time comparison.
    """
    return hmac.new(
        pepper.encode("utf-8"),
        token.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def verify_token_digest(token: str, stored_digest: str, pepper: str) -> bool:
    """
    Verify a token against its stored HMAC digest using constant-time comparison.

    Prevents timing attacks on token verification.
    """
    computed = token_digest(token, pepper)
    return hmac.compare_digest(computed, stored_digest)


def redact_ip(ip: str, pepper: str) -> str:
    """
    Pseudonymize an IP address for privacy-preserving logging.

    Returns a truncated HMAC digest (24 hex chars). Not reversible without pepper.
    GDPR-friendly: not personal data without the pepper.
    """
    return token_digest(ip, pepper)[:24]


# ---------------------------------------------------------------------------
# Webhook URL Validation (SSRF Prevention)
# ---------------------------------------------------------------------------

def validate_public_webhook_url(value: str) -> str:
    """
    Validate a webhook URL for safety (SSRF prevention).

    Requirements:
    - Must be HTTPS (no HTTP, no other schemes)
    - Must not contain embedded credentials (user:pass@host)
    - Hostname must resolve via DNS
    - ALL resolved IPs must be globally routable (no private, loopback, link-local)

    This prevents:
    - SSRF to internal services (169.254.169.254, 10.x, 192.168.x, 127.0.0.1)
    - Credential leakage via URL userinfo
    - Non-HTTPS interception

    Raises:
        SecurityValidationError: If any check fails.

    Note:
        DNS resolution is synchronous and blocking. This is intentional:
        - Called from sync endpoints (no event loop concern)
        - Must resolve BEFORE storing the URL
        - Engineering Proposal EP-001: inject async resolver in future
    """
    parsed = urlparse(value)

    # Scheme check
    if parsed.scheme != "https":
        raise SecurityValidationError("Webhook URL must use HTTPS")

    # Hostname must exist
    if not parsed.hostname:
        raise SecurityValidationError("Webhook URL must have a valid hostname")

    # No embedded credentials
    if parsed.username or parsed.password:
        raise SecurityValidationError("Webhook URL must not contain credentials")

    # DNS resolution + IP validation
    try:
        addresses = {
            item[4][0]
            for item in socket.getaddrinfo(parsed.hostname, 443, socket.AF_UNSPEC, socket.SOCK_STREAM)
        }
    except socket.gaierror as exc:
        raise SecurityValidationError(
            f"Webhook hostname '{parsed.hostname}' does not resolve"
        ) from exc

    if not addresses:
        raise SecurityValidationError("Webhook hostname resolved to no addresses")

    for raw in addresses:
        address = ipaddress.ip_address(raw)
        if not address.is_global:
            raise SecurityValidationError(
                f"Webhook must resolve only to public addresses "
                f"(got {raw} which is {address.is_private and 'private' or 'non-global'})"
            )

    return value


# ---------------------------------------------------------------------------
# Session Secrets
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class SessionSecrets:
    """
    Immutable pair of secrets for a new session.

    - token: HttpOnly cookie value (43 chars, URL-safe)
    - csrf: CSRF token for double-submit pattern (32 chars, URL-safe)

    Both are generated from os.urandom via secrets.token_urlsafe.
    """
    token: str
    csrf: str

    @classmethod
    def create(cls) -> "SessionSecrets":
        """Generate a new cryptographically random session secret pair."""
        return cls(
            token=new_token(_TOKEN_BYTES),
            csrf=new_token(_CSRF_TOKEN_BYTES),
        )