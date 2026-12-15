"""Core Wave 2 storage repositories: audit hash chain, idempotency, and seed helpers."""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

import sqlalchemy as sa
from sqlalchemy.orm import Session

from apd.contracts import ApdContractError, ErrorCode, RoleCode, UserStatus
from apd.storage.crypto import sha256_bytes
from apd.storage.db import PostgresAdvisoryLockManager
from apd.storage.models import (
    AuditLogModel,
    IdempotencyKeyModel,
    RoleModel,
    RuleSetModel,
    UserModel,
)


def _compute_audit_entry_hash(
    *,
    prev_hash: bytes | None,
    request_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    action: str,
    resource_type: str,
    resource_id: uuid.UUID | None,
    decision: str,
    reason_code: str | None,
    context: dict[str, Any],
) -> bytes:
    canonical = json.dumps(
        {
            "prev_hash": prev_hash.hex() if prev_hash else None,
            "request_id": str(request_id),
            "actor_id": str(actor_id) if actor_id else None,
            "action": action,
            "resource_type": resource_type,
            "resource_id": str(resource_id) if resource_id else None,
            "decision": decision,
            "reason_code": reason_code,
            "context": context,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).digest()


class AuditLogRepository:
    """Append-only hash-chained `audit_logs` repository (Data design §3.1)."""

    def __init__(self, lock_manager: PostgresAdvisoryLockManager | None = None) -> None:
        self._lock_manager = lock_manager or PostgresAdvisoryLockManager()

    def append(
        self,
        session: Session,
        *,
        request_id: uuid.UUID,
        action: str,
        resource_type: str,
        decision: str,
        actor_id: uuid.UUID | None = None,
        resource_id: uuid.UUID | None = None,
        company_id: uuid.UUID | None = None,
        sensitivity_level: str | None = None,
        reason_code: str | None = None,
        context: dict[str, Any] | None = None,
    ) -> AuditLogModel:
        """Append a single tamper-evident audit entry within the caller's transaction."""
        self._lock_manager.xact_lock(session, "audit_logs:chain")
        prev_hash = session.execute(
            sa.select(AuditLogModel.entry_hash)
            .order_by(AuditLogModel.seq.desc())
            .limit(1)
        ).scalar_one_or_none()

        safe_context = context or {}
        entry_hash = _compute_audit_entry_hash(
            prev_hash=prev_hash,
            request_id=request_id,
            actor_id=actor_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            decision=decision,
            reason_code=reason_code,
            context=safe_context,
        )
        row = AuditLogModel(
            actor_id=actor_id,
            request_id=request_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            company_id=company_id,
            sensitivity_level=sensitivity_level,
            decision=decision,
            reason_code=reason_code,
            context=safe_context,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
        )
        session.add(row)
        session.flush()
        return row


@dataclass(frozen=True)
class IdempotencyLookupResult:
    """Outcome of `IdempotencyRepository.begin_or_replay`."""

    outcome: Literal["NEW", "REPLAY"]
    record_id: uuid.UUID
    resource_id: uuid.UUID | None = None
    response_status: int | None = None
    response_ref: dict[str, Any] | None = None


class IdempotencyRepository:
    """Transactional `idempotency_keys` manager (API design §1)."""

    def begin_or_replay(
        self,
        session: Session,
        *,
        user_id: uuid.UUID,
        method: str,
        route: str,
        key_digest: bytes,
        request_digest: bytes,
        expires_at: datetime,
    ) -> IdempotencyLookupResult:
        """Acquire an idempotency slot or replay a completed response; raise on conflict."""
        existing = session.execute(
            sa.select(IdempotencyKeyModel)
            .where(
                IdempotencyKeyModel.user_id == user_id,
                IdempotencyKeyModel.method == method,
                IdempotencyKeyModel.route == route,
                IdempotencyKeyModel.key_digest == key_digest,
            )
            .with_for_update()
        ).scalar_one_or_none()

        if existing is not None:
            if existing.request_digest != request_digest:
                raise ApdContractError(
                    ErrorCode.REQ_IDEMPOTENCY_CONFLICT,
                    "Idempotency-Key reused with a different request payload",
                )
            if existing.response_status is None:
                raise ApdContractError(
                    ErrorCode.REQ_IN_PROGRESS,
                    "Request with this Idempotency-Key is currently in progress",
                )
            return IdempotencyLookupResult(
                outcome="REPLAY",
                record_id=existing.id,
                resource_id=existing.resource_id,
                response_status=existing.response_status,
                response_ref=existing.response_ref,
            )

        record = IdempotencyKeyModel(
            user_id=user_id,
            method=method,
            route=route,
            key_digest=key_digest,
            request_digest=request_digest,
            expires_at=expires_at,
        )
        session.add(record)
        session.flush()
        return IdempotencyLookupResult(outcome="NEW", record_id=record.id)

    def complete(
        self,
        session: Session,
        *,
        record_id: uuid.UUID,
        resource_id: uuid.UUID | None,
        response_status: int,
        response_ref: dict[str, Any] | None = None,
    ) -> None:
        """Finalize an idempotency key record with safe reference metadata."""
        session.execute(
            sa.update(IdempotencyKeyModel)
            .where(IdempotencyKeyModel.id == record_id)
            .values(
                resource_id=resource_id,
                response_status=response_status,
                response_ref=response_ref or {},
            )
        )


class SeedRepository:
    """Idempotent seed helpers for RBAC roles, users, and baseline rule sets."""

    def ensure_default_roles(self, session: Session) -> dict[RoleCode, RoleModel]:
        """Ensure the 3 canonical RBAC roles exist."""
        default_perms: dict[RoleCode, list[str]] = {
            RoleCode.OPERATOR: [
                "company.create",
                "batch.create",
                "batch.seal",
                "fill.create",
                "fill.apply_defaults",
                "profile.read",
                "template.list_published",
            ],
            RoleCode.REVIEWER: [
                "batch.resolve_company",
                "profile.read",
                "profile.correct",
                "eval.sample.release",
                "template.list_published",
            ],
            RoleCode.ADMIN: [
                "template.manage",
                "template.publish",
                "eval.manage",
                "audit.read",
                "role.manage",
            ],
        }
        roles_by_code: dict[RoleCode, RoleModel] = {}
        for code in RoleCode:
            row = session.execute(
                sa.select(RoleModel).where(RoleModel.code == code.value)
            ).scalar_one_or_none()
            if row is None:
                row = RoleModel(code=code.value, permissions=default_perms[code])
                session.add(row)
                session.flush()
            roles_by_code[code] = row
        return roles_by_code

    def ensure_user(
        self,
        session: Session,
        *,
        subject: str,
        display_name: str,
        status: UserStatus = UserStatus.ACTIVE,
    ) -> UserModel:
        """Idempotently fetch or create a user row by unique subject."""
        row = session.execute(
            sa.select(UserModel).where(UserModel.subject == subject)
        ).scalar_one_or_none()
        if row is None:
            row = UserModel(
                subject=subject,
                display_name=display_name,
                status=status.value,
                auth_version=1,
            )
            session.add(row)
            session.flush()
        return row

    def ensure_rule_set(
        self,
        session: Session,
        *,
        rule_version: str,
        definitions: dict[str, Any],
        approved_by: uuid.UUID | None = None,
        published_at: datetime | None = None,
    ) -> RuleSetModel:
        """Idempotently fetch or create a `rule_sets` row."""
        row = session.execute(
            sa.select(RuleSetModel).where(RuleSetModel.rule_version == rule_version)
        ).scalar_one_or_none()
        if row is None:
            canonical = json.dumps(definitions, sort_keys=True, separators=(",", ":")).encode(
                "utf-8"
            )
            row = RuleSetModel(
                rule_version=rule_version,
                definitions=definitions,
                digest=sha256_bytes(canonical),
                approved_by=approved_by,
                published_at=published_at,
            )
            session.add(row)
            session.flush()
        return row
