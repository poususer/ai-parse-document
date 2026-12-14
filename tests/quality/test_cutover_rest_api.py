"""Non-Docker FastAPI TestClient tests for ENFORCE cutover approval & rollback REST API."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from apd.auth import AuthContainer, AuthSettings, IdempotencyService, get_current_subject
from apd.auth.dependencies import AuthenticatedSubject
from apd.contracts import (
    AuditAction,
    CoverageStrategy,
    CutoverApproval,
    DeploymentVersionRef,
    ErrorCode,
    EvalCoverage,
    EvalReport,
    GateMode,
    LlmEvalItem,
    LlmEvalMode,
    MetricValue,
    ModelPurpose,
    QualityGatePolicy,
    QualityGatePriorCheck,
    QualityGateVerdict,
    RoleCode,
    RollbackRecord,
    RollbackRequest,
    RollbackTrigger,
    SensitivityLevel,
    TaskKind,
    TaskStatus,
    UserPrincipal,
    UserStatus,
)
from apd.policy import ActorPrincipal, RoleGrant
from apd.quality import LocalQualityGateService, create_quality_app
from apd.quality.cutover import CutoverAndRollbackManager
from apd.storage import IdempotencyLookupResult, StorageSettings


class _DummySession:
    def commit(self) -> None:
        return None

    def rollback(self) -> None:
        return None

    def close(self) -> None:
        return None


class _MemoryAuditRepo:
    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []

    def append(self, session: Session, **kwargs: Any) -> Any:
        del session
        row_id = uuid.uuid4()
        self.entries.append({"id": row_id, **dict(kwargs)})
        return type("AuditRow", (), {"id": row_id})()


class _MemoryIdempotencyRepo:
    def __init__(self) -> None:
        self.records: dict[tuple[uuid.UUID, str, str, bytes], dict[str, Any]] = {}
        self.by_id: dict[uuid.UUID, dict[str, Any]] = {}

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
        del session, expires_at
        k = (user_id, method, route, key_digest)
        existing = self.records.get(k)
        if existing is not None:
            if existing["request_digest"] != request_digest:
                from apd.contracts import ApdContractError

                raise ApdContractError(
                    ErrorCode.REQ_IDEMPOTENCY_CONFLICT,
                    "Idempotency-Key reused with a different request payload",
                )
            if existing["response_status"] is None:
                from apd.contracts import ApdContractError

                raise ApdContractError(
                    ErrorCode.REQ_IN_PROGRESS,
                    "Request with this Idempotency-Key is currently in progress",
                )
            return IdempotencyLookupResult(
                outcome="REPLAY",
                record_id=existing["id"],
                resource_id=existing["resource_id"],
                response_status=existing["response_status"],
                response_ref=existing["response_ref"],
            )
        rec_id = uuid.uuid4()
        rec: dict[str, Any] = {
            "id": rec_id,
            "user_id": user_id,
            "method": method,
            "route": route,
            "key_digest": key_digest,
            "request_digest": request_digest,
            "resource_id": None,
            "response_status": None,
            "response_ref": None,
        }
        self.records[k] = rec
        self.by_id[rec_id] = rec
        return IdempotencyLookupResult(outcome="NEW", record_id=rec_id)

    def complete(
        self,
        session: Session,
        *,
        record_id: uuid.UUID,
        resource_id: uuid.UUID | None,
        response_status: int,
        response_ref: dict[str, Any] | None = None,
    ) -> None:
        del session
        rec = self.by_id[record_id]
        rec["resource_id"] = resource_id
        rec["response_status"] = response_status
        rec["response_ref"] = response_ref


class _RecordingQualityRepo:
    def __init__(self) -> None:
        self.verdicts: dict[str, QualityGateVerdict] = {}
        self.cutovers: dict[str, CutoverApproval] = {}
        self.active: dict[ModelPurpose, DeploymentVersionRef] = {}
        self.approved: dict[ModelPurpose, dict[str, DeploymentVersionRef]] = {}
        self.rollbacks: dict[str, tuple[RollbackRequest, RollbackRecord]] = {}
        self.persisted_audits: list[dict[str, Any]] = []
        self.fail_cutover = False
        self.fail_rollback = False

    def load_state(
        self,
    ) -> tuple[
        dict[str, QualityGateVerdict],
        dict[str, CutoverApproval],
        dict[ModelPurpose, DeploymentVersionRef],
        dict[ModelPurpose, dict[str, DeploymentVersionRef]],
        dict[str, tuple[RollbackRequest, RollbackRecord]],
    ]:
        return (
            dict(self.verdicts),
            dict(self.cutovers),
            dict(self.active),
            {p: dict(m) for p, m in self.approved.items()},
            dict(self.rollbacks),
        )

    def record_seeded_version(
        self, version: DeploymentVersionRef, *, set_active: bool = True
    ) -> None:
        self.approved.setdefault(version.purpose, {})[version.version_id] = version
        if set_active:
            self.active[version.purpose] = version

    def record_verdict(self, verdict: QualityGateVerdict) -> None:
        self.verdicts[verdict.run_id] = verdict

    def get_verdict(self, run_id: str) -> QualityGateVerdict | None:
        return self.verdicts.get(run_id)

    def record_cutover_audit(
        self,
        *,
        approval_id: str,
        actor_id: str,
        decision: str,
        reason_code: str,
        context: dict[str, Any],
        approval: CutoverApproval | None = None,
    ) -> None:
        if self.fail_cutover and decision == "ALLOW":
            raise RuntimeError("Simulated PG cutover audit failure")
        self.persisted_audits.append(
            {
                "action": AuditAction.CUTOVER_APPROVED.value,
                "approval_id": approval_id,
                "actor_id": actor_id,
                "decision": decision,
                "reason_code": reason_code,
                "context": dict(context),
            }
        )
        if decision == "ALLOW" and approval is not None:
            p = approval.candidate_version.purpose
            m = self.approved.setdefault(p, {})
            m.setdefault(approval.rollback_target.version_id, approval.rollback_target)
            m[approval.candidate_version.version_id] = approval.candidate_version
            self.active[p] = approval.candidate_version
            self.cutovers[approval.approval_id] = approval

    def record_rollback_audit(
        self,
        *,
        target_version_id: str,
        actor_id: str,
        decision: str,
        reason_code: str,
        context: dict[str, Any],
        request: RollbackRequest | None = None,
        record: RollbackRecord | None = None,
    ) -> None:
        if self.fail_rollback and decision == "ALLOW":
            raise RuntimeError("Simulated PG rollback audit failure")
        self.persisted_audits.append(
            {
                "action": AuditAction.VERSION_ROLLED_BACK.value,
                "target_version_id": target_version_id,
                "actor_id": actor_id,
                "decision": decision,
                "reason_code": reason_code,
                "context": dict(context),
            }
        )
        if decision == "ALLOW" and request is not None and record is not None:
            p = record.restored_version.purpose
            self.approved.setdefault(p, {})[record.restored_version.version_id] = (
                record.restored_version
            )
            self.active[p] = record.restored_version
            self.rollbacks[request.approval_audit_id] = (request, record)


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
        permission_fingerprint=f"fp-{role.value}",
    )


def _version_ref(
    version_id: str,
    *,
    purpose: ModelPurpose = ModelPurpose.EXTRACT,
    prompt_version: str = "extract@1",
) -> DeploymentVersionRef:
    return DeploymentVersionRef(
        version_id=version_id,
        parser_version="local-cpu@1",
        prompt_version=prompt_version,
        model_name="model-alpha",
        model_revision="rev-1",
        rule_version="rules@1",
        purpose=purpose,
        sensitivity_scope=SensitivityLevel.NON_SENSITIVE,
        rollbackable=True,
    )


def _passing_report(run_id: str) -> EvalReport:
    item = LlmEvalItem(
        combination_key="local-cpu@1|extract@2|model-alpha|EXTRACT",
        parser_version="local-cpu@1",
        prompt_version="extract@2",
        model_name="model-alpha",
        purpose=ModelPurpose.EXTRACT,
        coverage_strategy=CoverageStrategy.FULL_THREE_LAYER,
        rule_score=0.98,
        golden_score=0.97,
        judge_score=0.90,
        total_score=95.6,
        normalized_match=MetricValue(numerator=97.0, denominator=100.0, value=0.97),
        abstention_precision=MetricValue(numerator=35.0, denominator=35.0, value=1.0),
        hallucination_rate=MetricValue(numerator=0.4, denominator=100.0, value=0.004),
        grounding_accuracy=MetricValue(numerator=99.0, denominator=100.0, value=0.99),
        p95_ms=500.0,
        cost=Decimal("0.040000"),
    )
    return EvalReport(
        task_id=run_id,
        eval_kind=TaskKind.LLM_EVAL,
        status=TaskStatus.SUCCEEDED,
        coverage_strategy=CoverageStrategy.FULL_THREE_LAYER,
        total_score=95.6,
        coverage=EvalCoverage(attempted=120, paired=120, failed=0),
        llm_items=[item],
        total_cost=Decimal("0.040000"),
    )


def _build_test_harness() -> tuple[
    TestClient,
    AuthContainer,
    LocalQualityGateService,
    _RecordingQualityRepo,
    _MemoryAuditRepo,
    dict[str, AuthenticatedSubject],
]:
    storage_settings = StorageSettings(
        hmac_key="synthetic-hmac-key-for-cutover-rest-tests-32b"
    )
    auth_settings = AuthSettings(
        jwt_secret="synthetic-jwt-secret-key-for-cutover-rest-tests-32b"
    )
    audit_repo = _MemoryAuditRepo()
    idem_repo = _MemoryIdempotencyRepo()
    auth_container = AuthContainer.build(
        session_factory=cast(sessionmaker[Session], lambda: _DummySession()),
        auth_settings=auth_settings,
        storage_settings=storage_settings,
    )
    auth_container.audit_repo = cast(Any, audit_repo)
    auth_container.idempotency_service = IdempotencyService(
        hmac_key=storage_settings.hmac_key,
        repository=cast(Any, idem_repo),
    )

    quality_repo = _RecordingQualityRepo()
    v1 = _version_ref("ver-extract-1", prompt_version="extract@1")
    quality_repo.record_seeded_version(v1, set_active=True)

    quality_service = LocalQualityGateService(require_verdict_for_cutover=True)
    quality_service._cutover = CutoverAndRollbackManager(
        require_verdict_for_cutover=True,
        repository=cast(Any, quality_repo),
    )

    subjects = {
        "admin": _make_subject(RoleCode.ADMIN, "33333333-3333-3333-3333-333333333333"),
        "operator": _make_subject(RoleCode.OPERATOR, "11111111-1111-1111-1111-111111111111"),
        "reviewer": _make_subject(RoleCode.REVIEWER, "22222222-2222-2222-2222-222222222222"),
    }
    current = {"subject": subjects["admin"]}

    app = create_quality_app(
        auth_container=auth_container,
        quality_gate_service=quality_service,
    )
    app.dependency_overrides[get_current_subject] = lambda: current["subject"]
    client = TestClient(app)
    return client, auth_container, quality_service, quality_repo, audit_repo, current


def test_cutover_rest_auth_and_rbac_admin_only() -> None:
    storage_settings = StorageSettings(hmac_key="synthetic-hmac-key-for-cutover-rest-tests-32b")
    auth_settings = AuthSettings(jwt_secret="synthetic-jwt-secret-key-for-cutover-rest-tests-32b")
    auth_container = AuthContainer.build(
        session_factory=cast(sessionmaker[Session], lambda: _DummySession()),
        auth_settings=auth_settings,
        storage_settings=storage_settings,
    )
    quality_service = LocalQualityGateService()
    app = create_quality_app(
        auth_container=auth_container,
        quality_gate_service=quality_service,
    )
    unauth_client = TestClient(app)

    r_unauth = unauth_client.get("/api/v1/eval/cutovers")
    assert r_unauth.status_code == 401
    assert r_unauth.json()["code"] == ErrorCode.AUTH_REQUIRED.value

    r_qtok = unauth_client.get("/api/v1/eval/cutovers?token=forbidden-query-jwt")
    assert r_qtok.status_code == 401
    assert r_qtok.json()["code"] == ErrorCode.AUTH_REQUIRED.value

    client, _ac, _qs, _qr, audit_repo, current = _build_test_harness()
    v2 = _version_ref("ver-extract-2", prompt_version="extract@2")
    for non_admin in ("operator", "reviewer"):
        current["subject"] = _make_subject(
            RoleCode.OPERATOR if non_admin == "operator" else RoleCode.REVIEWER
        )
        r_get = client.get("/api/v1/eval/cutovers")
        assert r_get.status_code == 403
        assert r_get.json()["code"] == ErrorCode.AUTH_FORBIDDEN.value

        r_appr = client.post(
            "/api/v1/eval/cutovers/approve",
            headers={"Idempotency-Key": str(uuid.uuid4())},
            json={
                "offline_report_task_id": "run-1",
                "candidate_version": v2.model_dump(mode="json"),
                "reason": "NON_ADMIN_ATTEMPT",
            },
        )
        assert r_appr.status_code == 403
        assert r_appr.json()["code"] == ErrorCode.AUTH_FORBIDDEN.value

        r_rb = client.post(
            "/api/v1/eval/cutovers/rollback",
            headers={"Idempotency-Key": str(uuid.uuid4())},
            json={
                "purpose": "EXTRACT",
                "target_version_id": "ver-extract-1",
                "reason": "NON_ADMIN_RB",
            },
        )
        assert r_rb.status_code == 403
        assert r_rb.json()["code"] == ErrorCode.AUTH_FORBIDDEN.value

    assert any(e["decision"] == "DENY" for e in audit_repo.entries)


def test_cutover_approve_rollback_idempotency_and_persistence_order() -> None:
    client, _ac, quality_service, quality_repo, _audit_repo, _current = _build_test_harness()
    v1 = _version_ref("ver-extract-1", prompt_version="extract@1")
    v2 = _version_ref("ver-extract-2", prompt_version="extract@2")

    # Initial GET shows v1 active
    r_init = client.get("/api/v1/eval/cutovers?purpose=EXTRACT")
    assert r_init.status_code == 200
    init_data = r_init.json()["data"]
    assert init_data["active_versions"]["EXTRACT"]["version_id"] == "ver-extract-1"
    assert init_data["cutovers"] == []

    # Invalid query parameter rejected with 400 REQ_INVALID
    assert client.get("/api/v1/eval/cutovers?unknown=1").status_code == 400
    assert client.get("/api/v1/eval/cutovers?purpose=INVALID").status_code == 400

    # Missing Idempotency-Key -> 400 REQ_INVALID
    r_no_idem = client.post(
        "/api/v1/eval/cutovers/approve",
        json={
            "offline_report_task_id": "run-pass-1",
            "candidate_version": v2.model_dump(mode="json"),
            "reason": "CUTOVER_OK",
        },
    )
    assert r_no_idem.status_code == 400
    assert r_no_idem.json()["code"] == ErrorCode.REQ_INVALID.value

    # Missing/non-evaluated verdict -> 428 REQ_PRECONDITION + DENY audit persisted
    r_no_verdict = client.post(
        "/api/v1/eval/cutovers/approve",
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json={
            "offline_report_task_id": "run-missing",
            "candidate_version": v2.model_dump(mode="json"),
            "reason": "TRY_NO_VERDICT",
        },
    )
    assert r_no_verdict.status_code == 428
    assert r_no_verdict.json()["code"] == ErrorCode.REQ_PRECONDITION.value
    assert quality_repo.persisted_audits[-1]["decision"] == "DENY"
    assert quality_service.get_active_version(ModelPurpose.EXTRACT) == v1

    # Record a REPORT_ONLY verdict -> still blocked (428 REQ_PRECONDITION)
    ro_policy = QualityGatePolicy(
        policy_version="wave3-ro@1",
        mode=GateMode.REPORT_ONLY,
        coverage_strategy=CoverageStrategy.FULL_THREE_LAYER,
    )
    prior = QualityGatePriorCheck(
        regression_tasks_all_succeeded=True,
        required_layers_present=True,
        baseline_present=True,
        blind_judge_completed=True,
        min_observed_critical_field_count=120,
        observed_abstention_count=40,
    )
    quality_service.evaluate_gate(
        _passing_report("run-ro-1"),
        ro_policy,
        prior,
        baseline=_passing_report("run-base-1"),
        eval_mode=LlmEvalMode.REGRESSION,
        schema_pass_rate=1.0,
    )
    r_ro = client.post(
        "/api/v1/eval/cutovers/approve",
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json={
            "offline_report_task_id": "run-ro-1",
            "candidate_version": v2.model_dump(mode="json"),
            "reason": "TRY_REPORT_ONLY",
        },
    )
    assert r_ro.status_code == 428
    assert quality_service.get_active_version(ModelPurpose.EXTRACT) == v1

    # Record an ENFORCE + PASS verdict
    enforce_policy = QualityGatePolicy(
        policy_version="wave3-enforce@1",
        mode=GateMode.ENFORCE,
        coverage_strategy=CoverageStrategy.FULL_THREE_LAYER,
        approved_by="33333333-3333-3333-3333-333333333333",
        approved_at=datetime(2026, 12, 14, 12, 0, tzinfo=UTC),
    )
    verdict = quality_service.evaluate_gate(
        _passing_report("run-enforce-pass"),
        enforce_policy,
        prior,
        baseline=_passing_report("run-base-1"),
        eval_mode=LlmEvalMode.REGRESSION,
        schema_pass_rate=1.0,
    )
    assert verdict.can_cutover is True

    # Persistence failure during cutover audit -> raises & memory MUST stay v1!
    quality_repo.fail_cutover = True
    try:
        client.post(
            "/api/v1/eval/cutovers/approve",
            headers={"Idempotency-Key": str(uuid.uuid4())},
            json={
                "offline_report_task_id": "run-enforce-pass",
                "candidate_version": v2.model_dump(mode="json"),
                "reason": "DB_DOWN_FIRST",
            },
        )
        raise AssertionError("Expected RuntimeError from failing repo")
    except RuntimeError:
        pass
    assert quality_service.get_active_version(ModelPurpose.EXTRACT) == v1

    # Recover DB -> ENFORCE approval succeeds, persists audit, promotes v2
    quality_repo.fail_cutover = False
    idem_approve = str(uuid.uuid4())
    approve_body = {
        "offline_report_task_id": "run-enforce-pass",
        "candidate_version": v2.model_dump(mode="json"),
        "reason": "ENFORCE_GATE_ALL_GREEN",
    }
    r_ok = client.post(
        "/api/v1/eval/cutovers/approve",
        headers={"Idempotency-Key": idem_approve},
        json=approve_body,
    )
    assert r_ok.status_code == 200
    appr_data = r_ok.json()["data"]
    assert appr_data["candidate_version"]["version_id"] == "ver-extract-2"
    assert appr_data["rollback_target"]["version_id"] == "ver-extract-1"
    assert appr_data["reason"] == "ENFORCE_GATE_ALL_GREEN"
    assert quality_service.get_active_version(ModelPurpose.EXTRACT) == v2
    assert quality_repo.persisted_audits[-1]["action"] == AuditAction.CUTOVER_APPROVED.value
    assert quality_repo.persisted_audits[-1]["decision"] == "ALLOW"

    # Idempotency replay & conflict
    r_replay = client.post(
        "/api/v1/eval/cutovers/approve",
        headers={"Idempotency-Key": idem_approve},
        json=approve_body,
    )
    assert r_replay.status_code == 200
    assert r_replay.json()["data"] == appr_data

    r_conflict = client.post(
        "/api/v1/eval/cutovers/approve",
        headers={"Idempotency-Key": idem_approve},
        json={**approve_body, "reason": "DIFFERENT_REASON"},
    )
    assert r_conflict.status_code == 409
    assert r_conflict.json()["code"] == ErrorCode.REQ_IDEMPOTENCY_CONFLICT.value

    # Stale from_version on rollback -> 412 REQ_VERSION_CONFLICT
    r_stale = client.post(
        "/api/v1/eval/cutovers/rollback",
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json={
            "target_version": v1.model_dump(mode="json"),
            "from_version": _version_ref("ver-stale-99").model_dump(mode="json"),
            "reason": "STALE_CHECK",
            "trigger_source": RollbackTrigger.MANUAL_ADMIN.value,
        },
    )
    assert r_stale.status_code == 412
    assert r_stale.json()["code"] == ErrorCode.REQ_VERSION_CONFLICT.value

    # Persistence failure during rollback audit -> active stays v2
    quality_repo.fail_rollback = True
    try:
        client.post(
            "/api/v1/eval/cutovers/rollback",
            headers={"Idempotency-Key": str(uuid.uuid4())},
            json={
                "purpose": "EXTRACT",
                "target_version_id": "ver-extract-1",
                "reason": "DRIFT_DETECTED",
                "trigger_source": RollbackTrigger.DRIFT.value,
            },
        )
        raise AssertionError("Expected RuntimeError from failing rollback repo")
    except RuntimeError:
        pass
    assert quality_service.get_active_version(ModelPurpose.EXTRACT) == v2

    # Recover DB -> rollback succeeds, persists audit, restores v1
    quality_repo.fail_rollback = False
    idem_rb = str(uuid.uuid4())
    rb_body = {
        "purpose": "EXTRACT",
        "target_version_id": "ver-extract-1",
        "reason": "DRIFT_DETECTED",
        "trigger_source": RollbackTrigger.DRIFT.value,
    }
    r_rb = client.post(
        "/api/v1/eval/cutovers/rollback",
        headers={"Idempotency-Key": idem_rb},
        json=rb_body,
    )
    assert r_rb.status_code == 200
    rb_data = r_rb.json()["data"]
    assert rb_data["restored_version"]["version_id"] == "ver-extract-1"
    assert rb_data["previous_version"]["version_id"] == "ver-extract-2"
    assert rb_data["reason_code"] == "DRIFT_DETECTED"
    assert quality_service.get_active_version(ModelPurpose.EXTRACT) == v1

    # Rollback idempotency replay & conflict
    r_rb_replay = client.post(
        "/api/v1/eval/cutovers/rollback",
        headers={"Idempotency-Key": idem_rb},
        json=rb_body,
    )
    assert r_rb_replay.status_code == 200
    assert r_rb_replay.json()["data"] == rb_data

    r_rb_conflict = client.post(
        "/api/v1/eval/cutovers/rollback",
        headers={"Idempotency-Key": idem_rb},
        json={**rb_body, "reason": "OTHER_REASON"},
    )
    assert r_rb_conflict.status_code == 409

    # GET /eval/cutovers reflects restored state & full cutover/rollback history
    r_final = client.get("/api/v1/eval/cutovers?purpose=EXTRACT")
    assert r_final.status_code == 200
    final_data = r_final.json()["data"]
    assert final_data["active_versions"]["EXTRACT"]["version_id"] == "ver-extract-1"
    assert len(final_data["cutovers"]) == 1
    assert len(final_data["rollbacks"]) == 1
    assert final_data["rollbacks"][0]["trigger_source"] == RollbackTrigger.DRIFT.value
