"""Port Protocols (9 domain ports + 2 storage repository ports)."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Protocol, runtime_checkable

from apd.contracts.api import UserPrincipal
from apd.contracts.evaluation import EvalReport, EvalRequest, TaskQuality
from apd.contracts.feedback import (
    FeedbackExportBatch,
    FeedbackReviewRequest,
    FeedbackReviewResult,
    SftExportManifest,
    SftJsonlRecord,
    SftSampleProvenance,
)
from apd.contracts.model import ModelRequest, ModelResult
from apd.contracts.parsing import ExpandLimits, ParseIR, ParseRequest
from apd.contracts.pdf import RenderResult
from apd.contracts.profile import BaseProfile, ProfileRequest, RuleSnapshot
from apd.contracts.quality import (
    CutoverApproval,
    JudgeEvaluationRequest,
    JudgeEvaluationResult,
    LayoutMetricDetail,
    LlmDashboardQuery,
    LlmDashboardResponse,
    PairedConfidenceInterval,
    QualityGatePolicy,
    QualityGatePriorCheck,
    QualityGateVerdict,
    RollbackRecord,
    RollbackRequest,
    ShadowParserSampleResult,
    ShadowSampleDecision,
    ShadowSamplingWindow,
    TedsMetricDetail,
)
from apd.contracts.refs import ChildRef, IRRef, SourceRef, TemplateSource
from apd.contracts.tasks import TaskEvent, TaskSnapshot
from apd.contracts.templates import FillPlan, TaskContext, TemplateSchema


@runtime_checkable
class PackageExpander(Protocol):
    """Port 1: Archive/email expansion boundary (Wave 1 returns UPLOAD_FORMAT)."""

    def expand(
        self,
        source_ref: SourceRef,
        kind: str,
        limits: ExpandLimits,
    ) -> list[ChildRef]:
        """Expand a container object into child refs within strict safety limits."""
        ...


@runtime_checkable
class ParserAdapter(Protocol):
    """Port 2: Dual-track document parser outputting Canonical Parse IR (ir.v1)."""

    def parse(self, request: ParseRequest) -> ParseIR:
        """Parse a document into cleaned ir.v1 with mutually exclusive page sets."""
        ...


@runtime_checkable
class ModelGateway(Protocol):
    """Port 3: Governed LLM gateway with strict schema and PII masking."""

    def invoke(self, request: ModelRequest) -> ModelResult:
        """Invoke an authorized model under budget, schema, and egress policy."""
        ...


@runtime_checkable
class ProfileService(Protocol):
    """Port 4: Entity resolution, authority fusion, and static BaseProfile builder."""

    def materialize(self, request: ProfileRequest) -> BaseProfile:
        """Materialize static BASE profile fields, provenance, and conflicts."""
        ...


@runtime_checkable
class TemplateRegistry(Protocol):
    """Ports 5 & 6: Blank template inspection and memory-only FillPlan projection."""

    def inspect(self, source: TemplateSource) -> TemplateSchema:
        """Inspect blank template AcroForm tree and widgets or register overlay mode."""
        ...

    def resolve(
        self,
        schema: TemplateSchema,
        base_profile: BaseProfile,
        task_context: TaskContext,
        rules: RuleSnapshot,
        as_of_date: date,
        defaults_applied: bool = False,
    ) -> FillPlan:
        """Resolve a memory-only FillPlan projection from static BASE + TaskContext."""
        ...


@runtime_checkable
class PdfEngine(Protocol):
    """Port 7: PDF form filling and independent reopen/appearance/pixel verification."""

    def render(self, source: TemplateSource, fill_plan: FillPlan) -> RenderResult:
        """Render target PDF and verify /V, /AP, glyphs, and clipping."""
        ...


@runtime_checkable
class EvaluationService(Protocol):
    """Ports 8 & 9: Synchronous deterministic verify and offline/online dual evaluation."""

    def verify(
        self,
        fill_plan: FillPlan,
        render_result: RenderResult,
        task_context: TaskContext,
        ir_refs: list[IRRef],
    ) -> TaskQuality:
        """Run deterministic local quality checks on every FILL task."""
        ...

    def run(self, request: EvalRequest) -> EvalReport:
        """Execute parser benchmark/shadow or LLM regression/online evaluation."""
        ...


@runtime_checkable
class TaskStore(Protocol):
    """Transactional task outbox/lease repository port (CHG-20261212-001 §1.2)."""

    def enqueue(self, snapshot: TaskSnapshot, events: list[TaskEvent]) -> TaskSnapshot:
        """Persist initial queued task and outbox events in one transaction."""
        ...

    def claim(
        self,
        task_id: str,
        lease_owner: str,
        lease_until: datetime,
    ) -> TaskSnapshot | None:
        """Atomically claim a queued/due task and increment attempt/revision."""
        ...

    def renew(
        self,
        task_id: str,
        lease_owner: str,
        revision: int,
        lease_until: datetime,
    ) -> bool:
        """Renew an active lease matching task state, owner, and revision."""
        ...

    def commit(
        self,
        snapshot: TaskSnapshot,
        events: list[TaskEvent],
        *,
        expected_revision: int,
        lease_owner: str,
    ) -> TaskSnapshot:
        """Commit updated task state and ordered events if lease and revision match."""
        ...

    def replay(self, task_id: str, after_event_id: int = 0) -> list[TaskEvent]:
        """Replay ordered task events strictly after after_event_id."""
        ...


@runtime_checkable
class ObjectStore(Protocol):
    """Verified immutable object repository port (CHG-20261212-001 §1.2)."""

    def put_verified(
        self,
        ref: SourceRef,
        data: bytes,
        *,
        expected_sha256: str | None = None,
    ) -> SourceRef:
        """Store object bytes after verifying length and SHA-256 digest."""
        ...

    def open_version(self, ref: SourceRef) -> bytes:
        """Read verified bytes for a pinned SourceRef version."""
        ...

    def delete_unreferenced(self, candidates: list[SourceRef]) -> dict[str, Any]:
        """Safely delete unreferenced orphan object versions and report summary."""
        ...


@runtime_checkable
class ShadowEvalService(Protocol):
    """Wave 3 W31 port: NON_SENSITIVE shadow sampling, TEDS/IoU layout & paired CI."""

    def sample(
        self,
        window: ShadowSamplingWindow,
        batch_id: str,
        source_refs: list[SourceRef],
    ) -> list[ShadowSampleDecision]:
        """Deterministically sample NON_SENSITIVE batches within window & budget limits."""
        ...

    def score_layout_and_tables(
        self,
        predicted: ParseIR,
        reference: ParseIR | None = None,
    ) -> tuple[TedsMetricDetail, LayoutMetricDetail]:
        """Compute structure/content TEDS, cell accuracy, IoU>=0.5 F1, reading order & links."""
        ...

    def compute_paired_ci(
        self,
        baseline_results: list[ShadowParserSampleResult],
        candidate_results: list[ShadowParserSampleResult],
        *,
        metric_name: str,
        bootstrap_iterations: int = 1000,
    ) -> PairedConfidenceInterval:
        """Compute company-clustered paired bootstrap CI keeping failures in denominators."""
        ...


@runtime_checkable
class QualityGateService(Protocol):
    """Wave 3 W32 port: Blind NON_SENSITIVE Judge, Quality Gate, Cutover & Rollback."""

    def evaluate_judge(self, request: JudgeEvaluationRequest) -> JudgeEvaluationResult:
        """Execute blind, non-recursive external LLM-as-a-Judge on NON_SENSITIVE input."""
        ...

    def evaluate_gate(
        self,
        report: EvalReport,
        policy: QualityGatePolicy,
        prior_check: QualityGatePriorCheck,
        *,
        baseline: EvalReport | None = None,
    ) -> QualityGateVerdict:
        """Evaluate FAIL > INSUFFICIENT > PASS gate verdict under server policy."""
        ...

    def approve_cutover(self, approval: CutoverApproval) -> CutoverApproval:
        """Bind an ENFORCE PASS offline regression report and rollback target for promotion."""
        ...

    def execute_rollback(self, request: RollbackRequest) -> RollbackRecord:
        """Roll back to a previously approved rollbackable version bundle."""
        ...


@runtime_checkable
class LlmDashboardService(Protocol):
    """Wave 3 W33 port: Route #58 `/api/v1/eval/llm-dashboard` query and grouping."""

    def query_dashboard(
        self,
        principal: UserPrincipal,
        query: LlmDashboardQuery,
    ) -> LlmDashboardResponse:
        """Return trend points & comparable strategy groups for authorized callers."""
        ...


@runtime_checkable
class FeedbackService(Protocol):
    """Wave 3 W34 port: Independent offline correction approval & draft/SFT JSONL export."""

    def review(self, request: FeedbackReviewRequest) -> FeedbackReviewResult:
        """Record an independent REVIEWER decision (reviewer != actor) with audit linkage."""
        ...

    def export_feedback(
        self,
        approved_reviews: list[FeedbackReviewResult],
        *,
        holdout_company_ids: list[str],
        base_rule_version: str,
        dataset_key: str,
    ) -> FeedbackExportBatch:
        """Idempotently emit de-valued rule drafts & GOLDEN sample drafts without publishing."""
        ...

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
        """Validate holdout isolation and emit controlled SFT/LoRA JSONL manifest metadata."""
        ...
