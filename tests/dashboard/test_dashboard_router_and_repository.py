"""Unit tests for Route #58 FastAPI router (`GET /api/v1/eval/llm-dashboard`) & PG reader."""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from apd.auth import AuthContainer, AuthenticatedSubject, AuthSettings, get_current_subject
from apd.contracts import (
    CoverageStrategy,
    ErrorCode,
    EvalCoverage,
    GateMode,
    GateStatus,
    LlmDashboardPoint,
    LlmDashboardQuery,
    LlmEvalMode,
    ModelPurpose,
    ObjectStore,
    RoleCode,
    SensitivityLevel,
    SourceRef,
    TaskStatus,
    UserPrincipal,
    UserStatus,
)
from apd.dashboard import (
    DashboardContainer,
    PostgresDashboardReader,
    create_dashboard_app,
    dashboard_router,
)
from apd.evaluation.schemas import LlmEvalReportData, LlmReportItemView
from apd.policy import ActorPrincipal, RoleGrant
from apd.storage import StorageSettings
from apd.storage.models import (
    LlmEvalRunModel,
    LlmEvalScoreModel,
    ModelCallModel,
    ObjectModel,
)


class _DummySession:
    """Minimal Session stand-in supporting session_scope() commit/rollback/close."""

    def commit(self) -> None:
        return None

    def rollback(self) -> None:
        return None

    def close(self) -> None:
        return None


class _RecordingAuditRepo:
    """In-memory audit log recorder matching AuditLogRepository.append()."""

    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []

    def append(self, session: Session, **kwargs: Any) -> None:
        del session
        self.entries.append(dict(kwargs))


class _FakeExecuteResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _FakeExecuteResult:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)


class _FakeReaderSession(_DummySession):
    """Session double dispatching SQLAlchemy select statements for PostgresDashboardReader."""

    def __init__(
        self,
        *,
        runs: list[LlmEvalRunModel],
        score_rows: list[tuple[LlmEvalScoreModel, ModelCallModel, str | None]],
        objects: list[ObjectModel],
    ) -> None:
        self._runs = runs
        self._score_rows = score_rows
        self._objects = objects

    def execute(self, stmt: Any) -> _FakeExecuteResult:
        sql_text = str(stmt)
        if "FROM llm_eval_runs" in sql_text:
            return _FakeExecuteResult(self._runs)
        if "FROM llm_eval_scores" in sql_text:
            return _FakeExecuteResult(self._score_rows)
        if "FROM objects" in sql_text:
            return _FakeExecuteResult(self._objects)
        return _FakeExecuteResult([])


class _MemoryObjectStore:
    """Minimal ObjectStore double storing verified bytes by object_id."""

    def __init__(self) -> None:
        self._blobs: dict[str, bytes] = {}

    def put_verified(
        self,
        ref: SourceRef,
        data: bytes,
        *,
        expected_sha256: str | None = None,
    ) -> SourceRef:
        del expected_sha256
        self._blobs[ref.object_id] = data
        return ref

    def open_version(self, ref: SourceRef) -> bytes:
        return self._blobs[ref.object_id]

    def delete_unreferenced(self, candidates: list[SourceRef]) -> dict[str, Any]:
        del candidates
        return {"deleted": 0}


@dataclass
class _StubEvalContainer:
    session_factory: sessionmaker[Session]
    auth_container: AuthContainer
    object_store: ObjectStore | None = None
    calls: int = field(default=0)


def _make_auth_container() -> tuple[AuthContainer, _RecordingAuditRepo]:
    auth_settings = AuthSettings(
        jwt_secret="-".join(("w33", "test", "jwt", "secret", "key", "at", "least", "32", "bytes")),
        cookie_secure=True,
    )
    storage_settings = StorageSettings(
        hmac_key="-".join(("w33", "test", "hmac", "key", "at", "least", "32", "bytes")),
        encryption_key="-".join(("w33", "test", "enc", "key", "at", "least", "32", "bytes")),
    )
    audit_repo = _RecordingAuditRepo()
    dummy_sf = cast(sessionmaker[Session], lambda: _DummySession())
    container = AuthContainer.build(
        session_factory=dummy_sf,
        auth_settings=auth_settings,
        storage_settings=storage_settings,
    )
    container.audit_repo = cast(Any, audit_repo)
    return container, audit_repo


def _make_subject(role: RoleCode, user_id: str | None = None) -> AuthenticatedSubject:
    uid = uuid.UUID(user_id) if user_id else uuid.uuid4()
    uid_str = str(uid)
    principal = UserPrincipal(
        user_id=uid_str,
        subject=f"{role.value.lower()}@local.dev",
        sid=f"sid-{uid_str[:8]}",
        auth_version=1,
        roles=[role],
        company_ids=[],
        permissions=[],
        is_service_account=False,
    )
    actor = ActorPrincipal(
        user_id=uid_str,
        status=UserStatus.ACTIVE,
        is_service_account=False,
        grants=[RoleGrant(grant_id=f"grant-{role.value}", role=role)],
    )
    return AuthenticatedSubject(
        user_uuid=uid,
        sid=principal.sid,
        auth_version=1,
        principal=principal,
        actor=actor,
        permission_fingerprint=f"fp-{role.value}-1",
    )


def _sample_points() -> list[LlmDashboardPoint]:
    base = datetime(2026, 12, 13, 14, 0, tzinfo=UTC)
    return [
        LlmDashboardPoint(
            task_id="run-http-1",
            combination_key="local-cpu@1|extract@1|model-alpha|EXTRACT",
            created_at=base,
            dataset_id="ds-http-1",
            eval_mode=LlmEvalMode.REGRESSION,
            purpose=ModelPurpose.EXTRACT,
            parser_version="local-cpu@1",
            prompt_version="extract@1",
            model_name="model-alpha",
            model_revision="rev-1",
            coverage_strategy=CoverageStrategy.FULL_THREE_LAYER,
            gate_mode=GateMode.ENFORCE,
            gate_status=GateStatus.PASS,
            rule_score=0.96,
            golden_score=0.97,
            judge_score=0.90,
            total_score=95.65,
            input_tokens=1200,
            output_tokens=200,
            p95_ms=320.0,
            cost=Decimal("0.040000"),
        ),
        LlmDashboardPoint(
            task_id="run-http-2",
            combination_key="local-cpu@1|extract@1|model-alpha|EXTRACT",
            created_at=base + timedelta(minutes=10),
            dataset_id="ds-http-1",
            eval_mode=LlmEvalMode.REGRESSION,
            purpose=ModelPurpose.EXTRACT,
            parser_version="local-cpu@1",
            prompt_version="extract@1",
            model_name="model-alpha",
            model_revision="rev-1",
            coverage_strategy=CoverageStrategy.FULL_THREE_LAYER,
            gate_mode=GateMode.ENFORCE,
            gate_status=GateStatus.PASS,
            rule_score=0.92,
            golden_score=0.90,
            judge_score=0.80,
            total_score=90.30,
            input_tokens=1100,
            output_tokens=190,
            p95_ms=280.0,
            cost=Decimal("0.035000"),
        ),
        LlmDashboardPoint(
            task_id="run-http-3",
            combination_key="local-cpu@1|map@1|model-beta|MAP",
            created_at=base + timedelta(minutes=20),
            dataset_id=None,
            eval_mode=LlmEvalMode.ONLINE,
            purpose=ModelPurpose.MAP,
            parser_version="local-cpu@1",
            prompt_version="map@1",
            model_name="model-beta",
            model_revision="rev-2",
            coverage_strategy=CoverageStrategy.RULE_ONLY,
            gate_mode=GateMode.REPORT_ONLY,
            gate_status=GateStatus.NOT_APPLICABLE,
            rule_score=0.94,
            golden_score=None,
            judge_score=None,
            total_score=94.0,
            input_tokens=500,
            output_tokens=80,
            p95_ms=140.0,
            cost=Decimal("0.010000"),
        ),
    ]


def test_http_auth_401_missing_token_and_query_token_rejected() -> None:
    auth_container, _ = _make_auth_container()
    container = DashboardContainer.build(
        session_factory=auth_container.session_factory,
        auth_container=auth_container,
        point_source=[],
    )
    app = create_dashboard_app(container)
    client = TestClient(app)

    # OpenAPI route path check
    openapi = client.get("/openapi.json")
    assert openapi.status_code == 200
    assert "/api/v1/eval/llm-dashboard" in openapi.json()["paths"]

    # Missing Bearer header -> 401 AUTH_REQUIRED, data=null, X-Request-ID, no-store
    unauth = client.get("/api/v1/eval/llm-dashboard")
    assert unauth.status_code == 401
    assert unauth.json()["code"] == ErrorCode.AUTH_REQUIRED.value
    assert unauth.json()["data"] is None
    assert "X-Request-ID" in unauth.headers
    assert unauth.headers.get("Cache-Control") == "no-store"

    # JWT passed in query string -> 401 AUTH_REQUIRED
    query_tok = client.get("/api/v1/eval/llm-dashboard?token=synthetic-token")
    assert query_tok.status_code == 401
    assert query_tok.json()["code"] == ErrorCode.AUTH_REQUIRED.value


def test_http_rbac_audit_pagination_and_validation() -> None:
    auth_container, audit_repo = _make_auth_container()
    container = DashboardContainer.build(
        session_factory=auth_container.session_factory,
        auth_container=auth_container,
        point_source=_sample_points(),
    )
    app = create_dashboard_app(container)

    active_subject = _make_subject(RoleCode.OPERATOR, "11111111-1111-1111-1111-111111111111")
    app.dependency_overrides[get_current_subject] = lambda: active_subject
    client = TestClient(app)

    # 1. OPERATOR denied -> 403 AUTH_FORBIDDEN + audit DENY logged
    op_resp = client.get("/api/v1/eval/llm-dashboard")
    assert op_resp.status_code == 403
    assert op_resp.json()["code"] == ErrorCode.AUTH_FORBIDDEN.value
    assert len(audit_repo.entries) == 1
    assert audit_repo.entries[0]["decision"] == "DENY"
    assert audit_repo.entries[0]["action"] == "LLM_EVAL_DASHBOARD"

    # 2. REVIEWER denied -> 403 AUTH_FORBIDDEN
    active_subject = _make_subject(RoleCode.REVIEWER, "22222222-2222-2222-2222-222222222222")
    rev_resp = client.get("/api/v1/eval/llm-dashboard")
    assert rev_resp.status_code == 403
    assert rev_resp.json()["code"] == ErrorCode.AUTH_FORBIDDEN.value

    # 3. ADMIN allowed -> 200 OK with items, groups, comparable_only, meta
    active_subject = _make_subject(RoleCode.ADMIN, "33333333-3333-3333-3333-333333333333")
    page1 = client.get("/api/v1/eval/llm-dashboard?sort=-total_score&limit=2")
    assert page1.status_code == 200
    body1 = page1.json()
    assert body1["code"] == "OK"
    assert body1["data"]["comparable_only"] is True
    assert [it["task_id"] for it in body1["data"]["items"]] == ["run-http-1", "run-http-3"]
    assert len(body1["data"]["groups"]) == 2
    assert body1["meta"]["has_more"] is True
    assert body1["meta"]["limit"] == 2
    cursor = body1["meta"]["next_cursor"]
    assert cursor

    page2 = client.get(f"/api/v1/eval/llm-dashboard?sort=-total_score&limit=2&cursor={cursor}")
    assert page2.status_code == 200
    body2 = page2.json()
    assert [it["task_id"] for it in body2["data"]["items"]] == ["run-http-2"]
    assert body2["meta"]["has_more"] is False
    assert body2["meta"]["next_cursor"] is None

    # 4. Invalid queries rejected with 400 REQ_INVALID
    bad_urls = [
        "/api/v1/eval/llm-dashboard?sort=unauthorized_field",
        "/api/v1/eval/llm-dashboard?sort=created_at,total_score",
        "/api/v1/eval/llm-dashboard?limit=0",
        "/api/v1/eval/llm-dashboard?limit=101",
        "/api/v1/eval/llm-dashboard?purpose=UNKNOWN",
        "/api/v1/eval/llm-dashboard?unknown_param=1",
        "/api/v1/eval/llm-dashboard?purpose=EXTRACT&purpose=MAP",
        "/api/v1/eval/llm-dashboard?created_from=2026-12-13T00:00:00",
        "/api/v1/eval/llm-dashboard?created_from=2026-12-14T00:00:00Z&created_to=2026-12-13T00:00:00Z",
        "/api/v1/eval/llm-dashboard?model_name=",
    ]
    for url in bad_urls:
        bad = client.get(url)
        assert bad.status_code == 400, f"Expected 400 for {url}, got {bad.status_code}"
        assert bad.json()["code"] == ErrorCode.REQ_INVALID.value


def test_router_fallback_to_evaluation_container_and_missing_container_503() -> None:
    auth_container, _ = _make_auth_container()
    admin_subject = _make_subject(RoleCode.ADMIN, "44444444-4444-4444-4444-444444444444")

    # Missing container -> 503 SYS_UNAVAILABLE
    from apd.auth import register_exception_handlers

    app_missing = FastAPI()
    register_exception_handlers(app_missing)
    app_missing.include_router(dashboard_router, prefix="/api/v1")
    app_missing.dependency_overrides[get_current_subject] = lambda: admin_subject
    missing_resp = TestClient(app_missing).get("/api/v1/eval/llm-dashboard")
    assert missing_resp.status_code == 503
    assert missing_resp.json()["code"] == ErrorCode.SYS_UNAVAILABLE.value

    # Fallback via app.state.evaluation_container (empty DB runs -> empty safe return)
    empty_reader_sf = cast(
        sessionmaker[Session],
        lambda: _FakeReaderSession(runs=[], score_rows=[], objects=[]),
    )
    app_fallback = FastAPI()
    register_exception_handlers(app_fallback)
    app_fallback.state.auth_container = auth_container
    app_fallback.state.evaluation_container = _StubEvalContainer(
        session_factory=empty_reader_sf,
        auth_container=auth_container,
    )
    app_fallback.include_router(dashboard_router, prefix="/api/v1")
    app_fallback.dependency_overrides[get_current_subject] = lambda: admin_subject
    ok_resp = TestClient(app_fallback).get("/api/v1/eval/llm-dashboard")
    assert ok_resp.status_code == 200
    assert ok_resp.json()["data"] == {"items": [], "groups": [], "comparable_only": True}


def test_postgres_dashboard_reader_reconstructs_regression_online_and_matrix_runs() -> None:
    now = datetime(2026, 12, 13, 15, 0, tzinfo=UTC)
    store = _MemoryObjectStore()

    ds_uuid = uuid.uuid4()
    reg_task_uuid = uuid.uuid4()
    report_obj_uuid = uuid.uuid4()
    online_task_uuid = uuid.uuid4()
    queued_task_uuid = uuid.uuid4()

    report_payload = LlmEvalReportData(
        task_id=str(reg_task_uuid),
        mode=LlmEvalMode.REGRESSION,
        status=TaskStatus.SUCCEEDED,
        gate_mode=GateMode.ENFORCE,
        gate_status=GateStatus.PASS,
        coverage=EvalCoverage(attempted=2, paired=2, failed=0),
        items=[
            LlmReportItemView(
                combination_key="local-cpu@1|extract@2|model-reg|EXTRACT",
                parser_version="local-cpu@1",
                prompt_version="extract@2",
                model_name="model-reg",
                purpose=ModelPurpose.EXTRACT,
                rule_score=0.96,
                golden_score=0.97,
                judge_score=0.80,
                total_score=94.65,
                input_tokens=4200,
                output_tokens=640,
                p95_ms=2100.0,
                cost=Decimal("0.120000"),
                currency="USD",
                gate_status=GateStatus.PASS,
            )
        ],
    )
    report_bytes = report_payload.model_dump_json().encode("utf-8")
    report_sha = hashlib.sha256(report_bytes).digest()
    store.put_verified(
        SourceRef(
            object_id=str(report_obj_uuid),
            version_id="v1",
            sha256=report_sha.hex(),
            media_type="application/json",
            sensitivity_level=SensitivityLevel.NON_SENSITIVE,
            size_bytes=len(report_bytes),
        ),
        report_bytes,
    )
    report_obj = ObjectModel(
        id=report_obj_uuid,
        bucket="eval-assets",
        object_key=f"runs/{reg_task_uuid}/llm-report",
        version_id="v1",
        sha256=report_sha,
        size_bytes=len(report_bytes),
        media_type="application/json",
        sensitivity_level=SensitivityLevel.NON_SENSITIVE.value,
        company_id=None,
        purpose="EVAL_REPORT",
    )

    reg_run = LlmEvalRunModel(
        task_id=reg_task_uuid,
        created_at=now,
        dataset_id=ds_uuid,
        mode=LlmEvalMode.REGRESSION.value,
        baseline_run_id=None,
        matrix=[
            {
                "parser_version": "local-cpu@1",
                "prompt_version": "extract@2",
                "model_name": "model-reg",
                "model_revision": "rev-reg-9",
                "purpose": ModelPurpose.EXTRACT.value,
            }
        ],
        gate_policy={"version": "wave3-enforce@1", "mode": GateMode.ENFORCE.value},
        gate_status=GateStatus.PASS.value,
        total_score=Decimal("94.650"),
        report_object_id=report_obj_uuid,
    )

    online_run = LlmEvalRunModel(
        task_id=online_task_uuid,
        created_at=now + timedelta(minutes=5),
        dataset_id=None,
        mode=LlmEvalMode.ONLINE.value,
        baseline_run_id=None,
        matrix=[
            {
                "parser_version": "local-cpu@1",
                "prompt_version": "extract@1",
                "model_name": "model-live",
                "model_revision": "rev-live-1",
                "purpose": ModelPurpose.EXTRACT.value,
            }
        ],
        gate_policy={"version": "wave2-report-only@1", "mode": GateMode.REPORT_ONLY.value},
        gate_status=GateStatus.NOT_APPLICABLE.value,
        total_score=Decimal("91.000"),
        report_object_id=None,
    )
    call_id = uuid.uuid4()
    online_call = ModelCallModel(
        id=call_id,
        task_id=online_task_uuid,
        purpose=ModelPurpose.EXTRACT.value,
        prompt_id=uuid.uuid4(),
        parser_version="local-cpu@1",
        model_name="model-live",
        model_revision="rev-live-1",
        attempt=1,
        input_object_id=uuid.uuid4(),
        output_object_id=None,
        input_hash=b"\x00" * 32,
        output_hash=None,
        masking_mode="NONE",
        input_tokens=None,
        output_tokens=None,
        duration_ms=185,
        cost=None,
        currency=None,
        error_code=None,
        parameters={},
    )
    online_score = LlmEvalScoreModel(
        id=uuid.uuid4(),
        created_at=now + timedelta(minutes=5),
        run_id=online_task_uuid,
        sample_id=None,
        call_id=call_id,
        judge_call_id=None,
        combination_key="local-cpu@1|extract@1|model-live|EXTRACT",
        rule_score=Decimal("0.91000"),
        golden_score=None,
        judge_score=None,
        total_score=Decimal("91.000"),
        details={"purpose": "EXTRACT"},
        error_code=None,
    )

    queued_run = LlmEvalRunModel(
        task_id=queued_task_uuid,
        created_at=now + timedelta(minutes=10),
        dataset_id=ds_uuid,
        mode=LlmEvalMode.REGRESSION.value,
        baseline_run_id=None,
        matrix=[
            {
                "parser_version": "local-cpu@1",
                "prompt_version": "classify@1",
                "model_name": "model-cls",
                "purpose": ModelPurpose.CLASSIFY.value,
            }
        ],
        gate_policy={"version": "wave3-enforce@1", "mode": GateMode.ENFORCE.value},
        gate_status=GateStatus.PENDING.value,
        total_score=None,
        report_object_id=None,
    )

    sf = cast(
        sessionmaker[Session],
        lambda: _FakeReaderSession(
            runs=[reg_run, online_run, queued_run],
            score_rows=[(online_score, online_call, "extract@1")],
            objects=[report_obj],
        ),
    )
    reader = PostgresDashboardReader(sf, store)
    points = reader.load_points(LlmDashboardQuery())
    assert len(points) == 3

    by_task = {pt.task_id: pt for pt in points}
    reg_pt = by_task[str(reg_task_uuid)]
    assert reg_pt.coverage_strategy == CoverageStrategy.FULL_THREE_LAYER
    assert reg_pt.gate_mode == GateMode.ENFORCE
    assert reg_pt.gate_status == GateStatus.PASS
    assert reg_pt.model_revision == "rev-reg-9"
    assert reg_pt.total_score == 94.65

    online_pt = by_task[str(online_task_uuid)]
    assert online_pt.coverage_strategy == CoverageStrategy.RULE_ONLY
    assert online_pt.eval_mode == LlmEvalMode.ONLINE
    assert online_pt.input_tokens == 0
    assert online_pt.output_tokens == 0
    assert online_pt.cost == Decimal("0.000000")
    assert online_pt.currency == "USD"
    assert online_pt.p95_ms == 185.0

    queued_pt = by_task[str(queued_task_uuid)]
    assert queued_pt.purpose == ModelPurpose.CLASSIFY
    assert queued_pt.gate_status == GateStatus.PENDING
    assert queued_pt.total_score is None

    # Non-UUID dataset_id returns [] cleanly without DB cast errors
    assert reader.load_points(LlmDashboardQuery(dataset_id="not-a-uuid")) == []
