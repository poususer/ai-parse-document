"""Unit tests for Wave 3 W32 Quality Gate, cutover enforcement, and rollback."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from apd.contracts import (
    ApdContractError,
    AuditAction,
    CoverageStrategy,
    CutoverAction,
    CutoverApproval,
    DeploymentVersionRef,
    ErrorCode,
    ErrorItem,
    EvalCoverage,
    EvalReport,
    GateMode,
    GateStatus,
    LlmEvalItem,
    LlmEvalMode,
    MetricValue,
    ModelPurpose,
    ParserEvalItem,
    QualityGatePolicy,
    QualityGatePriorCheck,
    QualityGateVerdict,
    RollbackRecord,
    RollbackRequest,
    RollbackTrigger,
    SensitivityLevel,
    TaskKind,
    TaskStatus,
)
from apd.quality import LocalQualityGateService


def _version_ref(version_id: str, *, rollbackable: bool = True) -> DeploymentVersionRef:
    return DeploymentVersionRef(
        version_id=version_id,
        parser_version="local-cpu@1",
        prompt_version="extract@2",
        model_name="synthetic-model",
        model_revision=f"rev-{version_id}",
        rule_version="rules@2",
        purpose=ModelPurpose.EXTRACT,
        sensitivity_scope=SensitivityLevel.NON_SENSITIVE,
        rollbackable=rollbackable,
    )


def _passing_llm_report(
    task_id: str = "run-pass-1",
    *,
    total_score: float = 95.0,
    normalized_match: float = 0.97,
    abstention_precision: float = 1.0,
    hallucination_rate: float = 0.0,
    grounding_accuracy: float = 0.99,
    p95_ms: float = 1000.0,
    total_cost: Decimal = Decimal("10.000000"),
    attempted: int = 100,
    failed: int = 0,
    status: TaskStatus = TaskStatus.SUCCEEDED,
    judge_score: float | None = 0.90,
    reasons: list[str] | None = None,
    errors: list[ErrorItem] | None = None,
) -> EvalReport:
    item = LlmEvalItem(
        combination_key="local-cpu@1|extract@2|synthetic-model|EXTRACT",
        parser_version="local-cpu@1",
        prompt_version="extract@2",
        model_name="synthetic-model",
        purpose=ModelPurpose.EXTRACT,
        rule_score=0.96,
        golden_score=0.96,
        judge_score=judge_score,
        total_score=total_score,
        normalized_match=MetricValue(
            numerator=normalized_match * 100.0,
            denominator=100.0,
            value=normalized_match,
        ),
        abstention_precision=MetricValue(
            numerator=abstention_precision * 35.0,
            denominator=35.0,
            value=abstention_precision,
        ),
        hallucination_rate=MetricValue(
            numerator=hallucination_rate * 100.0,
            denominator=100.0,
            value=hallucination_rate,
        ),
        grounding_accuracy=MetricValue(
            numerator=grounding_accuracy * 100.0,
            denominator=100.0,
            value=grounding_accuracy,
        ),
        p95_ms=p95_ms,
        cost=total_cost,
        coverage_strategy=CoverageStrategy.FULL_THREE_LAYER,
    )
    return EvalReport(
        task_id=task_id,
        eval_kind=TaskKind.LLM_EVAL,
        status=status,
        coverage_strategy=CoverageStrategy.FULL_THREE_LAYER,
        total_score=total_score,
        coverage=EvalCoverage(
            attempted=attempted,
            paired=attempted - failed,
            failed=failed,
        ),
        llm_items=[item],
        total_cost=total_cost,
        reasons=reasons or [],
        errors=errors or [],
    )


def _passing_prior_check() -> QualityGatePriorCheck:
    return QualityGatePriorCheck(
        regression_tasks_all_succeeded=True,
        required_layers_present=True,
        baseline_present=True,
        blind_judge_completed=True,
        min_observed_critical_field_count=120,
        observed_abstention_count=35,
    )


def test_report_only_reports_verdict_without_allowing_cutover(
    synthetic_quality_gate_policy: QualityGatePolicy,
) -> None:
    svc = LocalQualityGateService()
    report_only_policy = synthetic_quality_gate_policy.model_copy(
        update={
            "policy_version": "wave2-report-only@1",
            "mode": GateMode.REPORT_ONLY,
        }
    )
    report = _passing_llm_report("run-report-only")
    baseline = _passing_llm_report("run-baseline")
    prior = _passing_prior_check()

    verdict = svc.evaluate_gate(report, report_only_policy, prior, baseline=baseline)
    assert verdict.gate_mode == GateMode.REPORT_ONLY
    assert verdict.gate_status == GateStatus.PASS
    assert verdict.can_cutover is False

    # REPORT_ONLY verdict cannot authorize ENFORCE cutover
    approval = CutoverApproval(
        approval_id="appr-ro-1",
        offline_report_task_id="run-report-only",
        approval_audit_id="audit-ro-1",
        approved_by="admin-1",
        approved_at=datetime(2026, 12, 13, 12, 0, tzinfo=UTC),
        candidate_version=_version_ref("ver-2"),
        rollback_target=_version_ref("ver-1"),
    )
    with pytest.raises(ApdContractError) as exc_ro:
        svc.approve_cutover(approval)
    assert exc_ro.value.code == ErrorCode.REQ_PRECONDITION


def test_online_eval_returns_not_applicable_and_blocks_cutover(
    synthetic_quality_gate_policy: QualityGatePolicy,
) -> None:
    svc = LocalQualityGateService()
    online_report = _passing_llm_report(
        "run-online-1",
        judge_score=None,
        reasons=["ONLINE"],
    )
    prior = QualityGatePriorCheck(
        regression_tasks_all_succeeded=True,
        required_layers_present=False,
        baseline_present=False,
        blind_judge_completed=False,
        min_observed_critical_field_count=5,
        observed_abstention_count=0,
    )
    verdict = svc.evaluate_gate(
        online_report,
        synthetic_quality_gate_policy,
        prior,
        eval_mode=LlmEvalMode.ONLINE,
    )
    assert verdict.gate_status == GateStatus.NOT_APPLICABLE
    assert verdict.can_cutover is False


def test_enforce_gate_blocks_insufficient_samples_and_missing_prior(
    synthetic_quality_gate_policy: QualityGatePolicy,
) -> None:
    svc = LocalQualityGateService()
    report = _passing_llm_report("run-insuff-1")
    baseline = _passing_llm_report("run-base-1")

    # Critical field observations < 100 and abstention < 30 -> INSUFFICIENT
    insuff_prior = QualityGatePriorCheck(
        regression_tasks_all_succeeded=True,
        required_layers_present=True,
        baseline_present=True,
        blind_judge_completed=True,
        min_observed_critical_field_count=99,
        observed_abstention_count=29,
    )
    verdict = svc.evaluate_gate(
        report,
        synthetic_quality_gate_policy,
        insuff_prior,
        baseline=baseline,
    )
    assert verdict.gate_status == GateStatus.INSUFFICIENT
    assert verdict.can_cutover is False
    assert "INSUFFICIENT_CRITICAL_FIELD_OBSERVATIONS" in verdict.insufficient_reasons
    assert "INSUFFICIENT_ABSTENTION_OBSERVATIONS" in verdict.insufficient_reasons

    # Attempting cutover on INSUFFICIENT verdict must be rejected
    approval = CutoverApproval(
        approval_id="appr-insuff",
        offline_report_task_id="run-insuff-1",
        approval_audit_id="audit-insuff",
        approved_by="admin-1",
        approved_at=datetime(2026, 12, 13, 12, 0, tzinfo=UTC),
        candidate_version=_version_ref("ver-2"),
        rollback_target=_version_ref("ver-1"),
    )
    with pytest.raises(ApdContractError) as exc_insuff:
        svc.approve_cutover(approval)
    assert exc_insuff.value.code == ErrorCode.REQ_PRECONDITION

    # Missing baseline or incomplete blind judge also yields INSUFFICIENT
    missing_base = QualityGatePriorCheck(
        regression_tasks_all_succeeded=True,
        required_layers_present=True,
        baseline_present=False,
        blind_judge_completed=False,
        min_observed_critical_field_count=120,
        observed_abstention_count=35,
        missing_denominator_metrics=["abstention_precision"],
    )
    verdict_mb = svc.evaluate_gate(report, synthetic_quality_gate_policy, missing_base)
    assert verdict_mb.gate_status == GateStatus.INSUFFICIENT
    assert "BASELINE_MISSING" in verdict_mb.insufficient_reasons
    assert "BLIND_JUDGE_INCOMPLETE" in verdict_mb.insufficient_reasons
    assert "MISSING_DENOMINATOR:abstention_precision" in verdict_mb.insufficient_reasons


def test_fail_takes_strict_precedence_over_insufficient(
    synthetic_quality_gate_policy: QualityGatePolicy,
) -> None:
    svc = LocalQualityGateService()
    # Both insufficient observations AND hard critical hallucination / ungrounded key numbers
    report = _passing_llm_report("run-fail-prec", total_score=88.0)
    prior_both = QualityGatePriorCheck(
        regression_tasks_all_succeeded=False,
        required_layers_present=False,
        baseline_present=False,
        blind_judge_completed=False,
        min_observed_critical_field_count=10,
        observed_abstention_count=2,
        unauthorized_egress_detected=True,
        critical_hallucination_detected=True,
        dynamic_field_misfilled=True,
        ungrounded_key_number_count=2,
    )
    verdict = svc.evaluate_gate(report, synthetic_quality_gate_policy, prior_both)
    assert verdict.gate_status == GateStatus.FAIL
    assert verdict.can_cutover is False
    assert "UNAUTHORIZED_EGRESS_DETECTED" in verdict.hard_failure_reasons
    assert "CRITICAL_HALLUCINATION_DETECTED" in verdict.hard_failure_reasons
    assert "DYNAMIC_FIELD_MISFILLED" in verdict.hard_failure_reasons
    assert "UNGROUNDED_KEY_NUMBER_DETECTED" in verdict.hard_failure_reasons
    assert "TOTAL_SCORE_BELOW_GATE" in verdict.threshold_failure_reasons
    assert len(verdict.insufficient_reasons) > 0


def test_threshold_failures_and_zero_cost_baseline_handling(
    synthetic_quality_gate_policy: QualityGatePolicy,
) -> None:
    svc = LocalQualityGateService()
    policy = synthetic_quality_gate_policy.model_copy(
        update={
            "thresholds": synthetic_quality_gate_policy.thresholds.model_copy(
                update={"max_cost_per_package": Decimal("0.200000")}
            )
        }
    )
    prior = _passing_prior_check()
    zero_cost_baseline = _passing_llm_report(
        "run-base-zero",
        p95_ms=1000.0,
        total_cost=Decimal("0.000000"),
    )

    # Zero-cost baseline should not fail ratio check when cand_cost_per_pkg <= max_cost_per_package
    ok_cand = _passing_llm_report(
        "run-cand-ok",
        p95_ms=1150.0,
        total_cost=Decimal("15.000000"),  # 0.15 <= 0.20
    )
    v_ok = svc.evaluate_gate(ok_cand, policy, prior, baseline=zero_cost_baseline)
    assert v_ok.gate_status == GateStatus.PASS
    assert v_ok.can_cutover is True

    # Multiple threshold breaches -> FAIL
    bad_cand = _passing_llm_report(
        "run-cand-bad",
        total_score=89.0,
        normalized_match=0.94,
        abstention_precision=0.98,
        hallucination_rate=0.02,
        grounding_accuracy=0.97,
        p95_ms=1250.0,
        total_cost=Decimal("25.000000"),  # 0.25 > 0.20
    )
    v_bad = svc.evaluate_gate(
        bad_cand,
        policy,
        prior,
        baseline=zero_cost_baseline,
        schema_pass_rate=0.98,
    )
    assert v_bad.gate_status == GateStatus.FAIL
    assert v_bad.can_cutover is False
    for expected_reason in (
        "SCHEMA_PASS_RATE_BELOW_GATE",
        "TOTAL_SCORE_BELOW_GATE",
        "NORMALIZED_MATCH_BELOW_GATE",
        "ABSTENTION_BELOW_GATE",
        "HALLUCINATION_ABOVE_GATE",
        "GROUNDING_BELOW_GATE",
        "P95_LATENCY_RATIO_ABOVE_GATE",
        "COST_PER_PACKAGE_ABOVE_GATE",
    ):
        assert expected_reason in v_bad.threshold_failure_reasons

    # Parser eval F1 / fill accuracy drop > 0.5pp fails gate
    parser_base = EvalReport(
        task_id="p-base",
        eval_kind=TaskKind.PARSER_EVAL,
        status=TaskStatus.SUCCEEDED,
        coverage=EvalCoverage(attempted=100, paired=100, failed=0),
        parser_items=[
            ParserEvalItem(
                parser_version="local-cpu@1",
                field_f1=MetricValue(numerator=96.0, denominator=100.0, value=0.96),
                fill_accuracy=MetricValue(numerator=95.0, denominator=100.0, value=0.95),
                page_p95_ms=200.0,
            )
        ],
    )
    parser_cand = EvalReport(
        task_id="p-cand",
        eval_kind=TaskKind.PARSER_EVAL,
        status=TaskStatus.SUCCEEDED,
        coverage=EvalCoverage(attempted=100, paired=100, failed=0),
        parser_items=[
            ParserEvalItem(
                parser_version="local-cpu@1",
                field_f1=MetricValue(numerator=95.0, denominator=100.0, value=0.95),
                fill_accuracy=MetricValue(numerator=94.0, denominator=100.0, value=0.94),
                page_p95_ms=210.0,
            )
        ],
    )
    p_policy = policy.model_copy(
        update={
            "coverage_strategy": CoverageStrategy.RULE_ONLY,
            "require_blind_judge_for_semantic": False,
        }
    )
    v_parser = svc.evaluate_gate(parser_cand, p_policy, prior, baseline=parser_base)
    assert v_parser.gate_status == GateStatus.FAIL
    assert "FIELD_F1_DROP_ABOVE_GATE" in v_parser.threshold_failure_reasons
    assert "FILL_ACCURACY_DROP_ABOVE_GATE" in v_parser.threshold_failure_reasons


def test_enforce_policy_missing_approval_blocks_gate_and_cutover(
    synthetic_quality_gate_policy: QualityGatePolicy,
) -> None:
    svc = LocalQualityGateService()
    report = _passing_llm_report("run-no-appr")
    prior = _passing_prior_check()

    # Policy ENFORCE without approval constructed via model_construct must be rejected
    unapproved_policy = QualityGatePolicy.model_construct(
        policy_version="enforce-no-appr@1",
        mode=GateMode.ENFORCE,
        coverage_strategy=CoverageStrategy.FULL_THREE_LAYER,
        thresholds=synthetic_quality_gate_policy.thresholds,
        min_critical_field_observations=100,
        min_abstention_observations=30,
        require_all_regression_tasks_succeeded=True,
        require_baseline=True,
        require_blind_judge_for_semantic=True,
        require_approved_for_enforce=True,
        approved_by=None,
        approved_at=None,
    )
    with pytest.raises(ApdContractError) as exc_pol:
        svc.evaluate_gate(report, unapproved_policy, prior)
    assert exc_pol.value.code == ErrorCode.REQ_PRECONDITION

    # Attempting cutover without prior evaluated gate verdict must be rejected
    approval = CutoverApproval(
        approval_id="appr-no-verdict",
        offline_report_task_id="run-never-evaluated",
        approval_audit_id="audit-1",
        approved_by="admin-1",
        approved_at=datetime(2026, 12, 13, 12, 0, tzinfo=UTC),
        candidate_version=_version_ref("ver-2"),
        rollback_target=_version_ref("ver-1"),
    )
    with pytest.raises(ApdContractError) as exc_no_v:
        svc.approve_cutover(approval)
    assert exc_no_v.value.code == ErrorCode.REQ_PRECONDITION


def test_cutover_approval_idempotency_and_historical_rollback(
    synthetic_quality_gate_policy: QualityGatePolicy,
) -> None:
    svc = LocalQualityGateService()
    now = datetime(2026, 12, 13, 16, 0, tzinfo=UTC)
    v1 = _version_ref("ver-1")
    v2 = _version_ref("ver-2")
    v3 = _version_ref("ver-3")
    v_unapproved = _version_ref("ver-unapproved")

    svc.register_initial_version(v1)
    assert svc.get_active_version(ModelPurpose.EXTRACT) == v1

    # 1. Evaluate ENFORCE PASS regression run for ver-2
    baseline = _passing_llm_report("run-v1")
    report_v2 = _passing_llm_report("run-v2")
    verdict_v2 = svc.evaluate_gate(
        report_v2,
        synthetic_quality_gate_policy,
        _passing_prior_check(),
        baseline=baseline,
    )
    assert verdict_v2.gate_status == GateStatus.PASS
    assert verdict_v2.can_cutover is True

    appr_v2 = CutoverApproval(
        approval_id="appr-v2",
        offline_report_task_id="run-v2",
        approval_audit_id="audit-cutover-v2",
        approved_by="admin-1",
        approved_at=now,
        candidate_version=v2,
        rollback_target=v1,
    )
    res_appr_1 = svc.approve_cutover(appr_v2)
    assert res_appr_1 == appr_v2
    assert svc.get_active_version(ModelPurpose.EXTRACT) == v2

    # Idempotent retry of approve_cutover returns same CutoverApproval without extra audit
    audit_count_before = len(svc.audit_entries)
    res_appr_2 = svc.approve_cutover(appr_v2)
    assert res_appr_2 == appr_v2
    assert len(svc.audit_entries) == audit_count_before

    # Conflicting payload with same approval_id raises REQ_IDEMPOTENCY_CONFLICT
    with pytest.raises(ApdContractError) as exc_idem_cut:
        svc.approve_cutover(appr_v2.model_copy(update={"candidate_version": v3}))
    assert exc_idem_cut.value.code == ErrorCode.REQ_IDEMPOTENCY_CONFLICT

    # 2. Promote ver-3 (with rollback_target=v2)
    report_v3 = _passing_llm_report("run-v3")
    svc.evaluate_gate(
        report_v3,
        synthetic_quality_gate_policy,
        _passing_prior_check(),
        baseline=report_v2,
    )
    appr_v3 = CutoverApproval(
        approval_id="appr-v3",
        offline_report_task_id="run-v3",
        approval_audit_id="audit-cutover-v3",
        approved_by="admin-1",
        approved_at=now,
        candidate_version=v3,
        rollback_target=v2,
    )
    svc.approve_cutover(appr_v3)
    assert svc.get_active_version(ModelPurpose.EXTRACT) == v3
    assert [v.version_id for v in svc.list_approved_versions(ModelPurpose.EXTRACT)] == [
        "ver-1",
        "ver-2",
        "ver-3",
    ]

    # 3. Attempting rollback to an unapproved version must be rejected
    with pytest.raises(ApdContractError) as exc_unappr_rb:
        svc.execute_rollback(
            RollbackRequest(
                target_version=v_unapproved,
                from_version=v3,
                reason_code="MANUAL_ROLLBACK",
                trigger_source=RollbackTrigger.MANUAL_ADMIN,
                approved_by="admin-1",
                approval_audit_id="audit-rb-bad",
            )
        )
    assert exc_unappr_rb.value.code == ErrorCode.REQ_PRECONDITION
    assert svc.get_active_version(ModelPurpose.EXTRACT) == v3

    # 4. Roll back from ver-3 directly to historical approved ver-1
    rb_req = RollbackRequest(
        target_version=v1,
        from_version=v3,
        reason_code="JUDGE_DRIFT_DETECTED",
        trigger_source=RollbackTrigger.DRIFT,
        approved_by="admin-1",
        approval_audit_id="audit-rb-1",
    )
    rb_rec_1 = svc.execute_rollback(rb_req)
    assert rb_rec_1.action == CutoverAction.ROLLBACK
    assert rb_rec_1.restored_version == v1
    assert rb_rec_1.previous_version == v3
    assert svc.get_active_version(ModelPurpose.EXTRACT) == v1
    assert any(
        e.action == AuditAction.VERSION_ROLLED_BACK and e.decision == "ALLOW"
        for e in svc.audit_entries
    )

    # 5. Idempotent rollback retry returns identical RollbackRecord
    audit_count_rb = len(svc.audit_entries)
    rb_rec_2 = svc.execute_rollback(rb_req)
    assert rb_rec_2 == rb_rec_1
    assert len(svc.audit_entries) == audit_count_rb

    # Conflicting request with same approval_audit_id raises REQ_IDEMPOTENCY_CONFLICT
    with pytest.raises(ApdContractError) as exc_idem_rb:
        svc.execute_rollback(rb_req.model_copy(update={"reason_code": "OTHER_REASON"}))
    assert exc_idem_rb.value.code == ErrorCode.REQ_IDEMPOTENCY_CONFLICT

    # Stale rollback request (different approval_audit_id, wrong from_version=v3 when active=v1)
    with pytest.raises(ApdContractError) as exc_stale_rb:
        svc.execute_rollback(
            RollbackRequest(
                target_version=v2,
                from_version=v3,
                reason_code="STALE_RETRY",
                trigger_source=RollbackTrigger.GATE_FAIL,
                approved_by="admin-1",
                approval_audit_id="audit-rb-stale",
            )
        )
    assert exc_stale_rb.value.code == ErrorCode.REQ_VERSION_CONFLICT


def test_cutover_and_rollback_persistence_failure_keeps_memory_unchanged(
    synthetic_quality_gate_policy: QualityGatePolicy,
) -> None:
    """R2 regression: persistence exceptions during cutover/rollback must not drift memory."""
    from apd.quality.cutover import CutoverAndRollbackManager
    from apd.quality.gate import QualityGateEvaluator

    class _FailingRepo:
        def __init__(self) -> None:
            self.verdicts: dict[str, QualityGateVerdict] = {}
            self.cutovers: dict[str, CutoverApproval] = {}
            self.active: dict[ModelPurpose, DeploymentVersionRef] = {}
            self.approved: dict[ModelPurpose, dict[str, DeploymentVersionRef]] = {}
            self.rollbacks: dict[str, tuple[RollbackRequest, RollbackRecord]] = {}
            self.fail_seed = False
            self.fail_verdict = False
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
                {k: v for k, v in self.active.items()},
                {p: dict(m) for p, m in self.approved.items()},
                dict(self.rollbacks),
            )

        def record_seeded_version(
            self, version: DeploymentVersionRef, *, set_active: bool = True
        ) -> None:
            if self.fail_seed:
                raise RuntimeError("PG seed write failed")
            self.approved.setdefault(version.purpose, {})[version.version_id] = version
            if set_active:
                self.active[version.purpose] = version

        def record_verdict(self, verdict: QualityGateVerdict) -> None:
            if self.fail_verdict:
                raise RuntimeError("PG verdict write failed")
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
            context: dict[str, object],
            approval: CutoverApproval | None = None,
        ) -> None:
            _ = (approval_id, actor_id, reason_code, context)
            if self.fail_cutover and decision == "ALLOW":
                raise RuntimeError("PG cutover audit write failed")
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
            context: dict[str, object],
            request: RollbackRequest | None = None,
            record: RollbackRecord | None = None,
        ) -> None:
            _ = (target_version_id, actor_id, reason_code, context)
            if self.fail_rollback and decision == "ALLOW":
                raise RuntimeError("PG rollback audit write failed")
            if decision == "ALLOW" and request is not None and record is not None:
                p = record.restored_version.purpose
                self.approved.setdefault(p, {})[record.restored_version.version_id] = (
                    record.restored_version
                )
                self.active[p] = record.restored_version
                self.rollbacks[request.approval_audit_id] = (request, record)

    repo = _FailingRepo()
    v1 = _version_ref("ver-1")
    v2 = _version_ref("ver-2")
    repo.record_seeded_version(v1, set_active=True)

    mgr = CutoverAndRollbackManager(repository=repo)  # type: ignore[arg-type]
    assert mgr.get_active_version(ModelPurpose.EXTRACT) == v1

    verdict = QualityGateEvaluator().evaluate_gate(
        _passing_llm_report("run-v2-fail"),
        synthetic_quality_gate_policy,
        _passing_prior_check(),
        baseline=_passing_llm_report("run-v1-base"),
    )
    repo.fail_verdict = True
    with pytest.raises(RuntimeError, match="PG verdict write failed"):
        mgr.record_verdict(verdict)
    assert mgr.get_verdict("run-v2-fail") is None
    repo.fail_verdict = False
    mgr.record_verdict(verdict)
    assert mgr.get_verdict("run-v2-fail") == verdict

    # Cutover persistence fails -> active version, approved list, and audits must remain unchanged
    repo.fail_cutover = True
    appr = CutoverApproval(
        approval_id="appr-fail-1",
        offline_report_task_id="run-v2-fail",
        approval_audit_id="audit-fail-1",
        approved_by="admin-1",
        approved_at=datetime(2026, 12, 14, 10, 0, tzinfo=UTC),
        candidate_version=v2,
        rollback_target=v1,
    )
    audit_before = len(mgr.audit_entries)
    with pytest.raises(RuntimeError, match="PG cutover audit write failed"):
        mgr.approve_cutover(appr)
    assert mgr.get_active_version(ModelPurpose.EXTRACT) == v1
    assert mgr.list_approved_versions(ModelPurpose.EXTRACT) == [v1]
    assert len(mgr.audit_entries) == audit_before

    # Cutover succeeds once DB recovers, then rollback persistence fails -> active stays v2
    repo.fail_cutover = False
    mgr.approve_cutover(appr)
    assert mgr.get_active_version(ModelPurpose.EXTRACT) == v2

    repo.fail_rollback = True
    rb_req = RollbackRequest(
        target_version=v1,
        from_version=v2,
        reason_code="DRIFT_ROLLBACK",
        trigger_source=RollbackTrigger.DRIFT,
        approved_by="admin-1",
        approval_audit_id="audit-rb-fail-1",
    )
    audit_before_rb = len(mgr.audit_entries)
    with pytest.raises(RuntimeError, match="PG rollback audit write failed"):
        mgr.execute_rollback(rb_req)
    assert mgr.get_active_version(ModelPurpose.EXTRACT) == v2
    assert len(mgr.audit_entries) == audit_before_rb

    # Retrying after DB recovers succeeds cleanly without idempotency conflict
    repo.fail_rollback = False
    rb_rec = mgr.execute_rollback(rb_req)
    assert rb_rec.restored_version == v1
    assert mgr.get_active_version(ModelPurpose.EXTRACT) == v1
