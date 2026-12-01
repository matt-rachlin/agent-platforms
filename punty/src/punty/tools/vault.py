"""Small local envelope vault for connector credentials.

Ciphertext is durable authority data; the AES-256-GCM key is supplied through
``PUNTY_TOOL_SECRET_KEY`` or generated once in a mode-0600 file. Plaintext is
only returned to ConnectorExecutor and is never model-serializable.
"""

from __future__ import annotations

import base64
import os
from pathlib import Path


class SecretVaultUnavailable(RuntimeError):
    pass


class SecretVault:
    VERSION = 1

    def __init__(self, key: bytes) -> None:
        if len(key) != 32:
            raise ValueError("tool secret encryption key must be exactly 32 bytes")
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        except ModuleNotFoundError as error:  # pragma: no cover - packaging guard
            raise SecretVaultUnavailable(
                "encrypted tool connections require the cryptography package"
            ) from error
        self._cipher = AESGCM(key)

    @classmethod
    def from_environment_or_file(cls, key_path: Path) -> SecretVault:
        encoded = os.getenv("PUNTY_TOOL_SECRET_KEY")
        if encoded:
            try:
                key = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
            except ValueError as error:
                raise SecretVaultUnavailable(
                    "PUNTY_TOOL_SECRET_KEY must be URL-safe base64"
                ) from error
            return cls(key)
        key_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            descriptor = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            key = key_path.read_bytes()
            # Refuse a group/world-readable key on POSIX instead of quietly using it.
            if os.name == "posix" and key_path.stat().st_mode & 0o077:
                raise SecretVaultUnavailable(
                    f"tool secret key permissions are too broad: {key_path}"
                ) from None
            return cls(key)
        key = os.urandom(32)
        try:
            os.write(descriptor, key)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        return cls(key)

    def encrypt(self, *, connection_id: str, name: str, value: str) -> str:
        nonce = os.urandom(12)
        associated = self._associated(connection_id, name)
        ciphertext = self._cipher.encrypt(nonce, value.encode("utf-8"), associated)
        body = bytes([self.VERSION]) + nonce + ciphertext
        return base64.urlsafe_b64encode(body).decode("ascii")

    def decrypt(self, *, connection_id: str, name: str, ciphertext: str) -> str:
        try:
            body = base64.urlsafe_b64decode(ciphertext.encode("ascii"))
            version, nonce, payload = body[0], body[1:13], body[13:]
            if version != self.VERSION or len(nonce) != 12 or not payload:
                raise ValueError("unsupported or malformed ciphertext")
            plain = self._cipher.decrypt(nonce, payload, self._associated(connection_id, name))
            return plain.decode("utf-8")
        except Exception as error:  # noqa: BLE001 - normalize crypto/parsing failures
            raise SecretVaultUnavailable("stored tool secret could not be decrypted") from error

    @staticmethod
    def _associated(connection_id: str, name: str) -> bytes:
        return f"punty/tool-secret/v1/{connection_id}/{name}".encode()


__all__ = ["SecretVault", "SecretVaultUnavailable"]
