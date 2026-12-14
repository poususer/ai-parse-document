"""Real-time verification (EvaluationService.verify) and dual evaluation contracts."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any, Literal

from pydantic import Field, model_validator

from apd.contracts.base import (
    ContractModel,
    CurrencyCode,
    MetricValue,
    MoneyDecimal,
    OpaqueId,
    Score01,
    Sha256Hex,
)
from apd.contracts.enums import (
    AlertLevel,
    CoverageStrategy,
    ErrorScope,
    EvalDatasetKind,
    EvalDatasetStatus,
    GateMode,
    GateStatus,
    LlmEvalMode,
    ModelPurpose,
    ParserEvalMode,
    SensitivityLevel,
    TaskKind,
    TaskStatus,
)
from apd.contracts.errors import ErrorCode, ErrorItem
from apd.contracts.quality import (
    JudgeEvaluationResult,
    LayoutMetricDetail,
    PairedConfidenceInterval,
    QualityGateVerdict,
    ShadowSamplingWindow,
    TedsMetricDetail,
)


class QualityCheckItem(ContractModel):
    """Single deterministic quality check outcome produced by EvaluationService.verify."""

    check_name: str = Field(min_length=1)
    scope: ErrorScope
    ref_id: str = Field(min_length=1)
    field_path: str | None = None
    alert_level: AlertLevel
    passed: bool
    code: ErrorCode | None = None
    reason: str | None = None


class FieldQualityResult(ContractModel):
    """Per-field quality verification outcome."""

    field_id: str = Field(min_length=1)
    confidence_score: Score01
    alert_level: AlertLevel
    checks: list[QualityCheckItem] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)


class TaskQuality(ContractModel):
    """Output contract for EvaluationService.verify (deterministic local verification)."""

    task_trust_score: Score01
    has_red_alerts: bool
    field_qualities: list[FieldQualityResult] = Field(default_factory=list)
    checks: list[QualityCheckItem] = Field(default_factory=list)
    missing_required: list[str] = Field(default_factory=list)
    uncovered_documents: list[str] = Field(default_factory=list)
    errors: list[ErrorItem] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_red_alert_propagation(self) -> TaskQuality:
        any_red = any(
            fq.alert_level == AlertLevel.RED for fq in self.field_qualities
        ) or any(chk.alert_level == AlertLevel.RED for chk in self.checks)
        if any_red and not self.has_red_alerts:
            raise ValueError("has_red_alerts must be True whenever any RED alert exists")
        return self


class EvalBudget(ContractModel):
    """Budget guardrails for parser or LLM evaluation runs."""

    max_cost: MoneyDecimal | None = None
    currency: CurrencyCode = "USD"
    max_pages: int | None = Field(default=None, ge=1)
    max_calls: int | None = Field(default=None, ge=1)


class FixedPipelineConfig(ContractModel):
    """Frozen downstream configuration for Parser Evaluation (API design §5.2)."""

    prompt_version: str = Field(min_length=1)
    model_name: str = Field(min_length=1)
    model_revision: str = Field(min_length=1)
    template_id: OpaqueId
    rule_version: str = Field(min_length=1)
    as_of_date: date
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)


class LlmMatrixItem(ContractModel):
    """Single combination in an LLM Evaluation matrix (API design §5.3)."""

    parser_version: str = Field(min_length=1)
    prompt_version: str = Field(min_length=1)
    model_name: str = Field(min_length=1)
    model_revision: str | None = None
    purpose: ModelPurpose
    parameters: dict[str, Any] = Field(default_factory=dict)


class EvalDatasetRef(ContractModel):
    """Immutable reference to an evaluation dataset."""

    dataset_id: OpaqueId
    dataset_key: OpaqueId
    version_no: int = Field(ge=1)
    kind: EvalDatasetKind
    status: EvalDatasetStatus
    manifest_hash: Sha256Hex
    sample_count: int = Field(ge=0)
    sensitivity_level: SensitivityLevel


class EvalRequest(ContractModel):
    """Input contract for EvaluationService.run."""

    eval_kind: Literal[TaskKind.PARSER_EVAL, TaskKind.LLM_EVAL]
    dataset: EvalDatasetRef | None = None
    parser_eval_mode: ParserEvalMode | None = None
    llm_eval_mode: LlmEvalMode | None = None
    parser_versions: list[str] = Field(default_factory=list)
    fixed_pipeline: FixedPipelineConfig | None = None
    matrix: list[LlmMatrixItem] = Field(default_factory=list)
    baseline_run_id: OpaqueId | None = None
    gate_policy_version: str = Field(default="wave1-report-only@1", min_length=1)
    gate_mode: GateMode = GateMode.REPORT_ONLY
    coverage_strategy: CoverageStrategy | None = None
    shadow_window: ShadowSamplingWindow | None = None
    allow_external_judge: bool = False
    budget: EvalBudget = Field(default_factory=EvalBudget)

    @model_validator(mode="after")
    def _validate_eval_request(self) -> EvalRequest:
        if self.eval_kind == TaskKind.PARSER_EVAL:
            if self.parser_eval_mode is None:
                raise ValueError("PARSER_EVAL requires parser_eval_mode")
            if not self.parser_versions:
                raise ValueError("PARSER_EVAL requires at least one parser_version")
            if self.fixed_pipeline is None:
                raise ValueError("PARSER_EVAL requires fixed_pipeline")
            if self.parser_eval_mode == ParserEvalMode.BENCHMARK:
                if self.dataset is None or self.dataset.status != EvalDatasetStatus.FROZEN:
                    raise ValueError("PARSER_EVAL BENCHMARK requires a FROZEN dataset")
                if self.dataset.sensitivity_level != SensitivityLevel.NON_SENSITIVE:
                    raise ValueError("PARSER_EVAL BENCHMARK requires NON_SENSITIVE dataset")
            elif self.shadow_window is not None:
                if self.dataset is not None and (
                    self.dataset.sensitivity_level != SensitivityLevel.NON_SENSITIVE
                ):
                    raise ValueError("PARSER_EVAL SHADOW requires NON_SENSITIVE dataset")
                if not self.shadow_window.enabled or self.shadow_window.kill_switch_triggered:
                    raise ValueError("SHADOW evaluation requires an active shadow_window")
        else:
            if self.llm_eval_mode is None:
                raise ValueError("LLM_EVAL requires llm_eval_mode")
            if not self.matrix:
                raise ValueError("LLM_EVAL requires a non-empty matrix")
            purposes = {item.purpose for item in self.matrix}
            if len(purposes) != 1:
                raise ValueError("LLM_EVAL matrix must contain a single ModelPurpose")
            if self.llm_eval_mode == LlmEvalMode.REGRESSION and (
                self.dataset is None or self.dataset.status != EvalDatasetStatus.FROZEN
            ):
                raise ValueError("LLM_EVAL REGRESSION requires a FROZEN dataset")
            if (
                self.allow_external_judge
                and self.dataset is not None
                and self.dataset.sensitivity_level != SensitivityLevel.NON_SENSITIVE
            ):
                raise ValueError("External LLM-as-a-Judge requires NON_SENSITIVE dataset")
        return self


class EvalCoverage(ContractModel):
    """Evaluation sample coverage counters."""

    attempted: int = Field(ge=0)
    paired: int = Field(ge=0)
    failed: int = Field(ge=0)


class ParserEvalItem(ContractModel):
    """Aggregated metrics for one parser_version in a Parser Evaluation run."""

    parser_version: str = Field(min_length=1)
    cer: MetricValue | None = None
    wer: MetricValue | None = None
    numeric_exact: MetricValue | None = None
    teds: MetricValue | None = None
    cell_accuracy: MetricValue | None = None
    layout_f1: MetricValue | None = None
    reading_order: MetricValue | None = None
    header_footer_f1: MetricValue | None = None
    continuation_f1: MetricValue | None = None
    field_f1: MetricValue | None = None
    fill_accuracy: MetricValue | None = None
    page_p50_ms: float | None = Field(default=None, ge=0.0)
    page_p95_ms: float | None = Field(default=None, ge=0.0)
    peak_rss_bytes: int | None = Field(default=None, ge=0)
    cost_per_page: MoneyDecimal | None = None
    total_cost: MoneyDecimal = Decimal("0.000000")
    currency: CurrencyCode = "USD"
    teds_detail: TedsMetricDetail | None = None
    layout_detail: LayoutMetricDetail | None = None
    paired_ci: list[PairedConfidenceInterval] = Field(default_factory=list)


class LlmEvalItem(ContractModel):
    """Aggregated metrics for one matrix combination in an LLM Evaluation run."""

    combination_key: str = Field(min_length=1)
    parser_version: str = Field(min_length=1)
    prompt_version: str = Field(min_length=1)
    model_name: str = Field(min_length=1)
    purpose: ModelPurpose
    rule_score: Score01 | None = None
    golden_score: Score01 | None = None
    judge_score: Score01 | None = None
    total_score: float | None = Field(default=None, ge=0.0, le=100.0)
    exact_match: MetricValue | None = None
    normalized_match: MetricValue | None = None
    abstention_precision: MetricValue | None = None
    hallucination_rate: MetricValue | None = None
    grounding_accuracy: MetricValue | None = None
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    p95_ms: float | None = Field(default=None, ge=0.0)
    cost: MoneyDecimal = Decimal("0.000000")
    currency: CurrencyCode = "USD"
    gate_status: GateStatus = GateStatus.NOT_APPLICABLE
    coverage_strategy: CoverageStrategy | None = None
    judge_details: list[JudgeEvaluationResult] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)


class EvalReport(ContractModel):
    """Output contract for EvaluationService.run."""

    task_id: OpaqueId
    eval_kind: Literal[TaskKind.PARSER_EVAL, TaskKind.LLM_EVAL]
    status: TaskStatus
    gate_mode: GateMode = GateMode.REPORT_ONLY
    gate_status: GateStatus = GateStatus.NOT_APPLICABLE
    coverage_strategy: CoverageStrategy | None = None
    total_score: float | None = Field(default=None, ge=0.0, le=100.0)
    coverage: EvalCoverage
    parser_items: list[ParserEvalItem] = Field(default_factory=list)
    llm_items: list[LlmEvalItem] = Field(default_factory=list)
    paired_delta: dict[str, float | None] = Field(default_factory=dict)
    paired_ci: list[PairedConfidenceInterval] = Field(default_factory=list)
    gate_verdict: QualityGateVerdict | None = None
    total_cost: MoneyDecimal = Decimal("0.000000")
    currency: CurrencyCode = "USD"
    reasons: list[str] = Field(default_factory=list)
    errors: list[ErrorItem] = Field(default_factory=list)
