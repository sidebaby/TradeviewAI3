"""
Symmetric encryption for secrets at rest.

Uses Fernet (AES-128-CBC + HMAC-SHA256) from the `cryptography` library.
Provides authenticated encryption: ciphertext cannot be tampered without detection.

Architecture:
- SecretCipher is instantiated once at app startup (singleton)
- Injected into services that need encryption (alerts, API keys, etc.)
- Key is derived from APP_SECRET via SHA-256 → base64 (Fernet key format)

Security properties:
- Confidentiality: AES-128-CBC
- Integrity: HMAC-SHA256 (tamper detection)
- Key derivation: SHA-256 of application secret (32 bytes → Fernet key)

Limitations (documented, not bugs):
- No key rotation (acceptable for v1; add when first rotation is needed)
- No envelope encryption (acceptable for webhook URLs; add for larger secrets)
"""

from __future__ import annotations

import base64
import hashlib
import logging

from cryptography.fernet import Fernet, InvalidToken

logger = logging.getLogger("tradeview.crypto")


class DecryptionError(ValueError):
    """
    Raised when decryption fails (tampered ciphertext, wrong key, or corrupted data).

    Inherits from ValueError for backward compatibility with callers that catch broadly.
    """
    pass


class SecretCipher:
    """
    Authenticated symmetric encryption service.

    Usage:
        cipher = SecretCipher(settings.app_secret.get_secret_value())
        encrypted = cipher.encrypt("https://hooks.example.com/trading")
        decrypted = cipher.decrypt(encrypted)  # → "https://hooks.example.com/trading"

    Thread-safe: Fernet instances are immutable after construction.
    """

    def __init__(self, application_secret: str) -> None:
        """
        Initialize cipher from application secret.

        Derives a Fernet-compatible key via SHA-256(secret) → base64url.
        The same secret always produces the same key (deterministic).

        Args:
            application_secret: The APP_SECRET value (min 32 chars in production).

        Raises:
            ValueError: If secret is empty.
        """
        if not application_secret:
            raise ValueError("Application secret must not be empty")

        key = base64.urlsafe_b64encode(
            hashlib.sha256(application_secret.encode("utf-8")).digest()
        )
        self._fernet = Fernet(key)

    def encrypt(self, value: str) -> str:
        """
        Encrypt a plaintext string.

        Returns a URL-safe base64-encoded ciphertext string.
        The ciphertext includes a timestamp (Fernet protocol) for potential TTL checks.

        Args:
            value: Plaintext to encrypt (e.g., webhook URL, API key).

        Returns:
            Encrypted string safe for database storage.

        Raises:
            ValueError: If value is empty.
        """
        if not value:
            raise ValueError("Cannot encrypt empty value")
        return self._fernet.encrypt(value.encode("utf-8")).decode("utf-8")

    def decrypt(self, value: str) -> str:
        """
        Decrypt a ciphertext string.

        Args:
            value: Ciphertext produced by encrypt().

        Returns:
            Original plaintext string.

        Raises:
            DecryptionError: If ciphertext is tampered, corrupted, or from a different key.
        """
        try:
            return self._fernet.decrypt(value.encode("utf-8")).decode("utf-8")
        except InvalidToken as exc:
            logger.warning("Decryption failed: invalid or tampered ciphertext")
            raise DecryptionError(
                "Decryption failed. The data may be corrupted or was encrypted with a different key."
            ) from exc

    def encrypt_optional(self, value: str | None) -> str | None:
        """Encrypt if not None. Convenience for optional fields."""
        if value is None:
            return None
        return self.encrypt(value)

    def decrypt_optional(self, value: str | None) -> str | None:
        """Decrypt if not None. Convenience for optional fields."""
        if value is None:
            return None
        return self.decrypt(value)