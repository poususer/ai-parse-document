"""3-role RBAC policy engine (OPERATOR / REVIEWER / ADMIN)."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum

from pydantic import Field, model_validator

from apd.contracts import (
    ApdContractError,
    ContractModel,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    OpaqueId,
    RoleCode,
    SensitivityLevel,
    UserStatus,
)


class Permission(StrEnum):
    """Canonical authorization actions mapped to API design §2.2 RBAC matrix."""

    COMPANY_CREATE = "company.create"
    BATCH_UPLOAD = "batch.upload"
    BATCH_SEAL = "batch.seal"
    PARSE_TRIGGER = "parse.trigger"
    FILL_TRIGGER = "fill.trigger"
    FILL_APPLY_DEFAULTS = "fill.apply_defaults"
    COMPANY_DATA_READ = "company_data.read"
    SENSITIVE_DOWNLOAD = "sensitive.download"
    COMPANY_RESOLVE = "company.resolve"
    PROFILE_CORRECT = "profile.correct"
    REDACTED_COPY_REVIEW = "redacted_copy.review"
    FEEDBACK_REVIEW = "feedback.review"
    TEMPLATE_LIST_PUBLISHED = "template.list_published"
    TEMPLATE_MANAGE = "template.manage"
    EVAL_MANAGE = "eval.manage"
    EVAL_TRACE_READ = "eval.trace.read"
    AUDIT_READ = "audit.read"
    ROLE_ADMIN = "role.admin"


ROLE_PERMISSIONS: dict[RoleCode, frozenset[Permission]] = {
    RoleCode.OPERATOR: frozenset(
        {
            Permission.COMPANY_CREATE,
            Permission.BATCH_UPLOAD,
            Permission.BATCH_SEAL,
            Permission.PARSE_TRIGGER,
            Permission.FILL_TRIGGER,
            Permission.FILL_APPLY_DEFAULTS,
            Permission.COMPANY_DATA_READ,
            Permission.COMPANY_RESOLVE,
            Permission.PROFILE_CORRECT,
            Permission.TEMPLATE_LIST_PUBLISHED,
        }
    ),
    RoleCode.REVIEWER: frozenset(
        {
            Permission.COMPANY_DATA_READ,
            Permission.COMPANY_RESOLVE,
            Permission.PROFILE_CORRECT,
            Permission.FILL_TRIGGER,
            Permission.FILL_APPLY_DEFAULTS,
            Permission.REDACTED_COPY_REVIEW,
            Permission.FEEDBACK_REVIEW,
            Permission.TEMPLATE_LIST_PUBLISHED,
        }
    ),
    RoleCode.ADMIN: frozenset(
        {
            Permission.TEMPLATE_LIST_PUBLISHED,
            Permission.TEMPLATE_MANAGE,
            Permission.EVAL_MANAGE,
            Permission.AUDIT_READ,
            Permission.ROLE_ADMIN,
        }
    ),
}

# Explicit extra permissions assignable via user_roles.permissions within role boundaries.
ROLE_EXTRA_PERMISSIONS: dict[RoleCode, frozenset[Permission]] = {
    RoleCode.OPERATOR: frozenset({Permission.SENSITIVE_DOWNLOAD}),
    RoleCode.REVIEWER: frozenset({Permission.SENSITIVE_DOWNLOAD}),
    RoleCode.ADMIN: frozenset({Permission.EVAL_TRACE_READ}),
}

_COMPANY_SCOPED_PERMISSIONS: frozenset[Permission] = frozenset(
    {
        Permission.BATCH_UPLOAD,
        Permission.BATCH_SEAL,
        Permission.PARSE_TRIGGER,
        Permission.FILL_TRIGGER,
        Permission.FILL_APPLY_DEFAULTS,
        Permission.COMPANY_DATA_READ,
        Permission.SENSITIVE_DOWNLOAD,
        Permission.COMPANY_RESOLVE,
        Permission.PROFILE_CORRECT,
    }
)

_SELF_REVIEW_GUARDED_PERMISSIONS: frozenset[Permission] = frozenset(
    {
        Permission.REDACTED_COPY_REVIEW,
        Permission.FEEDBACK_REVIEW,
    }
)


class RoleGrant(ContractModel):
    """Single role grant assigned to a user (org-level or company/batch-scoped)."""

    grant_id: OpaqueId
    role: RoleCode
    company_id: OpaqueId | None = None
    batch_ids: frozenset[OpaqueId] = Field(default_factory=frozenset)
    permissions: frozenset[Permission] = Field(default_factory=frozenset)
    expires_at: datetime | None = None

    @model_validator(mode="after")
    def _validate_extra_permissions_within_role(self) -> RoleGrant:
        if self.role == RoleCode.ADMIN and self.company_id is not None:
            raise ValueError(
                "ADMIN role can only be granted at organization scope (company_id must be null)"
            )
        allowed_extra = ROLE_EXTRA_PERMISSIONS[self.role]
        disallowed = self.permissions - allowed_extra
        if disallowed:
            names = ", ".join(sorted(p.value for p in disallowed))
            raise ValueError(
                f"role {self.role.value} cannot be granted extra permissions: {names}"
            )
        return self


class ActorPrincipal(ContractModel):
    """Authenticated subject with active role grants."""

    user_id: OpaqueId
    status: UserStatus = UserStatus.ACTIVE
    is_service_account: bool = False
    grants: list[RoleGrant] = Field(default_factory=list)


class AccessContext(ContractModel):
    """Resource, sensitivity, and action context for an RBAC authorization check."""

    permission: Permission
    company_id: OpaqueId | None = None
    source_company_ids: list[OpaqueId] = Field(default_factory=list)
    batch_id: OpaqueId | None = None
    uploaded_by: OpaqueId | None = None
    sensitivity_level: SensitivityLevel | None = None
    resource_author_id: OpaqueId | None = None
    resource_id: OpaqueId | None = None
    is_interactive_login: bool = False
    mask_unauthorized_as_not_found: bool = True
    now: datetime | None = None


class PolicyDecision(ContractModel):
    """Structured authorization decision returned by RBAC checks."""

    allowed: bool
    reason_code: str
    error_code: ErrorCode | None = None
    matched_grant_ids: list[OpaqueId] = Field(default_factory=list)


def _is_grant_active(grant: RoleGrant, now: datetime) -> bool:
    if grant.expires_at is None:
        return True
    expires = grant.expires_at
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    return expires > now


def _grant_has_permission(grant: RoleGrant, perm: Permission) -> bool:
    return perm in ROLE_PERMISSIONS[grant.role] or perm in grant.permissions


def _grant_covers_company(grant: RoleGrant, company_id: OpaqueId) -> bool:
    # Admin has no implicit business company read/write.
    # Org-level OPERATOR/REVIEWER (company_id=None without batch-only scope) covers all companies.
    if (
        grant.role in {RoleCode.OPERATOR, RoleCode.REVIEWER}
        and grant.company_id is None
        and not grant.batch_ids
    ):
        return True
    return grant.company_id == company_id


def authorize(actor: ActorPrincipal, ctx: AccessContext) -> PolicyDecision:
    """Evaluate 3-role RBAC rules against actor grants and resource context."""
    now = ctx.now or datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)

    if actor.status != UserStatus.ACTIVE:
        return PolicyDecision(
            allowed=False,
            reason_code="USER_DISABLED",
            error_code=ErrorCode.AUTH_REQUIRED,
        )

    if ctx.is_interactive_login and actor.is_service_account:
        return PolicyDecision(
            allowed=False,
            reason_code="SERVICE_ACCOUNT_INTERACTIVE_FORBIDDEN",
            error_code=ErrorCode.AUTH_FORBIDDEN,
        )

    active_grants = [g for g in actor.grants if _is_grant_active(g, now)]
    if not active_grants:
        return PolicyDecision(
            allowed=False,
            reason_code="NO_ACTIVE_ROLE_GRANTS",
            error_code=ErrorCode.AUTH_FORBIDDEN,
        )

    if (
        ctx.permission in _SELF_REVIEW_GUARDED_PERMISSIONS
        and ctx.resource_author_id is not None
        and ctx.resource_author_id == actor.user_id
    ):
        return PolicyDecision(
            allowed=False,
            reason_code="SELF_REVIEW_FORBIDDEN",
            error_code=ErrorCode.AUTH_FORBIDDEN,
        )

    # Filter grants capable of performing the requested base permission.
    capable_grants = [g for g in active_grants if _grant_has_permission(g, ctx.permission)]
    if not capable_grants:
        return PolicyDecision(
            allowed=False,
            reason_code="PERMISSION_DENIED",
            error_code=ErrorCode.AUTH_FORBIDDEN,
        )

    # Company creation is restricted to org-level OPERATOR (company_id=None).
    if ctx.permission == Permission.COMPANY_CREATE:
        org_operator_grants = [
            g
            for g in capable_grants
            if g.role == RoleCode.OPERATOR and g.company_id is None
        ]
        if not org_operator_grants:
            return PolicyDecision(
                allowed=False,
                reason_code="ORG_OPERATOR_REQUIRED",
                error_code=ErrorCode.AUTH_FORBIDDEN,
            )
        return PolicyDecision(
            allowed=True,
            reason_code="ALLOWED",
            matched_grant_ids=[g.grant_id for g in org_operator_grants],
        )

    # Raw evaluation I/O requires eval.trace.read plus authorization on all source companies.
    if ctx.permission == Permission.EVAL_TRACE_READ:
        trace_grants = [g for g in active_grants if Permission.EVAL_TRACE_READ in g.permissions]
        if not trace_grants:
            return PolicyDecision(
                allowed=False,
                reason_code="EVAL_TRACE_PERMISSION_REQUIRED",
                error_code=ErrorCode.AUTH_FORBIDDEN,
            )
        for src_company_id in ctx.source_company_ids:
            if not any(
                _grant_covers_company(g, src_company_id)
                and _grant_has_permission(g, Permission.COMPANY_DATA_READ)
                for g in active_grants
            ):
                return PolicyDecision(
                    allowed=False,
                    reason_code="SOURCE_COMPANY_ACCESS_DENIED",
                    error_code=ErrorCode.AUTH_FORBIDDEN,
                )
        return PolicyDecision(
            allowed=True,
            reason_code="ALLOWED",
            matched_grant_ids=[g.grant_id for g in trace_grants],
        )

    # Sensitive downloads additionally require explicit sensitive.download permission.
    if (
        ctx.permission == Permission.COMPANY_DATA_READ
        and ctx.sensitivity_level == SensitivityLevel.SENSITIVE
        and ctx.resource_id is not None
    ):
        # Note: sensitive download itself uses Permission.SENSITIVE_DOWNLOAD explicitly;
        # callers requesting sensitive file download should check SENSITIVE_DOWNLOAD.
        pass

    if ctx.permission == Permission.SENSITIVE_DOWNLOAD:
        if ctx.company_id is None:
            return PolicyDecision(
                allowed=False,
                reason_code="COMPANY_SCOPE_REQUIRED",
                error_code=ErrorCode.AUTH_FORBIDDEN,
            )
        matching = [
            g
            for g in active_grants
            if Permission.SENSITIVE_DOWNLOAD in g.permissions
            and _grant_covers_company(g, ctx.company_id)
        ]
        if not matching:
            return PolicyDecision(
                allowed=False,
                reason_code="SENSITIVE_DOWNLOAD_FORBIDDEN",
                error_code=ErrorCode.AUTH_FORBIDDEN,
            )
        return PolicyDecision(
            allowed=True,
            reason_code="ALLOWED",
            matched_grant_ids=[g.grant_id for g in matching],
        )

    # Company-scoped or unbound-batch-scoped checks.
    if ctx.permission in _COMPANY_SCOPED_PERMISSIONS:
        if ctx.company_id is not None:
            company_grants = [
                g for g in capable_grants if _grant_covers_company(g, ctx.company_id)
            ]
            if not company_grants:
                deny_code = (
                    ErrorCode.RESOURCE_NOT_FOUND
                    if ctx.mask_unauthorized_as_not_found
                    else ErrorCode.AUTH_FORBIDDEN
                )
                return PolicyDecision(
                    allowed=False,
                    reason_code="COMPANY_ACCESS_DENIED",
                    error_code=deny_code,
                )
            # Rebind/Merge also checks source_company_ids if provided.
            for extra_company_id in ctx.source_company_ids:
                if not any(
                    _grant_covers_company(g, extra_company_id) for g in capable_grants
                ):
                    return PolicyDecision(
                        allowed=False,
                        reason_code="TARGET_OR_SOURCE_COMPANY_DENIED",
                        error_code=ErrorCode.AUTH_FORBIDDEN,
                    )
            return PolicyDecision(
                allowed=True,
                reason_code="ALLOWED",
                matched_grant_ids=[g.grant_id for g in company_grants],
            )

        # Unbound batch access: uploader (OPERATOR) or REVIEWER with explicit batch grant.
        if ctx.batch_id is not None:
            if ctx.uploaded_by is not None and ctx.uploaded_by == actor.user_id:
                op_grants = [g for g in capable_grants if g.role == RoleCode.OPERATOR]
                if op_grants:
                    return PolicyDecision(
                        allowed=True,
                        reason_code="ALLOWED_UNBOUND_UPLOADER",
                        matched_grant_ids=[g.grant_id for g in op_grants],
                    )
            reviewer_batch_grants = [
                g
                for g in capable_grants
                if g.role == RoleCode.REVIEWER
                and ((g.company_id is None and not g.batch_ids) or ctx.batch_id in g.batch_ids)
            ]
            if reviewer_batch_grants:
                return PolicyDecision(
                    allowed=True,
                    reason_code="ALLOWED_UNBOUND_REVIEWER",
                    matched_grant_ids=[g.grant_id for g in reviewer_batch_grants],
                )
            return PolicyDecision(
                allowed=False,
                reason_code="UNBOUND_BATCH_ACCESS_DENIED",
                error_code=ErrorCode.AUTH_FORBIDDEN,
            )

        return PolicyDecision(
            allowed=False,
            reason_code="RESOURCE_SCOPE_REQUIRED",
            error_code=ErrorCode.AUTH_FORBIDDEN,
        )

    # Organization-level admin/reviewer actions (templates, eval, audit, role admin, etc.)
    return PolicyDecision(
        allowed=True,
        reason_code="ALLOWED",
        matched_grant_ids=[g.grant_id for g in capable_grants],
    )


def require_authorized(actor: ActorPrincipal, ctx: AccessContext) -> PolicyDecision:
    """Enforce RBAC authorization and raise ApdContractError when denied."""
    decision = authorize(actor, ctx)
    if not decision.allowed:
        code = decision.error_code or ErrorCode.AUTH_FORBIDDEN
        ref_id = ctx.resource_id or ctx.company_id or ctx.batch_id or actor.user_id
        scope = ErrorScope.BATCH if ctx.batch_id and not ctx.company_id else ErrorScope.REQUEST
        raise ApdContractError(
            code,
            f"Authorization denied: {decision.reason_code}",
            errors=[
                ErrorItem(
                    scope=scope,
                    ref_id=ref_id,
                    code=code,
                    retryable=False,
                )
            ],
        )
    return decision


__all__ = [
    "ROLE_EXTRA_PERMISSIONS",
    "ROLE_PERMISSIONS",
    "AccessContext",
    "ActorPrincipal",
    "Permission",
    "PolicyDecision",
    "RoleGrant",
    "authorize",
    "require_authorized",
]
