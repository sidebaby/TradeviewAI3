"""
Application configuration via environment variables.

This module is the single source of truth for all runtime settings.
Every other module accesses configuration exclusively through get_settings().

Security:
- Secrets are wrapped in SecretStr (never logged, never serialized)
- Production environment enforces HTTPS, Postgres, strong secrets, Stripe keys
- Development defaults are safe for local use only

Architecture:
- Immutable singleton via @lru_cache
- Pydantic v2 validation at import time (fail-fast on misconfiguration)
- No I/O beyond reading .env file
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """
    Central application settings.

    All values are read from environment variables (or .env file).
    Field names map to env vars: app_secret → APP_SECRET, database_url → DATABASE_URL, etc.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        case_sensitive=False,
    )

    # --- Application ---
    app_name: str = "TradeView Pro"
    app_env: Literal["development", "test", "staging", "production"] = "development"
    app_version: str = "1.0.0"
    app_secret: SecretStr = SecretStr("development-only-secret-change-me")
    api_prefix: str = "/api/v1"
    web_origin: str = "http://localhost:3000"
    debug_tokens: bool = False  # Expose dev tokens in responses (NEVER true in prod)

    # --- Session / Auth ---
    cookie_name: str = "tvp_session"
    cookie_secure: bool = False
    session_hours: int = Field(default=12, ge=1, le=720)
    password_pepper: SecretStr = SecretStr("")

    # --- Database ---
    database_url: str = "sqlite:///./tradeview_dev.db"
    database_echo: bool = False

    # --- Cache / Rate Limiting ---
    redis_url: str = "redis://localhost:6379/0"

    # --- Market Data ---
    market_data_providers: str = "yfinance"
    polygon_api_key: SecretStr = SecretStr("")
    twelvedata_api_key: SecretStr = SecretStr("")
    alpha_vantage_api_key: SecretStr = SecretStr("")
    market_cache_seconds: int = Field(default=30, ge=1, le=3600)
    production_realtime: bool = False  # Gate: only True with licensed provider

    # --- AI / LLM ---
    openai_api_key: SecretStr = SecretStr("")
    anthropic_api_key: SecretStr = SecretStr("")
    ai_model: str = "gpt-4o-mini"
    ai_timeout_seconds: int = Field(default=30, ge=5, le=120)
    ai_max_tokens: int = Field(default=4096, ge=256, le=32768)

    # --- Billing (Stripe) ---
    stripe_secret_key: SecretStr = SecretStr("")
    stripe_webhook_secret: SecretStr = SecretStr("")
    stripe_pro_price_id: str = ""
    stripe_elite_price_id: str = ""

    # --- Notifications ---
    smtp_url: SecretStr = SecretStr("")
    telegram_bot_token: SecretStr = SecretStr("")

    # --- Observability ---
    sentry_dsn: SecretStr = SecretStr("")
    log_level: str = "INFO"

    # --- CORS ---
    cors_origins: str = "http://localhost:3000,http://localhost:5173"

    # --- Validators ---

    @field_validator("web_origin")
    @classmethod
    def no_trailing_slash(cls, value: str) -> str:
        """Strip trailing slash to prevent double-slash in URL construction."""
        return value.rstrip("/")

    @model_validator(mode="after")
    def production_safety(self) -> "Settings":
        """
        Enforce security invariants outside development/test.

        This validator runs after all fields are populated.
        It raises ValueError (→ startup crash) if any invariant is violated.
        Fail-fast is intentional: a misconfigured production instance must not start.
        """
        if self.app_env not in {"staging", "production"}:
            return self

        raw_secret = self.app_secret.get_secret_value()

        # Secret strength
        if len(raw_secret) < 32 or any(
            raw_secret.startswith(prefix)
            for prefix in ("development-", "replace-", "change-")
        ):
            raise ValueError(
                "APP_SECRET must be a unique random value of at least 32 characters "
                "in staging/production. Generate one with: python -c \"import secrets; print(secrets.token_urlsafe(48))\""
            )

        # HTTPS enforcement
        if not self.web_origin.startswith("https://"):
            raise ValueError("WEB_ORIGIN must use HTTPS in staging/production")

        # Database enforcement
        if self.database_url.startswith("sqlite"):
            raise ValueError(
                "PostgreSQL is required in staging/production. "
                "Set DATABASE_URL=postgresql+asyncpg://user:pass@host:5432/tradeview"
            )

        # Cookie security
        if not self.cookie_secure:
            raise ValueError("COOKIE_SECURE must be true in staging/production")

        # Email required for verification/recovery
        if not self.smtp_url.get_secret_value():
            raise ValueError("SMTP_URL is required for email verification and password recovery")

        # Stripe required for paid tiers
        if not (
            self.stripe_secret_key.get_secret_value()
            and self.stripe_webhook_secret.get_secret_value()
            and self.stripe_pro_price_id
            and self.stripe_elite_price_id
        ):
            raise ValueError(
                "Stripe credentials (STRIPE_SECRET_KEY, STRIPE_WEBHOOK_SECRET) "
                "and price IDs (STRIPE_PRO_PRICE_ID, STRIPE_ELITE_PRICE_ID) "
                "are required in staging/production"
            )

        # Licensed market data provider required
        licensed = (
            ("polygon" in self.providers and self.polygon_api_key.get_secret_value())
            or ("twelvedata" in self.providers and self.twelvedata_api_key.get_secret_value())
        )
        if not licensed:
            raise ValueError(
                "A licensed commercial market-data provider (Polygon or TwelveData) "
                "is required in staging/production. yfinance is development-only."
            )

        # Debug tokens must never be enabled
        if self.debug_tokens:
            raise ValueError("DEBUG_TOKENS must be false in staging/production")

        return self

    # --- Properties ---

    @property
    def providers(self) -> tuple[str, ...]:
        """Parse comma-separated provider list into a tuple."""
        return tuple(
            x.strip().lower()
            for x in self.market_data_providers.split(",")
            if x.strip()
        )

    @property
    def cors_origins_list(self) -> list[str]:
        """Parse comma-separated CORS origins into a list."""
        return [
            x.strip()
            for x in self.cors_origins.split(",")
            if x.strip()
        ]


@lru_cache
def get_settings() -> Settings:
    """
    Application settings singleton.

    Cached after first call. Settings are immutable for the process lifetime.
    For testing, use Settings() directly or clear the cache:
        get_settings.cache_clear()
    """
    return Settings()