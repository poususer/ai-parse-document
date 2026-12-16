"""Services for session auth (login/refresh/logout), RBAC grants/revokes, and audit queries."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from redis.exceptions import RedisError

from apd.auth.dependencies import AuthContainer, AuthenticatedSubject, authorize_and_audit
from apd.auth.envelope import (
    decode_signed_cursor,
    encode_signed_cursor,
    parse_iso_datetime,
    sanitize_audit_context,
)
from apd.contracts import (
    ApdContractError,
    AuditAction,
    ContractModel,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    RoleCode,
    UserStatus,
    resolve_sort_spec,
)
from apd.policy import ROLE_EXTRA_PERMISSIONS, AccessContext, Permission, authorize
from apd.storage import SeedRepository, session_scope, sha256_bytes
from apd.storage.models import AuditLogModel, CompanyModel, RoleModel, UserModel, UserRoleModel


class LoginRequest(ContractModel):
    """`POST /auth/login` payload."""

    subject: str
    password: str


class RefreshRequest(ContractModel):
    """`POST /auth/refresh` empty JSON payload."""


class GrantRoleRequest(ContractModel):
    """`POST /users/{user_id}/roles` payload."""

    code: RoleCode
    company_id: str | None = None
    permissions: list[str] = []
    expires_at: datetime | None = None


class RevokeRoleRequest(ContractModel):
    """`POST /users/{user_id}/roles/{grant_id}/revoke` payload."""

    reason: str


class UpdateRoleGrantRequest(ContractModel):
    """`PATCH /users/{user_id}/roles/{grant_id}` payload."""

    permissions: list[str] | None = None
    expires_at: datetime | None = None
    clear_expires_at: bool = False


@dataclass(frozen=True)
class LoginOutcome:
    """Result of successful authentication with tokens and cookie values."""

    access_token: str
    expires_in: int
    refresh_token: str
    refresh_ttl_seconds: int
    csrf_token: str


def _parse_uuid(value: str, *, field_name: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            f"{field_name} must be a valid UUID",
            errors=[
                ErrorItem(
                    scope=ErrorScope.REQUEST,
                    ref_id=field_name,
                    code=ErrorCode.REQ_INVALID,
                    retryable=False,
                )
            ],
        ) from exc


def _validate_origin(origin: str | None, allowed_origins: tuple[str, ...]) -> None:
    if not allowed_origins:
        return
    if not origin or origin not in allowed_origins:
        raise ApdContractError(
            ErrorCode.AUTH_FORBIDDEN,
            "Untrusted request origin",
            errors=[
                ErrorItem(
                    scope=ErrorScope.REQUEST,
                    ref_id="origin",
                    code=ErrorCode.AUTH_FORBIDDEN,
                    retryable=False,
                )
            ],
        )


def _validate_grant_permissions(
    role: RoleCode,
    company_uuid: uuid.UUID | None,
    permissions: list[str],
) -> list[str]:
    allowed_extra = ROLE_EXTRA_PERMISSIONS[role]
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in permissions:
        item = raw.strip()
        if not item:
            raise ApdContractError(ErrorCode.REQ_INVALID, "Empty permission entry")
        if item.startswith("batch:"):
            if role != RoleCode.REVIEWER or company_uuid is not None:
                raise ApdContractError(
                    ErrorCode.REQ_INVALID,
                    "Batch-scoped permissions are restricted to org-level REVIEWER grants",
                )
            batch_id = item.removeprefix("batch:").strip()
            _parse_uuid(batch_id, field_name="batch_id")
            canon = f"batch:{batch_id}"
            if canon not in seen:
                seen.add(canon)
                normalized.append(canon)
            continue
        try:
            perm = Permission(item)
        except ValueError as exc:
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                f"Unknown permission {item!r}",
            ) from exc
        if perm not in allowed_extra:
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                f"Role {role.value} cannot be granted extra permission {perm.value}",
            )
        if perm.value not in seen:
            seen.add(perm.value)
            normalized.append(perm.value)
    return normalized


class AuthService:
    """Handles login, refresh, logout, and role administration."""

    def __init__(self, container: AuthContainer) -> None:
        self._container = container

    def login(
        self,
        *,
        request_id: uuid.UUID,
        payload: LoginRequest,
        origin: str | None = None,
    ) -> LoginOutcome:
        """Authenticate intranet credentials and issue Access + Refresh JWTs."""
        _validate_origin(origin, self._container.auth_settings.allowed_origins)
        normalized_subject = payload.subject.strip().lower()
        if not normalized_subject or not payload.password:
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                "Subject and password are required",
            )

        if self._container.redis_store is not None:
            try:
                scope_hash = sha256_bytes(normalized_subject.encode("utf-8")).hex()[:16]
                allowed, _ = self._container.redis_store.check_rate_limit(
                    f"auth:login:{scope_hash}",
                    limit=self._container.auth_settings.login_rate_limit_per_minute,
                    window_seconds=60,
                )
                if not allowed:
                    raise ApdContractError(
                        ErrorCode.SYS_RATE_LIMITED,
                        "Too many login attempts",
                        errors=[
                            ErrorItem(
                                scope=ErrorScope.REQUEST,
                                ref_id="login",
                                code=ErrorCode.SYS_RATE_LIMITED,
                                retryable=True,
                                retry_after_seconds=60,
                            )
                        ],
                    )
            except RedisError:
                pass

        ver_res = self._container.identity_verifier.verify_credentials(
            normalized_subject, payload.password
        )

        with session_scope(self._container.session_factory) as session:
            user_row = session.execute(
                sa.select(UserModel).where(UserModel.subject == normalized_subject)
            ).scalar_one_or_none()

            if ver_res.is_service_account or (
                user_row is not None
                and self._container.identity_verifier.is_service_account(user_row.subject)
            ):
                self._container.audit_repo.append(
                    session,
                    request_id=request_id,
                    actor_id=user_row.id if user_row else None,
                    action=AuditAction.AUTH_LOGIN.value,
                    resource_type="session",
                    decision="DENY",
                    reason_code="SERVICE_ACCOUNT_INTERACTIVE_FORBIDDEN",
                    context={"method": "password"},
                )
                session.commit()
                raise ApdContractError(
                    ErrorCode.AUTH_FORBIDDEN,
                    "Service accounts cannot log in interactively",
                )

            if not ver_res.verified or user_row is None:
                self._container.audit_repo.append(
                    session,
                    request_id=request_id,
                    actor_id=user_row.id if user_row else None,
                    action=AuditAction.AUTH_LOGIN.value,
                    resource_type="session",
                    decision="DENY",
                    reason_code="INVALID_CREDENTIALS",
                    context={"method": "password"},
                )
                session.commit()
                raise ApdContractError(
                    ErrorCode.AUTH_REQUIRED,
                    "Invalid subject or credentials",
                )

            if user_row.status != UserStatus.ACTIVE.value:
                self._container.audit_repo.append(
                    session,
                    request_id=request_id,
                    actor_id=user_row.id,
                    action=AuditAction.AUTH_LOGIN.value,
                    resource_type="session",
                    decision="DENY",
                    reason_code="USER_DISABLED",
                    context={"method": "password"},
                )
                session.commit()
                raise ApdContractError(
                    ErrorCode.AUTH_REQUIRED,
                    "User account is disabled",
                )

            sid = str(uuid.uuid4())
            csrf_token = self._container.jwt_service.generate_csrf_token()
            access_token, expires_in = self._container.jwt_service.issue_access_token(
                user_id=str(user_row.id),
                sid=sid,
                auth_version=user_row.auth_version,
            )
            refresh_token, refresh_ttl = self._container.jwt_service.issue_refresh_token(
                user_id=str(user_row.id),
                sid=sid,
                auth_version=user_row.auth_version,
                csrf_token=csrf_token,
            )

            self._container.audit_repo.append(
                session,
                request_id=request_id,
                actor_id=user_row.id,
                action=AuditAction.AUTH_LOGIN.value,
                resource_type="session",
                decision="ALLOW",
                reason_code="OK",
                context={"sid": sid, "auth_version": user_row.auth_version},
            )
            return LoginOutcome(
                access_token=access_token,
                expires_in=expires_in,
                refresh_token=refresh_token,
                refresh_ttl_seconds=refresh_ttl,
                csrf_token=csrf_token,
            )

    def refresh(
        self,
        *,
        request_id: uuid.UUID,
        refresh_cookie: str | None,
        csrf_cookie: str | None,
        csrf_header: str | None,
        origin: str | None = None,
    ) -> tuple[str, int]:
        """Validate Refresh cookie + CSRF and issue a new Access JWT keeping the same `sid`."""
        _validate_origin(origin, self._container.auth_settings.allowed_origins)
        if not refresh_cookie:
            raise ApdContractError(ErrorCode.AUTH_REQUIRED, "Missing refresh session cookie")

        claims = self._container.jwt_service.decode_refresh_token(refresh_cookie)
        self._container.jwt_service.verify_csrf_binding(
            claims=claims,
            csrf_cookie=csrf_cookie,
            csrf_header=csrf_header,
        )

        user_uuid = _parse_uuid(claims.user_id, field_name="sub")
        with session_scope(self._container.session_factory) as session:
            user_row = session.get(UserModel, user_uuid)
            if (
                user_row is None
                or user_row.status != UserStatus.ACTIVE.value
                or user_row.auth_version != claims.auth_version
            ):
                self._container.audit_repo.append(
                    session,
                    request_id=request_id,
                    actor_id=user_row.id if user_row else None,
                    action=AuditAction.AUTH_REFRESH.value,
                    resource_type="session",
                    decision="DENY",
                    reason_code="SESSION_REVOKED",
                    context={"sid": claims.sid},
                )
                session.commit()
                raise ApdContractError(ErrorCode.AUTH_REQUIRED, "Refresh session is invalid")

            if self._container.identity_verifier.is_service_account(user_row.subject):
                raise ApdContractError(
                    ErrorCode.AUTH_FORBIDDEN,
                    "Service accounts cannot refresh interactive sessions",
                )

            access_token, expires_in = self._container.jwt_service.issue_access_token(
                user_id=str(user_row.id),
                sid=claims.sid,
                auth_version=user_row.auth_version,
            )
            self._container.audit_repo.append(
                session,
                request_id=request_id,
                actor_id=user_row.id,
                action=AuditAction.AUTH_REFRESH.value,
                resource_type="session",
                decision="ALLOW",
                reason_code="OK",
                context={"sid": claims.sid, "auth_version": user_row.auth_version},
            )
            return access_token, expires_in

    def logout(
        self,
        *,
        request_id: uuid.UUID,
        refresh_cookie: str | None,
        csrf_cookie: str | None,
        csrf_header: str | None,
        origin: str | None = None,
    ) -> None:
        """Increment `users.auth_version` to revoke all sessions across devices."""
        _validate_origin(origin, self._container.auth_settings.allowed_origins)
        if not refresh_cookie:
            raise ApdContractError(ErrorCode.AUTH_REQUIRED, "Missing refresh session cookie")

        claims = self._container.jwt_service.decode_refresh_token(refresh_cookie)
        self._container.jwt_service.verify_csrf_binding(
            claims=claims,
            csrf_cookie=csrf_cookie,
            csrf_header=csrf_header,
        )

        user_uuid = _parse_uuid(claims.user_id, field_name="sub")
        with session_scope(self._container.session_factory) as session:
            user_row = session.execute(
                sa.select(UserModel)
                .where(UserModel.id == user_uuid)
                .with_for_update(key_share=True)
            ).scalar_one_or_none()
            if user_row is None or user_row.auth_version != claims.auth_version:
                raise ApdContractError(ErrorCode.AUTH_REQUIRED, "Session already invalidated")

            user_row.auth_version += 1
            session.flush()
            self._container.audit_repo.append(
                session,
                request_id=request_id,
                actor_id=user_row.id,
                action=AuditAction.AUTH_LOGOUT.value,
                resource_type="session",
                decision="ALLOW",
                reason_code="OK",
                context={"sid": claims.sid, "auth_version": user_row.auth_version},
            )

    def grant_role(
        self,
        *,
        request_id: uuid.UUID,
        actor: AuthenticatedSubject,
        target_user_id: str,
        payload: GrantRoleRequest,
        idempotency_key: str | None,
        actual_path: str,
    ) -> tuple[int, dict[str, Any]]:
        """Grant an RBAC role to a user with idempotency and audit logging."""
        key = self._container.idempotency_service.require_key(idempotency_key)
        target_user_uuid = _parse_uuid(target_user_id, field_name="user_id")
        company_uuid = (
            _parse_uuid(payload.company_id, field_name="company_id")
            if payload.company_id is not None
            else None
        )
        if payload.code == RoleCode.ADMIN and company_uuid is not None:
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                "ADMIN role can only be granted at organization scope (company_id must be null)",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.REQUEST,
                        ref_id="company_id",
                        code=ErrorCode.REQ_INVALID,
                        retryable=False,
                    )
                ],
            )
        now_utc = datetime.now(UTC)

        expires_at = payload.expires_at
        if expires_at is not None:
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=UTC)
            if expires_at <= now_utc:
                raise ApdContractError(
                    ErrorCode.REQ_INVALID,
                    "expires_at must be in the future",
                )

        normalized_perms = _validate_grant_permissions(
            payload.code, company_uuid, payload.permissions
        )
        req_digest = self._container.idempotency_service.compute_request_digest(
            payload=payload.model_dump(mode="json")
        )

        with session_scope(self._container.session_factory) as session:
            authorize_and_audit(
                session,
                container=self._container,
                request_id=request_id,
                subject=actor,
                context=AccessContext(permission=Permission.ROLE_ADMIN),
                audit_action=AuditAction.ROLE_GRANTED.value,
                resource_type="user_role",
                company_uuid=company_uuid,
            )

            idem = self._container.idempotency_service.begin_or_replay(
                session,
                user_id=actor.user_uuid,
                method="POST",
                actual_path=actual_path,
                idempotency_key=key,
                request_digest=req_digest,
            )
            if idem.outcome == "REPLAY":
                return (
                    idem.response_status or 201,
                    dict(idem.response_ref or {"grant_id": str(idem.resource_id)}),
                )

            target_user = session.get(UserModel, target_user_uuid)
            if target_user is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Target user not found")
            if company_uuid is not None and session.get(CompanyModel, company_uuid) is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Company not found")

            roles_by_code = SeedRepository().ensure_default_roles(session)
            role_row = roles_by_code[payload.code]

            existing = session.execute(
                sa.select(UserRoleModel).where(
                    UserRoleModel.user_id == target_user_uuid,
                    UserRoleModel.role_id == role_row.id,
                    UserRoleModel.company_id.is_(None)
                    if company_uuid is None
                    else UserRoleModel.company_id == company_uuid,
                )
            ).scalar_one_or_none()

            if existing is not None:
                exp = existing.expires_at
                is_active = exp is None or (
                    exp.replace(tzinfo=UTC) if exp.tzinfo is None else exp
                ) > now_utc
                if is_active:
                    raise ApdContractError(
                        ErrorCode.TASK_STATE_CONFLICT,
                        "Active role grant already exists for this user and scope",
                    )
                existing.permissions = normalized_perms
                existing.expires_at = expires_at
                grant_row = existing
            else:
                grant_row = UserRoleModel(
                    user_id=target_user_uuid,
                    role_id=role_row.id,
                    company_id=company_uuid,
                    permissions=normalized_perms,
                    expires_at=expires_at,
                )
                session.add(grant_row)
            session.flush()

            self._container.audit_repo.append(
                session,
                request_id=request_id,
                actor_id=actor.user_uuid,
                action=AuditAction.ROLE_GRANTED.value,
                resource_type="user_role",
                resource_id=grant_row.id,
                company_id=company_uuid,
                decision="ALLOW",
                reason_code="OK",
                context={
                    "target_user_id": str(target_user_uuid),
                    "role": payload.code.value,
                    "permissions": normalized_perms,
                },
            )
            resp_data = {"grant_id": str(grant_row.id)}
            self._container.idempotency_service.complete(
                session,
                record_id=idem.record_id,
                resource_id=grant_row.id,
                response_status=201,
                response_ref=resp_data,
            )
            return 201, resp_data

    def revoke_role(
        self,
        *,
        request_id: uuid.UUID,
        actor: AuthenticatedSubject,
        target_user_id: str,
        grant_id: str,
        payload: RevokeRoleRequest,
        idempotency_key: str | None,
        actual_path: str,
    ) -> tuple[int, dict[str, Any]]:
        """Expire a role grant and bump target user's `auth_version` to invalidate tokens."""
        key = self._container.idempotency_service.require_key(idempotency_key)
        target_user_uuid = _parse_uuid(target_user_id, field_name="user_id")
        grant_uuid = _parse_uuid(grant_id, field_name="grant_id")
        reason = payload.reason.strip()
        if not reason:
            raise ApdContractError(ErrorCode.REQ_INVALID, "Revocation reason is required")

        req_digest = self._container.idempotency_service.compute_request_digest(
            payload=payload.model_dump(mode="json")
        )
        now_utc = datetime.now(UTC)

        with session_scope(self._container.session_factory) as session:
            authorize_and_audit(
                session,
                container=self._container,
                request_id=request_id,
                subject=actor,
                context=AccessContext(permission=Permission.ROLE_ADMIN),
                audit_action=AuditAction.ROLE_REVOKED.value,
                resource_type="user_role",
                resource_uuid=grant_uuid,
            )

            idem = self._container.idempotency_service.begin_or_replay(
                session,
                user_id=actor.user_uuid,
                method="POST",
                actual_path=actual_path,
                idempotency_key=key,
                request_digest=req_digest,
            )
            if idem.outcome == "REPLAY":
                return (
                    idem.response_status or 200,
                    dict(idem.response_ref or {"revoked": True}),
                )

            grant_row = session.execute(
                sa.select(UserRoleModel)
                .where(
                    UserRoleModel.id == grant_uuid,
                    UserRoleModel.user_id == target_user_uuid,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if grant_row is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Role grant not found")

            target_user = session.execute(
                sa.select(UserModel)
                .where(UserModel.id == target_user_uuid)
                .with_for_update(key_share=True)
            ).scalar_one()

            grant_row.expires_at = now_utc
            target_user.auth_version += 1
            session.flush()

            self._container.audit_repo.append(
                session,
                request_id=request_id,
                actor_id=actor.user_uuid,
                action=AuditAction.ROLE_REVOKED.value,
                resource_type="user_role",
                resource_id=grant_row.id,
                company_id=grant_row.company_id,
                decision="ALLOW",
                reason_code=reason,
                context={
                    "target_user_id": str(target_user_uuid),
                    "new_auth_version": target_user.auth_version,
                },
            )
            resp_data = {"revoked": True}
            self._container.idempotency_service.complete(
                session,
                record_id=idem.record_id,
                resource_id=grant_row.id,
                response_status=200,
                response_ref=resp_data,
            )
            return 200, resp_data

    def list_audit_logs(
        self,
        *,
        request_id: uuid.UUID,
        actor: AuthenticatedSubject,
        resource_id: str | None = None,
        actor_id: str | None = None,
        action: str | None = None,
        decision: str | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
        sort: str | None = None,
        cursor: str | None = None,
        limit: int = 20,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """List desensitized audit logs with strict sort whitelist & signed cursor."""
        if limit < 1 or limit > 100:
            raise ApdContractError(ErrorCode.REQ_INVALID, "limit must be between 1 and 100")

        sort_field, descending = resolve_sort_spec("/audit-logs", sort)
        resource_uuid = (
            _parse_uuid(resource_id, field_name="resource_id") if resource_id else None
        )
        actor_uuid = _parse_uuid(actor_id, field_name="actor_id") if actor_id else None
        dt_from = parse_iso_datetime(created_from, param_name="created_from")
        dt_to = parse_iso_datetime(created_to, param_name="created_to")

        filters: dict[str, Any] = {
            "resource_id": str(resource_uuid) if resource_uuid else None,
            "actor_id": str(actor_uuid) if actor_uuid else None,
            "action": action,
            "decision": decision,
            "created_from": dt_from.isoformat() if dt_from else None,
            "created_to": dt_to.isoformat() if dt_to else None,
        }

        cursor_tuple: list[Any] | None = None
        if cursor:
            cursor_tuple = decode_signed_cursor(
                cursor,
                secret=self._container.storage_settings.hmac_key,
                user_id=str(actor.user_uuid),
                permission_fingerprint=actor.permission_fingerprint,
                filters=filters,
                sort_field=sort_field,
                descending=descending,
            )

        with session_scope(self._container.session_factory) as session:
            authorize_and_audit(
                session,
                container=self._container,
                request_id=request_id,
                subject=actor,
                context=AccessContext(permission=Permission.AUDIT_READ),
                audit_action="AUDIT_QUERY",
                resource_type="audit_log",
            )

            stmt = sa.select(AuditLogModel)
            if resource_uuid is not None:
                stmt = stmt.where(AuditLogModel.resource_id == resource_uuid)
            if actor_uuid is not None:
                stmt = stmt.where(AuditLogModel.actor_id == actor_uuid)
            if action is not None:
                stmt = stmt.where(AuditLogModel.action == action)
            if decision is not None:
                stmt = stmt.where(AuditLogModel.decision == decision)
            if dt_from is not None:
                stmt = stmt.where(AuditLogModel.created_at >= dt_from)
            if dt_to is not None:
                stmt = stmt.where(AuditLogModel.created_at < dt_to)

            primary_col = (
                AuditLogModel.seq if sort_field == "seq" else AuditLogModel.created_at
            )
            if cursor_tuple is not None:
                if len(cursor_tuple) != 2:
                    raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid audit cursor tuple")
                raw_primary, raw_tie = cursor_tuple
                last_primary: Any = (
                    int(raw_primary)
                    if sort_field == "seq"
                    else datetime.fromisoformat(str(raw_primary))
                )
                last_tie = _parse_uuid(str(raw_tie), field_name="cursor_id")
                if descending:
                    stmt = stmt.where(
                        sa.or_(
                            primary_col < last_primary,
                            sa.and_(primary_col == last_primary, AuditLogModel.id < last_tie),
                        )
                    )
                else:
                    stmt = stmt.where(
                        sa.or_(
                            primary_col > last_primary,
                            sa.and_(primary_col == last_primary, AuditLogModel.id > last_tie),
                        )
                    )

            order_primary = primary_col.desc() if descending else primary_col.asc()
            order_tie = AuditLogModel.id.desc() if descending else AuditLogModel.id.asc()
            stmt = stmt.order_by(order_primary, order_tie).limit(limit + 1)

            rows = list(session.execute(stmt).scalars().all())
            has_more = len(rows) > limit
            page_rows = rows[:limit]

            items = [
                {
                    "audit_id": str(row.id),
                    "seq": row.seq,
                    "request_id": str(row.request_id),
                    "actor_id": str(row.actor_id) if row.actor_id else None,
                    "action": row.action,
                    "resource_type": row.resource_type,
                    "resource_id": str(row.resource_id) if row.resource_id else None,
                    "company_id": str(row.company_id) if row.company_id else None,
                    "sensitivity_level": row.sensitivity_level,
                    "decision": row.decision,
                    "reason_code": row.reason_code,
                    "context": sanitize_audit_context(row.context),
                    "created_at": row.created_at.isoformat(),
                }
                for row in page_rows
            ]

            next_cursor: str | None = None
            if has_more and page_rows:
                last_row = page_rows[-1]
                last_val = (
                    last_row.seq
                    if sort_field == "seq"
                    else last_row.created_at.isoformat()
                )
                next_cursor = encode_signed_cursor(
                    secret=self._container.storage_settings.hmac_key,
                    user_id=str(actor.user_uuid),
                    permission_fingerprint=actor.permission_fingerprint,
                    filters=filters,
                    sort_field=sort_field,
                    descending=descending,
                    last_values=[last_val, str(last_row.id)],
                )

            meta = {"next_cursor": next_cursor, "has_more": has_more, "limit": limit}
            return items, meta

    def update_role_grant(
        self,
        *,
        request_id: uuid.UUID,
        actor: AuthenticatedSubject,
        target_user_id: str,
        grant_id: str,
        payload: UpdateRoleGrantRequest,
        idempotency_key: str | None,
        actual_path: str,
    ) -> tuple[int, dict[str, Any]]:
        """Update permissions or expiry of an existing role grant and bump auth_version."""
        key = self._container.idempotency_service.require_key(idempotency_key)
        target_user_uuid = _parse_uuid(target_user_id, field_name="user_id")
        grant_uuid = _parse_uuid(grant_id, field_name="grant_id")
        if (
            payload.permissions is None
            and payload.expires_at is None
            and not payload.clear_expires_at
        ):
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                "Must provide permissions, expires_at, or clear_expires_at",
            )
        if payload.expires_at is not None and payload.clear_expires_at:
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                "Cannot specify both expires_at and clear_expires_at",
            )

        now_utc = datetime.now(UTC)
        new_expires_at = payload.expires_at
        if new_expires_at is not None:
            if new_expires_at.tzinfo is None:
                new_expires_at = new_expires_at.replace(tzinfo=UTC)
            if new_expires_at <= now_utc:
                raise ApdContractError(
                    ErrorCode.REQ_INVALID,
                    "expires_at must be in the future",
                )

        req_digest = self._container.idempotency_service.compute_request_digest(
            payload=payload.model_dump(mode="json")
        )

        with session_scope(self._container.session_factory) as session:
            authorize_and_audit(
                session,
                container=self._container,
                request_id=request_id,
                subject=actor,
                context=AccessContext(permission=Permission.ROLE_ADMIN),
                audit_action=AuditAction.ROLE_GRANTED.value,
                resource_type="user_role",
                resource_uuid=grant_uuid,
            )

            idem = self._container.idempotency_service.begin_or_replay(
                session,
                user_id=actor.user_uuid,
                method="PATCH",
                actual_path=actual_path,
                idempotency_key=key,
                request_digest=req_digest,
            )
            if idem.outcome == "REPLAY":
                return (
                    idem.response_status or 200,
                    dict(idem.response_ref or {"grant_id": str(grant_uuid)}),
                )

            grant_row = session.execute(
                sa.select(UserRoleModel)
                .where(
                    UserRoleModel.id == grant_uuid,
                    UserRoleModel.user_id == target_user_uuid,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if grant_row is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Role grant not found")

            role_row = session.get(RoleModel, grant_row.role_id)
            if role_row is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Role definition not found")
            role_code = RoleCode(role_row.code)

            if role_code == RoleCode.ADMIN and grant_row.company_id is not None:
                raise ApdContractError(
                    ErrorCode.REQ_INVALID,
                    "ADMIN role cannot be company-scoped",
                )

            if payload.permissions is not None:
                normalized_perms = _validate_grant_permissions(
                    role_code,
                    grant_row.company_id,
                    payload.permissions,
                )
                grant_row.permissions = normalized_perms

            if payload.clear_expires_at:
                grant_row.expires_at = None
            elif new_expires_at is not None:
                grant_row.expires_at = new_expires_at

            target_user = session.execute(
                sa.select(UserModel)
                .where(UserModel.id == target_user_uuid)
                .with_for_update(key_share=True)
            ).scalar_one()
            target_user.auth_version += 1
            session.flush()

            perms_list = [str(p) for p in (grant_row.permissions or [])]
            extra_perms = [p for p in perms_list if not p.startswith("batch:")]
            batch_ids = [
                p.removeprefix("batch:").strip()
                for p in perms_list
                if p.startswith("batch:")
            ]
            exp = grant_row.expires_at
            is_active = exp is None or (
                exp.replace(tzinfo=UTC) if exp.tzinfo is None else exp
            ) > now_utc

            self._container.audit_repo.append(
                session,
                request_id=request_id,
                actor_id=actor.user_uuid,
                action=AuditAction.ROLE_GRANTED.value,
                resource_type="user_role",
                resource_id=grant_row.id,
                company_id=grant_row.company_id,
                decision="ALLOW",
                reason_code="GRANT_UPDATED",
                context={
                    "operation": "UPDATE",
                    "target_user_id": str(target_user_uuid),
                    "role": role_code.value,
                    "permissions": perms_list,
                    "expires_at": exp.isoformat() if exp else None,
                    "new_auth_version": target_user.auth_version,
                },
            )

            resp_data = {
                "grant_id": str(grant_row.id),
                "user_id": str(target_user_uuid),
                "role": role_code.value,
                "company_id": str(grant_row.company_id) if grant_row.company_id else None,
                "permissions": perms_list,
                "extra_permissions": extra_perms,
                "batch_ids": batch_ids,
                "expires_at": exp.isoformat() if exp else None,
                "is_active": is_active,
            }
            self._container.idempotency_service.complete(
                session,
                record_id=idem.record_id,
                resource_id=grant_row.id,
                response_status=200,
                response_ref=resp_data,
            )
            return 200, resp_data

    def list_users(
        self,
        *,
        request_id: uuid.UUID,
        actor: AuthenticatedSubject,
        status: str | None = None,
        search: str | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
        sort: str | None = None,
        cursor: str | None = None,
        limit: int = 20,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """ADMIN-only paginated user directory with active grant summaries."""
        if limit < 1 or limit > 100:
            raise ApdContractError(ErrorCode.REQ_INVALID, "limit must be between 1 and 100")

        sort_field, descending = resolve_sort_spec("/users", sort)
        parsed_status: UserStatus | None = None
        if status is not None:
            try:
                parsed_status = UserStatus(status)
            except ValueError as exc:
                raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid user status filter") from exc

        cleaned_search = search.strip().lower() if search and search.strip() else None
        dt_from = parse_iso_datetime(created_from, param_name="created_from")
        dt_to = parse_iso_datetime(created_to, param_name="created_to")

        filters: dict[str, Any] = {
            "status": parsed_status.value if parsed_status else None,
            "search": cleaned_search,
            "created_from": dt_from.isoformat() if dt_from else None,
            "created_to": dt_to.isoformat() if dt_to else None,
        }
        cursor_tuple: list[Any] | None = None
        if cursor:
            cursor_tuple = decode_signed_cursor(
                cursor,
                secret=self._container.storage_settings.hmac_key,
                user_id=str(actor.user_uuid),
                permission_fingerprint=actor.permission_fingerprint,
                filters=filters,
                sort_field=sort_field,
                descending=descending,
            )

        now_utc = datetime.now(UTC)
        with session_scope(self._container.session_factory) as session:
            authorize_and_audit(
                session,
                container=self._container,
                request_id=request_id,
                subject=actor,
                context=AccessContext(permission=Permission.ROLE_ADMIN),
                audit_action="USER_LIST",
                resource_type="user",
            )

            stmt = sa.select(UserModel)
            if parsed_status is not None:
                stmt = stmt.where(UserModel.status == parsed_status.value)
            if cleaned_search is not None:
                pattern = f"%{cleaned_search}%"
                stmt = stmt.where(
                    sa.or_(
                        sa.func.lower(UserModel.subject).like(pattern),
                        sa.func.lower(UserModel.display_name).like(pattern),
                    )
                )
            if dt_from is not None:
                stmt = stmt.where(UserModel.created_at >= dt_from)
            if dt_to is not None:
                stmt = stmt.where(UserModel.created_at < dt_to)

            if sort_field == "subject":
                primary_col: Any = UserModel.subject
            elif sort_field == "display_name":
                primary_col = UserModel.display_name
            else:
                primary_col = UserModel.created_at

            if cursor_tuple is not None:
                if len(cursor_tuple) != 2:
                    raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid user cursor tuple")
                raw_primary, raw_tie = cursor_tuple
                last_primary: Any = (
                    datetime.fromisoformat(str(raw_primary))
                    if sort_field == "created_at"
                    else str(raw_primary)
                )
                last_tie = _parse_uuid(str(raw_tie), field_name="cursor_id")
                if descending:
                    stmt = stmt.where(
                        sa.or_(
                            primary_col < last_primary,
                            sa.and_(primary_col == last_primary, UserModel.id < last_tie),
                        )
                    )
                else:
                    stmt = stmt.where(
                        sa.or_(
                            primary_col > last_primary,
                            sa.and_(primary_col == last_primary, UserModel.id > last_tie),
                        )
                    )

            order_primary = primary_col.desc() if descending else primary_col.asc()
            order_tie = UserModel.id.desc() if descending else UserModel.id.asc()
            rows = list(
                session.execute(stmt.order_by(order_primary, order_tie).limit(limit + 1))
                .scalars()
                .all()
            )
            has_more = len(rows) > limit
            page_rows = rows[:limit]

            user_ids = [r.id for r in page_rows]
            grants_by_user: dict[uuid.UUID, list[dict[str, Any]]] = {}
            if user_ids:
                grant_rows = session.execute(
                    sa.select(UserRoleModel, RoleModel.code, CompanyModel.display_name)
                    .join(RoleModel, UserRoleModel.role_id == RoleModel.id)
                    .outerjoin(CompanyModel, UserRoleModel.company_id == CompanyModel.id)
                    .where(
                        UserRoleModel.user_id.in_(user_ids),
                        sa.or_(
                            UserRoleModel.expires_at.is_(None),
                            UserRoleModel.expires_at > now_utc,
                        ),
                    )
                    .order_by(UserRoleModel.created_at.asc(), UserRoleModel.id.asc())
                ).all()
                for ur, rcode, comp_name in grant_rows:
                    perms = [str(p) for p in (ur.permissions or [])]
                    grants_by_user.setdefault(ur.user_id, []).append(
                        {
                            "grant_id": str(ur.id),
                            "role": rcode,
                            "company_id": str(ur.company_id) if ur.company_id else None,
                            "company_display_name": comp_name,
                            "permissions": perms,
                            "extra_permissions": [p for p in perms if not p.startswith("batch:")],
                            "batch_ids": [
                                p.removeprefix("batch:").strip()
                                for p in perms
                                if p.startswith("batch:")
                            ],
                            "expires_at": ur.expires_at.isoformat() if ur.expires_at else None,
                        }
                    )

            items = [
                {
                    "user_id": str(row.id),
                    "subject": row.subject,
                    "display_name": row.display_name,
                    "status": row.status,
                    "is_service_account": self._container.identity_verifier.is_service_account(
                        row.subject
                    ),
                    "created_at": row.created_at.isoformat(),
                    "active_grants": grants_by_user.get(row.id, []),
                }
                for row in page_rows
            ]

            next_cursor: str | None = None
            if has_more and page_rows:
                last_row = page_rows[-1]
                if sort_field == "subject":
                    last_val: Any = last_row.subject
                elif sort_field == "display_name":
                    last_val = last_row.display_name
                else:
                    last_val = last_row.created_at.isoformat()
                next_cursor = encode_signed_cursor(
                    secret=self._container.storage_settings.hmac_key,
                    user_id=str(actor.user_uuid),
                    permission_fingerprint=actor.permission_fingerprint,
                    filters=filters,
                    sort_field=sort_field,
                    descending=descending,
                    last_values=[last_val, str(last_row.id)],
                )

            return items, {"next_cursor": next_cursor, "has_more": has_more, "limit": limit}

    def list_role_grants(
        self,
        *,
        request_id: uuid.UUID,
        actor: AuthenticatedSubject,
        user_id: str | None = None,
        role: str | None = None,
        company_id: str | None = None,
        include_expired: bool = False,
        created_from: str | None = None,
        created_to: str | None = None,
        sort: str | None = None,
        cursor: str | None = None,
        limit: int = 20,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """ADMIN-only paginated role grant list with scope and permission details."""
        if limit < 1 or limit > 100:
            raise ApdContractError(ErrorCode.REQ_INVALID, "limit must be between 1 and 100")

        sort_field, descending = resolve_sort_spec("/role-grants", sort)
        target_user_uuid = _parse_uuid(user_id, field_name="user_id") if user_id else None
        company_uuid = _parse_uuid(company_id, field_name="company_id") if company_id else None
        parsed_role: RoleCode | None = None
        if role is not None:
            try:
                parsed_role = RoleCode(role)
            except ValueError as exc:
                raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid role filter") from exc
        dt_from = parse_iso_datetime(created_from, param_name="created_from")
        dt_to = parse_iso_datetime(created_to, param_name="created_to")

        filters: dict[str, Any] = {
            "user_id": str(target_user_uuid) if target_user_uuid else None,
            "role": parsed_role.value if parsed_role else None,
            "company_id": str(company_uuid) if company_uuid else None,
            "include_expired": include_expired,
            "created_from": dt_from.isoformat() if dt_from else None,
            "created_to": dt_to.isoformat() if dt_to else None,
        }
        cursor_tuple: list[Any] | None = None
        if cursor:
            cursor_tuple = decode_signed_cursor(
                cursor,
                secret=self._container.storage_settings.hmac_key,
                user_id=str(actor.user_uuid),
                permission_fingerprint=actor.permission_fingerprint,
                filters=filters,
                sort_field=sort_field,
                descending=descending,
            )

        now_utc = datetime.now(UTC)
        with session_scope(self._container.session_factory) as session:
            authorize_and_audit(
                session,
                container=self._container,
                request_id=request_id,
                subject=actor,
                context=AccessContext(permission=Permission.ROLE_ADMIN),
                audit_action="ROLE_GRANT_LIST",
                resource_type="user_role",
            )

            stmt = (
                sa.select(
                    UserRoleModel,
                    RoleModel.code,
                    UserModel.subject,
                    UserModel.display_name,
                    CompanyModel.display_name,
                )
                .join(RoleModel, UserRoleModel.role_id == RoleModel.id)
                .join(UserModel, UserRoleModel.user_id == UserModel.id)
                .outerjoin(CompanyModel, UserRoleModel.company_id == CompanyModel.id)
            )
            if target_user_uuid is not None:
                stmt = stmt.where(UserRoleModel.user_id == target_user_uuid)
            if parsed_role is not None:
                stmt = stmt.where(RoleModel.code == parsed_role.value)
            if company_uuid is not None:
                stmt = stmt.where(UserRoleModel.company_id == company_uuid)
            if not include_expired:
                stmt = stmt.where(
                    sa.or_(
                        UserRoleModel.expires_at.is_(None),
                        UserRoleModel.expires_at > now_utc,
                    )
                )
            if dt_from is not None:
                stmt = stmt.where(UserRoleModel.created_at >= dt_from)
            if dt_to is not None:
                stmt = stmt.where(UserRoleModel.created_at < dt_to)

            primary_col = (
                UserRoleModel.expires_at
                if sort_field == "expires_at"
                else UserRoleModel.created_at
            )
            if cursor_tuple is not None:
                if len(cursor_tuple) != 2:
                    raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid role grant cursor")
                raw_primary, raw_tie = cursor_tuple
                last_primary = datetime.fromisoformat(str(raw_primary)) if raw_primary else None
                last_tie = _parse_uuid(str(raw_tie), field_name="cursor_id")
                if last_primary is not None:
                    if descending:
                        stmt = stmt.where(
                            sa.or_(
                                primary_col < last_primary,
                                sa.and_(primary_col == last_primary, UserRoleModel.id < last_tie),
                                primary_col.is_(None),
                            )
                        )
                    else:
                        stmt = stmt.where(
                            sa.or_(
                                primary_col > last_primary,
                                sa.and_(primary_col == last_primary, UserRoleModel.id > last_tie),
                            )
                        )
                else:
                    stmt = stmt.where(
                        sa.and_(
                            primary_col.is_(None),
                            UserRoleModel.id < last_tie
                            if descending
                            else UserRoleModel.id > last_tie,
                        )
                    )

            order_primary = (
                primary_col.desc().nulls_last()
                if descending
                else primary_col.asc().nulls_last()
            )
            order_tie = UserRoleModel.id.desc() if descending else UserRoleModel.id.asc()
            rows = list(
                session.execute(stmt.order_by(order_primary, order_tie).limit(limit + 1)).all()
            )
            has_more = len(rows) > limit
            page_rows = rows[:limit]

            items: list[dict[str, Any]] = []
            for ur, rcode, u_subj, u_name, comp_name in page_rows:
                perms = [str(p) for p in (ur.permissions or [])]
                exp = ur.expires_at
                is_active = exp is None or (
                    exp.replace(tzinfo=UTC) if exp.tzinfo is None else exp
                ) > now_utc
                items.append(
                    {
                        "grant_id": str(ur.id),
                        "user_id": str(ur.user_id),
                        "user_subject": u_subj,
                        "user_display_name": u_name,
                        "role": rcode,
                        "scope": "COMPANY" if ur.company_id else "ORG",
                        "company_id": str(ur.company_id) if ur.company_id else None,
                        "company_display_name": comp_name,
                        "permissions": perms,
                        "extra_permissions": [p for p in perms if not p.startswith("batch:")],
                        "batch_ids": [
                            p.removeprefix("batch:").strip()
                            for p in perms
                            if p.startswith("batch:")
                        ],
                        "expires_at": exp.isoformat() if exp else None,
                        "is_active": is_active,
                        "created_at": ur.created_at.isoformat(),
                    }
                )

            next_cursor: str | None = None
            if has_more and page_rows:
                last_ur = page_rows[-1][0]
                last_val = (
                    (last_ur.expires_at.isoformat() if last_ur.expires_at else None)
                    if sort_field == "expires_at"
                    else last_ur.created_at.isoformat()
                )
                next_cursor = encode_signed_cursor(
                    secret=self._container.storage_settings.hmac_key,
                    user_id=str(actor.user_uuid),
                    permission_fingerprint=actor.permission_fingerprint,
                    filters=filters,
                    sort_field=sort_field,
                    descending=descending,
                    last_values=[last_val, str(last_ur.id)],
                )

            return items, {"next_cursor": next_cursor, "has_more": has_more, "limit": limit}


def build_me_payload(subject: AuthenticatedSubject) -> dict[str, Any]:
    """Build `/me` and `/auth/me` capability and effective permission summary."""
    effective_perms = set(subject.principal.permissions)
    extra_perms = sorted({p.value for g in subject.actor.grants for p in g.permissions})
    batch_ids = sorted({bid for g in subject.actor.grants for bid in g.batch_ids})
    has_org_scope = any(
        g.role in {RoleCode.OPERATOR, RoleCode.REVIEWER}
        and g.company_id is None
        and not g.batch_ids
        for g in subject.actor.grants
    )
    can_create_company = authorize(
        subject.actor, AccessContext(permission=Permission.COMPANY_CREATE)
    ).allowed
    grants_view = [
        {
            "grant_id": g.grant_id,
            "role": g.role.value,
            "company_id": g.company_id,
            "permissions": sorted(p.value for p in g.permissions),
            "batch_ids": sorted(g.batch_ids),
            "expires_at": g.expires_at.isoformat() if g.expires_at else None,
        }
        for g in subject.actor.grants
    ]
    return {
        "user_id": subject.principal.user_id,
        "subject": subject.principal.subject,
        "roles": [r.value for r in subject.principal.roles],
        "company_ids": list(subject.principal.company_ids),
        "has_org_scope": has_org_scope,
        "batch_ids": batch_ids,
        "permissions": sorted(effective_perms),
        "extra_permissions": extra_perms,
        "grants": grants_view,
        "capabilities": {
            "can_create_company": can_create_company,
            "can_upload_batch": Permission.BATCH_UPLOAD.value in effective_perms,
            "can_seal_batch": Permission.BATCH_SEAL.value in effective_perms,
            "can_fill": Permission.FILL_TRIGGER.value in effective_perms,
            "can_apply_defaults": Permission.FILL_APPLY_DEFAULTS.value in effective_perms,
            "can_correct_profile": Permission.PROFILE_CORRECT.value in effective_perms,
            "can_resolve_company": Permission.COMPANY_RESOLVE.value in effective_perms,
            "can_sensitive_download": Permission.SENSITIVE_DOWNLOAD.value in effective_perms,
            "can_review_redacted_copy": Permission.REDACTED_COPY_REVIEW.value in effective_perms,
            "can_manage_templates": Permission.TEMPLATE_MANAGE.value in effective_perms,
            "can_manage_eval": Permission.EVAL_MANAGE.value in effective_perms,
            "can_read_audit": Permission.AUDIT_READ.value in effective_perms,
            "can_manage_roles": Permission.ROLE_ADMIN.value in effective_perms,
            "can_read_eval_trace": Permission.EVAL_TRACE_READ.value in effective_perms,
        },
    }
