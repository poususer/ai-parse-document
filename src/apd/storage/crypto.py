"""Cryptographic, SHA-256, HMAC, and authenticated encryption helpers."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from apd.contracts import ApdContractError, ErrorCode, ErrorItem, ErrorScope


def sha256_bytes(data: bytes) -> bytes:
    """Return raw 32-byte SHA-256 digest."""
    return hashlib.sha256(data).digest()


def sha256_hex(data: bytes) -> str:
    """Return lowercase 64-char hexadecimal SHA-256 digest."""
    return hashlib.sha256(data).hexdigest()


def hex_to_bytes32(hex_digest: str) -> bytes:
    """Convert a 64-character hex SHA-256 string to 32 raw bytes."""
    normalized = hex_digest.strip().lower()
    raw = bytes.fromhex(normalized)
    if len(raw) != 32:
        raise ValueError("SHA-256 digest must decode to exactly 32 bytes")
    return raw


def bytes32_to_hex(raw: bytes) -> str:
    """Convert raw 32-byte digest to lowercase 64-char hex string."""
    if len(raw) != 32:
        raise ValueError("SHA-256 bytea must be exactly 32 bytes")
    return raw.hex()


def hmac_digest(key: bytes | str, value: str) -> bytes:
    """Compute keyed HMAC-SHA256 digest for sensitive equality lookup indexes."""
    key_bytes = key.encode("utf-8") if isinstance(key, str) else key
    return hmac.new(key_bytes, value.encode("utf-8"), hashlib.sha256).digest()


def derive_fernet_key(secret: bytes | str) -> bytes:
    """Derive a valid 32-byte URL-safe base64 Fernet key from an arbitrary secret."""
    secret_bytes = secret.encode("utf-8") if isinstance(secret, str) else secret
    try:
        decoded = base64.urlsafe_b64decode(secret_bytes)
        if len(decoded) == 32 and len(secret_bytes) == 44:
            return secret_bytes
    except Exception:
        pass
    digest = hashlib.sha256(secret_bytes).digest()
    return base64.urlsafe_b64encode(digest)


def encrypt_bytes(secret: bytes | str, plaintext: bytes) -> bytes:
    """Encrypt bytes using authenticated symmetric Fernet encryption."""
    fernet = Fernet(derive_fernet_key(secret))
    return fernet.encrypt(plaintext)


def decrypt_bytes(secret: bytes | str, token: bytes, *, ttl_seconds: int | None = None) -> bytes:
    """Decrypt Fernet-encrypted bytes; fail closed on invalid or expired token."""
    fernet = Fernet(derive_fernet_key(secret))
    try:
        return fernet.decrypt(token, ttl=ttl_seconds)
    except InvalidToken as exc:
        raise ApdContractError(
            ErrorCode.POLICY_EGRESS_DENIED,
            "Encrypted payload is invalid or expired",
            errors=[
                ErrorItem(
                    scope=ErrorScope.REQUEST,
                    ref_id="encrypted-payload",
                    code=ErrorCode.POLICY_EGRESS_DENIED,
                    retryable=False,
                )
            ],
        ) from exc


def encrypt_json(secret: bytes | str, payload: dict[str, Any]) -> bytes:
    """Serialize a dict as canonical UTF-8 JSON and encrypt it."""
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return encrypt_bytes(secret, raw)


def decrypt_json(
    secret: bytes | str,
    token: bytes,
    *,
    ttl_seconds: int | None = None,
) -> dict[str, Any]:
    """Decrypt and parse a JSON object payload."""
    raw = decrypt_bytes(secret, token, ttl_seconds=ttl_seconds)
    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ApdContractError(
            ErrorCode.POLICY_EGRESS_DENIED,
            "Decrypted payload is not a JSON object",
        )
    return parsed
