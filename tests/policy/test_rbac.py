"""Unit tests for 3-role RBAC policy (OPERATOR / REVIEWER / ADMIN)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from apd.contracts import (
    ApdContractError,
    ErrorCode,
    RoleCode,
    SensitivityLevel,
    UserStatus,
)
from apd.policy import (
    AccessContext,
    ActorPrincipal,
    Permission,
    RoleGrant,
    authorize,
    require_authorized,
)


def _actor(
    user_id: str = "user-1",
    *,
    grants: list[RoleGrant] | None = None,
    status: UserStatus = UserStatus.ACTIVE,
    is_service_account: bool = False,
) -> ActorPrincipal:
    return ActorPrincipal(
        user_id=user_id,
        status=status,
        is_service_account=is_service_account,
        grants=grants or [],
    )


def test_operator_permissions_and_company_isolation() -> None:
    now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    org_op = _actor(
        "op-1",
        grants=[
            RoleGrant(grant_id="g-org", role=RoleCode.OPERATOR, company_id=None),
            RoleGrant(
                grant_id="g-comp-a",
                role=RoleCode.OPERATOR,
                company_id="comp-a",
                permissions=frozenset({Permission.SENSITIVE_DOWNLOAD}),
            ),
        ],
    )

    # Org-level OPERATOR can create company & list published templates
    assert authorize(org_op, AccessContext(permission=Permission.COMPANY_CREATE, now=now)).allowed
    assert authorize(
        org_op, AccessContext(permission=Permission.TEMPLATE_LIST_PUBLISHED, now=now)
    ).allowed

    # Company-scoped OPERATOR can trigger fill, read data, and sensitive download on comp-a
    assert authorize(
        org_op,
        AccessContext(permission=Permission.FILL_TRIGGER, company_id="comp-a", now=now),
    ).allowed
    assert authorize(
        org_op,
        AccessContext(
            permission=Permission.SENSITIVE_DOWNLOAD,
            company_id="comp-a",
            sensitivity_level=SensitivityLevel.SENSITIVE,
            now=now,
        ),
    ).allowed

    # Cross-company access by company-scoped operator is denied (masked as 404).
    # Org-level OPERATOR (company_id=None without batch-only scope) covers all companies (P0-05).
    assert authorize(
        org_op,
        AccessContext(permission=Permission.COMPANY_DATA_READ, company_id="comp-b", now=now),
    ).allowed
    scoped_only = _actor(
        "op-2",
        grants=[RoleGrant(grant_id="g-a", role=RoleCode.OPERATOR, company_id="comp-a")],
    )
    cross = authorize(
        scoped_only,
        AccessContext(permission=Permission.COMPANY_DATA_READ, company_id="comp-b", now=now),
    )
    assert not cross.allowed
    assert cross.error_code == ErrorCode.RESOURCE_NOT_FOUND

    # P0-01: OPERATOR has COMPANY_RESOLVE and PROFILE_CORRECT on authorized companies
    for allowed_closed_loop in (Permission.COMPANY_RESOLVE, Permission.PROFILE_CORRECT):
        assert authorize(
            org_op, AccessContext(permission=allowed_closed_loop, company_id="comp-a", now=now)
        ).allowed

    # OPERATOR cannot manage templates, run eval, or admin roles
    for forbidden_perm in (
        Permission.TEMPLATE_MANAGE,
        Permission.EVAL_MANAGE,
        Permission.ROLE_ADMIN,
    ):
        dec = authorize(
            org_op, AccessContext(permission=forbidden_perm, company_id="comp-a", now=now)
        )
        assert not dec.allowed
        assert dec.error_code == ErrorCode.AUTH_FORBIDDEN

    # Company-scoped OPERATOR without org grant cannot create new companies
    dec_create = authorize(
        scoped_only, AccessContext(permission=Permission.COMPANY_CREATE, now=now)
    )
    assert not dec_create.allowed
    assert dec_create.error_code == ErrorCode.AUTH_FORBIDDEN


def test_reviewer_permissions_self_review_guard_and_unbound_batch() -> None:
    now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    reviewer = _actor(
        "rev-1",
        grants=[
            RoleGrant(
                grant_id="g-rev-a",
                role=RoleCode.REVIEWER,
                company_id="comp-a",
                batch_ids=frozenset({"batch-unbound-1"}),
            ),
            RoleGrant(
                grant_id="g-rev-b",
                role=RoleCode.REVIEWER,
                company_id="comp-b",
            ),
        ],
    )

    assert authorize(
        reviewer,
        AccessContext(permission=Permission.PROFILE_CORRECT, company_id="comp-a", now=now),
    ).allowed
    assert authorize(
        reviewer,
        AccessContext(
            permission=Permission.COMPANY_RESOLVE,
            company_id="comp-a",
            source_company_ids=["comp-b"],
            now=now,
        ),
    ).allowed
    assert authorize(
        reviewer,
        AccessContext(
            permission=Permission.COMPANY_RESOLVE,
            batch_id="batch-unbound-1",
            now=now,
        ),
    ).allowed

    # Self-review is strictly forbidden
    self_rev = authorize(
        reviewer,
        AccessContext(
            permission=Permission.FEEDBACK_REVIEW,
            resource_author_id="rev-1",
            now=now,
        ),
    )
    assert not self_rev.allowed
    assert self_rev.error_code == ErrorCode.AUTH_FORBIDDEN

    # Independent reviewer for another author's correction is allowed
    assert authorize(
        reviewer,
        AccessContext(
            permission=Permission.FEEDBACK_REVIEW,
            resource_author_id="rev-2",
            now=now,
        ),
    ).allowed

    # P0-01: REVIEWER can trigger fill/defaults after correction, but not templates or companies.
    assert authorize(
        reviewer,
        AccessContext(permission=Permission.FILL_TRIGGER, company_id="comp-a", now=now),
    ).allowed
    assert not authorize(
        reviewer,
        AccessContext(permission=Permission.TEMPLATE_MANAGE, now=now),
    ).allowed


def test_admin_permissions_and_no_implicit_business_read() -> None:
    now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    admin = _actor(
        "admin-1",
        grants=[
            RoleGrant(grant_id="g-adm", role=RoleCode.ADMIN, company_id=None),
        ],
    )

    for allowed_perm in (
        Permission.TEMPLATE_LIST_PUBLISHED,
        Permission.TEMPLATE_MANAGE,
        Permission.EVAL_MANAGE,
        Permission.AUDIT_READ,
        Permission.ROLE_ADMIN,
    ):
        assert authorize(admin, AccessContext(permission=allowed_perm, now=now)).allowed

    # ADMIN has NO implicit business company read or fill/correction rights
    for denied_perm in (
        Permission.COMPANY_DATA_READ,
        Permission.FILL_TRIGGER,
        Permission.PROFILE_CORRECT,
        Permission.SENSITIVE_DOWNLOAD,
    ):
        dec = authorize(
            admin, AccessContext(permission=denied_perm, company_id="comp-a", now=now)
        )
        assert not dec.allowed
        assert dec.error_code == ErrorCode.AUTH_FORBIDDEN

    # Raw evaluation trace read requires BOTH eval.trace.read AND company read grants
    trace_denied = authorize(
        admin,
        AccessContext(
            permission=Permission.EVAL_TRACE_READ,
            source_company_ids=["comp-a"],
            now=now,
        ),
    )
    assert not trace_denied.allowed

    admin_with_trace = _actor(
        "admin-2",
        grants=[
            RoleGrant(
                grant_id="g-adm-trace",
                role=RoleCode.ADMIN,
                permissions=frozenset({Permission.EVAL_TRACE_READ}),
            ),
            RoleGrant(grant_id="g-op-a", role=RoleCode.OPERATOR, company_id="comp-a"),
        ],
    )
    assert authorize(
        admin_with_trace,
        AccessContext(
            permission=Permission.EVAL_TRACE_READ,
            source_company_ids=["comp-a"],
            now=now,
        ),
    ).allowed


def test_expiry_disabled_user_service_account_and_role_grant_bounds() -> None:
    now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    expired_actor = _actor(
        "op-exp",
        grants=[
            RoleGrant(
                grant_id="g-exp",
                role=RoleCode.OPERATOR,
                expires_at=now - timedelta(seconds=1),
            )
        ],
    )
    with pytest.raises(ApdContractError) as exc_info:
        require_authorized(
            expired_actor, AccessContext(permission=Permission.COMPANY_CREATE, now=now)
        )
    assert exc_info.value.code == ErrorCode.AUTH_FORBIDDEN

    disabled_actor = _actor(
        "op-dis",
        status=UserStatus.DISABLED,
        grants=[RoleGrant(grant_id="g-1", role=RoleCode.OPERATOR)],
    )
    dec_dis = authorize(
        disabled_actor, AccessContext(permission=Permission.COMPANY_CREATE, now=now)
    )
    assert not dec_dis.allowed
    assert dec_dis.error_code == ErrorCode.AUTH_REQUIRED

    svc_actor = _actor(
        "svc-1",
        is_service_account=True,
        grants=[RoleGrant(grant_id="g-svc", role=RoleCode.OPERATOR)],
    )
    dec_svc = authorize(
        svc_actor,
        AccessContext(permission=Permission.COMPANY_CREATE, is_interactive_login=True, now=now),
    )
    assert not dec_svc.allowed
    assert dec_svc.error_code == ErrorCode.AUTH_FORBIDDEN

    # Extra permissions outside role boundary are rejected by RoleGrant model validation
    with pytest.raises(ValueError, match="cannot be granted extra permissions"):
        RoleGrant(
            grant_id="g-bad",
            role=RoleCode.OPERATOR,
            permissions=frozenset({Permission.EVAL_TRACE_READ}),
        )
