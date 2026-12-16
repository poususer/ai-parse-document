"""Wave 2/3 API v1 envelope, route registry, sort whitelists, RBAC principal, and storage enums."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import Field

from apd.contracts.base import ContractModel, ImmutableRef, MediaType, OpaqueId, Sha256Hex
from apd.contracts.enums import ErrorScope, RoleCode, SensitivityLevel
from apd.contracts.errors import ApdContractError, ErrorCode, ErrorItem


class StorageBucket(StrEnum):
    """Canonical 5 MinIO buckets (Data design §5)."""

    CASE_INPUT = "case-input"
    CASE_ARTIFACTS = "case-artifacts"
    TEMPLATE_ASSETS = "template-assets"
    EVAL_ASSETS = "eval-assets"
    MODEL_TRACES = "model-traces"


class ObjectPurpose(StrEnum):
    """Canonical object purpose identifiers stored in `objects.purpose`."""

    SOURCE = "SOURCE"
    UPLOAD_PART = "UPLOAD_PART"
    IR = "IR"
    PDF = "PDF"
    REPORT = "REPORT"
    TEMPLATE_SOURCE = "TEMPLATE_SOURCE"
    EVAL_INPUT = "EVAL_INPUT"
    EVAL_GOLD = "EVAL_GOLD"
    EVAL_REPORT = "EVAL_REPORT"
    MODEL_INPUT = "MODEL_INPUT"
    MODEL_OUTPUT = "MODEL_OUTPUT"


class ObjectMetadata(ImmutableRef):
    """Immutable metadata view of a persisted `objects` row."""

    object_id: OpaqueId
    bucket: StorageBucket
    object_key: str = Field(min_length=1)
    version_id: str = Field(min_length=1)
    sha256: Sha256Hex
    size_bytes: int = Field(ge=0)
    media_type: MediaType
    sensitivity_level: SensitivityLevel
    company_id: OpaqueId | None = None
    purpose: ObjectPurpose
    retain_until: datetime | None = None
    legal_hold: bool = False


class PaginationMeta(ContractModel):
    """Cursor-based pagination metadata (API design §1)."""

    next_cursor: str | None = None
    has_more: bool = False
    limit: int = Field(default=20, ge=1, le=100)


class PaginatedItems[T](ContractModel):
    """Generic items container for paginated GET responses."""

    items: list[T] = Field(default_factory=list)


class ApiEnvelope[T](ContractModel):
    """Standard `/api/v1` JSON response envelope (API design §1)."""

    request_id: str = Field(min_length=1)
    code: str = Field(min_length=1)
    message: str
    data: T | None = None
    errors: list[ErrorItem] = Field(default_factory=list)
    meta: dict[str, Any] = Field(default_factory=dict)


class UserPrincipal(ContractModel):
    """Authenticated caller identity derived from JWT + database auth_version check."""

    user_id: OpaqueId
    subject: str = Field(min_length=1)
    sid: str = Field(min_length=1)
    auth_version: int = Field(ge=1)
    roles: list[RoleCode] = Field(default_factory=list)
    company_ids: list[OpaqueId] = Field(default_factory=list)
    permissions: list[str] = Field(default_factory=list)
    is_service_account: bool = False


class SortWhitelistSpec(ContractModel):
    """Single GET list route sort whitelist specification (API design §1)."""

    path: str = Field(min_length=1)
    allowed_fields: tuple[str, ...] = Field(min_length=1)
    default_sort: str = Field(min_length=1)
    tie_breaker_keys: tuple[str, ...] = Field(min_length=1)
    wave: Literal[2, 3] = 2


class ApiRouteSpec(ContractModel):
    """Registered `/api/v1` method + path contract specification."""

    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
    path: str = Field(min_length=1)
    wave: Literal[2, 3] = 2
    requires_if_match: bool = False
    requires_idempotency_key: bool = False


SORT_WHITELISTS: dict[str, SortWhitelistSpec] = {
    "/audit-logs": SortWhitelistSpec(
        path="/audit-logs",
        allowed_fields=("created_at", "seq"),
        default_sort="-seq",
        tie_breaker_keys=("id",),
    ),
    "/companies": SortWhitelistSpec(
        path="/companies",
        allowed_fields=("created_at", "display_name"),
        default_sort="-created_at",
        tie_breaker_keys=("id",),
    ),
    "/templates": SortWhitelistSpec(
        path="/templates",
        allowed_fields=("created_at", "template_key", "version_no"),
        default_sort="-created_at",
        tie_breaker_keys=("id",),
    ),
    "/templates/{template_id}/fields": SortWhitelistSpec(
        path="/templates/{template_id}/fields",
        allowed_fields=("created_at", "page", "field_id"),
        default_sort="page",
        tie_breaker_keys=("id",),
    ),
    "/fill-tasks/{task_id}/fields": SortWhitelistSpec(
        path="/fill-tasks/{task_id}/fields",
        allowed_fields=("created_at", "field_id", "render_status"),
        default_sort="field_id",
        tie_breaker_keys=("id",),
    ),
    "/fill-tasks/{task_id}/report": SortWhitelistSpec(
        path="/fill-tasks/{task_id}/report",
        allowed_fields=("created_at", "field_id", "render_status"),
        default_sort="field_id",
        tie_breaker_keys=("id",),
    ),
    "/companies/{company_id}/profile-versions": SortWhitelistSpec(
        path="/companies/{company_id}/profile-versions",
        allowed_fields=("created_at", "version_no"),
        default_sort="-version_no",
        tie_breaker_keys=("id",),
    ),
    "/companies/{company_id}/profile-versions/{profile_version_id}/fields": SortWhitelistSpec(
        path="/companies/{company_id}/profile-versions/{profile_version_id}/fields",
        allowed_fields=("created_at", "field_path", "confirmation_status"),
        default_sort="field_path",
        tie_breaker_keys=("id",),
    ),
    "/eval/datasets": SortWhitelistSpec(
        path="/eval/datasets",
        allowed_fields=("created_at", "dataset_key", "version_no"),
        default_sort="-created_at",
        tie_breaker_keys=("id",),
    ),
    "/eval/datasets/{dataset_id}/samples": SortWhitelistSpec(
        path="/eval/datasets/{dataset_id}/samples",
        allowed_fields=("created_at", "sample_ref", "split"),
        default_sort="-created_at",
        tie_breaker_keys=("id",),
    ),
    "/eval/parser-runs": SortWhitelistSpec(
        path="/eval/parser-runs",
        allowed_fields=("created_at", "mode", "status"),
        default_sort="-created_at",
        tie_breaker_keys=("task_id",),
    ),
    "/eval/parser-runs/{task_id}/metrics": SortWhitelistSpec(
        path="/eval/parser-runs/{task_id}/metrics",
        allowed_fields=("created_at", "parser_version", "duration_ms"),
        default_sort="-created_at",
        tie_breaker_keys=("id",),
    ),
    "/eval/parser-runs/{task_id}/report": SortWhitelistSpec(
        path="/eval/parser-runs/{task_id}/report",
        allowed_fields=("parser_version", "field_f1", "fill_accuracy"),
        default_sort="parser_version",
        tie_breaker_keys=("parser_version",),
    ),
    "/eval/llm-runs": SortWhitelistSpec(
        path="/eval/llm-runs",
        allowed_fields=("created_at", "gate_status", "total_score"),
        default_sort="-created_at",
        tie_breaker_keys=("task_id",),
    ),
    "/eval/llm-runs/{task_id}/scores": SortWhitelistSpec(
        path="/eval/llm-runs/{task_id}/scores",
        allowed_fields=("created_at", "combination_key", "total_score"),
        default_sort="-created_at",
        tie_breaker_keys=("id",),
    ),
    "/eval/llm-runs/{task_id}/report": SortWhitelistSpec(
        path="/eval/llm-runs/{task_id}/report",
        allowed_fields=("combination_key", "total_score"),
        default_sort="combination_key",
        tie_breaker_keys=("combination_key",),
    ),
    "/eval/llm-dashboard": SortWhitelistSpec(
        path="/eval/llm-dashboard",
        allowed_fields=("created_at", "combination_key", "total_score"),
        default_sort="-created_at",
        tie_breaker_keys=("task_id", "combination_key"),
        wave=3,
    ),
    "/tasks": SortWhitelistSpec(
        path="/tasks",
        allowed_fields=("created_at", "kind", "status"),
        default_sort="-created_at",
        tie_breaker_keys=("id",),
    ),
    "/users": SortWhitelistSpec(
        path="/users",
        allowed_fields=("created_at", "subject", "display_name"),
        default_sort="-created_at",
        tie_breaker_keys=("id",),
        wave=3,
    ),
    "/role-grants": SortWhitelistSpec(
        path="/role-grants",
        allowed_fields=("created_at", "expires_at"),
        default_sort="-created_at",
        tie_breaker_keys=("id",),
        wave=3,
    ),
    "/batches": SortWhitelistSpec(
        path="/batches",
        allowed_fields=("created_at", "status"),
        default_sort="-created_at",
        tie_breaker_keys=("id",),
        wave=3,
    ),
    "/eval/release-queue": SortWhitelistSpec(
        path="/eval/release-queue",
        allowed_fields=("created_at", "sample_ref"),
        default_sort="-created_at",
        tie_breaker_keys=("id",),
        wave=3,
    ),
}

WAVE2_SORT_WHITELISTS: dict[str, SortWhitelistSpec] = {
    path: spec for path, spec in SORT_WHITELISTS.items() if spec.wave == 2
}


def resolve_sort_spec(path: str, sort_param: str | None) -> tuple[str, bool]:
    """Validate a single sort key against SORT_WHITELISTS; return (field, descending)."""
    spec = SORT_WHITELISTS.get(path)
    if spec is None:
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            f"Unknown sortable path: {path}",
            errors=[
                ErrorItem(
                    scope=ErrorScope.REQUEST,
                    ref_id=path,
                    code=ErrorCode.REQ_INVALID,
                    retryable=False,
                )
            ],
        )
    effective = spec.default_sort if sort_param is None else sort_param.strip()
    if not effective or "," in effective:
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            "Sort parameter must be a single whitelisted field name",
            errors=[
                ErrorItem(
                    scope=ErrorScope.REQUEST,
                    ref_id=path,
                    code=ErrorCode.REQ_INVALID,
                    retryable=False,
                )
            ],
        )
    descending = effective.startswith("-")
    field_name = effective[1:] if descending else effective
    if field_name not in spec.allowed_fields:
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            f"Sort field {field_name!r} is not allowed for {path}",
            errors=[
                ErrorItem(
                    scope=ErrorScope.REQUEST,
                    ref_id=path,
                    code=ErrorCode.REQ_INVALID,
                    retryable=False,
                )
            ],
        )
    return field_name, descending


API_V1_ROUTES: tuple[ApiRouteSpec, ...] = (
    # §2.1 Session (4 Wave 2 + 1 Stage 1 alias)
    ApiRouteSpec(method="POST", path="/auth/login"),
    ApiRouteSpec(method="POST", path="/auth/refresh"),
    ApiRouteSpec(method="POST", path="/auth/logout"),
    ApiRouteSpec(method="GET", path="/me"),
    ApiRouteSpec(method="GET", path="/auth/me", wave=3),
    # §2.2 RBAC & Audit (3 Wave 2 + 3 Stage 1)
    ApiRouteSpec(method="GET", path="/audit-logs"),
    ApiRouteSpec(method="GET", path="/users", wave=3),
    ApiRouteSpec(method="GET", path="/role-grants", wave=3),
    ApiRouteSpec(method="POST", path="/users/{user_id}/roles", requires_idempotency_key=True),
    ApiRouteSpec(
        method="PATCH",
        path="/users/{user_id}/roles/{grant_id}",
        wave=3,
        requires_idempotency_key=True,
    ),
    ApiRouteSpec(
        method="POST",
        path="/users/{user_id}/roles/{grant_id}/revoke",
        requires_idempotency_key=True,
    ),
    # §3 Upload & Parse (11 Wave 2 + 1 Stage 1)
    ApiRouteSpec(method="POST", path="/companies", requires_idempotency_key=True),
    ApiRouteSpec(method="GET", path="/companies"),
    ApiRouteSpec(method="POST", path="/batches", requires_idempotency_key=True),
    ApiRouteSpec(method="GET", path="/batches", wave=3),
    ApiRouteSpec(
        method="POST",
        path="/companies/{company_id}/batches",
        requires_idempotency_key=True,
    ),
    ApiRouteSpec(method="GET", path="/batches/{batch_id}"),
    ApiRouteSpec(
        method="POST",
        path="/batches/{batch_id}/resolve-company",
        requires_idempotency_key=True,
    ),
    ApiRouteSpec(method="PUT", path="/batches/{batch_id}/documents/{doc_id}/parts/{part_no}"),
    ApiRouteSpec(
        method="POST",
        path="/batches/{batch_id}/documents/{doc_id}/complete",
        requires_idempotency_key=True,
    ),
    ApiRouteSpec(method="POST", path="/batches/{batch_id}/seal", requires_idempotency_key=True),
    ApiRouteSpec(method="GET", path="/documents/{doc_id}/parse"),
    ApiRouteSpec(
        method="POST",
        path="/documents/{doc_id}/parse-jobs",
        requires_idempotency_key=True,
    ),
    # §4.1 Templates (7)
    ApiRouteSpec(method="POST", path="/templates", requires_idempotency_key=True),
    ApiRouteSpec(method="GET", path="/templates"),
    ApiRouteSpec(method="GET", path="/templates/{template_id}"),
    ApiRouteSpec(method="GET", path="/templates/{template_id}/fields"),
    ApiRouteSpec(
        method="PATCH",
        path="/templates/{template_id}/fields/{template_field_id}",
        requires_if_match=True,
        requires_idempotency_key=True,
    ),
    ApiRouteSpec(
        method="POST",
        path="/templates/{template_id}/corrections",
        requires_if_match=True,
        requires_idempotency_key=True,
    ),
    ApiRouteSpec(
        method="POST",
        path="/templates/{template_id}/publish",
        requires_if_match=True,
        requires_idempotency_key=True,
    ),
    # §4.2 Fill & Download (7 Wave 2 + 2 preview + 1 Stage 1)
    ApiRouteSpec(method="POST", path="/fill-tasks", requires_idempotency_key=True),
    ApiRouteSpec(
        method="PATCH",
        path="/fill-tasks/{task_id}/application",
        wave=3,
        requires_idempotency_key=True,
    ),
    ApiRouteSpec(
        method="POST",
        path="/fill-tasks/{task_id}/apply-defaults",
        requires_idempotency_key=True,
    ),
    ApiRouteSpec(method="GET", path="/fill-tasks/{task_id}"),
    ApiRouteSpec(method="GET", path="/fill-tasks/{task_id}/fields"),
    ApiRouteSpec(method="GET", path="/fill-tasks/{task_id}/report"),
    ApiRouteSpec(
        method="POST",
        path="/fill-tasks/{task_id}/download",
        requires_idempotency_key=True,
    ),
    ApiRouteSpec(method="GET", path="/downloads/{ticket_id}"),
    ApiRouteSpec(method="GET", path="/fill-tasks/{task_id}/preview", wave=3),
    ApiRouteSpec(method="GET", path="/fill-tasks/{task_id}/preview/pages/{page}", wave=3),
    # §4.3 Profile & Corrections (5)
    ApiRouteSpec(method="GET", path="/companies/{company_id}/profile"),
    ApiRouteSpec(method="GET", path="/companies/{company_id}/profile-versions"),
    ApiRouteSpec(
        method="GET",
        path="/companies/{company_id}/profile-versions/{profile_version_id}/fields",
    ),
    ApiRouteSpec(method="GET", path="/documents/{doc_id}/pages/{page}"),
    ApiRouteSpec(method="GET", path="/documents/{doc_id}/preview", wave=3),
    ApiRouteSpec(method="GET", path="/documents/{doc_id}/preview/pages/{page}", wave=3),
    ApiRouteSpec(
        method="POST",
        path="/companies/{company_id}/corrections",
        requires_if_match=True,
        requires_idempotency_key=True,
    ),
    # §5.1 Eval Datasets (6 Wave 2 + 4 Stage 1)
    ApiRouteSpec(method="POST", path="/eval/datasets", requires_idempotency_key=True),
    ApiRouteSpec(method="GET", path="/eval/datasets"),
    ApiRouteSpec(method="GET", path="/eval/release-queue", wave=3),
    ApiRouteSpec(
        method="POST",
        path="/eval/datasets/{dataset_id}/samples",
        requires_idempotency_key=True,
    ),
    ApiRouteSpec(method="GET", path="/eval/datasets/{dataset_id}/samples"),
    ApiRouteSpec(
        method="PATCH",
        path="/eval/datasets/{dataset_id}/samples/{sample_id}",
        wave=3,
        requires_idempotency_key=True,
    ),
    ApiRouteSpec(
        method="PUT",
        path="/eval/datasets/{dataset_id}/samples/{sample_id}",
        wave=3,
        requires_idempotency_key=True,
    ),
    ApiRouteSpec(
        method="DELETE",
        path="/eval/datasets/{dataset_id}/samples/{sample_id}",
        wave=3,
        requires_idempotency_key=True,
    ),
    ApiRouteSpec(
        method="POST",
        path="/eval/datasets/{dataset_id}/samples/{sample_id}/release",
        requires_idempotency_key=True,
    ),
    ApiRouteSpec(
        method="POST",
        path="/eval/datasets/{dataset_id}/freeze",
        requires_idempotency_key=True,
    ),
    # §5.2 Parser Eval (5)
    ApiRouteSpec(method="POST", path="/eval/parser-runs", requires_idempotency_key=True),
    ApiRouteSpec(method="GET", path="/eval/parser-runs"),
    ApiRouteSpec(method="GET", path="/eval/parser-runs/{task_id}"),
    ApiRouteSpec(method="GET", path="/eval/parser-runs/{task_id}/report"),
    ApiRouteSpec(method="GET", path="/eval/parser-runs/{task_id}/metrics"),
    # §5.3 LLM Eval (5 Wave 2 + 1 Wave 3)
    ApiRouteSpec(method="POST", path="/eval/llm-runs", requires_idempotency_key=True),
    ApiRouteSpec(method="GET", path="/eval/llm-runs"),
    ApiRouteSpec(method="GET", path="/eval/llm-runs/{task_id}"),
    ApiRouteSpec(method="GET", path="/eval/llm-runs/{task_id}/report"),
    ApiRouteSpec(method="GET", path="/eval/llm-runs/{task_id}/scores"),
    ApiRouteSpec(method="GET", path="/eval/llm-dashboard", wave=3),
    ApiRouteSpec(method="GET", path="/eval/cutovers", wave=3),
    ApiRouteSpec(
        method="POST",
        path="/eval/cutovers/approve",
        wave=3,
        requires_idempotency_key=True,
    ),
    ApiRouteSpec(
        method="POST",
        path="/eval/cutovers/rollback",
        wave=3,
        requires_idempotency_key=True,
    ),
    # §6 Async Tasks (4)
    ApiRouteSpec(method="GET", path="/tasks"),
    ApiRouteSpec(method="GET", path="/tasks/{task_id}"),
    ApiRouteSpec(
        method="POST",
        path="/tasks/{task_id}/cancel",
        requires_idempotency_key=True,
    ),
    ApiRouteSpec(method="GET", path="/tasks/{task_id}/events"),
)

WAVE2_API_ROUTES: tuple[ApiRouteSpec, ...] = tuple(
    route for route in API_V1_ROUTES if route.wave == 2
)
IF_MATCH_ROUTES: frozenset[tuple[str, str]] = frozenset(
    (route.method, route.path) for route in API_V1_ROUTES if route.requires_if_match
)
