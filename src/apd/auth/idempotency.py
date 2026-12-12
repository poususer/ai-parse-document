"""Transactional idempotency service wrapping `IdempotencyRepository`."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from apd.contracts import ApdContractError, ErrorCode, ErrorItem, ErrorScope
from apd.storage import IdempotencyLookupResult, IdempotencyRepository, hmac_digest, sha256_bytes


class IdempotencyService:
    """Computes keyed request digests and coordinates transactional idempotency."""

    def __init__(
        self,
        *,
        hmac_key: str,
        repository: IdempotencyRepository | None = None,
        ttl_hours: int = 24,
    ) -> None:
        self._hmac_key = hmac_key
        self._repo = repository or IdempotencyRepository()
        self._ttl_hours = ttl_hours

    def require_key(self, idempotency_key: str | None) -> str:
        """Validate presence of `Idempotency-Key` header."""
        if idempotency_key is None or not idempotency_key.strip():
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                "Idempotency-Key header is required",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.REQUEST,
                        ref_id="Idempotency-Key",
                        code=ErrorCode.REQ_INVALID,
                        retryable=False,
                    )
                ],
            )
        return idempotency_key.strip()

    def compute_request_digest(
        self,
        *,
        payload: Any,
        if_match: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> bytes:
        """Compute deterministic SHA-256 over canonical payload, If-Match, and optional digests."""
        canonical = json.dumps(
            {
                "payload": payload,
                "if_match": if_match,
                "extra": extra or {},
            },
            sort_keys=True,
            separators=(",", ":"),
            default=str,
            ensure_ascii=False,
        ).encode("utf-8")
        return sha256_bytes(canonical)

    def begin_or_replay(
        self,
        session: Session,
        *,
        user_id: uuid.UUID,
        method: str,
        actual_path: str,
        idempotency_key: str,
        request_digest: bytes,
    ) -> IdempotencyLookupResult:
        """Begin a new idempotent request or replay/reject an existing one."""
        key_digest = hmac_digest(self._hmac_key, idempotency_key)
        expires_at = datetime.now(UTC) + timedelta(hours=self._ttl_hours)
        return self._repo.begin_or_replay(
            session,
            user_id=user_id,
            method=method.upper(),
            route=actual_path,
            key_digest=key_digest,
            request_digest=request_digest,
            expires_at=expires_at,
        )

    def complete(
        self,
        session: Session,
        *,
        record_id: uuid.UUID,
        resource_id: uuid.UUID | None,
        response_status: int,
        response_ref: dict[str, Any] | None = None,
    ) -> None:
        """Persist completed response reference inside the mutating transaction."""
        self._repo.complete(
            session,
            record_id=record_id,
            resource_id=resource_id,
            response_status=response_status,
            response_ref=response_ref,
        )
