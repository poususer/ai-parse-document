"""API §5 request/response schemas and controlled gold manifest contracts."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import Field

from apd.contracts import (
    ContractModel,
    CurrencyCode,
    EvalBudget,
    EvalCoverage,
    EvalDatasetKind,
    EvalDatasetStatus,
    EvalSplit,
    FixedPipelineConfig,
    GateMode,
    GateStatus,
    LlmEvalMode,
    LlmMatrixItem,
    ModelPurpose,
    MoneyDecimal,
    OpaqueId,
    ParserEvalMode,
    QualityGateVerdict,
    SensitivityLevel,
    Sha256Hex,
    TaskStage,
    TaskStatus,
    ValueSourceTier,
)
from apd.contracts.errors import ErrorCode, ErrorItem


class AllowedEvidenceItem(ContractModel):
    """Single allowed citation target in a GOLDEN evaluation sample."""

    doc_id: OpaqueId
    page: int = Field(ge=1)
    element_id: OpaqueId | None = None
    snippet: str | None = None


class EvalGoldManifest(ContractModel):
    """Controlled gold answer payload stored in `eval-assets` (`gold_object_id`)."""

    fields: dict[str, Any] = Field(default_factory=dict)
    expected_nulls: list[str] = Field(default_factory=list)
    tiers: dict[str, ValueSourceTier] = Field(default_factory=dict)
    pdf_fields: dict[str, str] = Field(default_factory=dict)
    required_evidence: dict[str, list[tuple[str, int]]] = Field(default_factory=dict)
    allowed_evidence: dict[str, list[AllowedEvidenceItem]] = Field(default_factory=dict)
    transcript: str | None = None
    numeric_tokens: dict[str, str] = Field(default_factory=dict)
    gold_pdf_object_id: OpaqueId | None = None
    gold_pdf_sha256: Sha256Hex | None = None

    def merged_fields(self) -> dict[str, Any]:
        """Return canonical business fields merged with explicit expected_nulls as None."""
        merged = dict(self.fields)
        for path in self.expected_nulls:
            merged.setdefault(path, None)
        return merged


class CreateEvalDatasetRequest(ContractModel):
    """`POST /eval/datasets` payload."""

    dataset_key: OpaqueId
    kind: EvalDatasetKind


class EvalDatasetSummary(ContractModel):
    """Dataset summary returned by dataset create/list/freeze endpoints."""

    dataset_id: OpaqueId
    dataset_key: OpaqueId
    version_no: int = Field(ge=1)
    kind: EvalDatasetKind
    status: EvalDatasetStatus
    sample_count: int = Field(ge=0)
    sensitivity_level: SensitivityLevel | None = None
    manifest_hash: Sha256Hex | None = None
    frozen_at: datetime | None = None
    created_at: datetime | None = None


class EvalSampleMetadataRequest(ContractModel):
    """JSON `metadata` part of `POST` / `PUT /eval/datasets/{dataset_id}/samples`."""

    sample_ref: OpaqueId
    batch_id: OpaqueId | None = None
    input_object_id: OpaqueId | None = None
    template_id: OpaqueId | None = None
    split: EvalSplit = EvalSplit.HOLDOUT
    redacted_copy: bool | None = None
    tags: dict[str, Any] = Field(default_factory=dict)


class PatchEvalSampleRequest(ContractModel):
    """JSON `PATCH /eval/datasets/{dataset_id}/samples/{sample_id}` or `metadata` update."""

    sample_ref: OpaqueId | None = None
    template_id: OpaqueId | None = None
    split: EvalSplit | None = None
    redacted_copy: bool | None = None
    tags: dict[str, Any] | None = None


class EvalSampleCreatedData(ContractModel):
    """`POST` / `PUT` / `PATCH /eval/datasets/{dataset_id}/samples` response payload."""

    sample_id: OpaqueId
    sample_ref: OpaqueId
    sample_hash: Sha256Hex
    sensitivity_level: SensitivityLevel
    has_gold: bool
    has_gold_pdf: bool = False
    redacted_copy: bool = False
    release_status: str = "NOT_REQUIRED"


class EvalSampleListItem(ContractModel):
    """Desensitized sample item returned by `GET /eval/datasets/{dataset_id}/samples`."""

    sample_id: OpaqueId
    sample_ref: OpaqueId
    sensitivity_level: SensitivityLevel
    split: EvalSplit
    template_id: OpaqueId | None = None
    batch_id: OpaqueId | None = None
    release_audit_id: OpaqueId | None = None
    tags: dict[str, Any] = Field(default_factory=dict)
    has_gold: bool
    has_gold_pdf: bool = False
    redacted_copy: bool = False
    release_decision: str | None = None
    release_status: str = "NOT_REQUIRED"
    sample_hash: Sha256Hex
    created_at: datetime


class EvalReleaseQueueItem(ContractModel):
    """Desensitized sample item returned by `GET /eval/release-queue`."""

    dataset_id: OpaqueId
    dataset_key: OpaqueId
    dataset_version_no: int = Field(ge=1)
    dataset_status: EvalDatasetStatus
    sample_id: OpaqueId
    sample_ref: OpaqueId
    sensitivity_level: SensitivityLevel
    split: EvalSplit
    template_id: OpaqueId | None = None
    batch_id: OpaqueId | None = None
    release_audit_id: OpaqueId | None = None
    tags: dict[str, Any] = Field(default_factory=dict)
    has_gold: bool
    has_gold_pdf: bool = False
    redacted_copy: bool = True
    release_decision: str | None = None
    release_status: str = "PENDING"
    can_review: bool = False
    sample_hash: Sha256Hex
    created_at: datetime


class DeleteEvalSampleData(ContractModel):
    """`DELETE /eval/datasets/{dataset_id}/samples/{sample_id}` response payload."""

    deleted: bool = True
    sample_id: OpaqueId
    dataset_id: OpaqueId
    previous_release_decision: str | None = None


class ReleaseSampleRequest(ContractModel):
    """`POST /eval/datasets/{dataset_id}/samples/{sample_id}/release` payload."""

    decision: Literal["APPROVE", "REJECT"]
    reason: str = Field(min_length=1)


class ReleaseSampleData(ContractModel):
    """Response for `POST /eval/datasets/{dataset_id}/samples/{sample_id}/release`."""

    sample_id: OpaqueId
    decision: Literal["APPROVE", "REJECT"]
    release_audit_id: OpaqueId


class FreezeDatasetRequest(ContractModel):
    """`POST /eval/datasets/{dataset_id}/freeze` payload."""

    expected_sample_count: int | None = Field(default=None, ge=1)


class CreateParserEvalRunRequest(ContractModel):
    """`POST /eval/parser-runs` payload."""

    mode: ParserEvalMode
    dataset_id: OpaqueId
    parser_versions: list[str] = Field(min_length=1)
    fixed_pipeline: FixedPipelineConfig
    budget: EvalBudget = Field(default_factory=EvalBudget)
    gate_policy: str = Field(default="wave2-report-only@1", min_length=1)


class ParserEvalRunCreatedData(ContractModel):
    """`POST /eval/parser-runs` 202 response payload."""

    task_id: OpaqueId
    status: TaskStatus
    mode: ParserEvalMode


class ParserEvalRunListItem(ContractModel):
    """`GET /eval/parser-runs` item."""

    task_id: OpaqueId
    mode: ParserEvalMode
    dataset_id: OpaqueId
    status: TaskStatus
    parser_versions: list[str]
    created_at: datetime


class ParserEvalRunDetailData(ContractModel):
    """`GET /eval/parser-runs/{task_id}` detail response."""

    task_id: OpaqueId
    status: TaskStatus
    stage: TaskStage
    mode: ParserEvalMode
    dataset_id: OpaqueId
    parser_versions: list[str]
    fixed_pipeline: dict[str, Any]
    budget: dict[str, Any]
    completed_units: int = Field(ge=0)
    total_units: int = Field(ge=0)
    errors: list[ErrorItem] = Field(default_factory=list)


class ParserReportItemView(ContractModel):
    """Flattened + detailed per-parser benchmark item matching API §5.2."""

    parser_version: str
    cer: float | None = None
    wer: float | None = None
    numeric_exact: float | None = None
    teds: float | None = None
    cell_accuracy: float | None = None
    layout_f1: float | None = None
    reading_order: float | None = None
    header_footer_f1: float | None = None
    continuation_f1: float | None = None
    field_f1: float | None = None
    fill_accuracy: float | None = None
    non_null_fill_accuracy: float | None = None
    page_p50_ms: float | None = None
    page_p95_ms: float | None = None
    peak_rss_bytes: int | None = None
    cost_per_page: MoneyDecimal = Decimal("0.000000")
    total_cost: MoneyDecimal = Decimal("0.000000")
    currency: CurrencyCode = "USD"
    metrics_detail: dict[str, Any] = Field(default_factory=dict)


class ParserEvalReportData(ContractModel):
    """`GET /eval/parser-runs/{task_id}/report` response."""

    task_id: OpaqueId
    mode: ParserEvalMode
    status: TaskStatus
    gate_mode: GateMode = GateMode.REPORT_ONLY
    gate_status: GateStatus = GateStatus.NOT_APPLICABLE
    coverage: EvalCoverage
    items: list[ParserReportItemView] = Field(default_factory=list)
    paired_delta: dict[str, float | None] = Field(default_factory=dict)
    total_cost: MoneyDecimal = Decimal("0.000000")
    currency: CurrencyCode = "USD"
    reasons: list[str] = Field(default_factory=list)


class ParserEvalMetricItem(ContractModel):
    """`GET /eval/parser-runs/{task_id}/metrics` per-sample item."""

    metric_id: OpaqueId
    sample_id: OpaqueId
    parser_version: str
    ir_object_id: OpaqueId | None = None
    metrics: dict[str, Any] = Field(default_factory=dict)
    page_count: int = Field(ge=0)
    duration_ms: int = Field(ge=0)
    peak_rss_bytes: int | None = None
    cost: MoneyDecimal | None = None
    currency: CurrencyCode | None = None
    error_code: ErrorCode | None = None
    created_at: datetime


class CreateLlmEvalRunRequest(ContractModel):
    """`POST /eval/llm-runs` payload."""

    mode: LlmEvalMode
    dataset_id: OpaqueId | None = None
    baseline_run_id: OpaqueId | None = None
    matrix: list[LlmMatrixItem] = Field(min_length=1)
    gate_policy: str = Field(default="wave2-report-only@1", min_length=1)
    budget: EvalBudget = Field(default_factory=EvalBudget)
    allow_external_judge: bool = False
    as_of_date: date | None = None


class LlmEvalRunCreatedData(ContractModel):
    """`POST /eval/llm-runs` 202 response payload."""

    task_id: OpaqueId
    status: TaskStatus
    gate_status: GateStatus


class LlmEvalRunListItem(ContractModel):
    """`GET /eval/llm-runs` item."""

    task_id: OpaqueId
    mode: LlmEvalMode
    dataset_id: OpaqueId | None = None
    baseline_run_id: OpaqueId | None = None
    status: TaskStatus
    total_score: float | None = None
    gate_status: GateStatus
    gate_mode: GateMode = GateMode.REPORT_ONLY
    created_at: datetime


class LlmEvalRunDetailData(ContractModel):
    """`GET /eval/llm-runs/{task_id}` detail response."""

    task_id: OpaqueId
    status: TaskStatus
    stage: TaskStage
    mode: LlmEvalMode
    dataset_id: OpaqueId | None = None
    baseline_run_id: OpaqueId | None = None
    matrix: list[dict[str, Any]]
    gate_policy: dict[str, Any]
    gate_mode: GateMode = GateMode.REPORT_ONLY
    gate_status: GateStatus
    total_score: float | None = None
    completed_units: int = Field(ge=0)
    total_units: int = Field(ge=0)
    errors: list[ErrorItem] = Field(default_factory=list)


class LlmReportItemView(ContractModel):
    """Per-combination item inside `GET /eval/llm-runs/{task_id}/report`."""

    combination_key: str
    parser_version: str
    prompt_version: str
    model_name: str
    purpose: ModelPurpose
    rule_score: float | None = None
    golden_score: float | None = None
    judge_score: float | None = None
    total_score: float | None = None
    exact_match: float | None = None
    normalized_match: float | None = None
    abstention_precision: float | None = None
    hallucination_rate: float | None = None
    grounding_accuracy: float | None = None
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    p95_ms: float | None = None
    cost: MoneyDecimal = Decimal("0.000000")
    currency: CurrencyCode = "USD"
    gate_status: GateStatus = GateStatus.NOT_APPLICABLE
    reasons: list[str] = Field(default_factory=list)
    metrics_detail: dict[str, Any] = Field(default_factory=dict)


class LlmEvalReportData(ContractModel):
    """`GET /eval/llm-runs/{task_id}/report` response."""

    task_id: OpaqueId
    mode: LlmEvalMode
    status: TaskStatus
    gate_mode: GateMode = GateMode.REPORT_ONLY
    gate_status: GateStatus
    gate_policy: dict[str, Any] = Field(default_factory=dict)
    total_score: float | None = None
    baseline_run_id: OpaqueId | None = None
    baseline_delta: dict[str, float | None] = Field(default_factory=dict)
    coverage: EvalCoverage
    total_cost: MoneyDecimal = Decimal("0.000000")
    currency: CurrencyCode = "USD"
    purpose_breakdown: dict[str, Any] = Field(default_factory=dict)
    items: list[LlmReportItemView] = Field(default_factory=list)
    gate_verdict: QualityGateVerdict | None = None
    reasons: list[str] = Field(default_factory=list)


class LlmEvalScoreItem(ContractModel):
    """`GET /eval/llm-runs/{task_id}/scores` item (desensitized by default)."""

    score_id: OpaqueId
    sample_id: OpaqueId | None = None
    call_id: OpaqueId
    judge_call_id: OpaqueId | None = None
    combination_key: str
    purpose: ModelPurpose | None = None
    rule_score: float
    golden_score: float | None = None
    judge_score: float | None = None
    total_score: float | None = None
    details: dict[str, Any] = Field(default_factory=dict)
    error_code: ErrorCode | None = None
    created_at: datetime


__all__ = [
    "AllowedEvidenceItem",
    "CreateEvalDatasetRequest",
    "CreateLlmEvalRunRequest",
    "CreateParserEvalRunRequest",
    "EvalDatasetSummary",
    "EvalGoldManifest",
    "EvalSampleCreatedData",
    "EvalSampleListItem",
    "EvalSampleMetadataRequest",
    "FreezeDatasetRequest",
    "LlmEvalReportData",
    "LlmEvalRunCreatedData",
    "LlmEvalRunDetailData",
    "LlmEvalRunListItem",
    "LlmEvalScoreItem",
    "LlmReportItemView",
    "ParserEvalMetricItem",
    "ParserEvalReportData",
    "ParserEvalRunCreatedData",
    "ParserEvalRunDetailData",
    "ParserEvalRunListItem",
    "ParserReportItemView",
    "ReleaseSampleData",
    "ReleaseSampleRequest",
]
