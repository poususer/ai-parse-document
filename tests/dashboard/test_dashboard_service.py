"""Unit tests for Wave 3 W33 LocalLlmDashboardService (grouping, #18 sort, pagination, RBAC)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from apd.contracts import (
    ApdContractError,
    CoverageStrategy,
    ErrorCode,
    GateMode,
    GateStatus,
    LlmDashboardPoint,
    LlmDashboardQuery,
    LlmDashboardService,
    LlmEvalMode,
    ModelPurpose,
    RoleCode,
    UserPrincipal,
)
from apd.dashboard import (
    LocalLlmDashboardService,
    infer_coverage_strategy,
)

_TEST_HMAC_KEY = "-".join(("w33", "dashboard", "unit", "test", "cursor", "hmac", "key"))


def _principal(
    user_id: str = "user-admin-1",
    *,
    roles: list[RoleCode] | None = None,
    permissions: list[str] | None = None,
    auth_version: int = 1,
) -> UserPrincipal:
    return UserPrincipal(
        user_id=user_id,
        subject=f"{user_id}@local.dev",
        sid=f"sid-{user_id}",
        auth_version=auth_version,
        roles=roles if roles is not None else [RoleCode.ADMIN],
        company_ids=[],
        permissions=permissions or [],
        is_service_account=False,
    )


def _point(
    *,
    task_id: str,
    created_at: datetime,
    purpose: ModelPurpose = ModelPurpose.EXTRACT,
    eval_mode: LlmEvalMode = LlmEvalMode.REGRESSION,
    parser_version: str = "local-cpu@1",
    prompt_version: str = "extract@1",
    model_name: str = "model-a",
    model_revision: str = "rev-1",
    coverage_strategy: CoverageStrategy = CoverageStrategy.FULL_THREE_LAYER,
    gate_mode: GateMode = GateMode.ENFORCE,
    gate_status: GateStatus = GateStatus.PASS,
    dataset_id: str | None = "ds-1",
    rule_score: float | None = 0.95,
    golden_score: float | None = 0.94,
    judge_score: float | None = 0.90,
    total_score: float | None = 94.25,
    combination_key: str | None = None,
) -> LlmDashboardPoint:
    combo = combination_key or f"{parser_version}|{prompt_version}|{model_name}|{purpose.value}"
    return LlmDashboardPoint(
        task_id=task_id,
        combination_key=combo,
        created_at=created_at,
        dataset_id=dataset_id,
        eval_mode=eval_mode,
        purpose=purpose,
        parser_version=parser_version,
        prompt_version=prompt_version,
        model_name=model_name,
        model_revision=model_revision,
        coverage_strategy=coverage_strategy,
        gate_mode=gate_mode,
        gate_status=gate_status,
        rule_score=rule_score,
        golden_score=golden_score,
        judge_score=judge_score,
        total_score=total_score,
        input_tokens=100,
        output_tokens=20,
        p95_ms=250.0,
        cost=Decimal("0.012000"),
        currency="USD",
    )


def test_protocol_conformance_and_empty_dataset() -> None:
    svc = LocalLlmDashboardService(hmac_key=_TEST_HMAC_KEY)
    assert isinstance(svc, LlmDashboardService)

    admin = _principal()
    resp, meta = svc.query_dashboard_page(admin, LlmDashboardQuery())
    assert resp.items == []
    assert resp.groups == []
    assert resp.comparable_only is True
    assert meta.next_cursor is None
    assert meta.has_more is False
    assert meta.limit == 20

    direct = svc.query_dashboard(admin, LlmDashboardQuery())
    assert direct == resp


def test_rbac_three_roles_enforcement() -> None:
    t0 = datetime(2026, 12, 13, 10, 0, tzinfo=UTC)
    svc = LocalLlmDashboardService(
        [_point(task_id="run-1", created_at=t0)],
        hmac_key=_TEST_HMAC_KEY,
    )

    # OPERATOR and REVIEWER are forbidden from dual-eval dashboard
    for denied_roles in ([RoleCode.OPERATOR], [RoleCode.REVIEWER], []):
        principal = _principal("denied-u", roles=denied_roles)
        with pytest.raises(ApdContractError) as exc_info:
            svc.query_dashboard(principal, LlmDashboardQuery())
        assert exc_info.value.code == ErrorCode.AUTH_FORBIDDEN

    # ADMIN and stacked OPERATOR+ADMIN are allowed
    for allowed_roles in ([RoleCode.ADMIN], [RoleCode.OPERATOR, RoleCode.ADMIN]):
        principal = _principal("allowed-u", roles=allowed_roles)
        resp = svc.query_dashboard(principal, LlmDashboardQuery())
        assert len(resp.items) == 1


def test_four_dimension_grouping_and_filtering() -> None:
    base = datetime(2026, 12, 13, 8, 0, tzinfo=UTC)
    pts = [
        # Group 1: EXTRACT | REGRESSION | FULL_THREE_LAYER (2 runs)
        _point(
            task_id="run-g1-1",
            created_at=base,
            total_score=90.0,
            gate_mode=GateMode.REPORT_ONLY,
        ),
        _point(
            task_id="run-g1-2",
            created_at=base + timedelta(hours=1),
            total_score=96.0,
            gate_mode=GateMode.ENFORCE,
        ),
        # Group 2: EXTRACT | REGRESSION | RULE_AND_GOLDEN (different coverage)
        _point(
            task_id="run-g2-1",
            created_at=base + timedelta(hours=2),
            coverage_strategy=CoverageStrategy.RULE_AND_GOLDEN,
            judge_score=None,
            total_score=92.0,
            gate_mode=GateMode.ENFORCE,
        ),
        # Group 3: EXTRACT | ONLINE | RULE_ONLY (different mode + coverage)
        _point(
            task_id="run-g3-1",
            created_at=base + timedelta(hours=3),
            eval_mode=LlmEvalMode.ONLINE,
            dataset_id=None,
            coverage_strategy=CoverageStrategy.RULE_ONLY,
            golden_score=None,
            judge_score=None,
            total_score=88.0,
            gate_mode=GateMode.REPORT_ONLY,
            gate_status=GateStatus.NOT_APPLICABLE,
        ),
        # Group 4: MAP | REGRESSION | FULL_THREE_LAYER (different purpose/prompt/model)
        _point(
            task_id="run-g4-1",
            created_at=base + timedelta(hours=4),
            purpose=ModelPurpose.MAP,
            prompt_version="map@2",
            model_name="model-b",
            total_score=None,
            gate_mode=GateMode.ENFORCE,
            gate_status=GateStatus.PENDING,
        ),
    ]
    svc = LocalLlmDashboardService(pts, hmac_key=_TEST_HMAC_KEY)
    admin = _principal()

    # Unfiltered with limit=2: items is paginated, while groups aggregates all 5 points!
    resp, meta = svc.query_dashboard_page(admin, LlmDashboardQuery(limit=2))
    assert resp.comparable_only is True
    assert len(resp.items) == 2
    assert meta.has_more is True
    assert len(resp.groups) == 4

    by_key = {g.group_key: g for g in resp.groups}
    g1_key = "EXTRACT|REGRESSION|FULL_THREE_LAYER|local-cpu@1|extract@1|model-a"
    g2_key = "EXTRACT|REGRESSION|RULE_AND_GOLDEN|local-cpu@1|extract@1|model-a"
    g3_key = "EXTRACT|ONLINE|RULE_ONLY|local-cpu@1|extract@1|model-a"
    g4_key = "MAP|REGRESSION|FULL_THREE_LAYER|local-cpu@1|map@2|model-b"
    assert set(by_key.keys()) == {g1_key, g2_key, g3_key, g4_key}

    g1 = by_key[g1_key]
    assert g1.run_count == 2
    assert g1.latest_total_score == 96.0
    assert g1.min_total_score == 90.0
    assert g1.avg_total_score == 93.0

    g4 = by_key[g4_key]
    assert g4.run_count == 1
    assert g4.latest_total_score is None
    assert g4.min_total_score is None
    assert g4.avg_total_score is None

    # Filter by gate_mode=ENFORCE
    enforce_resp = svc.query_dashboard(admin, LlmDashboardQuery(gate_mode=GateMode.ENFORCE))
    assert {p.task_id for p in enforce_resp.items} == {"run-g1-2", "run-g2-1", "run-g4-1"}

    # Filter by coverage_strategy=RULE_AND_GOLDEN
    rg_resp = svc.query_dashboard(
        admin, LlmDashboardQuery(coverage_strategy=CoverageStrategy.RULE_AND_GOLDEN)
    )
    assert [p.task_id for p in rg_resp.items] == ["run-g2-1"]

    # Filter by eval_mode=ONLINE
    online_resp = svc.query_dashboard(admin, LlmDashboardQuery(eval_mode=LlmEvalMode.ONLINE))
    assert [p.task_id for p in online_resp.items] == ["run-g3-1"]

    # Filter by [created_from, created_to) left-closed, right-open interval
    window_resp = svc.query_dashboard(
        admin,
        LlmDashboardQuery(
            created_from=base + timedelta(hours=1),
            created_to=base + timedelta(hours=3),
        ),
    )
    assert {p.task_id for p in window_resp.items} == {"run-g1-2", "run-g2-1"}


def test_sort_whitelist_18_tie_breakers_nulls_last_and_rejections() -> None:
    t0 = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    t1 = t0 + timedelta(minutes=5)
    pts = [
        _point(task_id="run-a", created_at=t0, total_score=90.0, combination_key="a"),
        _point(task_id="run-b", created_at=t0, total_score=90.0, combination_key="ab"),
        _point(task_id="run-c", created_at=t1, total_score=None, combination_key="ac"),
        _point(task_id="run-d", created_at=t1, total_score=95.0, combination_key="b"),
    ]
    svc = LocalLlmDashboardService(pts, hmac_key=_TEST_HMAC_KEY)
    admin = _principal()

    # Default sort (-created_at, tie-breaker -task_id, -combination_key)
    default_resp = svc.query_dashboard(admin, LlmDashboardQuery())
    assert [p.task_id for p in default_resp.items] == ["run-d", "run-c", "run-b", "run-a"]

    # Ascending total_score -> nulls must still sort LAST, tie-break +task_id
    asc_score = svc.query_dashboard(admin, LlmDashboardQuery(sort="total_score"))
    assert [p.task_id for p in asc_score.items] == ["run-a", "run-b", "run-d", "run-c"]

    # Descending total_score -> nulls must still sort LAST, tie-break -task_id
    desc_score = svc.query_dashboard(admin, LlmDashboardQuery(sort="-total_score"))
    assert [p.task_id for p in desc_score.items] == ["run-d", "run-b", "run-a", "run-c"]

    # Descending combination_key -> variable-length strings "b" > "ac" > "ab" > "a"
    desc_combo = svc.query_dashboard(admin, LlmDashboardQuery(sort="-combination_key"))
    assert [p.combination_key for p in desc_combo.items] == ["b", "ac", "ab", "a"]

    # Invalid sort fields / multi-sort / empty string -> REQ_INVALID
    for bad_sort in ("model_name", "purpose", "created_at,total_score", "", "--total_score"):
        with pytest.raises(ApdContractError) as exc_info:
            LlmDashboardQuery(sort=bad_sort)
        assert exc_info.value.code == ErrorCode.REQ_INVALID


def test_cursor_pagination_boundaries_and_binding_checks() -> None:
    t0 = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    pts = [
        _point(task_id=f"run-{i}", created_at=t0 + timedelta(minutes=i), total_score=80.0 + i)
        for i in range(5)
    ]
    svc = LocalLlmDashboardService(pts, hmac_key=_TEST_HMAC_KEY)
    admin = _principal("admin-1")

    # Walk all pages with limit=2
    collected: list[str] = []
    cursor: str | None = None
    for expected_has_more in (True, True, False):
        resp, meta = svc.query_dashboard_page(
            admin,
            LlmDashboardQuery(sort="total_score", limit=2, cursor=cursor),
        )
        assert meta.has_more is expected_has_more
        collected.extend(p.task_id for p in resp.items)
        cursor = meta.next_cursor
        if expected_has_more:
            assert cursor is not None
        else:
            assert cursor is None
    assert collected == ["run-0", "run-1", "run-2", "run-3", "run-4"]

    # Grab page 1 cursor to verify security/filter/sort bindings
    _, page1_meta = svc.query_dashboard_page(
        admin,
        LlmDashboardQuery(sort="total_score", limit=2),
    )
    assert page1_meta.next_cursor is not None

    # Changing sort invalidates cursor
    with pytest.raises(ApdContractError) as exc_sort:
        svc.query_dashboard_page(
            admin,
            LlmDashboardQuery(sort="-total_score", limit=2, cursor=page1_meta.next_cursor),
        )
    assert exc_sort.value.code == ErrorCode.REQ_INVALID

    # Changing filter invalidates cursor
    with pytest.raises(ApdContractError) as exc_filter:
        svc.query_dashboard_page(
            admin,
            LlmDashboardQuery(
                sort="total_score",
                model_name="model-a",
                limit=2,
                cursor=page1_meta.next_cursor,
            ),
        )
    assert exc_filter.value.code == ErrorCode.REQ_INVALID

    # Changing principal or auth_version invalidates cursor
    other_admin = _principal("admin-2")
    with pytest.raises(ApdContractError) as exc_user:
        svc.query_dashboard_page(
            other_admin,
            LlmDashboardQuery(sort="total_score", limit=2, cursor=page1_meta.next_cursor),
        )
    assert exc_user.value.code == ErrorCode.REQ_INVALID

    revoked_admin = _principal("admin-1", auth_version=2)
    with pytest.raises(ApdContractError) as exc_ver:
        svc.query_dashboard_page(
            revoked_admin,
            LlmDashboardQuery(sort="total_score", limit=2, cursor=page1_meta.next_cursor),
        )
    assert exc_ver.value.code == ErrorCode.REQ_INVALID

    # Tampered cursor rejected
    with pytest.raises(ApdContractError) as exc_tamper:
        svc.query_dashboard_page(
            admin,
            LlmDashboardQuery(sort="total_score", limit=2, cursor=page1_meta.next_cursor + "x"),
        )
    assert exc_tamper.value.code == ErrorCode.REQ_INVALID


def test_infer_coverage_strategy_consistency() -> None:
    assert (
        infer_coverage_strategy(rule_score=0.9, golden_score=None, judge_score=None)
        == CoverageStrategy.RULE_ONLY
    )
    assert (
        infer_coverage_strategy(rule_score=0.9, golden_score=0.8, judge_score=None)
        == CoverageStrategy.RULE_AND_GOLDEN
    )
    assert (
        infer_coverage_strategy(
            rule_score=0.9,
            golden_score=0.8,
            judge_score=0.7,
            explicit=CoverageStrategy.RULE_ONLY,
        )
        == CoverageStrategy.FULL_THREE_LAYER
    )
