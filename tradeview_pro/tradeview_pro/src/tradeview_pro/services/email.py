"""
Transactional email delivery via SMTP.

Handles: email verification, password reset, alert notifications.

Architecture:
- Stateless, fire-and-forget (called via FastAPI BackgroundTasks)
- Supports smtp:// (STARTTLS on 587) and smtps:// (implicit TLS on 465)
- SMTP URL format: smtp://user:password@host:port or smtps://user:password@host:port
- No connection pooling (new connection per email). Acceptable for current volume.
  See EP-015 for future pooling.

Security:
- Credentials extracted from URL (never logged)
- STARTTLS enforced for smtp:// scheme
- 10-second timeout prevents hanging connections
"""

from __future__ import annotations

import smtplib
from email.message import EmailMessage
from urllib.parse import unquote, urlparse


class EmailDeliveryError(RuntimeError):
    """Raised when email delivery fails (SMTP error, connection timeout, misconfiguration)."""
    pass


def send_email(smtp_url: str, recipient: str, subject: str, body: str) -> None:
    """
    Send a plain-text email via SMTP.

    Args:
        smtp_url: SMTP connection URL (smtp:// or smtps:// with credentials).
        recipient: Destination email address.
        subject: Email subject line.
        body: Plain-text email body.

    Raises:
        EmailDeliveryError: If SMTP URL is misconfigured or delivery fails.

    Note:
        This function is called via FastAPI BackgroundTasks. Exceptions are
        logged but do not affect the HTTP response. The user action (register,
        reset) succeeds regardless of email delivery.
    """
    parsed = urlparse(smtp_url)

    if parsed.scheme not in {"smtp", "smtps"} or not parsed.hostname:
        raise EmailDeliveryError("SMTP_URL is not configured correctly")

    port = parsed.port or (465 if parsed.scheme == "smtps" else 587)
    username = unquote(parsed.username or "")
    password = unquote(parsed.password or "")
    sender = username or "noreply@localhost"

    message = EmailMessage()
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = subject
    message.set_content(body)

    client_class = smtplib.SMTP_SSL if parsed.scheme == "smtps" else smtplib.SMTP

    try:
        with client_class(parsed.hostname, port, timeout=10) as client:
            if parsed.scheme == "smtp":
                client.starttls()
            if username:
                client.login(username, password)
            client.send_message(message)
    except (OSError, smtplib.SMTPException) as exc:
        raise EmailDeliveryError("Email delivery failed") from exc