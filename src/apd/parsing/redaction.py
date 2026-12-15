"""Pre-model and pre-storage regex credential cleaning and verification."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from apd.contracts import AuditAction, CredentialRedactionEvent, OpaqueId

REDACTION_RULE_VERSION = "redact@1.0"
REDACTED_TOKEN = "[REDACTED]"
ISOLATED_TOKEN = "[ISOLATED_CREDENTIAL_SEGMENT]"

_SEPARATOR_TRANSLATION = str.maketrans(
    {
        "\u2013": "-",
        "\u2014": "-",
        "\u2015": "-",
        "\uff0d": "-",
        "\uff1a": ":",
        "\uff1d": "=",
        "\uff5c": "|",
        "\uff5e": "~",
    }
)

_EMAIL_BODY = r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"

_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)

_EMAIL_DELIM_BOUNDED_RE = re.compile(
    rf"({_EMAIL_BODY})\s*([-=|:/~*#]{{2,}})\s*(?!\[REDACTED\])([^\r\n]+?)\s*\2"
)

_EMAIL_DELIM_UNBOUNDED_RE = re.compile(
    rf"({_EMAIL_BODY})\s*[-=|:/~*#]{{2,}}\s*(?!\[REDACTED\])([^\s,;]+)"
)

_EMAIL_COLON_SECRET_RE = re.compile(
    rf"({_EMAIL_BODY}):(?!//)(?!\[REDACTED\])([^\s,;]{{3,}})"
)

_KNOWN_TOKEN_RE = re.compile(
    r"\b(?:"
    r"sk-[A-Za-z0-9_-]{12,}"
    r"|gh[pou]_[A-Za-z0-9]{16,}"
    r"|github_pat_[A-Za-z0-9_]{16,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,}"
    r"|eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
    r")\b"
)

_AUTH_HEADER_RE = re.compile(
    r"(\bAuthorization\s*[:=]\s*(?:Bearer|Basic)\s+|\bBearer\s+)"
    r"(?!\[REDACTED\]|\[ISOLATED_CREDENTIAL_SEGMENT\])"
    r"([A-Za-z0-9._~+/=-]{8,})",
    re.IGNORECASE,
)

_CREDENTIAL_KEY_GROUP = (
    r"(?:"
    r"password|passwd|pwd|passcode|passphrase|secret_key|secret|"
    r"api_key|apikey|access_token|refresh_token|auth_token|bearer_token|"
    r"private_key|client_secret|credentials?|token|pin|"
    r"密码|口令|登录密码|交易密码|密钥|秘钥|令牌"
    r")"
)

_KV_SECRET_RE = re.compile(
    rf"(?P<prefix>(?:^|[\s,;|(\[{{\"'])"
    rf"(?<![A-Za-z0-9_]){_CREDENTIAL_KEY_GROUP}(?![A-Za-z0-9_])"
    rf"\s*(?:[:=]+|\bis\b)\s*)"
    rf"(?!\[REDACTED\]|\[ISOLATED_CREDENTIAL_SEGMENT\])"
    rf"(?P<value>\"[^\"\r\n]+\"|'[^'\r\n]+'|(?![\"'])[^\s,;\r\n\]\)}}]+)",
    re.IGNORECASE,
)

_AMBIGUOUS_CREDENTIAL_LINE_RE = re.compile(
    rf"(?im)^.*(?<![A-Za-z0-9_]){_CREDENTIAL_KEY_GROUP}(?![A-Za-z0-9_])\s*[:=]+\s*"
    rf"(?!\[REDACTED\]|\[ISOLATED_CREDENTIAL_SEGMENT\])\S.*$"
)


class CredentialIsolationError(RuntimeError):
    """Raised when residual credentials cannot be safely isolated from text."""


@dataclass(frozen=True)
class CleanResult:
    """Result of credential cleaning without retaining matched secret text."""

    cleaned_text: str
    redaction_count: int


def normalize_separators(text: str) -> str:
    """Normalize fullwidth/Unicode credential separators to canonical ASCII."""
    return text.translate(_SEPARATOR_TRANSLATION)


def detect_credentials(text: str) -> int:
    """Count potential credential matches in text without returning secret values."""
    normalized = normalize_separators(text)
    count = 0
    for pattern in (
        _PEM_PRIVATE_KEY_RE,
        _EMAIL_DELIM_BOUNDED_RE,
        _EMAIL_DELIM_UNBOUNDED_RE,
        _EMAIL_COLON_SECRET_RE,
        _KNOWN_TOKEN_RE,
        _AUTH_HEADER_RE,
        _KV_SECRET_RE,
    ):
        count += len(pattern.findall(normalized))
    return count


class CredentialCleaner:
    """Regex middleware stripping passwords, tokens, and credential segments in memory."""

    def __init__(self, rule_version: str = REDACTION_RULE_VERSION) -> None:
        self.rule_version = rule_version

    def clean_text(self, text: str) -> CleanResult:
        """Normalize separators, strip credentials, and verify zero residual matches."""
        if not text:
            return CleanResult(cleaned_text=text, redaction_count=0)

        working = normalize_separators(text)
        total_hits = 0

        working, hits = _PEM_PRIVATE_KEY_RE.subn(REDACTED_TOKEN, working)
        total_hits += hits

        working, hits = _EMAIL_DELIM_BOUNDED_RE.subn(rf"\1 {REDACTED_TOKEN}", working)
        total_hits += hits

        working, hits = _EMAIL_DELIM_UNBOUNDED_RE.subn(rf"\1 {REDACTED_TOKEN}", working)
        total_hits += hits

        working, hits = _EMAIL_COLON_SECRET_RE.subn(rf"\1 {REDACTED_TOKEN}", working)
        total_hits += hits

        working, hits = _KNOWN_TOKEN_RE.subn(REDACTED_TOKEN, working)
        total_hits += hits

        working, hits = _AUTH_HEADER_RE.subn(rf"\1{REDACTED_TOKEN}", working)
        total_hits += hits

        working, hits = _KV_SECRET_RE.subn(rf"\g<prefix>{REDACTED_TOKEN}", working)
        total_hits += hits

        # Verification re-scan; isolate any boundary-ambiguous residual segment.
        if detect_credentials(working) > 0 or _AMBIGUOUS_CREDENTIAL_LINE_RE.search(working):
            working, iso_hits = _AMBIGUOUS_CREDENTIAL_LINE_RE.subn(ISOLATED_TOKEN, working)
            total_hits += iso_hits
            if detect_credentials(working) > 0:
                raise CredentialIsolationError(
                    "Residual credential pattern remained after isolation pass"
                )

        return CleanResult(cleaned_text=working, redaction_count=total_hits)

    def build_event(
        self,
        *,
        doc_id: OpaqueId,
        redaction_count: int,
        page: int | None = None,
        target: Literal["TEXT", "TABLE", "METADATA", "MODEL_IO", "EXPORT"] = "TEXT",
    ) -> CredentialRedactionEvent:
        """Build a desensitized CredentialRedactionEvent without secret text or hashes."""
        return CredentialRedactionEvent(
            action=AuditAction.CREDENTIAL_REDACTED,
            doc_id=doc_id,
            rule_version=self.rule_version,
            redaction_count=redaction_count,
            page=page,
            target=target,
        )


def clean_credentials(text: str, *, rule_version: str = REDACTION_RULE_VERSION) -> CleanResult:
    """Convenience helper to clean credentials from a text string."""
    return CredentialCleaner(rule_version=rule_version).clean_text(text)
