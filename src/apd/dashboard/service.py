"""Wave 3 W33 LLM Evaluation Dashboard query, grouping, RBAC, and pagination service."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections import defaultdict
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any

from apd.auth.envelope import decode_signed_cursor, encode_signed_cursor
from apd.contracts import (
    ApdContractError,
    CoverageStrategy,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    LlmDashboardGroupSummary,
    LlmDashboardPoint,
    LlmDashboardQuery,
    LlmDashboardResponse,
    PaginationMeta,
    UserPrincipal,
    resolve_sort_spec,
)
from apd.policy import AccessContext, ActorPrincipal, Permission, RoleGrant, authorize

DASHBOARD_ROUTE_PATH = "/eval/llm-dashboard"
type DashboardPointSource = Sequence[LlmDashboardPoint] | Callable[
    [LlmDashboardQuery], Sequence[LlmDashboardPoint]
]


class _ReverseKey:
    """Order-reversing wrapper supporting arbitrary comparable values in sort keys."""

    __slots__ = ("value",)

    def __init__(self, value: Any) -> None:
        self.value = value

    def __lt__(self, other: _ReverseKey) -> bool:
        return bool(self.value > other.value)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _ReverseKey) and bool(self.value == other.value)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def infer_coverage_strategy(
    *,
    rule_score: float | None,
    golden_score: float | None,
    judge_score: float | None,
    explicit: CoverageStrategy | None = None,
) -> CoverageStrategy:
    """Resolve consistent CoverageStrategy without violating layer-score invariants."""
    del rule_score  # Rule layer is always permitted across all coverage strategies.
    if judge_score is not None:
        return CoverageStrategy.FULL_THREE_LAYER
    if golden_score is not None:
        if explicit == CoverageStrategy.FULL_THREE_LAYER:
            return CoverageStrategy.FULL_THREE_LAYER
        return CoverageStrategy.RULE_AND_GOLDEN
    return explicit or CoverageStrategy.RULE_ONLY


def build_principal_permission_fingerprint(principal: UserPrincipal) -> str:
    """Compute a deterministic fingerprint bound to principal roles, permissions & auth_version."""
    payload = {
        "auth_version": principal.auth_version,
        "roles": sorted(r.value for r in principal.roles),
        "permissions": sorted(set(principal.permissions)),
        "company_ids": sorted(set(principal.company_ids)),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def authorize_dashboard_principal(principal: UserPrincipal) -> None:
    """Enforce 3-role RBAC for `/api/v1/eval/llm-dashboard` (`ADMIN` / `eval.manage`)."""
    grants: list[RoleGrant] = [
        RoleGrant(
            grant_id=f"principal-role-{idx}-{role.value}",
            role=role,
        )
        for idx, role in enumerate(principal.roles)
    ]
    actor = ActorPrincipal(
        user_id=principal.user_id,
        is_service_account=principal.is_service_account,
        grants=grants,
    )
    decision = authorize(
        actor,
        AccessContext(
            permission=Permission.EVAL_MANAGE,
            resource_id="eval-llm-dashboard",
        ),
    )
    if decision.allowed:
        return

    # Support explicit `eval.manage` permission on non-role-derived test principals
    # only if the principal did not solely carry OPERATOR/REVIEWER without eval.manage.
    if Permission.EVAL_MANAGE.value in principal.permissions and not grants:
        return

    code = decision.error_code or ErrorCode.AUTH_FORBIDDEN
    raise ApdContractError(
        code,
        f"Authorization denied: {decision.reason_code}",
        errors=[
            ErrorItem(
                scope=ErrorScope.REQUEST,
                ref_id="eval-llm-dashboard",
                code=code,
                retryable=False,
            )
        ],
    )


def filter_dashboard_points(
    points: Sequence[LlmDashboardPoint],
    query: LlmDashboardQuery,
) -> list[LlmDashboardPoint]:
    """Filter dashboard points using all LlmDashboardQuery dimensions and [from, to) time bounds."""
    dt_from = _ensure_utc(query.created_from) if query.created_from is not None else None
    dt_to = _ensure_utc(query.created_to) if query.created_to is not None else None

    filtered: list[LlmDashboardPoint] = []
    for pt in points:
        if query.dataset_id is not None and pt.dataset_id != query.dataset_id:
            continue
        if query.purpose is not None and pt.purpose != query.purpose:
            continue
        if query.eval_mode is not None and pt.eval_mode != query.eval_mode:
            continue
        if query.parser_version is not None and pt.parser_version != query.parser_version:
            continue
        if query.prompt_version is not None and pt.prompt_version != query.prompt_version:
            continue
        if query.model_name is not None and pt.model_name != query.model_name:
            continue
        if query.gate_mode is not None and pt.gate_mode != query.gate_mode:
            continue
        if query.coverage_strategy is not None and pt.coverage_strategy != query.coverage_strategy:
            continue
        pt_created = _ensure_utc(pt.created_at)
        if dt_from is not None and pt_created < dt_from:
            continue
        if dt_to is not None and pt_created >= dt_to:
            continue
        filtered.append(pt)
    return filtered


def build_dashboard_groups(
    points: Sequence[LlmDashboardPoint],
) -> list[LlmDashboardGroupSummary]:
    """Aggregate comparable groups keyed by purpose, eval_mode, coverage_strategy & versions."""
    buckets: dict[
        tuple[str, str, str, str, str, str],
        list[LlmDashboardPoint],
    ] = defaultdict(list)

    for pt in points:
        key_tuple = (
            pt.purpose.value,
            pt.eval_mode.value,
            pt.coverage_strategy.value,
            pt.parser_version,
            pt.prompt_version,
            pt.model_name,
        )
        buckets[key_tuple].append(pt)

    summaries: list[LlmDashboardGroupSummary] = []
    for key_tuple in sorted(buckets):
        group_pts = buckets[key_tuple]
        ordered = sorted(
            group_pts,
            key=lambda p: (_ensure_utc(p.created_at), p.task_id, p.combination_key),
            reverse=True,
        )
        scored_values = [p.total_score for p in ordered if p.total_score is not None]
        latest_score = round(scored_values[0], 3) if scored_values else None
        min_score = round(min(scored_values), 3) if scored_values else None
        avg_score = round(sum(scored_values) / len(scored_values), 3) if scored_values else None

        sample_pt = ordered[0]
        group_key = "|".join(key_tuple)
        summaries.append(
            LlmDashboardGroupSummary(
                group_key=group_key,
                purpose=sample_pt.purpose,
                eval_mode=sample_pt.eval_mode,
                coverage_strategy=sample_pt.coverage_strategy,
                parser_version=sample_pt.parser_version,
                prompt_version=sample_pt.prompt_version,
                model_name=sample_pt.model_name,
                run_count=len({p.task_id for p in group_pts}),
                latest_total_score=latest_score,
                min_total_score=min_score,
                avg_total_score=avg_score,
            )
        )
    return summaries


def _extract_primary_value(pt: LlmDashboardPoint, sort_field: str) -> Any:
    if sort_field == "created_at":
        return _ensure_utc(pt.created_at)
    if sort_field == "total_score":
        return pt.total_score
    return pt.combination_key


def _serialize_primary_value(value: Any, sort_field: str) -> Any:
    if value is None:
        return None
    if sort_field == "created_at" and isinstance(value, datetime):
        return value.isoformat()
    if sort_field == "total_score":
        return float(value)
    return str(value)


def _deserialize_primary_value(raw: Any, sort_field: str) -> Any:
    if raw is None:
        return None
    if sort_field == "created_at":
        try:
            return _ensure_utc(datetime.fromisoformat(str(raw)))
        except ValueError as exc:
            raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid pagination cursor") from exc
    if sort_field == "total_score":
        try:
            return float(raw)
        except (TypeError, ValueError) as exc:
            raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid pagination cursor") from exc
    return str(raw)


def _build_sort_key(
    primary: Any,
    task_id: str,
    combination_key: str,
    *,
    descending: bool,
) -> tuple[bool, Any, Any, Any]:
    is_null = primary is None
    if is_null:
        ordered_primary: Any = None
    elif descending:
        ordered_primary = _ReverseKey(primary)
    else:
        ordered_primary = primary

    ordered_task = _ReverseKey(task_id) if descending else task_id
    ordered_combo = _ReverseKey(combination_key) if descending else combination_key
    return (is_null, ordered_primary, ordered_task, ordered_combo)


def _query_filter_digest_map(query: LlmDashboardQuery) -> dict[str, Any]:
    return {
        "dataset_id": query.dataset_id,
        "purpose": query.purpose.value if query.purpose else None,
        "eval_mode": query.eval_mode.value if query.eval_mode else None,
        "parser_version": query.parser_version,
        "prompt_version": query.prompt_version,
        "model_name": query.model_name,
        "gate_mode": query.gate_mode.value if query.gate_mode else None,
        "coverage_strategy": query.coverage_strategy.value if query.coverage_strategy else None,
        "created_from": _ensure_utc(query.created_from).isoformat() if query.created_from else None,
        "created_to": _ensure_utc(query.created_to).isoformat() if query.created_to else None,
    }


def paginate_dashboard_points(
    *,
    points: Sequence[LlmDashboardPoint],
    query: LlmDashboardQuery,
    user_id: str,
    permission_fingerprint: str,
    hmac_key: str,
) -> tuple[list[LlmDashboardPoint], PaginationMeta]:
    """Sort by whitelist #18 (`task_id, combination_key` tie-breakers) and apply signed cursor."""
    sort_field, descending = resolve_sort_spec(DASHBOARD_ROUTE_PATH, query.sort)
    filters = _query_filter_digest_map(query)

    cursor_key: tuple[bool, Any, Any, Any] | None = None
    if query.cursor is not None:
        raw_values = decode_signed_cursor(
            query.cursor,
            secret=hmac_key,
            user_id=user_id,
            permission_fingerprint=permission_fingerprint,
            filters=filters,
            sort_field=sort_field,
            descending=descending,
        )
        if len(raw_values) != 3:
            raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid pagination cursor tuple")
        last_primary = _deserialize_primary_value(raw_values[0], sort_field)
        last_task_id = str(raw_values[1])
        last_combo = str(raw_values[2])
        cursor_key = _build_sort_key(
            last_primary,
            last_task_id,
            last_combo,
            descending=descending,
        )

    ordered = sorted(
        points,
        key=lambda pt: _build_sort_key(
            _extract_primary_value(pt, sort_field),
            pt.task_id,
            pt.combination_key,
            descending=descending,
        ),
    )

    if cursor_key is not None:
        ordered = [
            pt
            for pt in ordered
            if _build_sort_key(
                _extract_primary_value(pt, sort_field),
                pt.task_id,
                pt.combination_key,
                descending=descending,
            )
            > cursor_key
        ]

    page_items = ordered[: query.limit]
    has_more = len(ordered) > query.limit
    next_cursor: str | None = None
    if has_more and page_items:
        last_pt = page_items[-1]
        last_primary_val = _serialize_primary_value(
            _extract_primary_value(last_pt, sort_field),
            sort_field,
        )
        next_cursor = encode_signed_cursor(
            secret=hmac_key,
            user_id=user_id,
            permission_fingerprint=permission_fingerprint,
            filters=filters,
            sort_field=sort_field,
            descending=descending,
            last_values=[last_primary_val, last_pt.task_id, last_pt.combination_key],
        )

    meta = PaginationMeta(
        next_cursor=next_cursor,
        has_more=has_more,
        limit=query.limit,
    )
    return page_items, meta


class LocalLlmDashboardService:
    """Implements Wave 3 `LlmDashboardService` with RBAC, 4D grouping, and #18 pagination."""

    def __init__(
        self,
        point_source: DashboardPointSource | None = None,
        *,
        hmac_key: str | None = None,
    ) -> None:
        if callable(point_source):
            self._static_points: list[LlmDashboardPoint] | None = None
            self._loader: Callable[[LlmDashboardQuery], Sequence[LlmDashboardPoint]] | None = (
                point_source
            )
        else:
            self._static_points = list(point_source) if point_source is not None else []
            self._loader = None
        self._hmac_key = hmac_key or uuid.uuid4().hex

    def add_point(self, point: LlmDashboardPoint) -> None:
        """Append a dashboard point to an in-memory dashboard service instance."""
        if self._static_points is None:
            raise RuntimeError("Cannot add_point when backed by a dynamic point loader")
        self._static_points.append(point)

    def add_points(self, points: Sequence[LlmDashboardPoint]) -> None:
        """Append multiple dashboard points to an in-memory dashboard service instance."""
        for pt in points:
            self.add_point(pt)

    def _load_points(self, query: LlmDashboardQuery) -> Sequence[LlmDashboardPoint]:
        if self._loader is not None:
            return self._loader(query)
        return self._static_points or []

    def query_dashboard_page(
        self,
        principal: UserPrincipal,
        query: LlmDashboardQuery,
        *,
        permission_fingerprint: str | None = None,
        skip_principal_rbac: bool = False,
    ) -> tuple[LlmDashboardResponse, PaginationMeta]:
        """Authorize caller, filter/group points, paginate via #18 whitelist, and return meta."""
        if not skip_principal_rbac:
            authorize_dashboard_principal(principal)

        fp = permission_fingerprint or build_principal_permission_fingerprint(principal)
        raw_points = self._load_points(query)
        filtered_points = filter_dashboard_points(raw_points, query)
        groups = build_dashboard_groups(filtered_points)
        page_items, meta = paginate_dashboard_points(
            points=filtered_points,
            query=query,
            user_id=principal.user_id,
            permission_fingerprint=fp,
            hmac_key=self._hmac_key,
        )
        try:
            response = LlmDashboardResponse(
                items=page_items,
                groups=groups,
                comparable_only=True,
            )
        except ValueError as exc:
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                f"Invalid dashboard point data: {exc}",
            ) from exc
        return response, meta

    def query_dashboard(
        self,
        principal: UserPrincipal,
        query: LlmDashboardQuery,
    ) -> LlmDashboardResponse:
        """Return trend points & comparable strategy groups for authorized callers."""
        response, _ = self.query_dashboard_page(principal, query)
        return response


__all__ = [
    "DASHBOARD_ROUTE_PATH",
    "DashboardPointSource",
    "LocalLlmDashboardService",
    "authorize_dashboard_principal",
    "build_dashboard_groups",
    "build_principal_permission_fingerprint",
    "filter_dashboard_points",
    "infer_coverage_strategy",
    "paginate_dashboard_points",
]
