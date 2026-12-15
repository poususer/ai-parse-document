"""Wave 3 quality contracts: Shadow/Layout metrics, Judge Rubric, Quality Gate & Dashboard."""

from __future__ import annotations

import math
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator

from apd.contracts.api import resolve_sort_spec
from apd.contracts.base import (
    ContractModel,
    CurrencyCode,
    MetricValue,
    MoneyDecimal,
    OpaqueId,
    Score01,
)
from apd.contracts.enums import (
    CoverageStrategy,
    CutoverAction,
    GateMode,
    GateStatus,
    JudgeDeductionDimension,
    LlmEvalMode,
    ModelPurpose,
    RollbackTrigger,
    SensitivityLevel,
)
from apd.contracts.errors import ErrorCode
from apd.contracts.refs import EvidenceRef, SourceRef


class ShadowSamplingWindow(ContractModel):
    """Bounded, NON_SENSITIVE-only sampling window for Parser SHADOW runs (AI design §6)."""

    window_id: OpaqueId
    dataset_id: OpaqueId | None = None
    enabled: bool = True
    kill_switch_triggered: bool = False
    sensitivity_level: Literal[SensitivityLevel.NON_SENSITIVE] = SensitivityLevel.NON_SENSITIVE
    sample_rate_pct: float = Field(gt=0.0, le=100.0)
    batch_hash_salt: str = Field(min_length=1)
    daily_sample_limit: int = Field(ge=1)
    daily_page_limit: int | None = Field(default=None, ge=1)
    daily_cost_limit: MoneyDecimal
    currency: CurrencyCode = "USD"
    window_start: datetime
    window_end: datetime
    sampled_count_today: int = Field(default=0, ge=0)
    spent_today: MoneyDecimal = Decimal("0.000000")
    allow_auto_cutover: Literal[False] = False

    @model_validator(mode="after")
    def _validate_window_bounds(self) -> ShadowSamplingWindow:
        if self.window_end <= self.window_start:
            raise ValueError("window_end must be strictly after window_start")
        if not math.isfinite(self.sample_rate_pct):
            raise ValueError("sample_rate_pct must be finite")
        return self

    def is_open_for_sampling(self, now: datetime | None = None) -> bool:
        """Check whether the window, caps, and kill switch currently permit sampling."""
        if not self.enabled or self.kill_switch_triggered:
            return False
        if self.sampled_count_today >= self.daily_sample_limit:
            return False
        if self.spent_today >= self.daily_cost_limit:
            return False
        return not (now is not None and (now < self.window_start or now >= self.window_end))


class ShadowSampleDecision(ContractModel):
    """Auditable hash-based sampling decision for a single sealed batch in SHADOW mode."""

    batch_id: OpaqueId
    window_id: OpaqueId
    source_ref: SourceRef
    batch_hash_bucket: int = Field(ge=0, lt=10_000)
    selected: bool
    reason: str = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_non_sensitive_selection(self) -> ShadowSampleDecision:
        if self.selected and self.source_ref.sensitivity_level != SensitivityLevel.NON_SENSITIVE:
            raise ValueError("SHADOW sampling must never select SENSITIVE sources")
        return self


class TedsMetricDetail(ContractModel):
    """Wave 3 TEDS & table cell metrics (structure vs content tree edit distance similarity)."""

    structure_teds: MetricValue
    content_teds: MetricValue
    cell_accuracy: MetricValue
    gold_table_count: int = Field(default=0, ge=0)
    missing_table_count: int = Field(default=0, ge=0)
    hard_case_only: bool = True


class LayoutMetricDetail(ContractModel):
    """Wave 3 IoU (>=0.5) layout, reading order, header/footer, and continuation metrics."""

    iou_threshold: float = Field(default=0.5, ge=0.5, le=1.0)
    element_f1: MetricValue
    reading_order_pair_accuracy: MetricValue
    header_footer_f1: MetricValue
    continuation_f1: MetricValue
    matched_elements: int = Field(default=0, ge=0)
    predicted_elements: int = Field(default=0, ge=0)
    gold_elements: int = Field(default=0, ge=0)
    missed_reading_order_pairs: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _validate_finite_iou(self) -> LayoutMetricDetail:
        if not math.isfinite(self.iou_threshold):
            raise ValueError("iou_threshold must be finite")
        return self


class ShadowParserSampleResult(ContractModel):
    """Per-sample SHADOW / layout outcome keeping failed samples in denominators."""

    sample_id: OpaqueId
    company_id: OpaqueId | None = None
    parser_version: str = Field(min_length=1)
    succeeded: bool
    counted_in_denominator: Literal[True] = True
    has_ground_truth: bool = False
    error_code: ErrorCode | None = None
    page_count: int = Field(ge=0)
    duration_ms: int = Field(ge=0)
    peak_rss_bytes: int | None = Field(default=None, ge=0)
    cost: MoneyDecimal = Decimal("0.000000")
    currency: CurrencyCode = "USD"
    teds_detail: TedsMetricDetail | None = None
    layout_detail: LayoutMetricDetail | None = None
    accuracy_applicable: bool = False

    @model_validator(mode="after")
    def _validate_no_truth_no_accuracy(self) -> ShadowParserSampleResult:
        if not self.has_ground_truth and self.accuracy_applicable:
            raise ValueError("unlabeled SHADOW sample must not report accuracy as applicable")
        return self


class PairedConfidenceInterval(ContractModel):
    """Company-clustered paired bootstrap confidence interval for Wave 3 metric deltas."""

    metric_name: str = Field(min_length=1)
    baseline_parser_version: str = Field(min_length=1)
    candidate_parser_version: str = Field(min_length=1)
    delta_estimate: float | None = None
    ci_lower: float | None = None
    ci_upper: float | None = None
    confidence_level: float = Field(default=0.95, gt=0.0, lt=1.0)
    resampling_unit: Literal["COMPANY"] = "COMPANY"
    company_cluster_count: int = Field(ge=0)
    bootstrap_iterations: int = Field(default=1000, ge=100)
    applicable: bool = True
    reason: str | None = None

    @model_validator(mode="after")
    def _validate_interval_bounds(self) -> PairedConfidenceInterval:
        if self.applicable:
            if (
                self.delta_estimate is None
                or self.ci_lower is None
                or self.ci_upper is None
            ):
                raise ValueError(
                    "applicable PairedConfidenceInterval requires delta_estimate, "
                    "ci_lower, and ci_upper"
                )
            if not (
                math.isfinite(self.delta_estimate)
                and math.isfinite(self.ci_lower)
                and math.isfinite(self.ci_upper)
            ):
                raise ValueError("PairedConfidenceInterval bounds must be finite")
            if not (self.ci_lower <= self.delta_estimate <= self.ci_upper):
                raise ValueError(
                    "PairedConfidenceInterval must satisfy ci_lower <= delta <= ci_upper"
                )
            if self.company_cluster_count < 1:
                raise ValueError(
                    "applicable PairedConfidenceInterval requires >= 1 company cluster"
                )
        elif not self.reason or not self.reason.strip():
            raise ValueError("non-applicable PairedConfidenceInterval must provide a reason")
        return self


class JudgeDeductionItem(ContractModel):
    """Single justified deduction emitted by blind LLM-as-a-Judge (AI design §7.1)."""

    dimension: JudgeDeductionDimension
    reason: str = Field(min_length=1)
    evidence_refs: list[OpaqueId] = Field(min_length=1)


class JudgeRubricScores(ContractModel):
    """Four 0-4 rubric dimensions yielding J = (0.40F + 0.25Cov + 0.20Conf + 0.15Clar) / 4."""

    faithfulness: int = Field(ge=0, le=4)
    coverage: int = Field(ge=0, le=4)
    conflict_handling: int = Field(ge=0, le=4)
    clarity: int = Field(ge=0, le=4)

    def weighted_score(self) -> float:
        """Compute normalized Layer 3 Judge score J in [0.0, 1.0]."""
        raw = (
            0.40 * self.faithfulness
            + 0.25 * self.coverage
            + 0.20 * self.conflict_handling
            + 0.15 * self.clarity
        ) / 4.0
        return round(raw, 5)


class JudgeEvaluationRequest(ContractModel):
    """Strict blind, non-recursive, NON_SENSITIVE-only external LLM-as-a-Judge input."""

    judge_request_id: OpaqueId
    run_id: OpaqueId
    target_call_id: OpaqueId
    target_purpose: Literal[
        ModelPurpose.CLASSIFY,
        ModelPurpose.EXTRACT,
        ModelPurpose.MAP,
    ]
    sensitivity_level: Literal[SensitivityLevel.NON_SENSITIVE] = SensitivityLevel.NON_SENSITIVE
    source_refs: list[SourceRef] = Field(min_length=1)
    blind_mode: Literal[True] = True
    candidate_alias: OpaqueId
    prompt_text: str = Field(min_length=1)
    approved_evidence: list[EvidenceRef] = Field(min_length=1)
    candidate_output: dict[str, Any] = Field(default_factory=dict)
    rubric_version: str = Field(default="rubric.v1", min_length=1)
    allow_external_egress: bool = True
    is_recursive: Literal[False] = False

    @model_validator(mode="after")
    def _validate_non_sensitive_sources(self) -> JudgeEvaluationRequest:
        if any(ref.sensitivity_level != SensitivityLevel.NON_SENSITIVE for ref in self.source_refs):
            raise ValueError(
                "External LLM-as-a-Judge strictly forbids any SENSITIVE source_ref"
            )
        return self


class JudgeEvaluationResult(ContractModel):
    """Structured rubric result matching AI design §7.1 deduction & score invariants."""

    judge_call_id: OpaqueId
    target_call_id: OpaqueId
    rubric_version: str = Field(default="rubric.v1", min_length=1)
    scores: JudgeRubricScores
    judge_score: Score01
    deductions: list[JudgeDeductionItem] = Field(default_factory=list)
    is_recursive: Literal[False] = False

    @model_validator(mode="after")
    def _validate_rubric_score_and_deductions(self) -> JudgeEvaluationResult:
        expected = self.scores.weighted_score()
        if abs(self.judge_score - expected) > 1e-4:
            raise ValueError(
                f"judge_score {self.judge_score} does not match rubric score {expected}"
            )
        deducted_dims = {item.dimension for item in self.deductions}
        score_map = {
            JudgeDeductionDimension.FAITHFULNESS: self.scores.faithfulness,
            JudgeDeductionDimension.COVERAGE: self.scores.coverage,
            JudgeDeductionDimension.CONFLICT_HANDLING: self.scores.conflict_handling,
            JudgeDeductionDimension.CLARITY: self.scores.clarity,
        }
        for dim, val in score_map.items():
            if val < 4 and dim not in deducted_dims:
                raise ValueError(
                    f"Rubric score {val} < 4 for {dim.value} requires at least one deduction entry"
                )
        return self


class QualityGateThresholds(ContractModel):
    """Numeric quality gate thresholds proposed in AI design §7.2."""

    min_total_score: float = Field(default=90.0, ge=0.0, le=100.0)
    min_schema_pass_rate: Score01 = 0.99
    min_normalized_match: Score01 = 0.95
    min_abstention_precision: Score01 = 0.99
    max_hallucination_rate: Score01 = 0.01
    min_grounding_accuracy: Score01 = 0.98
    allow_ungrounded_key_numbers: bool = False
    max_field_f1_drop_pp: float = Field(default=0.5, ge=0.0)
    max_fill_accuracy_drop_pp: float = Field(default=0.5, ge=0.0)
    max_p95_latency_ratio: float = Field(default=1.20, gt=0.0)
    max_cost_baseline_ratio: float = Field(default=1.20, gt=0.0)
    max_cost_per_package: MoneyDecimal | None = None


class QualityGatePolicy(ContractModel):
    """Server-side expanded quality gate policy (`gate_policy` JSONB, API §5.3)."""

    policy_version: str = Field(min_length=1)
    mode: GateMode = GateMode.REPORT_ONLY
    coverage_strategy: CoverageStrategy = CoverageStrategy.FULL_THREE_LAYER
    thresholds: QualityGateThresholds = Field(default_factory=QualityGateThresholds)
    min_critical_field_observations: int = Field(default=100, ge=1)
    min_abstention_observations: int = Field(default=30, ge=0)
    require_all_regression_tasks_succeeded: bool = True
    require_baseline: bool = True
    require_blind_judge_for_semantic: bool = True
    require_approved_for_enforce: bool = True
    approved_by: OpaqueId | None = None
    approved_at: datetime | None = None

    @model_validator(mode="after")
    def _validate_enforce_approval(self) -> QualityGatePolicy:
        if (
            self.mode == GateMode.ENFORCE
            and self.require_approved_for_enforce
            and (self.approved_by is None or self.approved_at is None)
        ):
            raise ValueError("ENFORCE quality gate policy requires approved_by and approved_at")
        return self


class QualityGatePriorCheck(ContractModel):
    """Prior completeness & hard safety inputs evaluated before Quality Gate release."""

    regression_tasks_all_succeeded: bool
    required_layers_present: bool
    baseline_present: bool
    blind_judge_completed: bool
    min_observed_critical_field_count: int = Field(ge=0)
    observed_abstention_count: int = Field(ge=0)
    missing_denominator_metrics: list[str] = Field(default_factory=list)
    unauthorized_egress_detected: bool = False
    critical_hallucination_detected: bool = False
    dynamic_field_misfilled: bool = False
    ungrounded_key_number_count: int = Field(default=0, ge=0)


class QualityGateVerdict(ContractModel):
    """Final Quality Gate outcome honoring strict FAIL > INSUFFICIENT > PASS precedence."""

    run_id: OpaqueId
    policy_version: str = Field(min_length=1)
    gate_mode: GateMode
    gate_status: GateStatus
    coverage_strategy: CoverageStrategy
    hard_failure_reasons: list[str] = Field(default_factory=list)
    insufficient_reasons: list[str] = Field(default_factory=list)
    threshold_failure_reasons: list[str] = Field(default_factory=list)
    can_cutover: bool = False
    evaluated_at: datetime

    @model_validator(mode="after")
    def _validate_precedence_and_cutover(self) -> QualityGateVerdict:
        has_fail = bool(self.hard_failure_reasons or self.threshold_failure_reasons)
        has_insuff = bool(self.insufficient_reasons)
        if has_fail and self.gate_status not in (
            GateStatus.FAIL,
            GateStatus.NOT_APPLICABLE,
        ):
            raise ValueError("FAIL takes precedence over INSUFFICIENT and PASS when failures exist")
        if (
            not has_fail
            and has_insuff
            and self.gate_status not in (GateStatus.INSUFFICIENT, GateStatus.NOT_APPLICABLE)
        ):
            raise ValueError("INSUFFICIENT is required when prior completeness checks fail")
        if self.gate_status == GateStatus.PASS and (has_fail or has_insuff):
            raise ValueError("PASS verdict cannot coexist with failure or insufficiency reasons")
        if self.can_cutover and (
            self.gate_mode != GateMode.ENFORCE or self.gate_status != GateStatus.PASS
        ):
            raise ValueError("can_cutover requires gate_mode=ENFORCE and gate_status=PASS")
        return self


class DeploymentVersionRef(ContractModel):
    """Immutable version bundle reference used in cutover approvals and rollbacks."""

    version_id: OpaqueId
    parser_version: str = Field(min_length=1)
    prompt_version: str = Field(min_length=1)
    model_name: str = Field(min_length=1)
    model_revision: str = Field(min_length=1)
    rule_version: str = Field(min_length=1)
    purpose: ModelPurpose
    sensitivity_scope: SensitivityLevel
    rollbackable: bool = True


class CutoverApproval(ContractModel):
    """Deployment cutover binding ENFORCE PASS offline regression report & rollback target."""

    approval_id: OpaqueId
    action: Literal[CutoverAction.PROMOTE] = CutoverAction.PROMOTE
    offline_report_task_id: OpaqueId
    source_eval_mode: Literal[LlmEvalMode.REGRESSION] = LlmEvalMode.REGRESSION
    gate_mode: Literal[GateMode.ENFORCE] = GateMode.ENFORCE
    gate_status: Literal[GateStatus.PASS] = GateStatus.PASS
    approval_audit_id: OpaqueId
    approved_by: OpaqueId
    approved_at: datetime
    candidate_version: DeploymentVersionRef
    rollback_target: DeploymentVersionRef
    reason: str | None = None

    @model_validator(mode="after")
    def _validate_rollback_target(self) -> CutoverApproval:
        if not self.rollback_target.rollbackable:
            raise ValueError("CutoverApproval requires a rollbackable rollback_target")
        if self.rollback_target.version_id == self.candidate_version.version_id:
            raise ValueError("rollback_target must differ from candidate_version")
        return self


class RollbackRequest(ContractModel):
    """Request to roll back an active version bundle to an earlier approved bundle."""

    target_version: DeploymentVersionRef
    from_version: DeploymentVersionRef
    reason_code: str = Field(min_length=1)
    trigger_source: RollbackTrigger
    approved_by: OpaqueId
    approval_audit_id: OpaqueId

    @model_validator(mode="after")
    def _validate_target(self) -> RollbackRequest:
        if not self.target_version.rollbackable:
            raise ValueError("RollbackRequest target_version must be rollbackable")
        if self.target_version.version_id == self.from_version.version_id:
            raise ValueError("RollbackRequest target_version must differ from from_version")
        return self


class RollbackRecord(ContractModel):
    """Completed rollback audit record."""

    rollback_id: OpaqueId
    action: Literal[CutoverAction.ROLLBACK] = CutoverAction.ROLLBACK
    restored_version: DeploymentVersionRef
    previous_version: DeploymentVersionRef
    approval_audit_id: OpaqueId
    executed_at: datetime
    reason_code: str = Field(min_length=1)


class LlmDashboardQuery(ContractModel):
    """Query contract for Route #58 `GET /api/v1/eval/llm-dashboard` (API §5.3 & §1)."""

    dataset_id: OpaqueId | None = None
    purpose: ModelPurpose | None = None
    eval_mode: LlmEvalMode | None = None
    parser_version: str | None = None
    prompt_version: str | None = None
    model_name: str | None = None
    gate_mode: GateMode | None = None
    coverage_strategy: CoverageStrategy | None = None
    created_from: datetime | None = None
    created_to: datetime | None = None
    sort: str | None = None
    cursor: str | None = None
    limit: int = Field(default=20, ge=1, le=100)

    @field_validator("sort")
    @classmethod
    def _validate_dashboard_sort(cls, value: str | None) -> str | None:
        if value is not None:
            resolve_sort_spec("/eval/llm-dashboard", value)
        return value

    @model_validator(mode="after")
    def _validate_time_range(self) -> LlmDashboardQuery:
        if (
            self.created_from is not None
            and self.created_to is not None
            and self.created_to < self.created_from
        ):
            raise ValueError("created_to must be >= created_from")
        return self


class LlmDashboardPoint(ContractModel):
    """Per-(run, combination_key) trend point returned by `GET /api/v1/eval/llm-dashboard`."""

    task_id: OpaqueId
    combination_key: str = Field(min_length=1)
    created_at: datetime
    dataset_id: OpaqueId | None = None
    eval_mode: LlmEvalMode
    purpose: ModelPurpose
    parser_version: str = Field(min_length=1)
    prompt_version: str = Field(min_length=1)
    model_name: str = Field(min_length=1)
    model_revision: str | None = None
    coverage_strategy: CoverageStrategy
    gate_mode: GateMode
    gate_status: GateStatus
    rule_score: Score01 | None = None
    golden_score: Score01 | None = None
    judge_score: Score01 | None = None
    total_score: float | None = Field(default=None, ge=0.0, le=100.0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    p95_ms: float | None = Field(default=None, ge=0.0)
    cost: MoneyDecimal = Decimal("0.000000")
    currency: CurrencyCode = "USD"

    @model_validator(mode="after")
    def _validate_coverage_strategy_consistency(self) -> LlmDashboardPoint:
        if self.coverage_strategy == CoverageStrategy.RULE_ONLY and (
            self.golden_score is not None or self.judge_score is not None
        ):
            raise ValueError(
                "RULE_ONLY dashboard point must have golden_score=None, judge_score=None"
            )
        if (
            self.coverage_strategy == CoverageStrategy.RULE_AND_GOLDEN
            and self.judge_score is not None
        ):
            raise ValueError("RULE_AND_GOLDEN dashboard point must have judge_score=None")
        return self


class LlmDashboardGroupSummary(ContractModel):
    """Grouped dashboard aggregation keyed by purpose, mode, coverage strategy & versions."""

    group_key: str = Field(min_length=1)
    purpose: ModelPurpose
    eval_mode: LlmEvalMode
    coverage_strategy: CoverageStrategy
    parser_version: str | None = None
    prompt_version: str | None = None
    model_name: str | None = None
    run_count: int = Field(ge=1)
    latest_total_score: float | None = Field(default=None, ge=0.0, le=100.0)
    min_total_score: float | None = Field(default=None, ge=0.0, le=100.0)
    avg_total_score: float | None = Field(default=None, ge=0.0, le=100.0)


class LlmDashboardResponse(ContractModel):
    """Paginated response payload for `GET /api/v1/eval/llm-dashboard`."""

    items: list[LlmDashboardPoint] = Field(default_factory=list)
    groups: list[LlmDashboardGroupSummary] = Field(default_factory=list)
    comparable_only: bool = True

    @model_validator(mode="after")
    def _validate_unique_run_combination_points(self) -> LlmDashboardResponse:
        seen: set[tuple[str, str]] = set()
        for pt in self.items:
            key = (pt.task_id, pt.combination_key)
            if key in seen:
                raise ValueError(
                    f"duplicate (task_id, combination_key) in dashboard response: {key!r}"
                )
            seen.add(key)
        return self


__all__ = [
    "CutoverApproval",
    "DeploymentVersionRef",
    "JudgeDeductionItem",
    "JudgeEvaluationRequest",
    "JudgeEvaluationResult",
    "JudgeRubricScores",
    "LayoutMetricDetail",
    "LlmDashboardGroupSummary",
    "LlmDashboardPoint",
    "LlmDashboardQuery",
    "LlmDashboardResponse",
    "PairedConfidenceInterval",
    "QualityGatePolicy",
    "QualityGatePriorCheck",
    "QualityGateThresholds",
    "QualityGateVerdict",
    "RollbackRecord",
    "RollbackRequest",
    "ShadowParserSampleResult",
    "ShadowSampleDecision",
    "ShadowSamplingWindow",
    "TedsMetricDetail",
]
