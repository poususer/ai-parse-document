"""Intranet identity verification adapter using pwdlib (Argon2/bcrypt)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from pwdlib import PasswordHash


@dataclass(frozen=True)
class IdentityRecord:
    """Registered intranet identity entry (hashed credential only, never plaintext)."""

    subject: str
    password_hash: str
    is_service_account: bool = False


@dataclass(frozen=True)
class IdentityVerificationResult:
    """Outcome of intranet credential verification."""

    verified: bool
    is_service_account: bool = False
    reason_code: str = "OK"


@runtime_checkable
class IdentityVerifier(Protocol):
    """Port for intranet credential verification (API design §2.1)."""

    def verify_credentials(self, subject: str, password: str) -> IdentityVerificationResult:
        """Verify subject + password in constant time without echoing credentials."""
        ...

    def is_service_account(self, subject: str) -> bool:
        """Return whether the subject is a non-interactive service account."""
        ...


class LocalIntranetIdentityStore:
    """In-memory hashed intranet identity directory backed by pwdlib Argon2/bcrypt."""

    def __init__(self, *, password_hasher: PasswordHash | None = None) -> None:
        self._hasher = password_hasher or PasswordHash.recommended()
        self._records: dict[str, IdentityRecord] = {}

    def register(
        self,
        subject: str,
        password: str | None = None,
        *,
        password_hash: str | None = None,
        is_service_account: bool = False,
    ) -> None:
        """Register or update an intranet subject with a salted password hash."""
        normalized = subject.strip().lower()
        if not normalized:
            raise ValueError("subject must be non-empty")
        if password_hash is None:
            if password is None or not password:
                raise ValueError("password or password_hash must be provided")
            computed_hash = self._hasher.hash(password)
        else:
            computed_hash = password_hash
        self._records[normalized] = IdentityRecord(
            subject=normalized,
            password_hash=computed_hash,
            is_service_account=is_service_account,
        )

    def register_service_account(self, subject: str) -> None:
        """Register a non-interactive service account (interactive login always denied)."""
        normalized = subject.strip().lower()
        if not normalized:
            raise ValueError("subject must be non-empty")
        # Service accounts cannot log in interactively; store a dummy unmatchable marker.
        self._records[normalized] = IdentityRecord(
            subject=normalized,
            password_hash="",
            is_service_account=True,
        )

    def is_service_account(self, subject: str) -> bool:
        """Check explicit registration or canonical `svc:` / `service@` prefix."""
        normalized = subject.strip().lower()
        rec = self._records.get(normalized)
        if rec is not None:
            return rec.is_service_account
        return normalized.startswith("svc:") or normalized.startswith("service@")

    def verify_credentials(self, subject: str, password: str) -> IdentityVerificationResult:
        """Verify password via pwdlib in constant time."""
        normalized = subject.strip().lower()
        rec = self._records.get(normalized)
        if rec is None:
            return IdentityVerificationResult(
                verified=False,
                is_service_account=self.is_service_account(normalized),
                reason_code="INVALID_CREDENTIALS",
            )
        if rec.is_service_account:
            return IdentityVerificationResult(
                verified=False,
                is_service_account=True,
                reason_code="SERVICE_ACCOUNT_INTERACTIVE_FORBIDDEN",
            )
        if not password or not rec.password_hash:
            return IdentityVerificationResult(
                verified=False,
                is_service_account=False,
                reason_code="INVALID_CREDENTIALS",
            )
        if not self._hasher.verify(password, rec.password_hash):
            return IdentityVerificationResult(
                verified=False,
                is_service_account=False,
                reason_code="INVALID_CREDENTIALS",
            )
        return IdentityVerificationResult(verified=True, is_service_account=False, reason_code="OK")
