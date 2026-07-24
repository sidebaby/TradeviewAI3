"""
Notification delivery dispatcher: webhook, email, Telegram.

Stateless async dispatcher used by the alert worker.
Each method returns a DeliveryResult (never raises for delivery failures).

Architecture:
- webhook: HTTP POST with SSRF prevention (validate_public_webhook_url + no redirects)
- email: Sync SMTP wrapped in asyncio.to_thread (non-blocking)
- telegram: Telegram Bot API sendMessage

Security:
- Webhook URLs validated for SSRF (public IPs only, HTTPS only, no credentials)
- follow_redirects=False prevents redirect-based SSRF bypass
- 8-second timeout prevents hanging connections
- Bot token never logged

FIXED: type(exc).name → type(exc).__name__ (CRITICAL — AttributeError on every failure)
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import httpx

from tradeview_pro.core.security import validate_public_webhook_url
from tradeview_pro.services.email import send_email


@dataclass(frozen=True)
class DeliveryResult:
    """
    Immutable result of a notification delivery attempt.

    Attributes:
        status: "delivered" | "retry" | "failed"
        response_code: HTTP status code (for webhook/telegram), None for email
        error: Error description (for retry/failed), None for delivered
    """
    status: str
    response_code: int | None = None
    error: str | None = None


class NotificationDispatcher:
    """
    Async notification dispatcher.

    All methods are async and never raise for delivery failures.
    Failures are captured in DeliveryResult for the caller to handle
    (logging, retry scheduling, dead-letter queue).
    """

    async def webhook(self, url: str, payload: dict[str, object]) -> DeliveryResult:
        """
        Deliver notification via HTTP POST webhook.

        Security:
        - URL validated for SSRF (public IPs, HTTPS, no credentials)
        - follow_redirects=False (prevents redirect-based SSRF)
        - 8s timeout

        Returns:
        - "delivered" on 2xx response
        - "retry" on non-2xx or connection error
        """
        validated = validate_public_webhook_url(url)
        try:
            async with httpx.AsyncClient(timeout=8, follow_redirects=False) as client:
                response = await client.post(validated, json=payload)
            if 200 <= response.status_code < 300:
                return DeliveryResult("delivered", response.status_code)
            return DeliveryResult("retry", response.status_code, "non_success_response")
        except (httpx.HTTPError, OSError) as exc:
            # FIXED: was `type(exc).name` — AttributeError (.name doesn't exist on type)
            return DeliveryResult("retry", error=type(exc).__name__)

    async def email(
        self, smtp_url: str, recipient: str, subject: str, body: str
    ) -> DeliveryResult:
        """
        Deliver notification via SMTP email.

        Wraps sync send_email in asyncio.to_thread (non-blocking).
        Returns "delivered" on success, "retry" on any failure.
        """
        try:
            await asyncio.to_thread(send_email, smtp_url, recipient, subject, body)
            return DeliveryResult("delivered")
        except Exception as exc:
            return DeliveryResult("retry", error=type(exc).__name__)

    async def telegram(self, bot_token: str, chat_id: str, text: str) -> DeliveryResult:
        """
        Deliver notification via Telegram Bot API.

        Uses sendMessage endpoint with disable_web_page_preview=True.
        Returns "failed" if bot_token is empty (not configured).
        """
        if not bot_token:
            return DeliveryResult("failed", error="telegram_not_configured")
        try:
            async with httpx.AsyncClient(timeout=8, follow_redirects=False) as client:
                response = await client.post(
                    f"https://api.telegram.org/bot{bot_token}/sendMessage",
                    json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
                )
            if 200 <= response.status_code < 300:
                return DeliveryResult("delivered", response.status_code)
            return DeliveryResult("retry", response.status_code, "telegram_non_success")
        except httpx.HTTPError as exc:
            return DeliveryResult("retry", error=type(exc).__name__)