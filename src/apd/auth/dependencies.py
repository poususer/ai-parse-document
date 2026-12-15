"""FastAPI dependencies for JWT authentication, DB auth_version check, and RBAC."""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated

import sqlalchemy as sa
from fastapi import Depends, Header, Request
from sqlalchemy.orm import Session, sessionmaker

from apd.auth.config import AuthSettings, get_auth_settings
from apd.auth.envelope import extract_request_id, sanitize_audit_context
from apd.auth.idempotency import IdempotencyService
from apd.auth.identity import IdentityVerifier, LocalIntranetIdentityStore
from apd.auth.tokens import JwtService
from apd.contracts import (
    ApdContractError,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    RoleCode,
    SensitivityLevel,
    UserPrincipal,
    UserStatus,
)
from apd.policy import (
    ROLE_EXTRA_PERMISSIONS,
    ROLE_PERMISSIONS,
    AccessContext,
    ActorPrincipal,
    Permission,
    PolicyDecision,
    RoleGrant,
    authorize,
)
from apd.storage import (
    AuditLogRepository,
    RedisCoordinationStore,
    StorageSettings,
    get_storage_settings,
    session_scope,
)
from apd.storage.models import RoleModel, UserModel, UserRoleModel

_FORBIDDEN_QUERY_TOKEN_PARAMS: frozenset[str] = frozenset(
    {"token", "access_token", "jwt", "bearer", "auth", "refresh_token"}
)


@dataclass(frozen=True)
class AuthenticatedSubject:
    """Resolved and DB-verified caller principal + RBAC actor."""

    user_uuid: uuid.UUID
    sid: str
    auth_version: int
    principal: UserPrincipal
    actor: ActorPrincipal
    permission_fingerprint: str


@dataclass
class AuthContainer:
    """Dependency container attached to `app.state.auth_container`."""

    session_factory: sessionmaker[Session]
    auth_settings: AuthSettings
    storage_settings: StorageSettings
    jwt_service: JwtService
    identity_verifier: IdentityVerifier
    audit_repo: AuditLogRepository
    idempotency_service: IdempotencyService
    redis_store: RedisCoordinationStore | None = None

    @classmethod
    def build(
        cls,
        *,
        session_factory: sessionmaker[Session],
        auth_settings: AuthSettings | None = None,
        storage_settings: StorageSettings | None = None,
        identity_verifier: IdentityVerifier | None = None,
        redis_store: RedisCoordinationStore | None = None,
    ) -> AuthContainer:
        a_settings = auth_settings or get_auth_settings()
        s_settings = storage_settings or get_storage_settings()
        verifier = identity_verifier or LocalIntranetIdentityStore()
        return cls(
            session_factory=session_factory,
            auth_settings=a_settings,
            storage_settings=s_settings,
            jwt_service=JwtService(a_settings),
            identity_verifier=verifier,
            audit_repo=AuditLogRepository(),
            idempotency_service=IdempotencyService(
                hmac_key=s_settings.hmac_key,
                ttl_hours=a_settings.idempotency_ttl_hours,
            ),
            redis_store=redis_store,
        )


def get_auth_container(request: Request) -> AuthContainer:
    """Retrieve `AuthContainer` from `request.app.state`."""
    container = getattr(request.app.state, "auth_container", None)
    if not isinstance(container, AuthContainer):
        raise ApdContractError(
            ErrorCode.SYS_UNAVAILABLE,
            "Authentication container is not configured",
        )
    return container


def _parse_grant_permissions(
    role: RoleCode,
    raw_perms: object,
) -> tuple[frozenset[Permission], frozenset[str]]:
    extra_perms: set[Permission] = set()
    batch_ids: set[str] = set()
    if not isinstance(raw_perms, list):
        return frozenset(), frozenset()

    allowed_extra = ROLE_EXTRA_PERMISSIONS[role]
    for item in raw_perms:
        if not isinstance(item, str):
            continue
        if item.startswith("batch:") and role == RoleCode.REVIEWER:
            batch_id = item.removeprefix("batch:").strip()
            if batch_id:
                batch_ids.add(batch_id)
            continue
        try:
            perm = Permission(item)
        except ValueError:
            continue
        if perm in allowed_extra:
            extra_perms.add(perm)
    return frozenset(extra_perms), frozenset(batch_ids)


def load_authenticated_subject(
    session: Session,
    *,
    user_id: str,
    expected_auth_version: int,
    sid: str,
    identity_verifier: IdentityVerifier,
    now: datetime | None = None,
) -> AuthenticatedSubject:
    """Load user + active grants from PostgreSQL and enforce ACTIVE status and auth_version."""
    try:
        user_uuid = uuid.UUID(user_id)
    except ValueError as exc:
        raise ApdContractError(ErrorCode.AUTH_REQUIRED, "Invalid subject identifier") from exc

    user_row = session.get(UserModel, user_uuid)
    if user_row is None:
        raise ApdContractError(ErrorCode.AUTH_REQUIRED, "User account not found")
    if user_row.status != UserStatus.ACTIVE.value:
        raise ApdContractError(ErrorCode.AUTH_REQUIRED, "User account is disabled")
    if user_row.auth_version != expected_auth_version:
        raise ApdContractError(
            ErrorCode.AUTH_REQUIRED,
            "Session has been revoked or superseded",
        )

    now_utc = now or datetime.now(UTC)
    rows = session.execute(
        sa.select(UserRoleModel, RoleModel.code)
        .join(RoleModel, UserRoleModel.role_id == RoleModel.id)
        .where(
            UserRoleModel.user_id == user_uuid,
            sa.or_(
                UserRoleModel.expires_at.is_(None),
                UserRoleModel.expires_at > now_utc,
            ),
        )
    ).all()

    grants: list[RoleGrant] = []
    roles_set: set[RoleCode] = set()
    company_ids_set: set[str] = set()
    effective_perms_set: set[str] = set()
    fp_items: list[dict[str, object]] = []

    for ur, role_code_str in rows:
        role_code = RoleCode(role_code_str)
        company_str = str(ur.company_id) if ur.company_id else None
        extra_perms, batch_ids = _parse_grant_permissions(role_code, ur.permissions)
        grant = RoleGrant(
            grant_id=str(ur.id),
            role=role_code,
            company_id=company_str,
            batch_ids=batch_ids if company_str is None else frozenset(),
            permissions=extra_perms,
            expires_at=ur.expires_at,
        )
        grants.append(grant)
        roles_set.add(role_code)
        if company_str is not None:
            company_ids_set.add(company_str)
        for p in ROLE_PERMISSIONS[role_code]:
            effective_perms_set.add(p.value)
        for p in extra_perms:
            effective_perms_set.add(p.value)
        fp_items.append(
            {
                "id": grant.grant_id,
                "role": role_code.value,
                "company_id": company_str,
                "perms": sorted(p.value for p in extra_perms),
                "batches": sorted(grant.batch_ids),
            }
        )

    is_svc = identity_verifier.is_service_account(user_row.subject)
    fp_raw = json.dumps(
        {"ver": user_row.auth_version, "grants": sorted(fp_items, key=lambda x: str(x["id"]))},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    perm_fp = hashlib.sha256(fp_raw).hexdigest()

    principal = UserPrincipal(
        user_id=str(user_row.id),
        subject=user_row.subject,
        sid=sid,
        auth_version=user_row.auth_version,
        roles=sorted(roles_set, key=lambda r: r.value),
        company_ids=sorted(company_ids_set),
        permissions=sorted(effective_perms_set),
        is_service_account=is_svc,
    )
    actor = ActorPrincipal(
        user_id=str(user_row.id),
        status=UserStatus(user_row.status),
        is_service_account=is_svc,
        grants=grants,
    )
    return AuthenticatedSubject(
        user_uuid=user_row.id,
        sid=sid,
        auth_version=user_row.auth_version,
        principal=principal,
        actor=actor,
        permission_fingerprint=perm_fp,
    )


def get_current_subject(
    request: Request,
    container: Annotated[AuthContainer, Depends(get_auth_container)],
    authorization: Annotated[str | None, Header()] = None,
) -> AuthenticatedSubject:
    """Authenticate Bearer Access JWT and verify DB status + `auth_version`."""
    # Reject tokens passed in URL query parameters (API design §2.1).
    for qp_name in request.query_params:
        if qp_name.lower() in _FORBIDDEN_QUERY_TOKEN_PARAMS:
            raise ApdContractError(
                ErrorCode.AUTH_REQUIRED,
                "JWT must not be supplied in URL query parameters",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.REQUEST,
                        ref_id="authorization",
                        code=ErrorCode.AUTH_REQUIRED,
                        retryable=False,
                    )
                ],
            )

    if not authorization:
        raise ApdContractError(ErrorCode.AUTH_REQUIRED, "Missing Authorization header")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise ApdContractError(ErrorCode.AUTH_REQUIRED, "Invalid Bearer authorization scheme")

    claims = container.jwt_service.decode_access_token(token.strip())
    with session_scope(container.session_factory) as session:
        return load_authenticated_subject(
            session,
            user_id=claims.user_id,
            expected_auth_version=claims.auth_version,
            sid=claims.sid,
            identity_verifier=container.identity_verifier,
        )


def authorize_and_audit(
    session: Session,
    *,
    container: AuthContainer,
    request_id: uuid.UUID,
    subject: AuthenticatedSubject,
    context: AccessContext,
    audit_action: str,
    resource_type: str,
    resource_uuid: uuid.UUID | None = None,
    company_uuid: uuid.UUID | None = None,
    sensitivity_level: SensitivityLevel | None = None,
    audit_on_allow: bool = False,
    audit_context: dict[str, object] | None = None,
) -> PolicyDecision:
    """Evaluate RBAC policy and persist structured audit log on denial (and optionally allow)."""
    decision = authorize(subject.actor, context)
    safe_ctx = sanitize_audit_context(dict(audit_context or {}))
    safe_ctx["permission"] = context.permission.value
    if not decision.allowed:
        container.audit_repo.append(
            session,
            request_id=request_id,
            actor_id=subject.user_uuid,
            action=audit_action,
            resource_type=resource_type,
            resource_id=resource_uuid,
            company_id=company_uuid,
            sensitivity_level=sensitivity_level.value if sensitivity_level else None,
            decision="DENY",
            reason_code=decision.reason_code,
            context=safe_ctx,
        )
        session.commit()
        code = decision.error_code or ErrorCode.AUTH_FORBIDDEN
        ref_id = context.resource_id or context.company_id or context.batch_id or str(
            subject.user_uuid
        )
        scope = (
            ErrorScope.BATCH
            if context.batch_id and not context.company_id
            else ErrorScope.REQUEST
        )
        raise ApdContractError(
            code,
            f"Authorization denied: {decision.reason_code}",
            errors=[ErrorItem(scope=scope, ref_id=ref_id, code=code, retryable=False)],
        )

    if audit_on_allow:
        container.audit_repo.append(
            session,
            request_id=request_id,
            actor_id=subject.user_uuid,
            action=audit_action,
            resource_type=resource_type,
            resource_id=resource_uuid,
            company_id=company_uuid,
            sensitivity_level=sensitivity_level.value if sensitivity_level else None,
            decision="ALLOW",
            reason_code=decision.reason_code,
            context=safe_ctx,
        )
    return decision


def require_permission(
    permission: Permission,
    *,
    audit_action: str = "RBAC_CHECK",
    resource_type: str = "system",
) -> object:
    """FastAPI dependency enforcing an organization-level RBAC permission."""

    def _dependency(
        request: Request,
        subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
        container: Annotated[AuthContainer, Depends(get_auth_container)],
    ) -> AuthenticatedSubject:
        req_id = extract_request_id(request)
        with session_scope(container.session_factory) as session:
            authorize_and_audit(
                session,
                container=container,
                request_id=req_id,
                subject=subject,
                context=AccessContext(permission=permission),
                audit_action=audit_action,
                resource_type=resource_type,
            )
        return subject

    return Depends(_dependency)
