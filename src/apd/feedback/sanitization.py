"""PII/credential sanitization, de-valued rule construction, and SFT/LoRA JSONL validation."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from typing import Any

from apd.contracts import (
    ApdContractError,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    FeedbackTargetKind,
    SftJsonlMessage,
    SftJsonlRecord,
)
from apd.policy.redaction import redact_credentials, scan_credentials, scan_residual_pii

_FORBIDDEN_RAW_RULE_KEYS: frozenset[str] = frozenset(
    {
        "raw_value",
        "old_value",
        "new_value",
        "customer_name",
        "client_value",
        "ein",
        "ssn",
        "passport_number",
    }
)

_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_EIN_RE = re.compile(r"\b\d{2}-\d{7}\b")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)")
_PASSPORT_RE = re.compile(r"\b(?:passport\s*(?:no\.?|number|#)?\s*[:=]?\s*)[A-Z0-9]{6,12}\b", re.I)

_PII_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (_SSN_RE, "[REDACTED_SSN]"),
    (_EIN_RE, "[REDACTED_EIN]"),
    (_EMAIL_RE, "[REDACTED_EMAIL]"),
    (_PHONE_RE, "[REDACTED_PHONE]"),
    (_PASSPORT_RE, "[REDACTED_PASSPORT]"),
)

_FIELD_NORMALIZER_MAP: dict[str, dict[str, Any]] = {
    "company.ein": {"normalizer": "EIN_9_DIGITS", "strip_delimiters": True},
    "company.legal_name": {"normalizer": "LEGAL_SUFFIX_CANONICAL", "case_fold": "UPPER"},
    "company.entity_type": {"normalizer": "ENTITY_TYPE_DICTIONARY"},
    "company.formation_date": {"normalizer": "ISO_DATE_YYYY_MM_DD", "reject_ambiguous": True},
    "company.registration_country": {"normalizer": "ISO_COUNTRY_ALPHA2"},
    "company.registration_state": {"normalizer": "US_STATE_CODE_2"},
    "contact.email": {"normalizer": "EMAIL_LOWERCASE_TRIM"},
    "contact.phone": {"normalizer": "PHONE_E164_OR_NANP"},
}


def canonical_json_bytes(payload: Any) -> bytes:
    """Serialize payload deterministically to UTF-8 JSON bytes."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def canonical_sha256(payload: Any) -> str:
    """Return lowercase 64-char SHA-256 hex digest of canonically serialized JSON."""
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def _egress_error(reason: str, *, ref_id: str, field_path: str | None = None) -> ApdContractError:
    return ApdContractError(
        ErrorCode.POLICY_EGRESS_DENIED,
        reason,
        errors=[
            ErrorItem(
                scope=ErrorScope.SAMPLE,
                ref_id=ref_id,
                code=ErrorCode.POLICY_EGRESS_DENIED,
                retryable=False,
                field_path=field_path,
            )
        ],
    )


def find_forbidden_rule_key(obj: Any) -> str | None:
    """Return first forbidden raw-value key found recursively in obj, if any."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            lowered = str(key).lower()
            if lowered in _FORBIDDEN_RAW_RULE_KEYS:
                return lowered
            nested = find_forbidden_rule_key(value)
            if nested is not None:
                return nested
    elif isinstance(obj, list):
        for item in obj:
            nested = find_forbidden_rule_key(item)
            if nested is not None:
                return nested
    return None


def sanitize_text_for_export(
    text: str,
    *,
    doc_id: str = "feedback-export",
    forbidden_literals: Sequence[str] = (),
) -> tuple[str, int]:
    """Redact credentials, residual PII patterns, and explicit sensitive literals from text."""
    cleaned, cred_event = redact_credentials(text, doc_id=doc_id, target="EXPORT")
    redactions = cred_event.redaction_count if cred_event is not None else 0

    for pattern, replacement in _PII_REPLACEMENTS:
        cleaned, count = pattern.subn(replacement, cleaned)
        redactions += count

    ordered_literals = sorted(
        (lit for lit in forbidden_literals if len(lit.strip()) >= 4),
        key=len,
        reverse=True,
    )
    for literal in ordered_literals:
        escaped = re.compile(re.escape(literal), re.IGNORECASE)
        cleaned, count = escaped.subn("[REDACTED_PII]", cleaned)
        redactions += count

    return cleaned, redactions


def sanitize_payload_for_export(
    payload: Any,
    *,
    doc_id: str = "feedback-export",
    forbidden_literals: Sequence[str] = (),
) -> tuple[Any, int]:
    """Recursively sanitize strings inside dict/list payloads for safe offline export."""
    if isinstance(payload, str):
        return sanitize_text_for_export(
            payload,
            doc_id=doc_id,
            forbidden_literals=forbidden_literals,
        )
    if isinstance(payload, list):
        out_list: list[Any] = []
        total = 0
        for item in payload:
            sanitized_item, count = sanitize_payload_for_export(
                item,
                doc_id=doc_id,
                forbidden_literals=forbidden_literals,
            )
            out_list.append(sanitized_item)
            total += count
        return out_list, total
    if isinstance(payload, dict):
        out_dict: dict[str, Any] = {}
        total = 0
        for key, value in payload.items():
            sanitized_val, count = sanitize_payload_for_export(
                value,
                doc_id=doc_id,
                forbidden_literals=forbidden_literals,
            )
            out_dict[key] = sanitized_val
            total += count
        return out_dict, total
    return payload, 0


def assert_no_pii_or_credentials(
    payload: Any,
    *,
    ref_id: str,
    context_label: str,
    forbidden_literals: Sequence[str] = (),
    field_path: str | None = None,
) -> None:
    """Verify serialized payload contains zero credentials, residual PII, or raw literals."""
    serialized = (
        payload
        if isinstance(payload, str)
        else canonical_json_bytes(payload).decode("utf-8")
    )
    if scan_credentials(serialized).has_credentials:
        raise _egress_error(
            f"Credential pattern detected in {context_label}; export refused",
            ref_id=ref_id,
            field_path=field_path,
        )
    if scan_residual_pii(serialized) or _PASSPORT_RE.search(serialized):
        raise _egress_error(
            f"Unmasked PII pattern detected in {context_label}; export refused",
            ref_id=ref_id,
            field_path=field_path,
        )
    lowered = serialized.casefold()
    for literal in forbidden_literals:
        stripped = literal.strip()
        if len(stripped) >= 4 and stripped.casefold() in lowered:
            raise _egress_error(
                f"Forbidden raw customer literal leaked in {context_label}; export refused",
                ref_id=ref_id,
                field_path=field_path,
            )


def _shape_signature(value: Any) -> str:
    """Return an abstract structural signature of a value without leaking characters/digits."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "BOOL"
    if isinstance(value, (int, float)):
        return "NUMBER"
    text = str(value).strip()
    if not text:
        return "EMPTY"
    if _EIN_RE.fullmatch(text):
        return "PATTERN:DD-DDDDDDD"
    if _SSN_RE.fullmatch(text):
        return "PATTERN:DDD-DD-DDDD"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return "PATTERN:YYYY-MM-DD"
    tokens = text.split()
    has_digits = any(ch.isdigit() for ch in text)
    has_alpha = any(ch.isalpha() for ch in text)
    return f"TEXT(tokens={len(tokens)},alpha={has_alpha},digits={has_digits},len={len(text)})"


def build_devalued_rule_payload(
    *,
    correction_id: str,
    target_kind: FeedbackTargetKind,
    field_path: str,
    reason: str,
    old_value: Any = None,
    new_value: Any = None,
    custom_condition: dict[str, Any] | None = None,
    custom_normalizer: dict[str, Any] | None = None,
    custom_anti_example: dict[str, Any] | None = None,
    forbidden_literals: Sequence[str] = (),
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Construct and verify strictly de-valued rule condition, normalizer, and anti-example."""
    reason_code = re.sub(r"[^A-Z0-9_]+", "_", reason.strip().upper()).strip("_") or "CORRECTION"
    devalued_condition = (
        dict(custom_condition)
        if custom_condition is not None
        else {
            "target_kind": target_kind.value,
            "field_path": field_path,
            "op": "normalize_and_verify_evidence",
            "reason_code": reason_code,
        }
    )

    if custom_normalizer is not None:
        normalizer_spec = dict(custom_normalizer)
    elif target_kind == FeedbackTargetKind.TEMPLATE_FIELD:
        normalizer_spec = {
            "normalizer": "TEMPLATE_MAPPING_ALIGNMENT",
            "field_path": field_path,
        }
    else:
        normalizer_spec = dict(
            _FIELD_NORMALIZER_MAP.get(
                field_path,
                {"normalizer": "CANONICAL_WHITESPACE_AND_TYPE", "field_path": field_path},
            )
        )

    anti_example_pattern = (
        dict(custom_anti_example)
        if custom_anti_example is not None
        else {
            "require_grounded_evidence": True,
            "old_shape": _shape_signature(old_value),
            "expected_shape": _shape_signature(new_value),
        }
    )

    raw_literals = list(forbidden_literals)
    for val in (old_value, new_value):
        if val is not None:
            text_val = str(val).strip()
            if len(text_val) >= 4:
                raw_literals.append(text_val)

    for label, section in (
        ("devalued_condition", devalued_condition),
        ("normalizer_spec", normalizer_spec),
        ("anti_example_pattern", anti_example_pattern),
    ):
        bad_key = find_forbidden_rule_key(section)
        if bad_key is not None:
            raise _egress_error(
                f"Forbidden raw key {bad_key!r} in RuleDraftExport.{label}",
                ref_id=correction_id,
                field_path=field_path,
            )
        assert_no_pii_or_credentials(
            section,
            ref_id=correction_id,
            context_label=f"RuleDraftExport.{label}",
            forbidden_literals=raw_literals,
            field_path=field_path,
        )

    return devalued_condition, normalizer_spec, anti_example_pattern


def build_sanitized_sft_record(
    *,
    system_prompt: str,
    ir_payload: dict[str, Any],
    truth_payload: dict[str, Any],
    doc_id: str = "sft-sample",
    forbidden_literals: Sequence[str] = (),
) -> tuple[SftJsonlRecord, int]:
    """Sanitize IR & verified truth payloads and build a validated SftJsonlRecord."""
    clean_system, sys_redactions = sanitize_text_for_export(
        system_prompt,
        doc_id=doc_id,
        forbidden_literals=forbidden_literals,
    )
    clean_ir, ir_redactions = sanitize_payload_for_export(
        ir_payload,
        doc_id=doc_id,
        forbidden_literals=forbidden_literals,
    )
    clean_truth, truth_redactions = sanitize_payload_for_export(
        truth_payload,
        doc_id=doc_id,
        forbidden_literals=forbidden_literals,
    )

    assert_no_pii_or_credentials(
        clean_system,
        ref_id=doc_id,
        context_label="SFT system prompt",
        forbidden_literals=forbidden_literals,
    )
    assert_no_pii_or_credentials(
        clean_ir,
        ref_id=doc_id,
        context_label="SFT user IR payload",
        forbidden_literals=forbidden_literals,
    )
    assert_no_pii_or_credentials(
        clean_truth,
        ref_id=doc_id,
        context_label="SFT assistant ground truth payload",
        forbidden_literals=forbidden_literals,
    )

    record = SftJsonlRecord(
        messages=(
            SftJsonlMessage(role="system", content=clean_system),
            SftJsonlMessage(
                role="user",
                content=json.dumps(
                    clean_ir, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                ),
            ),
            SftJsonlMessage(
                role="assistant",
                content=json.dumps(
                    clean_truth, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                ),
            ),
        )
    )
    return record, sys_redactions + ir_redactions + truth_redactions


__all__ = [
    "assert_no_pii_or_credentials",
    "build_devalued_rule_payload",
    "build_sanitized_sft_record",
    "canonical_json_bytes",
    "canonical_sha256",
    "find_forbidden_rule_key",
    "sanitize_payload_for_export",
    "sanitize_text_for_export",
]
