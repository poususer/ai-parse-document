"""PII placeholder masking round-trip and strict encrypted mapping verification."""

from __future__ import annotations

import json
import math
import secrets
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

from cryptography.fernet import Fernet, InvalidToken
from pydantic import Field, model_validator

if TYPE_CHECKING:
    from redis import Redis

from apd.contracts import (
    ApdContractError,
    BusinessFieldPath,
    ContractModel,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    MaskingMode,
    ModelPurpose,
    OpaqueId,
    SensitivityLevel,
    Sha256Hex,
)
from apd.policy.egress import WHITELIST_EXTRACT_FIELDS
from apd.policy.redaction import scan_credentials

MAX_MASK_TTL_SECONDS = 600  # 10 minutes (AI design §3.1, Data design §5)


class MaskingItemInput(ContractModel):
    """Positioned candidate value and evidence awaiting PII placeholder masking."""

    field_path: BusinessFieldPath
    value: str
    doc_id: OpaqueId
    page: int = Field(ge=1)
    element_id: OpaqueId
    span_start: int = Field(ge=0)
    span_end: int = Field(ge=0)
    source_sha256: Sha256Hex
    evidence_snippet: str | None = None

    @model_validator(mode="after")
    def _validate_span(self) -> MaskingItemInput:
        if self.span_end < self.span_start:
            raise ValueError("span_end must be >= span_start")
        return self


class MaskedItem(ContractModel):
    """Outbound item containing only opaque call-scoped placeholders and aliases."""

    field_path: BusinessFieldPath
    placeholder: str = Field(min_length=1)
    doc_alias: str = Field(min_length=1)
    page: int = Field(ge=1)
    element_alias: str = Field(min_length=1)
    snippet_placeholder: str | None = None


class MaskedOutboundBundle(ContractModel):
    """Outbound masked payload metadata bound to a single ModelGateway call_id."""

    call_id: OpaqueId
    task_id: OpaqueId
    purpose: ModelPurpose
    masking_mode: Literal[MaskingMode.PII_MASKED] = MaskingMode.PII_MASKED
    items: list[MaskedItem]
    expires_at: datetime


class OutboundResponseItem(ContractModel):
    """Model response item referencing issued opaque placeholders for restoration."""

    field_path: BusinessFieldPath
    placeholder: str = Field(min_length=1)
    doc_alias: str = Field(min_length=1)
    page: int = Field(ge=1)
    element_alias: str = Field(min_length=1)
    snippet_placeholder: str | None = None


class RestoredItem(ContractModel):
    """Restored local value verified against encrypted mapping and source hash."""

    field_path: BusinessFieldPath
    value: str
    doc_id: OpaqueId
    page: int = Field(ge=1)
    element_id: OpaqueId
    span_start: int
    span_end: int
    evidence_snippet: str | None = None


class _StoredMappingEntry(ContractModel):
    field_path: BusinessFieldPath
    placeholder: str
    doc_alias: str
    doc_id: OpaqueId
    page: int
    element_id: OpaqueId
    element_alias: str
    span_start: int
    span_end: int
    source_sha256: Sha256Hex
    value: str
    snippet_placeholder: str | None = None
    evidence_snippet: str | None = None


class _StoredMappingPayload(ContractModel):
    call_id: OpaqueId
    task_id: OpaqueId
    purpose: ModelPurpose
    company_id: OpaqueId | None = None
    uploaded_by: OpaqueId | None = None
    batch_id: OpaqueId | None = None
    binding_revision: int | None = None
    created_at: datetime
    expires_at: datetime
    entries: list[_StoredMappingEntry]


@runtime_checkable
class MaskingMappingStore(Protocol):
    """Encrypted ephemeral mapping store protocol (e.g. Redis apd:v1:mask:{call_id})."""

    def put_encrypted(self, call_id: str, ciphertext: bytes, expires_at: datetime) -> None:
        """Persist encrypted mapping bytes until expires_at."""
        ...

    def pop_encrypted(self, call_id: str) -> bytes | None:
        """Atomically retrieve and delete encrypted mapping bytes (one-time consume)."""
        ...


class InMemoryEncryptedMaskStore:
    """In-memory encrypted store simulating Redis apd:v1:mask:{call_id} semantics."""

    def __init__(self) -> None:
        self._records: dict[str, tuple[bytes, datetime]] = {}

    def put_encrypted(self, call_id: str, ciphertext: bytes, expires_at: datetime) -> None:
        self._records[call_id] = (ciphertext, expires_at)

    def pop_encrypted(self, call_id: str) -> bytes | None:
        rec = self._records.pop(call_id, None)
        if rec is None:
            return None
        return rec[0]

    def has_key(self, call_id: str) -> bool:
        """Return True if an unconsumed mapping entry currently exists."""
        return call_id in self._records

    def corrupt_for_test(self, call_id: str, tampered: bytes) -> None:
        """Replace stored ciphertext to simulate tampering in unit tests."""
        if call_id in self._records:
            _, exp = self._records[call_id]
            self._records[call_id] = (tampered, exp)


class RedisEncryptedMaskStore:
    """Redis-backed encrypted ephemeral mapping store (`apd:v1:mask:{call_id}`)."""

    def __init__(
        self,
        client: Redis,
        *,
        now_fn: Callable[[], datetime] | None = None,
        key_prefix: str = "apd:v1:mask:",
    ) -> None:
        self._client = client
        self._now_fn = now_fn or (lambda: datetime.now(UTC))
        self._key_prefix = key_prefix

    def _key(self, call_id: str) -> str:
        return f"{self._key_prefix}{call_id}"

    def put_encrypted(self, call_id: str, ciphertext: bytes, expires_at: datetime) -> None:
        """Persist encrypted ciphertext in Redis with bounded TTL (max 600s)."""
        now = self._now_fn()
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        exp = expires_at if expires_at.tzinfo is not None else expires_at.replace(tzinfo=UTC)
        remaining = (exp - now).total_seconds()
        if remaining <= 0:
            return
        ttl_seconds = max(1, min(MAX_MASK_TTL_SECONDS, math.ceil(remaining)))
        self._client.set(self._key(call_id), ciphertext, ex=ttl_seconds)

    def pop_encrypted(self, call_id: str) -> bytes | None:
        """Atomically read and delete ciphertext from Redis; return None if missing/expired."""
        key = self._key(call_id)
        pipe = self._client.pipeline()
        pipe.get(key)
        pipe.delete(key)
        raw, _ = pipe.execute()
        if raw is None:
            return None
        return raw if isinstance(raw, bytes) else str(raw).encode("utf-8")

    def has_key(self, call_id: str) -> bool:
        """Return True if an unconsumed mapping key exists in Redis."""
        return bool(self._client.exists(self._key(call_id)))


def _deny_egress(reason: str, *, ref_id: str, field_path: str | None = None) -> ApdContractError:
    return ApdContractError(
        ErrorCode.POLICY_EGRESS_DENIED,
        reason,
        errors=[
            ErrorItem(
                scope=ErrorScope.TASK,
                ref_id=ref_id,
                code=ErrorCode.POLICY_EGRESS_DENIED,
                retryable=False,
                field_path=field_path,
            )
        ],
    )


class PiiMasker:
    """Local PII placeholder masker with encrypted one-time binding store."""

    def __init__(
        self,
        *,
        store: MaskingMappingStore | None = None,
        fernet_key: bytes | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._store: MaskingMappingStore = store or InMemoryEncryptedMaskStore()
        self._fernet = Fernet(fernet_key or Fernet.generate_key())
        self._now_fn = now_fn or (lambda: datetime.now(UTC))

    @property
    def store(self) -> MaskingMappingStore:
        """Return the underlying mapping store."""
        return self._store

    def mask(
        self,
        *,
        task_id: OpaqueId,
        purpose: ModelPurpose,
        sensitivity_level: SensitivityLevel,
        items: Sequence[MaskingItemInput],
        company_id: OpaqueId | None = None,
        uploaded_by: OpaqueId | None = None,
        batch_id: OpaqueId | None = None,
        binding_revision: int | None = None,
        ttl_seconds: int = MAX_MASK_TTL_SECONDS,
    ) -> MaskedOutboundBundle:
        """Project whitelisted fields, generate opaque placeholders, and store encrypted mapping."""
        if sensitivity_level == SensitivityLevel.SENSITIVE and purpose == ModelPurpose.JUDGE:
            raise _deny_egress(
                "SENSITIVE data cannot be masked for external LLM-as-a-Judge",
                ref_id=task_id,
            )

        if not items:
            raise _deny_egress("Masking requires at least one candidate item", ref_id=task_id)

        if ttl_seconds <= 0 or ttl_seconds > MAX_MASK_TTL_SECONDS:
            raise _deny_egress(
                f"Mask TTL must be between 1 and {MAX_MASK_TTL_SECONDS} seconds",
                ref_id=task_id,
            )

        has_company_binding = company_id is not None
        has_pending_binding = (
            uploaded_by is not None and batch_id is not None and binding_revision is not None
        )
        if not has_company_binding and not has_pending_binding:
            raise _deny_egress(
                "Mask mapping requires company_id or (uploaded_by, batch_id, binding_revision)",
                ref_id=task_id,
            )

        now = self._now_fn()
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        expires_at = now + timedelta(seconds=ttl_seconds)
        call_id = f"call-{secrets.token_hex(12)}"

        doc_aliases: dict[str, str] = {}
        elem_aliases: dict[tuple[str, int, str], str] = {}
        outbound_items: list[MaskedItem] = []
        stored_entries: list[_StoredMappingEntry] = []

        for item in items:
            if (
                sensitivity_level == SensitivityLevel.SENSITIVE
                and purpose == ModelPurpose.EXTRACT
                and item.field_path not in WHITELIST_EXTRACT_FIELDS
            ):
                raise _deny_egress(
                    f"Field {item.field_path!r} is not whitelisted for SENSITIVE external EXTRACT",
                    ref_id=task_id,
                    field_path=item.field_path,
                )

            if scan_credentials(item.value).has_credentials or (
                item.evidence_snippet is not None
                and scan_credentials(item.evidence_snippet).has_credentials
            ):
                raise _deny_egress(
                    "Credential pattern detected during PII masking; outbound refused",
                    ref_id=task_id,
                    field_path=item.field_path,
                )

            doc_alias = doc_aliases.setdefault(item.doc_id, f"doc_{len(doc_aliases) + 1}")
            elem_key = (item.doc_id, item.page, item.element_id)
            elem_alias = elem_aliases.setdefault(elem_key, f"el_{len(elem_aliases) + 1}")
            placeholder = f"<<PH_{secrets.token_hex(8)}>>"
            snippet_placeholder = (
                f"<<SNIP_{secrets.token_hex(8)}>>" if item.evidence_snippet is not None else None
            )

            outbound_items.append(
                MaskedItem(
                    field_path=item.field_path,
                    placeholder=placeholder,
                    doc_alias=doc_alias,
                    page=item.page,
                    element_alias=elem_alias,
                    snippet_placeholder=snippet_placeholder,
                )
            )
            stored_entries.append(
                _StoredMappingEntry(
                    field_path=item.field_path,
                    placeholder=placeholder,
                    doc_alias=doc_alias,
                    doc_id=item.doc_id,
                    page=item.page,
                    element_id=item.element_id,
                    element_alias=elem_alias,
                    span_start=item.span_start,
                    span_end=item.span_end,
                    source_sha256=item.source_sha256,
                    value=item.value,
                    snippet_placeholder=snippet_placeholder,
                    evidence_snippet=item.evidence_snippet,
                )
            )

        payload = _StoredMappingPayload(
            call_id=call_id,
            task_id=task_id,
            purpose=purpose,
            company_id=company_id,
            uploaded_by=uploaded_by,
            batch_id=batch_id,
            binding_revision=binding_revision,
            created_at=now,
            expires_at=expires_at,
            entries=stored_entries,
        )
        ciphertext = self._fernet.encrypt(payload.model_dump_json().encode("utf-8"))
        self._store.put_encrypted(call_id, ciphertext, expires_at)

        return MaskedOutboundBundle(
            call_id=call_id,
            task_id=task_id,
            purpose=purpose,
            items=outbound_items,
            expires_at=expires_at,
        )

    def restore(
        self,
        *,
        call_id: OpaqueId,
        task_id: OpaqueId,
        purpose: ModelPurpose,
        response_items: Sequence[OutboundResponseItem],
        current_source_hashes: dict[str, str],
        company_id: OpaqueId | None = None,
        uploaded_by: OpaqueId | None = None,
        batch_id: OpaqueId | None = None,
        binding_revision: int | None = None,
        ir_text_verifier: Callable[[str, int, str, str], bool] | None = None,
    ) -> list[RestoredItem]:
        """Atomically consume mapping, verify bindings/TTL/positions, and restore values."""
        ciphertext = self._store.pop_encrypted(call_id)
        if ciphertext is None:
            raise _deny_egress(
                "Mask mapping missing, expired, or already consumed",
                ref_id=task_id,
            )

        try:
            raw_json = self._fernet.decrypt(ciphertext).decode("utf-8")
            stored = _StoredMappingPayload.model_validate(json.loads(raw_json))
        except (InvalidToken, UnicodeDecodeError, ValueError) as exc:
            raise _deny_egress(
                "Mask mapping failed decryption or integrity verification",
                ref_id=task_id,
            ) from exc

        now = self._now_fn()
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        exp = stored.expires_at
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=UTC)
        if now > exp:
            raise _deny_egress("Mask mapping expired before restoration", ref_id=task_id)

        if (
            stored.call_id != call_id
            or stored.task_id != task_id
            or stored.purpose != purpose
            or stored.company_id != company_id
            or stored.uploaded_by != uploaded_by
            or stored.batch_id != batch_id
            or stored.binding_revision != binding_revision
        ):
            raise _deny_egress(
                "Mask mapping context binding mismatch; refusing restoration",
                ref_id=task_id,
            )

        by_placeholder = {entry.placeholder: entry for entry in stored.entries}
        restored: list[RestoredItem] = []

        for resp in response_items:
            entry = by_placeholder.get(resp.placeholder)
            if entry is None:
                raise _deny_egress(
                    "Unknown, tampered, or spliced placeholder in outbound response",
                    ref_id=task_id,
                    field_path=resp.field_path,
                )
            if resp.field_path != entry.field_path:
                raise _deny_egress(
                    "Cross-field placeholder reuse detected; refusing restoration",
                    ref_id=task_id,
                    field_path=resp.field_path,
                )
            if (
                resp.doc_alias != entry.doc_alias
                or resp.page != entry.page
                or resp.element_alias != entry.element_alias
            ):
                raise _deny_egress(
                    "Cross-location placeholder reuse detected; refusing restoration",
                    ref_id=task_id,
                    field_path=resp.field_path,
                )
            if resp.snippet_placeholder != entry.snippet_placeholder:
                raise _deny_egress(
                    "Snippet placeholder mismatch or tampering detected",
                    ref_id=task_id,
                    field_path=resp.field_path,
                )
            if current_source_hashes.get(entry.doc_id) != entry.source_sha256:
                raise _deny_egress(
                    "Source document digest changed since masking; refusing restoration",
                    ref_id=task_id,
                    field_path=resp.field_path,
                )
            if ir_text_verifier is not None and not ir_text_verifier(
                entry.doc_id, entry.page, entry.element_id, entry.value
            ):
                raise _deny_egress(
                    "Restored value failed verbatim IR verification",
                    ref_id=task_id,
                    field_path=resp.field_path,
                )

            restored.append(
                RestoredItem(
                    field_path=entry.field_path,
                    value=entry.value,
                    doc_id=entry.doc_id,
                    page=entry.page,
                    element_id=entry.element_id,
                    span_start=entry.span_start,
                    span_end=entry.span_end,
                    evidence_snippet=entry.evidence_snippet,
                )
            )

        return restored


__all__ = [
    "MAX_MASK_TTL_SECONDS",
    "InMemoryEncryptedMaskStore",
    "MaskedItem",
    "MaskedOutboundBundle",
    "MaskingItemInput",
    "MaskingMappingStore",
    "OutboundResponseItem",
    "PiiMasker",
    "RedisEncryptedMaskStore",
    "RestoredItem",
]
