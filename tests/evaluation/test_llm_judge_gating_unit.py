"""Zero-Docker unit regression tests for Wave 3 R2 external Judge gating & incomplete accounting."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import pytest

from apd.auth.dependencies import AuthenticatedSubject
from apd.auth.idempotency import IdempotencyLookupResult
from apd.contracts import (
    ApdContractError,
    CoverageStrategy,
    ErrorCode,
    EvalDatasetStatus,
    EvalSplit,
    EvidenceRef,
    ExtractedFieldCandidate,
    GateMode,
    GateStatus,
    LlmEvalMode,
    LlmMatrixItem,
    MaskingMode,
    ModelBudget,
    ModelPurpose,
    ModelRequest,
    ModelResult,
    ModelUsage,
    RoleCode,
    SensitivityLevel,
    SourceRef,
    TaskKind,
    TaskSnapshot,
    TaskStage,
    TaskStatus,
    UserPrincipal,
    ValueSourceTier,
)
from apd.evaluation.api_service import EvaluationApiService, EvaluationContainer
from apd.evaluation.dataset import EvalSampleSpec
from apd.evaluation.runners import LlmEvalRunner
from apd.evaluation.schemas import CreateLlmEvalRunRequest, EvalGoldManifest, LlmEvalReportData
from apd.parsing import LocalParserAdapter
from apd.policy import ActorPrincipal, RoleGrant
from apd.quality import LocalQualityGateService
from apd.storage import StorageSettings
from apd.storage.models import (
    EvalDatasetModel,
    EvalSampleModel,
    LlmEvalRunModel,
    ObjectModel,
    PromptVersionModel,
    RuleSetModel,
    TaskModel,
)


class _InMemoryObjectStore:
    def __init__(self) -> None:
        self._blobs: dict[tuple[str, str], bytes] = {}

    def put_verified(
        self,
        ref: SourceRef,
        data: bytes,
        *,
        expected_sha256: str | None = None,
    ) -> SourceRef:
        digest = hashlib.sha256(data).hexdigest()
        if expected_sha256 is not None and digest != expected_sha256:
            raise AssertionError(f"sha256 mismatch: {digest} != {expected_sha256}")
        self._blobs[(ref.object_id, ref.version_id)] = data
        return ref.model_copy(update={"sha256": digest, "size_bytes": len(data)})

    def open_version(self, ref: SourceRef) -> bytes:
        return self._blobs[(ref.object_id, ref.version_id)]

    def delete_unreferenced(self, candidates: list[SourceRef]) -> dict[str, Any]:
        _ = candidates
        return {"deleted": 0}


class _FakeResult:
    def __init__(self, items: list[Any]) -> None:
        self._items = items

    def scalars(self) -> _FakeResult:
        return self

    def all(self) -> list[Any]:
        return list(self._items)

    def scalar_one_or_none(self) -> Any:
        return self._items[0] if self._items else None


class _FakeSession:
    def __init__(self, db: _FakeDb) -> None:
        self._db = db

    def get(self, model_cls: type[Any], key: Any) -> Any:
        return self._db.tables.get(model_cls, {}).get(key)

    def add(self, obj: Any) -> None:
        if getattr(obj, "id", None) is None and hasattr(obj, "id"):
            obj.id = uuid.uuid4()
        self._db.tables.setdefault(type(obj), {})
        pk = getattr(obj, "id", None) or getattr(obj, "task_id", None) or uuid.uuid4()
        self._db.tables[type(obj)][pk] = obj
        self._db.added.append(obj)

    def flush(self) -> None:
        return None

    def commit(self) -> None:
        return None

    def rollback(self) -> None:
        return None

    def close(self) -> None:
        return None

    def execute(self, stmt: Any) -> _FakeResult:
        sql = str(stmt)
        if "FROM eval_samples" in sql:
            samples = list(self._db.tables.get(EvalSampleModel, {}).values())
            return _FakeResult(samples)
        if "FROM rule_sets" in sql:
            rules = list(self._db.tables.get(RuleSetModel, {}).values())
            for r in rules:
                if (
                    self._db.active_rule_version is None
                    or r.rule_version == self._db.active_rule_version
                ):
                    return _FakeResult([r])
            return _FakeResult([])
        if "FROM prompt_versions" in sql:
            return _FakeResult(list(self._db.tables.get(PromptVersionModel, {}).values()))
        if "UPDATE llm_eval_runs" in sql:
            params = stmt.compile().params
            for run in self._db.tables.get(LlmEvalRunModel, {}).values():
                for k, v in params.items():
                    if hasattr(run, k) and k != "task_id_1":
                        setattr(run, k, v)
            return _FakeResult([])
        return _FakeResult([])


class _FakeDb:
    def __init__(self) -> None:
        self.tables: dict[type[Any], dict[Any, Any]] = {}
        self.added: list[Any] = []
        self.active_rule_version: str | None = None

    def session_factory(self) -> _FakeSession:
        return _FakeSession(self)


class _FakeTaskStore:
    def __init__(self, snapshot: TaskSnapshot) -> None:
        self._snapshot = snapshot
        self.events: list[Any] = []

    def claim(self, task_id: str, lease_owner: str, lease_until: datetime) -> TaskSnapshot | None:
        _ = (lease_owner, lease_until)
        if task_id != self._snapshot.task_id:
            return None
        self._snapshot = self._snapshot.model_copy(
            update={"status": TaskStatus.RUNNING, "revision": self._snapshot.revision + 1}
        )
        return self._snapshot

    def renew(
        self,
        task_id: str,
        lease_owner: str,
        revision: int,
        lease_until: datetime,
    ) -> bool:
        _ = (task_id, lease_owner, revision, lease_until)
        return True

    def is_cancel_requested(self, task_id: str) -> bool:
        _ = task_id
        return False

    def get_snapshot(self, task_id: str) -> TaskSnapshot | None:
        return self._snapshot if task_id == self._snapshot.task_id else None

    def commit(
        self,
        snapshot: TaskSnapshot,
        events: list[Any],
        *,
        expected_revision: int,
        lease_owner: str,
    ) -> TaskSnapshot:
        _ = (expected_revision, lease_owner)
        self.events.extend(events)
        self._snapshot = snapshot
        return snapshot


class _NoopAuditRepo:
    def append(self, session: Any, **kwargs: Any) -> None:
        _ = (session, kwargs)


class _FakeIdempotency:
    def require_key(self, key: str | None) -> str:
        return key or str(uuid.uuid4())

    def compute_request_digest(self, *, payload: dict[str, Any]) -> bytes:
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).digest()

    def begin_or_replay(self, session: Any, **kwargs: Any) -> IdempotencyLookupResult:
        _ = (session, kwargs)
        return IdempotencyLookupResult(outcome="NEW", record_id=uuid.uuid4())

    def complete(self, session: Any, **kwargs: Any) -> None:
        _ = (session, kwargs)


def _make_rule_set_row(policy_version: str, coverage_strategy: CoverageStrategy) -> RuleSetModel:
    from apd.contracts import QualityGatePolicy

    policy = QualityGatePolicy(
        policy_version=policy_version,
        mode=GateMode.ENFORCE,
        coverage_strategy=coverage_strategy,
        min_critical_field_observations=1,
        min_abstention_observations=0,
        require_baseline=False,
        require_blind_judge_for_semantic=(coverage_strategy == CoverageStrategy.FULL_THREE_LAYER),
        approved_by="admin-1",
        approved_at=datetime(2026, 12, 14, 10, 0, tzinfo=UTC),
    )
    defs = policy.model_dump(mode="json")
    canonical = json.dumps(defs, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    digest = hashlib.sha256(canonical).digest()
    return RuleSetModel(
        id=uuid.uuid4(),
        rule_version=f"gate_policy:{policy_version}",
        definitions=defs,
        digest=digest,
        published_at=datetime(2026, 12, 14, 10, 0, tzinfo=UTC),
        approved_by=None,
    )


def _seed_api_dataset(db: _FakeDb, *, ds_id: uuid.UUID) -> None:
    db.tables.setdefault(EvalDatasetModel, {})[ds_id] = EvalDatasetModel(
        id=ds_id,
        dataset_key="unit-ds",
        version_no=1,
        kind="GOLDEN",
        status=EvalDatasetStatus.FROZEN.value,
        manifest_hash=b"\x00" * 32,
        created_by=uuid.uuid4(),
        frozen_at=datetime(2026, 12, 14, 10, 0, tzinfo=UTC),
    )
    sample_id = uuid.uuid4()
    db.tables.setdefault(EvalSampleModel, {})[sample_id] = EvalSampleModel(
        id=sample_id,
        dataset_id=ds_id,
        sample_ref="s-1",
        sensitivity_level=SensitivityLevel.NON_SENSITIVE.value,
        split=EvalSplit.TRAIN.value,
        input_object_id=uuid.uuid4(),
        gold_object_id=None,
        sample_hash=b"\x11" * 32,
        tags={},
    )


def _make_api_service(
    db: _FakeDb,
    *,
    allow_external_judge: bool | None = None,
) -> EvaluationApiService:
    auth_container = type(
        "_AuthStub",
        (),
        {
            "idempotency_service": _FakeIdempotency(),
            "audit_repo": _NoopAuditRepo(),
            "storage_settings": StorageSettings(),
        },
    )()
    container = EvaluationContainer.build(
        session_factory=db.session_factory,  # type: ignore[arg-type]
        object_store=_InMemoryObjectStore(),
        auth_container=auth_container,  # type: ignore[arg-type]
        task_store=type("_TS", (), {})(),  # type: ignore[arg-type]
        allow_external_judge=allow_external_judge,
    )
    svc = EvaluationApiService(container)
    svc._audit = _NoopAuditRepo()  # type: ignore[assignment]
    return svc


def _admin_subject() -> AuthenticatedSubject:
    uid = uuid.uuid4()
    return AuthenticatedSubject(
        user_uuid=uid,
        sid="sid-1",
        auth_version=1,
        principal=UserPrincipal(
            user_id=str(uid),
            subject="admin@local.dev",
            sid="sid-1",
            auth_version=1,
            roles=[RoleCode.ADMIN],
        ),
        actor=ActorPrincipal(
            user_id=str(uid),
            grants=[RoleGrant(grant_id="g-admin", role=RoleCode.ADMIN)],
        ),
        permission_fingerprint="fp-admin",
    )


def test_api_create_llm_run_strict_and_external_judge_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 regression #1 (api_service.py:2260): client allow_external_judge cannot bypass env."""
    ds_id = uuid.uuid4()
    policy_ver = "unit-full-3@1"
    rule_ver = "unit-rule-only@1"

    def _submit(
        *,
        env_flag: str,
        payload_flag: bool,
        policy: str,
        strategy: CoverageStrategy,
    ) -> bool:
        monkeypatch.setenv("APD_ALLOW_EXTERNAL_JUDGE", env_flag)
        db = _FakeDb()
        _seed_api_dataset(db, ds_id=ds_id)
        db.tables.setdefault(RuleSetModel, {})[uuid.uuid4()] = _make_rule_set_row(policy, strategy)
        db.active_rule_version = f"gate_policy:{policy}"
        svc = _make_api_service(db)
        req = CreateLlmEvalRunRequest(
            mode=LlmEvalMode.REGRESSION,
            dataset_id=str(ds_id),
            matrix=[
                LlmMatrixItem(
                    parser_version="local-cpu@1",
                    prompt_version="extract@1",
                    model_name="stub-model",
                    purpose=ModelPurpose.EXTRACT,
                )
            ],
            gate_policy=policy,
            allow_external_judge=payload_flag,
        )
        svc.create_llm_run(
            request_id=uuid.uuid4(),
            subject=_admin_subject(),
            payload=req,
            idempotency_key=str(uuid.uuid4()),
            actual_path="/api/v1/eval/llm-runs",
        )
        tasks = list(db.tables[TaskModel].values())
        assert len(tasks) == 1
        return bool((tasks[0].snapshot or {}).get("allow_external_judge"))

    # Env=false + client=true + FULL_THREE_LAYER -> MUST be False
    assert (
        _submit(
            env_flag="false",
            payload_flag=True,
            policy=policy_ver,
            strategy=CoverageStrategy.FULL_THREE_LAYER,
        )
        is False
    )
    # Env=true + client=false + FULL_THREE_LAYER -> MUST be False
    assert (
        _submit(
            env_flag="true",
            payload_flag=False,
            policy=policy_ver,
            strategy=CoverageStrategy.FULL_THREE_LAYER,
        )
        is False
    )
    # Env=true + client=true + RULE_AND_GOLDEN -> MUST be False
    assert (
        _submit(
            env_flag="true",
            payload_flag=True,
            policy=rule_ver,
            strategy=CoverageStrategy.RULE_AND_GOLDEN,
        )
        is False
    )
    # Env=true + client=true + FULL_THREE_LAYER -> True
    assert (
        _submit(
            env_flag="true",
            payload_flag=True,
            policy=policy_ver,
            strategy=CoverageStrategy.FULL_THREE_LAYER,
        )
        is True
    )


class _StubModelGateway:
    def __init__(self, *, judge_behavior: str = "ok") -> None:
        self.judge_calls: list[ModelRequest] = []
        self.judge_behavior = judge_behavior

    def invoke(self, request: ModelRequest) -> ModelResult:
        if request.purpose == ModelPurpose.JUDGE:
            self.judge_calls.append(request)
            if self.judge_behavior == "contract_error":
                raise ApdContractError(ErrorCode.SYS_UNAVAILABLE, "judge unavailable")
            if self.judge_behavior == "runtime_error":
                raise RuntimeError("transient gateway outage")
            return ModelResult(
                call_id=request.call_id or f"jcall-{uuid.uuid4().hex[:12]}",
                purpose=ModelPurpose.JUDGE,
                model_name=request.model_alias,
                model_revision="rev-j",
                prompt_version=request.prompt_version,
                masking_mode=MaskingMode.NONE,
                structured_output={
                    "faithfulness": 4,
                    "coverage": 4,
                    "conflict_handling": 4,
                    "clarity": 4,
                    "deductions": [],
                },
                usage=ModelUsage(input_tokens=10, output_tokens=10, duration_ms=5),
            )
        raise AssertionError("Non-judge invocation should use sample_predictor in this unit test")


def _setup_runner_case(
    *,
    runner_allow_judge: bool,
    snapshot_allow_judge: bool,
    coverage_strategy: CoverageStrategy,
    sample_count: int = 1,
    include_evidence: bool = True,
    judge_behavior: str = "ok",
    fail_second_judge: bool = False,
) -> tuple[TaskSnapshot, LlmEvalReportData, _StubModelGateway]:
    db = _FakeDb()
    obj_store = _InMemoryObjectStore()
    ds_id = uuid.uuid4()
    task_id = uuid.uuid4()
    policy_ver = f"unit-policy-{coverage_strategy.value.lower()}@1"
    rule_row = _make_rule_set_row(policy_ver, coverage_strategy)
    db.tables.setdefault(RuleSetModel, {})[rule_row.id] = rule_row
    db.active_rule_version = rule_row.rule_version

    db.tables.setdefault(EvalDatasetModel, {})[ds_id] = EvalDatasetModel(
        id=ds_id,
        dataset_key="unit-ds",
        version_no=1,
        kind="GOLDEN",
        status=EvalDatasetStatus.FROZEN.value,
        manifest_hash=b"\x00" * 32,
        created_by=uuid.uuid4(),
        frozen_at=datetime(2026, 12, 14, 10, 0, tzinfo=UTC),
    )

    sample_ids: list[uuid.UUID] = []
    for idx in range(sample_count):
        sid = uuid.uuid4()
        sample_ids.append(sid)
        in_oid = uuid.uuid4()
        in_bytes = f"Legal Name: SYNTHETIC CORP {idx}\n".encode()
        in_sha = hashlib.sha256(in_bytes).digest()
        in_ref = SourceRef(
            object_id=str(in_oid),
            version_id="v1",
            sha256=in_sha.hex(),
            media_type="text/plain",
            sensitivity_level=SensitivityLevel.NON_SENSITIVE,
            size_bytes=len(in_bytes),
        )
        obj_store.put_verified(in_ref, in_bytes)
        db.tables.setdefault(ObjectModel, {})[in_oid] = ObjectModel(
            id=in_oid,
            bucket="eval-assets",
            object_key=f"in/{sid}",
            version_id="v1",
            sha256=in_sha,
            size_bytes=len(in_bytes),
            media_type="text/plain",
            sensitivity_level=SensitivityLevel.NON_SENSITIVE.value,
            company_id=None,
            purpose="EVAL_SAMPLE",
        )

        gold_oid = uuid.uuid4()
        gold_manifest = EvalGoldManifest(
            fields=(
                {
                    "company.legal_name": f"SYNTHETIC CORP {idx}",
                    "application.bond_amount": None,
                }
                if include_evidence
                else {"application.bond_amount": None}
            ),
            tiers={"company.legal_name": "DOCUMENT_EXTRACTED"} if include_evidence else {},
            allowed_evidence=(
                {
                    "company.legal_name": [
                        {
                            "doc_id": str(sid),
                            "page": 1,
                            "snippet": f"SYNTHETIC CORP {idx}",
                        }
                    ]
                }
                if include_evidence
                else {}
            ),
        )
        gold_bytes = gold_manifest.model_dump_json().encode("utf-8")
        gold_sha = hashlib.sha256(gold_bytes).digest()
        gold_ref = SourceRef(
            object_id=str(gold_oid),
            version_id="v1",
            sha256=gold_sha.hex(),
            media_type="application/json",
            sensitivity_level=SensitivityLevel.NON_SENSITIVE,
            size_bytes=len(gold_bytes),
        )
        obj_store.put_verified(gold_ref, gold_bytes)
        db.tables.setdefault(ObjectModel, {})[gold_oid] = ObjectModel(
            id=gold_oid,
            bucket="eval-assets",
            object_key=f"gold/{sid}",
            version_id="v1",
            sha256=gold_sha,
            size_bytes=len(gold_bytes),
            media_type="application/json",
            sensitivity_level=SensitivityLevel.NON_SENSITIVE.value,
            company_id=None,
            purpose="EVAL_GOLD",
        )

        db.tables.setdefault(EvalSampleModel, {})[sid] = EvalSampleModel(
            id=sid,
            dataset_id=ds_id,
            sample_ref=f"s-{idx}",
            sensitivity_level=SensitivityLevel.NON_SENSITIVE.value,
            split=EvalSplit.HOLDOUT.value,
            input_object_id=in_oid,
            gold_object_id=gold_oid,
            sample_hash=b"\x22" * 32,
            tags={},
        )

    matrix_item = LlmMatrixItem(
        parser_version="local-cpu@1",
        prompt_version="extract@1",
        model_name="unit-model",
        purpose=ModelPurpose.EXTRACT,
    )
    db.tables.setdefault(LlmEvalRunModel, {})[task_id] = LlmEvalRunModel(
        task_id=task_id,
        dataset_id=ds_id,
        mode=LlmEvalMode.REGRESSION.value,
        baseline_run_id=None,
        matrix=[matrix_item.model_dump(mode="json")],
        gate_policy={"policy_version": policy_ver, "mode": GateMode.ENFORCE.value},
        gate_status=GateStatus.PENDING.value,
        total_score=None,
        report_object_id=None,
    )
    db.tables.setdefault(TaskModel, {})[task_id] = TaskModel(
        id=task_id,
        kind=TaskKind.LLM_EVAL.value,
        company_id=None,
        created_by=uuid.uuid4(),
        status=TaskStatus.QUEUED.value,
        stage=TaskStage.VALIDATE.value,
        completed_units=0,
        total_units=sample_count,
        revision=0,
        attempt=0,
        next_attempt_at=datetime.now(UTC),
        cancel_requested=False,
        errors=[],
        snapshot={
            "dataset_id": str(ds_id),
            "mode": LlmEvalMode.REGRESSION.value,
            "budget": {},
            "allow_external_judge": snapshot_allow_judge,
        },
    )
    task_snap = TaskSnapshot(
        task_id=str(task_id),
        kind=TaskKind.LLM_EVAL,
        status=TaskStatus.QUEUED,
        stage=TaskStage.VALIDATE,
        completed_units=0,
        total_units=sample_count,
        revision=0,
    )
    task_store = _FakeTaskStore(task_snap)

    class _MixedGateway(_StubModelGateway):
        def invoke(self, request: ModelRequest) -> ModelResult:
            if (
                fail_second_judge
                and request.purpose == ModelPurpose.JUDGE
                and len(self.judge_calls) >= 1
            ):
                self.judge_calls.append(request)
                raise RuntimeError("second sample judge outage")
            return super().invoke(request)

    gw = _MixedGateway(judge_behavior=judge_behavior)
    gate_svc = LocalQualityGateService(model_gateway=gw)  # type: ignore[arg-type]

    def _predictor(
        sample: EvalSampleSpec,
        combo: LlmMatrixItem,
        ir_by_doc: dict[str, Any],
    ) -> tuple[ModelRequest, ModelResult]:
        _ = (combo, ir_by_doc)
        doc_id = sample.input_ref.doc_id or sample.sample_id
        req = ModelRequest(
            call_id=str(uuid.uuid4()),
            task_id=str(task_id),
            purpose=ModelPurpose.EXTRACT,
            source_refs=[sample.input_ref],
            sensitivity_level=SensitivityLevel.NON_SENSITIVE,
            prompt_version="extract@1",
            model_alias="unit-model",
            output_schema={"type": "object"},
            budget=ModelBudget(max_input_tokens=1000, max_output_tokens=500),
            masking_mode=MaskingMode.NONE,
            allow_external_egress=True,
        )
        if include_evidence:
            cands = [
                ExtractedFieldCandidate(
                    field_path="company.legal_name",
                    value=sample.gold_fields["company.legal_name"],
                    value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                    evidence=[
                        EvidenceRef(
                            doc_id=doc_id,
                            page=1,
                            evidence_snippet=str(sample.gold_fields["company.legal_name"]),
                        )
                    ],
                ),
                ExtractedFieldCandidate(
                    field_path="application.bond_amount",
                    value=None,
                    value_source_tier=ValueSourceTier.ABSTAIN_NULL,
                    evidence=[],
                    reason="NOT_IN_SOURCE",
                ),
            ]
        else:
            cands = [
                ExtractedFieldCandidate(
                    field_path="application.bond_amount",
                    value=None,
                    value_source_tier=ValueSourceTier.ABSTAIN_NULL,
                    evidence=[],
                    reason="NOT_IN_SOURCE",
                )
            ]
        res = ModelResult(
            call_id=req.call_id or str(uuid.uuid4()),
            purpose=ModelPurpose.EXTRACT,
            model_name="unit-model",
            model_revision="rev-1",
            prompt_version="extract@1",
            masking_mode=MaskingMode.NONE,
            candidates=cands,
            usage=ModelUsage(input_tokens=50, output_tokens=20, duration_ms=10),
        )
        return req, res

    @contextmanager
    def _fake_session_scope(factory: Any) -> Iterator[_FakeSession]:
        _ = factory
        yield _FakeSession(db)

    import apd.evaluation.runners as runners_mod

    orig_scope = runners_mod.session_scope
    runners_mod.session_scope = _fake_session_scope  # type: ignore[assignment]
    try:
        runner = LlmEvalRunner(
            session_factory=db.session_factory,  # type: ignore[arg-type]
            task_store=task_store,  # type: ignore[arg-type]
            object_store=obj_store,
            model_gateway=gw,  # type: ignore[arg-type]
            local_parser_adapter=LocalParserAdapter(obj_store),
            allow_external_judge=runner_allow_judge,
            quality_gate_service=gate_svc,
            audit_repo=_NoopAuditRepo(),  # type: ignore[arg-type]
            sample_predictor=_predictor,
        )
        final_snap = runner.run_task(str(task_id))
    finally:
        runners_mod.session_scope = orig_scope

    assert final_snap is not None
    run_row = db.tables[LlmEvalRunModel][task_id]
    assert run_row.report_object_id is not None
    report_obj = next(
        val
        for key, val in obj_store._blobs.items()
        if key[0] == str(run_row.report_object_id)
    )
    report_data = LlmEvalReportData.model_validate(json.loads(report_obj.decode("utf-8")))
    return final_snap, report_data, gw


def test_runner_strict_and_prevents_snapshot_bypass() -> None:
    """R2 regression #1 (runners.py:1330): runner=False + snapshot=True must not run Judge."""
    _, report, gw = _setup_runner_case(
        runner_allow_judge=False,
        snapshot_allow_judge=True,
        coverage_strategy=CoverageStrategy.FULL_THREE_LAYER,
    )
    assert len(gw.judge_calls) == 0
    assert report.items[0].judge_score is None
    assert report.gate_status == GateStatus.INSUFFICIENT
    assert report.gate_verdict is not None
    assert "BLIND_JUDGE_INCOMPLETE" in report.gate_verdict.insufficient_reasons


def test_runner_coverage_strategy_gates_external_judge() -> None:
    """R2 regression #2 (runners.py:1420,1796): non-FULL_THREE_LAYER must never call Judge."""
    for strat in (CoverageStrategy.RULE_ONLY, CoverageStrategy.RULE_AND_GOLDEN):
        _, report, gw = _setup_runner_case(
            runner_allow_judge=True,
            snapshot_allow_judge=True,
            coverage_strategy=strat,
        )
        assert len(gw.judge_calls) == 0
        assert report.items[0].judge_score is None
        assert report.gate_verdict is not None
        assert report.gate_verdict.coverage_strategy == strat
        assert report.gate_status == GateStatus.PASS
        assert "BLIND_JUDGE_EXECUTED" not in report.reasons


def test_runner_never_forges_evidence_and_marks_judge_failures_incomplete() -> None:
    """R2 regression #2 (runners.py:1595,1903): missing evidence & judge fail -> INSUFFICIENT."""
    # 1. Missing approved evidence: must NOT forge IR_VERIFIED_EVIDENCE or call Judge
    snap_no_ev, rep_no_ev, gw_no_ev = _setup_runner_case(
        runner_allow_judge=True,
        snapshot_allow_judge=True,
        coverage_strategy=CoverageStrategy.FULL_THREE_LAYER,
        include_evidence=False,
    )
    assert len(gw_no_ev.judge_calls) == 0
    assert rep_no_ev.items[0].judge_score is None
    assert rep_no_ev.gate_status == GateStatus.INSUFFICIENT
    assert rep_no_ev.gate_verdict is not None
    assert rep_no_ev.gate_verdict.can_cutover is False
    assert "BLIND_JUDGE_INCOMPLETE" in rep_no_ev.gate_verdict.insufficient_reasons
    assert "BLIND_JUDGE_INCOMPLETE" in rep_no_ev.reasons
    assert "BLIND_JUDGE_EXECUTED" not in rep_no_ev.reasons
    assert any(err.code == ErrorCode.FIELD_EVIDENCE_INVALID for err in snap_no_ev.errors)

    # 2. Partial Judge failure across 2 samples: must NOT masquerade as completed
    snap_part, rep_part, gw_part = _setup_runner_case(
        runner_allow_judge=True,
        snapshot_allow_judge=True,
        coverage_strategy=CoverageStrategy.FULL_THREE_LAYER,
        sample_count=2,
        fail_second_judge=True,
    )
    assert len(gw_part.judge_calls) == 2
    assert rep_part.items[0].judge_score is None
    assert rep_part.gate_status == GateStatus.INSUFFICIENT
    assert rep_part.gate_verdict is not None
    assert rep_part.gate_verdict.can_cutover is False
    assert "BLIND_JUDGE_INCOMPLETE" in rep_part.gate_verdict.insufficient_reasons
    assert "JUDGE_SCORE_MISSING" in rep_part.gate_verdict.insufficient_reasons
    assert "BLIND_JUDGE_EXECUTED" not in rep_part.reasons
    assert any(err.code == ErrorCode.SYS_UNAVAILABLE for err in snap_part.errors)

    # 3. Single-sample ApdContractError from Judge -> INSUFFICIENT, zero partial score
    snap_cerr, rep_cerr, gw_cerr = _setup_runner_case(
        runner_allow_judge=True,
        snapshot_allow_judge=True,
        coverage_strategy=CoverageStrategy.FULL_THREE_LAYER,
        sample_count=1,
        judge_behavior="contract_error",
    )
    assert len(gw_cerr.judge_calls) == 1
    assert rep_cerr.items[0].judge_score is None
    assert rep_cerr.gate_status == GateStatus.INSUFFICIENT
    assert rep_cerr.gate_verdict is not None
    assert "BLIND_JUDGE_INCOMPLETE" in rep_cerr.gate_verdict.insufficient_reasons
    assert any(err.code == ErrorCode.SYS_UNAVAILABLE for err in snap_cerr.errors)

    # 4. Positive FULL_THREE_LAYER with real evidence and all Judge calls passing -> PASS
    _, rep_ok, gw_ok = _setup_runner_case(
        runner_allow_judge=True,
        snapshot_allow_judge=True,
        coverage_strategy=CoverageStrategy.FULL_THREE_LAYER,
        sample_count=2,
        include_evidence=True,
    )
    assert len(gw_ok.judge_calls) == 2
    assert rep_ok.items[0].judge_score == 1.0
    assert rep_ok.gate_status == GateStatus.PASS
    assert rep_ok.gate_verdict is not None
    assert rep_ok.gate_verdict.can_cutover is True
    assert "BLIND_JUDGE_EXECUTED" in rep_ok.reasons
