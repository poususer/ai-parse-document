"""Wave 3 high-order contract tests: Shadow/Layout, Judge Rubric, Gate/Cutover/Rollback,
Route #58 LLM Dashboard, Offline Feedback Review & SFT/LoRA JSONL, and Wave 3 Ports.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError

from apd.contracts import (
    API_V1_ROUTES,
    SORT_WHITELISTS,
    ApdContractError,
    AuditAction,
    CoverageStrategy,
    CutoverAction,
    CutoverApproval,
    DeploymentVersionRef,
    ErrorCode,
    EvalCoverage,
    EvalDatasetKind,
    EvalDatasetRef,
    EvalDatasetStatus,
    EvalReport,
    EvalRequest,
    EvalSplit,
    EvidenceRef,
    FeedbackExportBatch,
    FeedbackReviewRequest,
    FeedbackReviewResult,
    FeedbackService,
    FeedbackTargetKind,
    FixedPipelineConfig,
    GateMode,
    GateStatus,
    GoldenSampleDraftExport,
    JudgeDeductionDimension,
    JudgeDeductionItem,
    JudgeEvaluationRequest,
    JudgeEvaluationResult,
    JudgeRubricScores,
    LayoutMetricDetail,
    LlmDashboardGroupSummary,
    LlmDashboardPoint,
    LlmDashboardQuery,
    LlmDashboardResponse,
    LlmDashboardService,
    LlmEvalMode,
    LlmMatrixItem,
    MetricValue,
    ModelPurpose,
    PairedConfidenceInterval,
    ParseIR,
    ParserEvalItem,
    ParserEvalMode,
    QualityGatePolicy,
    QualityGatePriorCheck,
    QualityGateService,
    QualityGateVerdict,
    ReviewStatus,
    RollbackRecord,
    RollbackRequest,
    RollbackTrigger,
    RuleDraftExport,
    SensitivityLevel,
    SftExportManifest,
    SftJsonlMessage,
    SftJsonlRecord,
    SftSampleProvenance,
    ShadowEvalService,
    ShadowParserSampleResult,
    ShadowSampleDecision,
    ShadowSamplingWindow,
    SourceRef,
    TaskKind,
    TaskStatus,
    TedsMetricDetail,
    UserPrincipal,
    resolve_sort_spec,
)


def _version_ref(version_id: str, *, rollbackable: bool = True) -> DeploymentVersionRef:
    return DeploymentVersionRef(
        version_id=version_id,
        parser_version="local-cpu@1",
        prompt_version="extract@2",
        model_name="synthetic-model-b",
        model_revision="rev-2",
        rule_version="rules@2",
        purpose=ModelPurpose.EXTRACT,
        sensitivity_scope=SensitivityLevel.NON_SENSITIVE,
        rollbackable=rollbackable,
    )


def test_shadow_window_layout_teds_and_paired_ci_contracts(
    synthetic_shadow_window: ShadowSamplingWindow,
    synthetic_source_ref_factory: Callable[..., SourceRef],
) -> None:
    now = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    assert synthetic_shadow_window.is_open_for_sampling(now)
    assert synthetic_shadow_window.allow_auto_cutover is False

    killed = synthetic_shadow_window.model_copy(update={"kill_switch_triggered": True})
    assert not killed.is_open_for_sampling(now)

    at_cap = synthetic_shadow_window.model_copy(
        update={"sampled_count_today": synthetic_shadow_window.daily_sample_limit}
    )
    assert not at_cap.is_open_for_sampling(now)

    # SHADOW window strictly forbids SENSITIVE sensitivity_level
    with pytest.raises(ValidationError):
        ShadowSamplingWindow(
            window_id="bad-win",
            sensitivity_level=SensitivityLevel.SENSITIVE,  # type: ignore[arg-type]
            sample_rate_pct=10.0,
            batch_hash_salt="salt",
            daily_sample_limit=10,
            daily_cost_limit=Decimal("5.00"),
            window_start=now,
            window_end=now + timedelta(hours=1),
        )

    # Selecting a SENSITIVE SourceRef inside ShadowSampleDecision is forbidden
    sens_ref = synthetic_source_ref_factory(sensitivity_level=SensitivityLevel.SENSITIVE)
    with pytest.raises(ValidationError):
        ShadowSampleDecision(
            batch_id="batch-1",
            window_id="shadow-win-1",
            source_ref=sens_ref,
            batch_hash_bucket=100,
            selected=True,
            reason="HASH_BUCKET_MATCH",
        )

    # Unlabeled shadow sample cannot report accuracy as applicable
    with pytest.raises(ValidationError):
        ShadowParserSampleResult(
            sample_id="s-shadow-1",
            parser_version="local-cpu@1",
            succeeded=True,
            has_ground_truth=False,
            page_count=2,
            duration_ms=120,
            accuracy_applicable=True,
        )

    teds = TedsMetricDetail(
        structure_teds=MetricValue(numerator=0.96, denominator=1.0, value=0.96),
        content_teds=MetricValue(numerator=0.91, denominator=1.0, value=0.91),
        cell_accuracy=MetricValue(numerator=19.0, denominator=20.0, value=0.95),
        gold_table_count=2,
        missing_table_count=0,
    )
    layout = LayoutMetricDetail(
        iou_threshold=0.5,
        element_f1=MetricValue(numerator=20.0, denominator=21.0, value=0.952381),
        reading_order_pair_accuracy=MetricValue(numerator=18.0, denominator=20.0, value=0.9),
        header_footer_f1=MetricValue(numerator=4.0, denominator=4.0, value=1.0),
        continuation_f1=MetricValue(numerator=2.0, denominator=2.0, value=1.0),
        matched_elements=10,
        predicted_elements=10,
        gold_elements=11,
        missed_reading_order_pairs=2,
    )
    ci = PairedConfidenceInterval(
        metric_name="field_f1",
        baseline_parser_version="local-cpu@1",
        candidate_parser_version="external@1",
        delta_estimate=0.02,
        ci_lower=0.005,
        ci_upper=0.035,
        company_cluster_count=12,
    )
    assert ci.resampling_unit == "COMPANY"

    item = ParserEvalItem(
        parser_version="local-cpu@1",
        teds=teds.content_teds,
        cell_accuracy=teds.cell_accuracy,
        layout_f1=layout.element_f1,
        reading_order=layout.reading_order_pair_accuracy,
        header_footer_f1=layout.header_footer_f1,
        continuation_f1=layout.continuation_f1,
        teds_detail=teds,
        layout_detail=layout,
        paired_ci=[ci],
    )
    assert item.layout_detail is not None and item.layout_detail.iou_threshold == 0.5

    # Invalid EvalRequest when shadow_window has kill switch triggered
    with pytest.raises(ValidationError):
        EvalRequest(
            eval_kind=TaskKind.PARSER_EVAL,
            parser_eval_mode=ParserEvalMode.SHADOW,
            parser_versions=["local-cpu@1"],
            fixed_pipeline=FixedPipelineConfig(
                prompt_version="extract@1",
                model_name="m1",
                model_revision="r1",
                template_id="tpl-1",
                rule_version="rules@1",
                as_of_date=now.date(),
            ),
            dataset=EvalDatasetRef(
                dataset_id="ds-shadow-1",
                dataset_key="shadow-ds",
                version_no=1,
                kind=EvalDatasetKind.SHADOW,
                status=EvalDatasetStatus.FROZEN,
                manifest_hash="a" * 64,
                sample_count=5,
                sensitivity_level=SensitivityLevel.NON_SENSITIVE,
            ),
            shadow_window=killed,
        )


def test_judge_rubric_non_sensitive_blind_and_non_recursive(
    synthetic_judge_request_factory: Callable[..., JudgeEvaluationRequest],
    synthetic_source_ref_factory: Callable[..., SourceRef],
) -> None:
    req = synthetic_judge_request_factory()
    assert req.sensitivity_level == SensitivityLevel.NON_SENSITIVE
    assert req.blind_mode is True
    assert req.is_recursive is False

    # SENSITIVE input must be rejected by JudgeEvaluationRequest
    sens_ref = synthetic_source_ref_factory(sensitivity_level=SensitivityLevel.SENSITIVE)
    with pytest.raises(ValidationError):
        JudgeEvaluationRequest(
            judge_request_id="j-sens",
            run_id="r-1",
            target_call_id="c-1",
            target_purpose=ModelPurpose.EXTRACT,
            sensitivity_level=SensitivityLevel.NON_SENSITIVE,
            source_refs=[sens_ref],
            candidate_alias="cand-a",
            prompt_text="prompt",
            approved_evidence=[EvidenceRef(doc_id="d1", page=1, evidence_snippet="SYNTHETIC")],
        )

    # Recursive JUDGE -> JUDGE target must be rejected
    with pytest.raises(ValidationError):
        JudgeEvaluationRequest(
            judge_request_id="j-rec",
            run_id="r-1",
            target_call_id="c-judge-1",
            target_purpose=ModelPurpose.JUDGE,  # type: ignore[arg-type]
            source_refs=[synthetic_source_ref_factory(sensitivity_level=SensitivityLevel.NON_SENSITIVE)],
            candidate_alias="cand-judge",
            prompt_text="prompt",
            approved_evidence=[EvidenceRef(doc_id="d1", page=1, evidence_snippet="SYNTHETIC")],
        )

    # Rubric weighted score check: (0.40*4 + 0.25*3 + 0.20*4 + 0.15*4) / 4 = 3.75 / 4 = 0.9375
    scores = JudgeRubricScores(
        faithfulness=4,
        coverage=3,
        conflict_handling=4,
        clarity=4,
    )
    assert scores.weighted_score() == 0.9375

    result = JudgeEvaluationResult(
        judge_call_id="jcall-1",
        target_call_id="model-call-1",
        scores=scores,
        judge_score=0.9375,
        deductions=[
            JudgeDeductionItem(
                dimension=JudgeDeductionDimension.COVERAGE,
                reason="OMITTED_SECONDARY_ADDRESS",
                evidence_refs=["elem-2"],
            )
        ],
    )
    assert result.is_recursive is False

    # Missing deduction when score < 4 must raise ValidationError
    with pytest.raises(ValidationError):
        JudgeEvaluationResult(
            judge_call_id="jcall-2",
            target_call_id="model-call-1",
            scores=scores,
            judge_score=0.9375,
            deductions=[],
        )


def test_quality_gate_precedence_cutover_approval_and_rollback(
    synthetic_quality_gate_policy: QualityGatePolicy,
) -> None:
    now = datetime(2026, 12, 13, 15, 0, tzinfo=UTC)
    assert synthetic_quality_gate_policy.thresholds.min_total_score == 90.0
    assert synthetic_quality_gate_policy.min_critical_field_observations == 100
    assert synthetic_quality_gate_policy.min_abstention_observations == 30

    # ENFORCE without server approval must fail
    with pytest.raises(ValidationError):
        QualityGatePolicy(
            policy_version="unapproved-enforce@1",
            mode=GateMode.ENFORCE,
        )

    prior_ok = QualityGatePriorCheck(
        regression_tasks_all_succeeded=True,
        required_layers_present=True,
        baseline_present=True,
        blind_judge_completed=True,
        min_observed_critical_field_count=120,
        observed_abstention_count=35,
    )
    assert prior_ok.ungrounded_key_number_count == 0

    # FAIL > INSUFFICIENT > PASS precedence: FAIL + INSUFFICIENT cannot return INSUFFICIENT
    with pytest.raises(ValidationError):
        QualityGateVerdict(
            run_id="run-1",
            policy_version="wave3-enforce@1",
            gate_mode=GateMode.ENFORCE,
            gate_status=GateStatus.INSUFFICIENT,
            coverage_strategy=CoverageStrategy.FULL_THREE_LAYER,
            hard_failure_reasons=["UNAUTHORIZED_EGRESS"],
            insufficient_reasons=["BASELINE_MISSING"],
            can_cutover=False,
            evaluated_at=now,
        )

    # REPORT_ONLY PASS cannot permit cutover
    with pytest.raises(ValidationError):
        QualityGateVerdict(
            run_id="run-2",
            policy_version="wave2-report-only@1",
            gate_mode=GateMode.REPORT_ONLY,
            gate_status=GateStatus.PASS,
            coverage_strategy=CoverageStrategy.RULE_AND_GOLDEN,
            can_cutover=True,
            evaluated_at=now,
        )

    verdict_pass = QualityGateVerdict(
        run_id="run-3",
        policy_version="wave3-enforce@1",
        gate_mode=GateMode.ENFORCE,
        gate_status=GateStatus.PASS,
        coverage_strategy=CoverageStrategy.FULL_THREE_LAYER,
        can_cutover=True,
        evaluated_at=now,
    )
    assert verdict_pass.can_cutover is True

    cand_ver = _version_ref("ver-2")
    prev_ver = _version_ref("ver-1")
    approval = CutoverApproval(
        approval_id="appr-1",
        offline_report_task_id="run-3",
        approval_audit_id="audit-cutover-1",
        approved_by="admin-1",
        approved_at=now,
        candidate_version=cand_ver,
        rollback_target=prev_ver,
    )
    assert approval.action == CutoverAction.PROMOTE

    # Same rollback_target as candidate_version must fail
    with pytest.raises(ValidationError):
        CutoverApproval(
            approval_id="appr-bad",
            offline_report_task_id="run-3",
            approval_audit_id="audit-1",
            approved_by="admin-1",
            approved_at=now,
            candidate_version=cand_ver,
            rollback_target=cand_ver,
        )

    # ONLINE mode cannot be used to promote cutover
    with pytest.raises(ValidationError):
        CutoverApproval(
            approval_id="appr-online",
            offline_report_task_id="run-online",
            source_eval_mode=LlmEvalMode.ONLINE,  # type: ignore[arg-type]
            approval_audit_id="audit-2",
            approved_by="admin-1",
            approved_at=now,
            candidate_version=cand_ver,
            rollback_target=prev_ver,
        )

    rb_req = RollbackRequest(
        target_version=prev_ver,
        from_version=cand_ver,
        reason_code="JUDGE_DRIFT_DETECTED",
        trigger_source=RollbackTrigger.DRIFT,
        approved_by="admin-1",
        approval_audit_id="audit-rb-1",
    )
    assert rb_req.target_version.version_id == "ver-1"


def test_route_58_llm_dashboard_and_sort_whitelist_18() -> None:
    assert len(API_V1_ROUTES) == 75
    assert len(SORT_WHITELISTS) == 22
    spec = SORT_WHITELISTS["/eval/llm-dashboard"]
    assert spec.wave == 3
    assert spec.allowed_fields == ("created_at", "combination_key", "total_score")
    assert spec.tie_breaker_keys == ("task_id", "combination_key")
    assert resolve_sort_spec("/eval/llm-dashboard", None) == ("created_at", True)
    assert resolve_sort_spec("/eval/llm-dashboard", "total_score") == ("total_score", False)

    query = LlmDashboardQuery(
        purpose=ModelPurpose.EXTRACT,
        eval_mode=LlmEvalMode.REGRESSION,
        coverage_strategy=CoverageStrategy.FULL_THREE_LAYER,
        sort="-total_score",
    )
    assert query.limit == 20

    with pytest.raises(ApdContractError) as exc_sort:
        LlmDashboardQuery(sort="unauthorized_col")
    assert exc_sort.value.code == ErrorCode.REQ_INVALID

    now = datetime(2026, 12, 13, 18, 0, tzinfo=UTC)
    pt = LlmDashboardPoint(
        task_id="run-dash-1",
        combination_key="local-cpu@1|extract@1|m1|EXTRACT",
        created_at=now,
        dataset_id="ds-1",
        eval_mode=LlmEvalMode.REGRESSION,
        purpose=ModelPurpose.EXTRACT,
        parser_version="local-cpu@1",
        prompt_version="extract@1",
        model_name="m1",
        model_revision="rev-1",
        coverage_strategy=CoverageStrategy.FULL_THREE_LAYER,
        gate_mode=GateMode.ENFORCE,
        gate_status=GateStatus.PASS,
        rule_score=0.96,
        golden_score=0.97,
        judge_score=0.80,
        total_score=94.65,
    )
    # RULE_ONLY forbids golden/judge scores to enforce comparable coverage strategy
    with pytest.raises(ValidationError):
        LlmDashboardPoint(
            task_id="run-dash-bad",
            combination_key="combo",
            created_at=now,
            eval_mode=LlmEvalMode.ONLINE,
            purpose=ModelPurpose.EXTRACT,
            parser_version="local-cpu@1",
            prompt_version="extract@1",
            model_name="m1",
            coverage_strategy=CoverageStrategy.RULE_ONLY,
            gate_mode=GateMode.REPORT_ONLY,
            gate_status=GateStatus.NOT_APPLICABLE,
            rule_score=0.95,
            golden_score=0.90,
        )

    resp = LlmDashboardResponse(
        items=[pt],
        groups=[
            LlmDashboardGroupSummary(
                group_key="EXTRACT|REGRESSION|FULL_THREE_LAYER",
                purpose=ModelPurpose.EXTRACT,
                eval_mode=LlmEvalMode.REGRESSION,
                coverage_strategy=CoverageStrategy.FULL_THREE_LAYER,
                model_name="m1",
                run_count=1,
                latest_total_score=94.65,
                min_total_score=94.65,
                avg_total_score=94.65,
            )
        ],
    )
    assert resp.comparable_only is True

    # Duplicate (task_id, combination_key) violates #18 tie-breaker uniqueness
    with pytest.raises(ValidationError):
        LlmDashboardResponse(items=[pt, pt])


def test_offline_feedback_review_export_and_sft_jsonl_contracts(
    synthetic_feedback_review_request: FeedbackReviewRequest,
    synthetic_sft_jsonl_record: SftJsonlRecord,
) -> None:
    assert (
        synthetic_feedback_review_request.reviewer_id
        != synthetic_feedback_review_request.actor_id
    )

    # Self-review (reviewer_id == actor_id) is forbidden
    with pytest.raises(ValidationError):
        FeedbackReviewRequest.model_validate(
            {
                **synthetic_feedback_review_request.model_dump(),
                "reviewer_id": synthetic_feedback_review_request.actor_id,
            }
        )
    with pytest.raises(ValidationError):
        FeedbackReviewRequest(
            correction_id="corr-self",
            target_kind=FeedbackTargetKind.PROFILE_FIELD,
            profile_field_id="pf-1",
            result_version_id="pv-2",
            actor_id="same-user",
            reviewer_id="same-user",
            decision=ReviewStatus.APPROVED,
            reason="SELF_APPROVAL_ATTEMPT",
            evidence_verified=True,
            scope_verified=True,
            source_digest="b" * 64,
            evidence=[EvidenceRef(doc_id="d1", page=1, evidence_snippet="SYNTHETIC")],
        )

    # Unapproved / unverified evidence cannot be APPROVED
    with pytest.raises(ValidationError):
        FeedbackReviewRequest(
            correction_id="corr-unver",
            target_kind=FeedbackTargetKind.TEMPLATE_FIELD,
            template_field_id="tf-1",
            result_template_id="tpl-2",
            actor_id="admin-1",
            reviewer_id="reviewer-2",
            decision=ReviewStatus.APPROVED,
            reason="NO_EVIDENCE_CHECK",
            evidence_verified=False,
            scope_verified=True,
            source_digest="c" * 64,
            evidence=[EvidenceRef(doc_id="d1", page=1, evidence_snippet="SYNTHETIC")],
        )

    now = datetime(2026, 12, 13, 20, 0, tzinfo=UTC)
    approved_res = FeedbackReviewResult(
        correction_id="corr-synthetic-1",
        target_kind=FeedbackTargetKind.PROFILE_FIELD,
        review_status=ReviewStatus.APPROVED,
        reviewed_by="reviewer-1",
        review_audit_id="audit-rev-1",
        source_digest="b" * 64,
        dedup_key="d" * 64,
        reviewed_at=now,
    )
    rejected_res = FeedbackReviewResult(
        correction_id="corr-rejected",
        target_kind=FeedbackTargetKind.PROFILE_FIELD,
        review_status=ReviewStatus.REJECTED,
        reviewed_by="reviewer-1",
        review_audit_id="audit-rev-2",
        source_digest="e" * 64,
        dedup_key="f" * 64,
        reviewed_at=now,
    )

    rule_draft = RuleDraftExport(
        draft_id="rule-draft-1",
        base_rule_version="rules@1",
        draft_rule_version="rules@2-draft",
        rollback_rule_version="rules@1",
        source_correction_ids=["corr-synthetic-1"],
        review_audit_ids=["audit-rev-1"],
        dedup_key="d" * 64,
        devalued_condition={"field_path": "company.legal_name", "op": "normalize_suffix"},
        normalizer_spec={"transform": "LEGAL_SUFFIX_CANONICAL"},
        anti_example_pattern={"reject_regex": "N/A"},
    )
    assert rule_draft.published is False

    # RuleDraftExport must forbid raw value keys
    with pytest.raises(ValidationError):
        RuleDraftExport(
            draft_id="rule-draft-bad",
            base_rule_version="rules@1",
            draft_rule_version="rules@2-draft",
            rollback_rule_version="rules@1",
            source_correction_ids=["corr-synthetic-1"],
            review_audit_ids=["audit-rev-1"],
            dedup_key="d" * 64,
            devalued_condition={"raw_value": "LEAKED_CUSTOMER"},
        )

    golden_draft = GoldenSampleDraftExport(
        draft_id="gold-draft-1",
        dataset_key="golden-customs-v2",
        source_correction_id="corr-synthetic-1",
        review_audit_id="audit-rev-1",
        release_audit_id="audit-rel-1",
        dedup_key="d" * 64,
        source_company_id="comp-train-1",
        split=EvalSplit.TRAIN,
        desensitized_input_object_id="obj-desens-1",
        input_sha256="1" * 64,
        evidence=[EvidenceRef(doc_id="doc-1", page=1, evidence_snippet="SYNTHETIC")],
        expected_fields={"company.legal_name": "SYNTHETIC EXAMPLE LOGISTICS LLC"},
    )
    assert golden_draft.auto_frozen is False

    export_batch = FeedbackExportBatch(
        export_id="exp-1",
        approved_reviews=[approved_res],
        rule_drafts=[rule_draft],
        golden_sample_drafts=[golden_draft],
        dedup_keys=["d" * 64],
        holdout_company_ids=["comp-holdout-9"],
    )
    assert export_batch.auto_published is False

    # Rejected review cannot enter FeedbackExportBatch
    with pytest.raises(ValidationError):
        FeedbackExportBatch(
            export_id="exp-bad",
            approved_reviews=[rejected_res],
            rule_drafts=[rule_draft],
        )

    # SFT/LoRA JSONL validation + holdout same-company isolation
    assert json.loads(synthetic_sft_jsonl_record.messages[1].content)["schema_version"] == "ir.v1"
    with pytest.raises(ValidationError):
        SftJsonlRecord(
            messages=(
                SftJsonlMessage(role="system", content="sys"),
                SftJsonlMessage(role="user", content="NOT_VALID_JSON"),
                SftJsonlMessage(role="assistant", content="{}"),
            )
        )

    prov = SftSampleProvenance(
        sample_id="sft-sample-1",
        sample_hash="2" * 64,
        prompt_version="extract@1",
        source_kind="APPROVED_CORRECTION",
        source_company_id="comp-train-1",
        approval_audit_id="audit-rev-1",
        release_audit_id="audit-rel-1",
        record_sha256="3" * 64,
    )
    manifest = SftExportManifest(
        manifest_id="sft-manifest-1",
        export_filter_policy="train-high-score-or-approved@1",
        jsonl_object_id="obj-sft-1",
        jsonl_sha256="4" * 64,
        holdout_company_ids=["comp-holdout-9"],
        entries=[prov],
    )
    assert manifest.training_executed is False
    assert manifest.deployed is False

    # Holdout same-company overlap must be blocked
    with pytest.raises(ValidationError):
        SftExportManifest(
            manifest_id="sft-manifest-leak",
            export_filter_policy="train-high-score-or-approved@1",
            jsonl_object_id="obj-sft-1",
            jsonl_sha256="4" * 64,
            holdout_company_ids=["comp-train-1"],
            entries=[prov],
        )


class _StubShadowEvalService:
    def sample(
        self,
        window: ShadowSamplingWindow,
        batch_id: str,
        source_refs: list[SourceRef],
    ) -> list[ShadowSampleDecision]:
        raise NotImplementedError

    def score_layout_and_tables(
        self,
        predicted: ParseIR,
        reference: ParseIR | None = None,
    ) -> tuple[TedsMetricDetail, LayoutMetricDetail]:
        raise NotImplementedError

    def compute_paired_ci(
        self,
        baseline_results: list[ShadowParserSampleResult],
        candidate_results: list[ShadowParserSampleResult],
        *,
        metric_name: str,
        bootstrap_iterations: int = 1000,
    ) -> PairedConfidenceInterval:
        raise NotImplementedError


class _StubQualityGateService:
    def evaluate_judge(self, request: JudgeEvaluationRequest) -> JudgeEvaluationResult:
        raise NotImplementedError

    def evaluate_gate(
        self,
        report: EvalReport,
        policy: QualityGatePolicy,
        prior_check: QualityGatePriorCheck,
        *,
        baseline: EvalReport | None = None,
    ) -> QualityGateVerdict:
        raise NotImplementedError

    def approve_cutover(self, approval: CutoverApproval) -> CutoverApproval:
        raise NotImplementedError

    def execute_rollback(self, request: RollbackRequest) -> RollbackRecord:
        raise NotImplementedError


class _StubLlmDashboardService:
    def query_dashboard(
        self,
        principal: UserPrincipal,
        query: LlmDashboardQuery,
    ) -> LlmDashboardResponse:
        raise NotImplementedError


class _StubFeedbackService:
    def review(self, request: FeedbackReviewRequest) -> FeedbackReviewResult:
        raise NotImplementedError

    def export_feedback(
        self,
        approved_reviews: list[FeedbackReviewResult],
        *,
        holdout_company_ids: list[str],
        base_rule_version: str,
        dataset_key: str,
    ) -> FeedbackExportBatch:
        raise NotImplementedError

    def build_sft_manifest(
        self,
        records: list[SftJsonlRecord],
        provenance: list[SftSampleProvenance],
        *,
        holdout_company_ids: list[str],
        export_filter_policy: str,
        jsonl_object_id: str,
        jsonl_sha256: str,
    ) -> SftExportManifest:
        raise NotImplementedError


def test_wave3_runtime_checkable_ports_and_audit_actions() -> None:
    assert isinstance(_StubShadowEvalService(), ShadowEvalService)
    assert isinstance(_StubQualityGateService(), QualityGateService)
    assert isinstance(_StubLlmDashboardService(), LlmDashboardService)
    assert isinstance(_StubFeedbackService(), FeedbackService)
    assert AuditAction.SHADOW_SAMPLED.value == "SHADOW_SAMPLED"
    assert AuditAction.JUDGE_EVALUATED.value == "JUDGE_EVALUATED"
    assert AuditAction.CUTOVER_APPROVED.value == "CUTOVER_APPROVED"
    assert AuditAction.VERSION_ROLLED_BACK.value == "VERSION_ROLLED_BACK"
    assert EvalCoverage(attempted=0, paired=0, failed=0).failed == 0
    assert LlmMatrixItem(
        parser_version="local-cpu@1",
        prompt_version="extract@1",
        model_name="m1",
        purpose=ModelPurpose.EXTRACT,
    ).purpose == ModelPurpose.EXTRACT
    assert EvalReport(
        task_id="t1",
        eval_kind=TaskKind.LLM_EVAL,
        status=TaskStatus.SUCCEEDED,
        coverage=EvalCoverage(attempted=1, paired=1, failed=0),
    ).gate_verdict is None
