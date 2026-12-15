"""Credential & residual PII scanning and redaction helpers for policy enforcement."""

from __future__ import annotations

import re
from typing import Literal

from apd.contracts import ContractModel, CredentialRedactionEvent, OpaqueId

REDACTION_RULE_VERSION = "redact.v1"

_REDACTED_PLACEHOLDER_GUARD = (
    r"(?!\[REDACTED(?:_CREDENTIAL)?\]|\[ISOLATED_CREDENTIAL_SEGMENT\])"
)

# Patterns for credential / secret detection (never store or echo matched text/hashes).
# Tuples of (compiled_pattern, replacement_template).
_CREDENTIAL_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Delimited password after email/username, e.g. user@example.com----secret----
    (
        re.compile(
            rf"([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{{2,}})[-:=|]{{2,}}"
            rf"{_REDACTED_PLACEHOLDER_GUARD}[^\s]{{3,}}"
        ),
        r"\1[REDACTED_CREDENTIAL]",
    ),
    # Explicit key-value secret/password/token assignments
    (
        re.compile(
            rf"\b(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token)"
            rf"\s*[:=]\s*{_REDACTED_PLACEHOLDER_GUARD}\S+",
            re.IGNORECASE,
        ),
        "[REDACTED_CREDENTIAL]",
    ),
    # Bearer tokens
    (
        re.compile(
            rf"\bBearer\s+{_REDACTED_PLACEHOLDER_GUARD}[A-Za-z0-9\-._~+/]{{12,}}=*",
            re.IGNORECASE,
        ),
        "[REDACTED_CREDENTIAL]",
    ),
    # Common cloud / LLM / Git token prefixes
    (
        re.compile(r"\b(?:sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})\b"),
        "[REDACTED_CREDENTIAL]",
    ),
    # PEM private key headers
    (
        re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
        "[REDACTED_CREDENTIAL]",
    ),
)

# Patterns for unmasked PII detection on outbound model payloads.
_RESIDUAL_PII_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),  # SSN
    re.compile(r"\b\d{2}-\d{7}\b"),  # EIN
    re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),  # Email
    re.compile(r"(?<!\d)(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)"),  # US Phone
)


class CredentialScanResult(ContractModel):
    """Desensitized result of scanning text for credentials/secrets."""

    has_credentials: bool
    match_count: int
    rule_version: str = REDACTION_RULE_VERSION


def scan_credentials(
    text: str,
    *,
    rule_version: str = REDACTION_RULE_VERSION,
) -> CredentialScanResult:
    """Scan text for credential/password patterns without exposing matched values."""
    count = 0
    for pattern, _ in _CREDENTIAL_PATTERNS:
        count += len(pattern.findall(text))
    return CredentialScanResult(
        has_credentials=count > 0,
        match_count=count,
        rule_version=rule_version,
    )


def redact_credentials(
    text: str,
    *,
    doc_id: OpaqueId,
    rule_version: str = REDACTION_RULE_VERSION,
    page: int | None = None,
    target: Literal["TEXT", "TABLE", "METADATA", "MODEL_IO", "EXPORT"] = "TEXT",
) -> tuple[str, CredentialRedactionEvent | None]:
    """Strip credential segments from text and emit a desensitized redaction audit event."""
    cleaned = text
    total_count = 0
    for pattern, replacement in _CREDENTIAL_PATTERNS:
        cleaned, num_subs = pattern.subn(replacement, cleaned)
        total_count += num_subs
    if total_count == 0:
        return cleaned, None
    event = CredentialRedactionEvent(
        doc_id=doc_id,
        rule_version=rule_version,
        redaction_count=total_count,
        page=page,
        target=target,
    )
    return cleaned, event


def scan_residual_pii(text: str) -> bool:
    """Return True if unmasked PII patterns (SSN, EIN, email, phone) appear in text."""
    return any(pattern.search(text) is not None for pattern in _RESIDUAL_PII_PATTERNS)


__all__ = [
    "REDACTION_RULE_VERSION",
    "CredentialScanResult",
    "redact_credentials",
    "scan_credentials",
    "scan_residual_pii",
]
