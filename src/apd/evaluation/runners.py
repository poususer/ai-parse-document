"""Worker-side runners for PARSER_EVAL (end-to-end gold_pdf benchmark) and LLM_EVAL (3D)."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy.orm import Session, sessionmaker

from apd.contracts import (
    ApdContractError,
    AuditAction,
    CoverageStrategy,
    DefaultRuleSpec,
    ErrorCode,
    ErrorEventData,
    ErrorItem,
    ErrorScope,
    EvalBudget,
    EvalCoverage,
    EvalProgressEventData,
    EvalReport,
    EvidenceRef,
    FixedPipelineConfig,
    GateMode,
    GateStatus,
    IRRef,
    JudgeEvaluationRequest,
    JudgeEvaluationResult,
    LlmEvalItem,
    LlmEvalMode,
    LlmMatrixItem,
    MappingStatus,
    MaskingMode,
    MetricValue,
    ModelBudget,
    ModelGateway,
    ModelPurpose,
    ModelRequest,
    ModelResult,
    ObjectPurpose,
    ObjectStore,
    ParseIR,
    ParserAdapter,
    ParseRequest,
    ParserEvalItem,
    ParserEvalMode,
    ParseRoute,
    PdfEngine,
    ProfileRequest,
    QualityGatePolicy,
    QualityGatePriorCheck,
    RuleSnapshot,
    SensitivityLevel,
    SourceRef,
    StorageBucket,
    TaskContext,
    TaskEventData,
    TaskKind,
    TaskSnapshot,
    TaskStage,
    TaskStatus,
    TemplateFieldMapping,
    TemplateFieldSpec,
    TemplateMode,
    TemplateRegistry,
    TemplateSchema,
    TemplateSource,
    TemplateStatus,
    ValueSourceTier,
    WidgetSpec,
)
from apd.contracts.templates import AdHocFieldSpec
from apd.evaluation.dataset import EvalSampleSpec
from apd.evaluation.gold_pdf import compare_render_with_gold_pdf
from apd.evaluation.metrics import (
    LlmSampleOutcome,
    ParserSampleOutcome,
    aggregate_llm_metrics,
    aggregate_parser_metrics,
    compute_llm_total_score,
    compute_online_rule_breakdown,
    evaluate_llm_prediction_against_sample,
)
from apd.evaluation.online import _ensure_prompt_row, _ensure_trace_object
from apd.evaluation.schemas import (
    EvalGoldManifest,
    LlmEvalReportData,
    LlmReportItemView,
    ParserEvalReportData,
    ParserReportItemView,
)
from apd.evaluation.service import LocalEvaluationService, _is_external_parser
from apd.parsing import LocalParserAdapter
from apd.pdf import LocalPdfEngine
from apd.policy import enforce_eval_judge_egress
from apd.profiles import DefaultProfileService, InMemoryCompanyDirectory, InMemoryIRStore

if TYPE_CHECKING:
    from apd.quality import LocalQualityGateService
from apd.storage import (
    AuditLogRepository,
    PostgresTaskStore,
    build_eval_run_key,
    bytes32_to_hex,
    hex_to_bytes32,
    session_scope,
    sha256_hex,
)
from apd.storage.models import (
    DocumentModel,
    EvalDatasetModel,
    EvalSampleModel,
    FieldDefinitionModel,
    FormTemplateModel,
    LlmEvalRunModel,
    LlmEvalScoreModel,
    ModelCallModel,
    ObjectModel,
    ParserEvalMetricModel,
    ParserEvalRunModel,
    RuleSetModel,
    TaskModel,
    TemplateFieldModel,
    TemplateMappingModel,
)
from apd.tasks.engine import TaskLeaseSession
from apd.templates import LocalTemplateRegistry


def _store_eval_bytes(
    object_store: ObjectStore,
    *,
    task_id: str,
    kind: str,
    data: bytes,
    media_type: str,
    sensitivity_level: SensitivityLevel,
    purpose: ObjectPurpose,
) -> SourceRef:
    obj_id = str(uuid.uuid4())
    digest = sha256_hex(data)
    ref = SourceRef(
        object_id=obj_id,
        version_id="v1",
        sha256=digest,
        media_type=media_type,
        sensitivity_level=sensitivity_level,
        size_bytes=len(data),
    )
    put_kwargs: dict[str, Any] = {}
    if hasattr(object_store, "ensure_buckets"):
        put_kwargs = {
            "bucket": StorageBucket.EVAL_ASSETS,
            "object_key": build_eval_run_key(task_id=task_id, kind=kind, sha256=digest),
            "purpose": purpose,
        }
    return object_store.put_verified(ref, data, expected_sha256=digest, **put_kwargs)


def _load_sample_inputs(
    session: Session,
    sample_row: EvalSampleModel,
) -> list[tuple[str, SourceRef]]:
    """Resolve input document SourceRefs for a sample (from batch documents or input_object_id)."""
    sensitivity = SensitivityLevel(sample_row.sensitivity_level)
    if sample_row.batch_id is not None:
        rows = session.execute(
            sa.select(DocumentModel, ObjectModel)
            .join(ObjectModel, DocumentModel.object_id == ObjectModel.id)
            .where(
                DocumentModel.batch_id == sample_row.batch_id,
                DocumentModel.upload_status == "READY",
            )
            .order_by(DocumentModel.created_at.asc(), DocumentModel.id.asc())
        ).all()
        if rows:
            refs: list[tuple[str, SourceRef]] = []
            for doc, obj in rows:
                refs.append(
                    (
                        str(doc.id),
                        SourceRef(
                            object_id=str(obj.id),
                            version_id=obj.version_id,
                            sha256=bytes32_to_hex(obj.sha256),
                            media_type=obj.media_type,
                            sensitivity_level=sensitivity,
                            doc_id=str(doc.id),
                            batch_id=str(sample_row.batch_id),
                            company_id=None,
                            size_bytes=obj.size_bytes,
                        ),
                    )
                )
            return refs

    in_obj = session.get(ObjectModel, sample_row.input_object_id)
    if in_obj is None:
        raise ApdContractError(
            ErrorCode.RESOURCE_NOT_FOUND,
            f"Input object {sample_row.input_object_id} not found",
        )
    doc_id = str(sample_row.id)
    return [
        (
            doc_id,
            SourceRef(
                object_id=str(in_obj.id),
                version_id=in_obj.version_id,
                sha256=bytes32_to_hex(in_obj.sha256),
                media_type=in_obj.media_type,
                sensitivity_level=sensitivity,
                doc_id=doc_id,
                batch_id=str(sample_row.batch_id) if sample_row.batch_id else None,
                company_id=None,
                size_bytes=in_obj.size_bytes,
            ),
        )
    ]


def _load_gold_manifest(
    session: Session,
    object_store: ObjectStore,
    sample_row: EvalSampleModel,
) -> EvalGoldManifest:
    if sample_row.gold_object_id is None:
        return EvalGoldManifest()
    obj = session.get(ObjectModel, sample_row.gold_object_id)
    if obj is None:
        return EvalGoldManifest()
    ref = SourceRef(
        object_id=str(obj.id),
        version_id=obj.version_id,
        sha256=bytes32_to_hex(obj.sha256),
        media_type=obj.media_type,
        sensitivity_level=SensitivityLevel(obj.sensitivity_level),
        size_bytes=obj.size_bytes,
    )
    raw = object_store.open_version(ref)
    if obj.media_type == "application/pdf":
        from apd.evaluation.gold_pdf import extract_gold_pdf_field_values

        return EvalGoldManifest(
            pdf_fields=extract_gold_pdf_field_values(raw),
            gold_pdf_object_id=str(obj.id),
            gold_pdf_sha256=bytes32_to_hex(obj.sha256),
        )
    return EvalGoldManifest.model_validate(json.loads(raw.decode("utf-8")))


def load_template_schema_and_source(
    session: Session,
    object_store: ObjectStore,
    template_id: uuid.UUID,
    registry: TemplateRegistry,
) -> tuple[TemplateSchema, TemplateSource]:
    """Load TemplateSource and TemplateSchema from PostgreSQL (falling back to PDF inspect)."""
    tpl = session.get(FormTemplateModel, template_id)
    if tpl is None:
        raise ApdContractError(
            ErrorCode.RESOURCE_NOT_FOUND,
            f"Template {template_id} not found",
        )
    obj = session.get(ObjectModel, tpl.object_id)
    if obj is None:
        raise ApdContractError(
            ErrorCode.RESOURCE_NOT_FOUND,
            f"Template object {tpl.object_id} not found",
        )
    source_ref = SourceRef(
        object_id=str(obj.id),
        version_id=obj.version_id,
        sha256=bytes32_to_hex(obj.sha256),
        media_type=obj.media_type,
        sensitivity_level=SensitivityLevel(obj.sensitivity_level),
        size_bytes=obj.size_bytes,
    )
    tpl_source = TemplateSource(
        template_id=str(tpl.id),
        template_key=tpl.template_key,
        version_no=tpl.version_no,
        source_ref=source_ref,
    )

    field_rows = list(
        session.execute(
            sa.select(TemplateFieldModel)
            .where(TemplateFieldModel.template_id == tpl.id)
            .order_by(TemplateFieldModel.page.asc(), TemplateFieldModel.field_id.asc())
        )
        .scalars()
        .all()
    )
    if not field_rows:
        schema = registry.inspect(tpl_source)
        return schema, tpl_source

    field_ids = [f.id for f in field_rows]
    mapping_rows = session.execute(
        sa.select(TemplateMappingModel, FieldDefinitionModel.field_path)
        .outerjoin(
            FieldDefinitionModel,
            TemplateMappingModel.definition_id == FieldDefinitionModel.id,
        )
        .where(TemplateMappingModel.template_field_id.in_(field_ids))
        .order_by(TemplateMappingModel.template_field_id.asc(), TemplateMappingModel.position.asc())
    ).all()

    mappings_by_field: dict[uuid.UUID, list[TemplateFieldMapping]] = {}
    for m_row, def_path in mapping_rows:
        params = dict(m_row.parameters or {})
        ad_hoc_raw = params.get("ad_hoc")
        ad_hoc_spec = (
            AdHocFieldSpec.model_validate(ad_hoc_raw) if isinstance(ad_hoc_raw, dict) else None
        )
        mappings_by_field.setdefault(m_row.template_field_id, []).append(
            TemplateFieldMapping(
                position=m_row.position,
                field_path=def_path if ad_hoc_spec is None else None,
                transform_id=m_row.transform_id,
                parameters=params,
                ad_hoc=ad_hoc_spec,
                mapping_source=m_row.mapping_source,
                confidence=float(m_row.confidence) if m_row.confidence is not None else None,
            )
        )

    specs: list[TemplateFieldSpec] = []
    for f_row in field_rows:
        widgets = [WidgetSpec.model_validate(w) for w in (f_row.widgets or [])]
        if not widgets:
            widgets = [
                WidgetSpec(
                    page=f_row.page,
                    rect=(
                        float(f_row.rect[0]),
                        float(f_row.rect[1]),
                        float(f_row.rect[2]),
                        float(f_row.rect[3]),
                    ),
                )
            ]
        default_rule = (
            DefaultRuleSpec.model_validate(f_row.default_rule)
            if isinstance(f_row.default_rule, dict)
            else None
        )
        rect_list = list(f_row.rect)
        specs.append(
            TemplateFieldSpec(
                template_field_id=str(f_row.id),
                field_id=f_row.field_id,
                ft=f_row.ft,
                tu=f_row.tu,
                page=f_row.page,
                rect=(
                    float(rect_list[0]),
                    float(rect_list[1]),
                    float(rect_list[2]),
                    float(rect_list[3]),
                ),
                widgets=widgets,
                required=f_row.required,
                constraints=dict(f_row.constraints or {}),
                default_rule=default_rule,
                mapping_status=MappingStatus(f_row.mapping_status),
                mappings=mappings_by_field.get(f_row.id, []),
            )
        )

    schema = TemplateSchema(
        template_id=str(tpl.id),
        template_key=tpl.template_key,
        version_no=tpl.version_no,
        mode=TemplateMode(tpl.mode),
        status=TemplateStatus(tpl.status),
        page_count=tpl.page_count or 1,
        source_hash=bytes32_to_hex(obj.sha256),
        schema_version=tpl.schema_version,
        rule_version=tpl.rule_version,
        mapping_hash=bytes32_to_hex(tpl.mapping_hash) if tpl.mapping_hash else None,
        fields=specs,
    )
    return schema, tpl_source


def _load_rule_snapshot(session: Session, rule_version: str) -> RuleSnapshot:
    row = session.execute(
        sa.select(RuleSetModel).where(RuleSetModel.rule_version == rule_version)
    ).scalar_one_or_none()
    if row is None:
        return RuleSnapshot(rule_version=rule_version, definitions={}, default_rules_enabled=False)
    return RuleSnapshot(
        rule_version=row.rule_version,
        definitions=dict(row.definitions or {}),
        digest=bytes32_to_hex(row.digest),
        default_rules_enabled=False,
    )


def _metric_to_dict(metric: Any) -> dict[str, Any]:
    if metric is None:
        return {"numerator": None, "denominator": None, "value": None, "applicable": False}
    return {
        "numerator": metric.numerator,
        "denominator": metric.denominator,
        "value": metric.value,
        "applicable": metric.applicable,
        "reason": metric.reason,
    }


def _parser_item_to_report_view(
    item: ParserEvalItem,
    *,
    non_null_hits: int,
    non_null_total: int,
    tier_breakdown: dict[str, dict[str, int]],
) -> ParserReportItemView:
    non_null_acc = round(non_null_hits / non_null_total, 6) if non_null_total > 0 else None
    return ParserReportItemView(
        parser_version=item.parser_version,
        cer=item.cer.value if item.cer else None,
        wer=item.wer.value if item.wer else None,
        numeric_exact=item.numeric_exact.value if item.numeric_exact else None,
        teds=item.teds.value if item.teds else None,
        cell_accuracy=item.cell_accuracy.value if item.cell_accuracy else None,
        layout_f1=item.layout_f1.value if item.layout_f1 else None,
        reading_order=item.reading_order.value if item.reading_order else None,
        header_footer_f1=item.header_footer_f1.value if item.header_footer_f1 else None,
        continuation_f1=item.continuation_f1.value if item.continuation_f1 else None,
        field_f1=item.field_f1.value if item.field_f1 else None,
        fill_accuracy=item.fill_accuracy.value if item.fill_accuracy else None,
        non_null_fill_accuracy=non_null_acc,
        page_p50_ms=item.page_p50_ms,
        page_p95_ms=item.page_p95_ms,
        peak_rss_bytes=item.peak_rss_bytes,
        cost_per_page=item.cost_per_page or Decimal("0.000000"),
        total_cost=item.total_cost,
        currency=item.currency,
        metrics_detail={
            "cer": _metric_to_dict(item.cer),
            "wer": _metric_to_dict(item.wer),
            "numeric_exact": _metric_to_dict(item.numeric_exact),
            "teds": _metric_to_dict(item.teds),
            "cell_accuracy": _metric_to_dict(item.cell_accuracy),
            "layout_f1": _metric_to_dict(item.layout_f1),
            "reading_order": _metric_to_dict(item.reading_order),
            "header_footer_f1": _metric_to_dict(item.header_footer_f1),
            "continuation_f1": _metric_to_dict(item.continuation_f1),
            "field_f1": _metric_to_dict(item.field_f1),
            "fill_accuracy": _metric_to_dict(item.fill_accuracy),
            "non_null_fill_accuracy": {
                "numerator": float(non_null_hits) if non_null_total > 0 else None,
                "denominator": float(non_null_total),
                "value": non_null_acc,
                "applicable": non_null_total > 0,
                "reason": None if non_null_total > 0 else "NO_NON_NULL_GOLD",
            },
            "tier_breakdown": tier_breakdown,
        },
    )


class ParserEvalRunner:
    """Executes queued `PARSER_EVAL` tasks end-to-end against human-standard `gold_pdf`."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        task_store: PostgresTaskStore,
        object_store: ObjectStore,
        local_parser_adapter: ParserAdapter | None = None,
        external_parser_adapter: ParserAdapter | None = None,
        model_gateway: ModelGateway | None = None,
        template_registry: TemplateRegistry | None = None,
        pdf_engine: PdfEngine | None = None,
        external_parser_versions: set[str] | None = None,
        audit_repo: AuditLogRepository | None = None,
        lease_owner: str = "worker-eval-parser",
        lease_seconds: int = 300,
    ) -> None:
        self._session_factory = session_factory
        self._task_store = task_store
        self._object_store = object_store
        self._local_parser = local_parser_adapter or LocalParserAdapter(object_store)
        self._external_parser = external_parser_adapter
        self._model_gateway = model_gateway
        self._template_registry = template_registry or LocalTemplateRegistry(object_store)
        self._pdf_engine = pdf_engine or LocalPdfEngine(object_store)
        self._external_parser_versions = external_parser_versions or set()
        self._audit_repo = audit_repo or AuditLogRepository()
        self._lease_owner = lease_owner
        self._lease_seconds = lease_seconds

    def run_task(self, task_id: str) -> TaskSnapshot | None:
        """Claim and execute a queued PARSER_EVAL task; returns None if claim missed."""
        lease_until = datetime.now(UTC) + timedelta(seconds=self._lease_seconds)
        claimed = self._task_store.claim(task_id, self._lease_owner, lease_until)
        if claimed is None:
            return None

        lease = TaskLeaseSession(
            task_store=self._task_store,
            lease_owner=self._lease_owner,
            snapshot=claimed,
            lease_seconds=self._lease_seconds,
        )
        task_uuid = uuid.UUID(task_id)

        with session_scope(self._session_factory) as session:
            run_row = session.get(ParserEvalRunModel, task_uuid)
            if run_row is None:
                return lease.commit_events(
                    status=TaskStatus.FAILED,
                    stage=TaskStage.VALIDATE,
                    error_code=ErrorCode.RESOURCE_NOT_FOUND,
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.TASK,
                            ref_id=task_id,
                            code=ErrorCode.RESOURCE_NOT_FOUND,
                            retryable=False,
                        )
                    ],
                )
            dataset_row = session.get(EvalDatasetModel, run_row.dataset_id)
            if dataset_row is None or dataset_row.status != "FROZEN":
                return lease.commit_events(
                    status=TaskStatus.FAILED,
                    stage=TaskStage.VALIDATE,
                    error_code=ErrorCode.EVAL_DATASET_INVALID,
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.TASK,
                            ref_id=str(run_row.dataset_id),
                            code=ErrorCode.EVAL_DATASET_INVALID,
                            retryable=False,
                        )
                    ],
                )
            sample_rows = list(
                session.execute(
                    sa.select(EvalSampleModel)
                    .where(EvalSampleModel.dataset_id == dataset_row.id)
                    .order_by(EvalSampleModel.created_at.asc(), EvalSampleModel.id.asc())
                )
                .scalars()
                .all()
            )
            mode = ParserEvalMode(run_row.mode)
            parser_versions = list(run_row.parser_versions)
            fixed_pipeline = FixedPipelineConfig.model_validate(run_row.fixed_pipeline)
            budget = EvalBudget.model_validate(run_row.budget or {})

            sample_specs: list[EvalSampleSpec] = []
            gold_by_sample: dict[str, EvalGoldManifest] = {}
            inputs_by_sample: dict[str, list[tuple[str, SourceRef]]] = {}
            any_sensitive = False
            for s_row in sample_rows:
                if s_row.sensitivity_level == SensitivityLevel.SENSITIVE.value:
                    any_sensitive = True
                gold_manifest = _load_gold_manifest(session, self._object_store, s_row)
                gold_by_sample[str(s_row.id)] = gold_manifest
                in_refs = _load_sample_inputs(session, s_row)
                inputs_by_sample[str(s_row.id)] = in_refs
                first_ref = in_refs[0][1]
                sample_specs.append(
                    EvalSampleSpec(
                        sample_id=str(s_row.id),
                        sample_ref=s_row.sample_ref,
                        sensitivity_level=SensitivityLevel(s_row.sensitivity_level),
                        split=s_row.split,  # type: ignore[arg-type]
                        input_ref=first_ref,
                        gold_fields=gold_manifest.merged_fields(),
                        gold_tiers=dict(gold_manifest.tiers),
                        gold_required_evidence=dict(gold_manifest.required_evidence),
                        pdf_fields=dict(gold_manifest.pdf_fields),
                        gold_transcript=gold_manifest.transcript,
                        template_id=str(s_row.template_id) if s_row.template_id else None,
                        batch_id=str(s_row.batch_id) if s_row.batch_id else None,
                        release_audit_id=(
                            str(s_row.release_audit_id) if s_row.release_audit_id else None
                        ),
                        tags=dict(s_row.tags or {}),
                        sample_hash=bytes32_to_hex(s_row.sample_hash),
                    )
                )

            tpl_uuid = uuid.UUID(fixed_pipeline.template_id)
            template_schema, template_source = load_template_schema_and_source(
                session,
                self._object_store,
                tpl_uuid,
                self._template_registry,
            )
            rule_snapshot = _load_rule_snapshot(session, fixed_pipeline.rule_version)

        # Hard sensitivity block before parsing any sample.
        if any_sensitive and any(
            _is_external_parser(pv, self._external_parser_versions) for pv in parser_versions
        ):
            with session_scope(self._session_factory) as session:
                self._audit_repo.append(
                    session,
                    request_id=uuid.uuid4(),
                    action=AuditAction.ROUTE_DENIED.value,
                    resource_type="PARSER_EVAL_RUN",
                    resource_id=task_uuid,
                    sensitivity_level=SensitivityLevel.SENSITIVE.value,
                    decision="DENY",
                    reason_code=ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE.value,
                )
            return lease.commit_events(
                status=TaskStatus.FAILED,
                stage=TaskStage.VALIDATE,
                error_code=ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE,
                errors=[
                    ErrorItem(
                        scope=ErrorScope.PROVIDER,
                        ref_id=task_id,
                        code=ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE,
                        retryable=False,
                    )
                ],
            )

        total_units = len(parser_versions) * len(sample_specs)
        completed_units = 0
        failed_units = 0
        lease.commit_events(
            status=TaskStatus.RUNNING,
            stage=TaskStage.PARSE,
            completed_units=0,
            total_units=total_units,
        )

        parser_items: list[ParserEvalItem] = []
        report_item_views: list[ParserReportItemView] = []
        errors: list[ErrorItem] = []
        total_attempted = 0
        total_paired = 0
        total_failed = 0
        total_cost = Decimal("0.000000")
        pages_used = 0
        calls_used = 0

        for pv in parser_versions:
            is_ext = _is_external_parser(pv, self._external_parser_versions)
            outcomes_by_sample: dict[str, ParserSampleOutcome] = {}
            pv_non_null_hits = 0
            pv_non_null_total = 0
            pv_tier_breakdown: dict[str, dict[str, int]] = {
                t.value: {"total": 0, "correct": 0} for t in ValueSourceTier
            }

            for sample in sample_specs:
                if lease.is_cancel_requested():
                    return lease.commit_events(
                        status=TaskStatus.CANCELLED,
                        stage=TaskStage.REPORT,
                        completed_units=completed_units,
                        total_units=total_units,
                    )
                lease.renew()

                budget_hit = (
                    (budget.max_calls is not None and calls_used >= budget.max_calls)
                    or (budget.max_pages is not None and pages_used >= budget.max_pages)
                    or (budget.max_cost is not None and total_cost >= budget.max_cost)
                )

                ir_object_id: uuid.UUID | None = None
                sample_diag: dict[str, Any] = {}
                t_start = time.monotonic()

                if budget_hit:
                    outcome = ParserSampleOutcome(
                        sample_id=sample.sample_id,
                        parser_version=pv,
                        succeeded=False,
                        error_code=ErrorCode.EVAL_BUDGET_EXCEEDED,
                    )
                    err = ErrorItem(
                        scope=ErrorScope.SAMPLE,
                        ref_id=sample.sample_id,
                        code=ErrorCode.EVAL_BUDGET_EXCEEDED,
                        retryable=False,
                    )
                    errors.append(err)
                else:
                    outcome, ir_ref_stored, sample_diag, sample_err = self._execute_single_sample(
                        task_id=task_id,
                        sample=sample,
                        gold_manifest=gold_by_sample[sample.sample_id],
                        input_refs=inputs_by_sample[sample.sample_id],
                        parser_version=pv,
                        is_external=is_ext,
                        fixed_pipeline=fixed_pipeline,
                        template_schema=template_schema,
                        template_source=template_source,
                        rule_snapshot=rule_snapshot,
                    )
                    if ir_ref_stored is not None:
                        ir_object_id = uuid.UUID(ir_ref_stored.object_id)
                    if sample_err is not None:
                        errors.append(sample_err)

                elapsed_ms = max(
                    int(sum(outcome.page_timings_ms)),
                    int((time.monotonic() - t_start) * 1000),
                )
                calls_used += 1
                pages_used += max(1, len(outcome.page_timings_ms))
                total_cost += outcome.cost
                outcomes_by_sample[sample.sample_id] = outcome

                if not outcome.succeeded:
                    failed_units += 1
                else:
                    pv_non_null_hits += int(sample_diag.get("non_null_hits", 0))
                    pv_non_null_total += int(sample_diag.get("non_null_total", 0))
                    for tier_k, counts in sample_diag.get("tier_breakdown", {}).items():
                        if tier_k in pv_tier_breakdown:
                            pv_tier_breakdown[tier_k]["total"] += int(counts.get("total", 0))
                            pv_tier_breakdown[tier_k]["correct"] += int(counts.get("correct", 0))

                if not outcome.succeeded and sample.gold_fields:
                    for path, gval in sample.gold_fields.items():
                        tkey = sample.gold_tiers.get(
                            path,
                            ValueSourceTier.ABSTAIN_NULL
                            if gval is None
                            else ValueSourceTier.DOCUMENT_EXTRACTED,
                        ).value
                        pv_tier_breakdown[tkey]["total"] += 1
                        if gval is not None:
                            pv_non_null_total += 1

                # Persist per-sample metric row in DB (failed samples also produce rows!)
                per_item, per_cov = aggregate_parser_metrics(
                    parser_version=pv,
                    samples=[sample],
                    outcomes_by_sample={sample.sample_id: outcome},
                )
                metric_payload = {
                    "field_f1": _metric_to_dict(per_item.field_f1),
                    "fill_accuracy": _metric_to_dict(per_item.fill_accuracy),
                    "cer": _metric_to_dict(per_item.cer),
                    "wer": _metric_to_dict(per_item.wer),
                    "numeric_exact": _metric_to_dict(per_item.numeric_exact),
                    "page_timings_ms": list(outcome.page_timings_ms),
                    "coverage": per_cov.model_dump(mode="json"),
                    "diagnostics": sample_diag,
                    "failures": (
                        [outcome.error_code.value] if outcome.error_code is not None else []
                    ),
                }
                with session_scope(self._session_factory) as session:
                    session.add(
                        ParserEvalMetricModel(
                            run_id=task_uuid,
                            sample_id=uuid.UUID(sample.sample_id),
                            parser_version=pv,
                            ir_object_id=ir_object_id,
                            metrics=metric_payload,
                            page_count=max(1, len(outcome.page_timings_ms)),
                            duration_ms=elapsed_ms,
                            peak_rss_bytes=outcome.peak_rss_bytes,
                            cost=outcome.cost,
                            currency=outcome.currency,
                            error_code=outcome.error_code.value if outcome.error_code else None,
                        )
                    )

                completed_units += 1
                evt_list: list[TaskEventData] = [
                    EvalProgressEventData(
                        task_id=task_id,
                        revision=lease.revision + 1,
                        completed_units=completed_units,
                        total_units=total_units,
                        failed_units=failed_units,
                    )
                ]
                if not outcome.succeeded and outcome.error_code is not None:
                    evt_list.append(
                        ErrorEventData(
                            task_id=task_id,
                            revision=lease.revision + 1,
                            code=outcome.error_code,
                            scope=ErrorScope.SAMPLE,
                            ref_id=sample.sample_id,
                            retryable=False,
                        )
                    )
                lease.commit_events(
                    status=TaskStatus.RUNNING,
                    stage=TaskStage.SCORE,
                    completed_units=completed_units,
                    total_units=total_units,
                    event_datas=evt_list,
                )

            agg_item, agg_cov = aggregate_parser_metrics(
                parser_version=pv,
                samples=sample_specs,
                outcomes_by_sample=outcomes_by_sample,
            )
            parser_items.append(agg_item)
            report_item_views.append(
                _parser_item_to_report_view(
                    agg_item,
                    non_null_hits=pv_non_null_hits,
                    non_null_total=pv_non_null_total,
                    tier_breakdown=pv_tier_breakdown,
                )
            )
            total_attempted += agg_cov.attempted
            total_paired += agg_cov.paired
            total_failed += agg_cov.failed

        paired_delta: dict[str, float | None] = {}
        if len(parser_items) >= 2:
            base = parser_items[0]
            cand = parser_items[-1]
            if (
                base.field_f1 is not None
                and cand.field_f1 is not None
                and base.field_f1.value is not None
                and cand.field_f1.value is not None
            ):
                paired_delta["field_f1"] = round(cand.field_f1.value - base.field_f1.value, 6)
            if (
                base.fill_accuracy is not None
                and cand.fill_accuracy is not None
                and base.fill_accuracy.value is not None
                and cand.fill_accuracy.value is not None
            ):
                paired_delta["fill_accuracy"] = round(
                    cand.fill_accuracy.value - base.fill_accuracy.value, 6
                )

        final_status = LocalEvaluationService._resolve_eval_task_status(
            attempted=total_attempted,
            paired=total_paired,
            failed=total_failed,
        )
        reasons = ["WAVE2_REPORT_ONLY", "WAVE3_HIGH_ORDER_METRICS_DISABLED"]
        if total_failed > 0:
            reasons.append("SAMPLE_FAILURES_INCLUDED_IN_DENOMINATOR")

        report_data = ParserEvalReportData(
            task_id=task_id,
            mode=mode,
            status=final_status,
            gate_mode=GateMode.REPORT_ONLY,
            gate_status=GateStatus.NOT_APPLICABLE,
            coverage=EvalCoverage(
                attempted=total_attempted,
                paired=total_paired,
                failed=total_failed,
            ),
            items=report_item_views,
            paired_delta=paired_delta,
            total_cost=total_cost,
            currency=budget.currency,
            reasons=reasons,
        )
        report_bytes = report_data.model_dump_json().encode("utf-8")
        report_ref = _store_eval_bytes(
            self._object_store,
            task_id=task_id,
            kind="parser-report",
            data=report_bytes,
            media_type="application/json",
            sensitivity_level=SensitivityLevel.NON_SENSITIVE,
            purpose=ObjectPurpose.EVAL_REPORT,
        )
        with session_scope(self._session_factory) as session:
            session.execute(
                sa.update(ParserEvalRunModel)
                .where(ParserEvalRunModel.task_id == task_uuid)
                .values(report_object_id=uuid.UUID(report_ref.object_id))
            )
            self._audit_repo.append(
                session,
                request_id=uuid.uuid4(),
                action=AuditAction.EVAL_EXECUTED.value,
                resource_type="PARSER_EVAL_RUN",
                resource_id=task_uuid,
                sensitivity_level=SensitivityLevel.NON_SENSITIVE.value,
                decision="ALLOW",
                reason_code="REPORT_ONLY",
                context={
                    "mode": mode.value,
                    "attempted": total_attempted,
                    "paired": total_paired,
                    "failed": total_failed,
                },
            )

        return lease.commit_events(
            status=final_status,
            stage=TaskStage.REPORT,
            completed_units=completed_units,
            total_units=total_units,
            error_code=errors[0].code if final_status == TaskStatus.FAILED and errors else None,
            errors=errors,
        )

    def _execute_single_sample(
        self,
        *,
        task_id: str,
        sample: EvalSampleSpec,
        gold_manifest: EvalGoldManifest,
        input_refs: list[tuple[str, SourceRef]],
        parser_version: str,
        is_external: bool,
        fixed_pipeline: FixedPipelineConfig,
        template_schema: TemplateSchema,
        template_source: TemplateSource,
        rule_snapshot: RuleSnapshot,
    ) -> tuple[ParserSampleOutcome, SourceRef | None, dict[str, Any], ErrorItem | None]:
        adapter: ParserAdapter
        route: ParseRoute
        if is_external:
            if self._external_parser is None:
                err = ErrorItem(
                    scope=ErrorScope.PROVIDER,
                    ref_id=parser_version,
                    code=ErrorCode.SYS_UNAVAILABLE,
                    retryable=False,
                )
                return (
                    ParserSampleOutcome(
                        sample_id=sample.sample_id,
                        parser_version=parser_version,
                        succeeded=False,
                        error_code=ErrorCode.SYS_UNAVAILABLE,
                    ),
                    None,
                    {},
                    err,
                )
            adapter = self._external_parser
            route = ParseRoute.EXTERNAL
        else:
            adapter = self._local_parser
            route = ParseRoute.LOCAL

        ir_store = InMemoryIRStore()
        ir_refs: list[IRRef] = []
        ir_by_doc: dict[str, ParseIR] = {}
        page_timings: list[float] = []
        peak_rss: int | None = None
        parse_cost = Decimal("0.000000")
        currency = "USD"
        combined_texts: list[str] = []
        first_stored_ir_ref: SourceRef | None = None

        try:
            for doc_id, sref in input_refs:
                ir = adapter.parse(
                    ParseRequest(
                        doc_id=doc_id,
                        source_ref=sref,
                        route=route,
                        parser_version=parser_version,
                    )
                )
                if not ir.pages:
                    raise ApdContractError(
                        ErrorCode.PARSE_PAGE_FAILED,
                        f"Parser {parser_version} yielded zero usable pages for {doc_id}",
                    )
                ir_json = ir.model_dump_json().encode("utf-8")
                stored_ir = _store_eval_bytes(
                    self._object_store,
                    task_id=task_id,
                    kind=f"ir-{parser_version}-{doc_id}",
                    data=ir_json,
                    media_type="application/json",
                    sensitivity_level=sample.sensitivity_level,
                    purpose=ObjectPurpose.IR,
                )
                if first_stored_ir_ref is None:
                    first_stored_ir_ref = stored_ir
                ir_ref = IRRef(
                    doc_id=doc_id,
                    parse_task_id=task_id,
                    artifact_id=stored_ir.object_id,
                    ir_object_id=stored_ir.object_id,
                    ir_hash=stored_ir.sha256,
                    parser_version=parser_version,
                    route=route,
                    sensitivity_level=sample.sensitivity_level,
                    failed_pages=tuple(fp.page for fp in ir.failed_pages),
                )
                ir_store.register(ir_ref, ir)
                ir_refs.append(ir_ref)
                ir_by_doc[doc_id] = ir
                page_timings.extend(float(p.duration_ms) for p in ir.pages)
                if ir.peak_rss_bytes is not None:
                    peak_rss = (
                        ir.peak_rss_bytes
                        if peak_rss is None
                        else max(peak_rss, ir.peak_rss_bytes)
                    )
                parse_cost += ir.cost
                currency = ir.currency
                combined_texts.extend(p.markdown for p in ir.pages if p.markdown)

            # Isolated in-memory company directory: never touches business profile tables!
            profile_svc = DefaultProfileService(
                ir_loader=ir_store,
                company_directory=InMemoryCompanyDirectory(),
                model_gateway=self._model_gateway,
            )
            base_profile = profile_svc.materialize(
                ProfileRequest(
                    batch_id=sample.batch_id or f"eval-batch-{sample.sample_id}",
                    ir_refs=ir_refs,
                    rules=rule_snapshot,
                    as_of_date=fixed_pipeline.as_of_date,
                )
            )
            task_context = TaskContext(
                resolution=base_profile.resolution,
                checklist_doc_categories=[
                    cls.category
                    for ir_doc in ir_by_doc.values()
                    for cls in ir_doc.classifications
                    if cls.category is not None
                ],
            )
            fill_plan = self._template_registry.resolve(
                template_schema,
                base_profile,
                task_context,
                rule_snapshot,
                fixed_pipeline.as_of_date,
                defaults_applied=False,
            )
            render_result = self._pdf_engine.render(template_source, fill_plan)
            if render_result.render_check.failed_count > 0:
                raise ApdContractError(
                    ErrorCode.PDF_VERIFY_FAILED,
                    "PDF render verification failed in parser benchmark",
                )
            LocalEvaluationService(ir_by_doc_id=ir_by_doc).verify(
                fill_plan, render_result, task_context, ir_refs
            )

            pred_fields, pred_tiers, rendered_ok, diag = compare_render_with_gold_pdf(
                gold_manifest=gold_manifest,
                fill_plan=fill_plan,
                render_result=render_result,
                template_schema=template_schema,
            )
            predicted_text = "\n".join(combined_texts) if combined_texts else None

            # Also expose numeric token extraction for exact-number diagnostics
            pred_numeric: dict[str, str] = {}
            for k in gold_manifest.numeric_tokens:
                if k in pred_fields and pred_fields[k] is not None:
                    pred_numeric[k] = str(pred_fields[k]).strip()

            return (
                ParserSampleOutcome(
                    sample_id=sample.sample_id,
                    parser_version=parser_version,
                    succeeded=True,
                    page_timings_ms=page_timings or [1.0],
                    peak_rss_bytes=peak_rss,
                    cost=parse_cost,
                    currency=currency,
                    predicted_fields=pred_fields,
                    predicted_tiers=pred_tiers,
                    rendered_ok_fields=rendered_ok,
                    predicted_text=predicted_text,
                    predicted_numeric_tokens=pred_numeric,
                    gold_numeric_tokens=dict(gold_manifest.numeric_tokens),
                ),
                first_stored_ir_ref,
                diag,
                None,
            )
        except ApdContractError as exc:
            err = ErrorItem(
                scope=ErrorScope.SAMPLE,
                ref_id=sample.sample_id,
                code=exc.code,
                retryable=False,
            )
            return (
                ParserSampleOutcome(
                    sample_id=sample.sample_id,
                    parser_version=parser_version,
                    succeeded=False,
                    error_code=exc.code,
                    page_timings_ms=page_timings,
                    peak_rss_bytes=peak_rss,
                    cost=parse_cost,
                    currency=currency,
                    gold_numeric_tokens=dict(gold_manifest.numeric_tokens),
                ),
                first_stored_ir_ref,
                {},
                err,
            )


_KEY_NUMBER_PATHS: frozenset[str] = frozenset(
    {
        "company.ein",
        "importer.cbp_number",
        "company.registration_number",
    }
)


def _llm_report_data_to_eval_report(data: LlmEvalReportData) -> EvalReport:
    def _mv(
        detail: dict[str, Any],
        key: str,
        fallback_val: float | None,
    ) -> MetricValue | None:
        raw = detail.get(key)
        if isinstance(raw, dict):
            return MetricValue.model_validate(raw)
        if fallback_val is not None:
            return MetricValue(numerator=fallback_val, denominator=1.0, value=fallback_val)
        return None

    items: list[LlmEvalItem] = []
    for it in data.items:
        detail = dict(it.metrics_detail or {})
        items.append(
            LlmEvalItem(
                combination_key=it.combination_key,
                parser_version=it.parser_version,
                prompt_version=it.prompt_version,
                model_name=it.model_name,
                purpose=it.purpose,
                rule_score=it.rule_score,
                golden_score=it.golden_score,
                judge_score=it.judge_score,
                total_score=it.total_score,
                exact_match=_mv(detail, "exact_match", it.exact_match),
                normalized_match=_mv(detail, "normalized_match", it.normalized_match),
                abstention_precision=_mv(detail, "abstention_precision", it.abstention_precision),
                hallucination_rate=_mv(detail, "hallucination_rate", it.hallucination_rate),
                grounding_accuracy=_mv(detail, "grounding_accuracy", it.grounding_accuracy),
                input_tokens=it.input_tokens,
                output_tokens=it.output_tokens,
                p95_ms=it.p95_ms,
                cost=it.cost,
                currency=it.currency,
                gate_status=it.gate_status,
                reasons=list(it.reasons),
            )
        )
    return EvalReport(
        task_id=data.task_id,
        eval_kind=TaskKind.LLM_EVAL,
        status=data.status,
        gate_mode=data.gate_mode,
        gate_status=data.gate_status,
        total_score=data.total_score,
        coverage=data.coverage,
        llm_items=items,
        gate_verdict=data.gate_verdict,
        total_cost=data.total_cost,
        currency=data.currency,
        reasons=list(data.reasons),
    )


class LlmEvalRunner:
    """Executes queued `LLM_EVAL` offline 3D regression tasks with Quality Gate."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        task_store: PostgresTaskStore,
        object_store: ObjectStore,
        model_gateway: ModelGateway | None = None,
        local_parser_adapter: ParserAdapter | None = None,
        external_parser_adapter: ParserAdapter | None = None,
        external_parser_versions: set[str] | None = None,
        allow_external_judge: bool = False,
        quality_gate_service: LocalQualityGateService | None = None,
        judge_model_alias: str = "judge-default",
        judge_prompt_version: str = "judge@1",
        audit_repo: AuditLogRepository | None = None,
        lease_owner: str = "worker-eval-llm",
        lease_seconds: int = 300,
        sample_predictor: Callable[
            [EvalSampleSpec, LlmMatrixItem, dict[str, ParseIR]],
            tuple[ModelRequest, ModelResult],
        ]
        | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._task_store = task_store
        self._object_store = object_store
        self._model_gateway = model_gateway
        self._local_parser = local_parser_adapter or LocalParserAdapter(object_store)
        self._external_parser = external_parser_adapter
        self._external_parser_versions = external_parser_versions or set()
        self._allow_external_judge = allow_external_judge
        self._quality_gate_service = quality_gate_service
        self._judge_model_alias = judge_model_alias
        self._judge_prompt_version = judge_prompt_version
        self._audit_repo = audit_repo or AuditLogRepository()
        self._lease_owner = lease_owner
        self._lease_seconds = lease_seconds
        self._sample_predictor = sample_predictor

    def run_task(self, task_id: str) -> TaskSnapshot | None:
        """Claim and execute a queued LLM_EVAL REGRESSION task; returns None if claim missed."""
        from apd.quality import (
            BlindJudgeEvaluator,
            PostgresQualityRepository,
            QualityGateEvaluator,
            apply_judge_results_to_llm_item,
            resolve_gate_policy_in_session,
        )

        lease_until = datetime.now(UTC) + timedelta(seconds=self._lease_seconds)
        claimed = self._task_store.claim(task_id, self._lease_owner, lease_until)
        if claimed is None:
            return None

        lease = TaskLeaseSession(
            task_store=self._task_store,
            lease_owner=self._lease_owner,
            snapshot=claimed,
            lease_seconds=self._lease_seconds,
        )
        task_uuid = uuid.UUID(task_id)

        with session_scope(self._session_factory) as session:
            run_row = session.get(LlmEvalRunModel, task_uuid)
            if run_row is None or run_row.dataset_id is None:
                return lease.commit_events(
                    status=TaskStatus.FAILED,
                    stage=TaskStage.VALIDATE,
                    error_code=ErrorCode.EVAL_DATASET_INVALID,
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.TASK,
                            ref_id=task_id,
                            code=ErrorCode.EVAL_DATASET_INVALID,
                            retryable=False,
                        )
                    ],
                )
            dataset_row = session.get(EvalDatasetModel, run_row.dataset_id)
            if dataset_row is None or dataset_row.status != "FROZEN":
                return lease.commit_events(
                    status=TaskStatus.FAILED,
                    stage=TaskStage.VALIDATE,
                    error_code=ErrorCode.EVAL_DATASET_INVALID,
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.TASK,
                            ref_id=str(run_row.dataset_id),
                            code=ErrorCode.EVAL_DATASET_INVALID,
                            retryable=False,
                        )
                    ],
                )
            sample_rows = list(
                session.execute(
                    sa.select(EvalSampleModel)
                    .where(EvalSampleModel.dataset_id == dataset_row.id)
                    .order_by(EvalSampleModel.created_at.asc(), EvalSampleModel.id.asc())
                )
                .scalars()
                .all()
            )
            matrix = [LlmMatrixItem.model_validate(item) for item in run_row.matrix]
            gate_policy_raw = dict(run_row.gate_policy or {})
            raw_policy_version = str(
                gate_policy_raw.get("policy_version")
                or gate_policy_raw.get("version")
                or "wave2-report-only@1"
            )
            raw_mode_str = gate_policy_raw.get("mode")
            expected_mode = (
                GateMode.ENFORCE if raw_mode_str == GateMode.ENFORCE.value else None
            )
            try:
                resolved_policy: QualityGatePolicy = resolve_gate_policy_in_session(
                    session,
                    raw_policy_version,
                    expected_mode=expected_mode,
                )
            except ApdContractError as exc:
                return lease.commit_events(
                    status=TaskStatus.FAILED,
                    stage=TaskStage.VALIDATE,
                    error_code=exc.code,
                    errors=exc.errors,
                )
            baseline_run_id = str(run_row.baseline_run_id) if run_row.baseline_run_id else None
            baseline_report_obj_id: uuid.UUID | None = None
            if run_row.baseline_run_id is not None:
                base_row = session.get(LlmEvalRunModel, run_row.baseline_run_id)
                if base_row is not None:
                    baseline_report_obj_id = base_row.report_object_id

            task_row = session.get(TaskModel, task_uuid)
            snapshot_meta = dict(task_row.snapshot or {}) if task_row else {}
            budget = EvalBudget.model_validate(snapshot_meta.get("budget") or {})
            run_allow_judge = bool(self._allow_external_judge) and bool(
                snapshot_meta.get("allow_external_judge", False)
            )

            sample_specs: list[EvalSampleSpec] = []
            inputs_by_sample: dict[str, list[tuple[str, SourceRef]]] = {}
            any_sensitive = False
            for s_row in sample_rows:
                if s_row.sensitivity_level == SensitivityLevel.SENSITIVE.value:
                    any_sensitive = True
                gold_manifest = _load_gold_manifest(session, self._object_store, s_row)
                in_refs = _load_sample_inputs(session, s_row)
                inputs_by_sample[str(s_row.id)] = in_refs
                sample_specs.append(
                    EvalSampleSpec(
                        sample_id=str(s_row.id),
                        sample_ref=s_row.sample_ref,
                        sensitivity_level=SensitivityLevel(s_row.sensitivity_level),
                        split=s_row.split,  # type: ignore[arg-type]
                        input_ref=in_refs[0][1],
                        gold_fields=gold_manifest.merged_fields(),
                        gold_tiers=dict(gold_manifest.tiers),
                        gold_required_evidence=dict(gold_manifest.required_evidence),
                        allowed_evidence={
                            k: [ev.model_dump(mode="json") for ev in v]
                            for k, v in gold_manifest.allowed_evidence.items()
                        },
                        pdf_fields=dict(gold_manifest.pdf_fields),
                        gold_transcript=gold_manifest.transcript,
                        template_id=str(s_row.template_id) if s_row.template_id else None,
                        batch_id=str(s_row.batch_id) if s_row.batch_id else None,
                        release_audit_id=(
                            str(s_row.release_audit_id) if s_row.release_audit_id else None
                        ),
                        tags=dict(s_row.tags or {}),
                        sample_hash=bytes32_to_hex(s_row.sample_hash),
                    )
                )

        max_sens = SensitivityLevel.SENSITIVE if any_sensitive else SensitivityLevel.NON_SENSITIVE
        try:
            enforce_eval_judge_egress(
                max_sens,
                allow_external_judge=run_allow_judge,
                ref_id=task_id,
            )
        except ApdContractError as exc:
            with session_scope(self._session_factory) as session:
                self._audit_repo.append(
                    session,
                    request_id=uuid.uuid4(),
                    action=AuditAction.POLICY_EGRESS_DENIED.value,
                    resource_type="LLM_EVAL_RUN",
                    resource_id=task_uuid,
                    sensitivity_level=max_sens.value,
                    decision="DENY",
                    reason_code=exc.code.value,
                )
            return lease.commit_events(
                status=TaskStatus.FAILED,
                stage=TaskStage.VALIDATE,
                error_code=exc.code,
                errors=exc.errors,
            )

        purpose = matrix[0].purpose
        exec_stage = TaskStage.MAP if purpose == ModelPurpose.MAP else TaskStage.EXTRACT
        total_units = len(matrix) * len(sample_specs)
        completed_units = 0
        failed_units = 0
        lease.commit_events(
            status=TaskStatus.RUNNING,
            stage=exec_stage,
            completed_units=0,
            total_units=total_units,
        )

        # Cache ParseIR per (sample_id, parser_version)
        ir_cache: dict[tuple[str, str], dict[str, ParseIR]] = {}
        llm_items: list[LlmEvalItem] = []
        report_items: list[LlmReportItemView] = []
        errors: list[ErrorItem] = []
        total_attempted = 0
        total_paired = 0
        total_failed = 0
        total_cost = Decimal("0.000000")
        calls_used = 0
        ungrounded_key_number_count = 0
        all_judge_results: list[JudgeEvaluationResult] = []
        judge_attempted_count = 0
        judge_failed_count = 0
        blind_judge: BlindJudgeEvaluator | None = None
        if (
            run_allow_judge
            and resolved_policy.coverage_strategy == CoverageStrategy.FULL_THREE_LAYER
            and max_sens == SensitivityLevel.NON_SENSITIVE
            and self._model_gateway is not None
            and purpose in {ModelPurpose.CLASSIFY, ModelPurpose.EXTRACT, ModelPurpose.MAP}
        ):
            if (
                self._quality_gate_service is not None
                and self._quality_gate_service.judge_evaluator._model_gateway
                is self._model_gateway
            ):
                blind_judge = self._quality_gate_service.judge_evaluator
            else:
                blind_judge = BlindJudgeEvaluator(
                    model_gateway=self._model_gateway,
                    model_alias=self._judge_model_alias,
                    prompt_version=self._judge_prompt_version,
                )

        for combo in matrix:
            combo_key = (
                f"{combo.parser_version}|{combo.prompt_version}|"
                f"{combo.model_name}|{combo.purpose.value}"
            )
            outcomes_by_sample: dict[str, LlmSampleOutcome] = {}
            combo_judge_results: list[JudgeEvaluationResult] = []
            combo_judge_failed = 0
            is_ext_parser = _is_external_parser(
                combo.parser_version, self._external_parser_versions
            )

            for sample in sample_specs:
                if lease.is_cancel_requested():
                    return lease.commit_events(
                        status=TaskStatus.CANCELLED,
                        stage=TaskStage.REPORT,
                        completed_units=completed_units,
                        total_units=total_units,
                    )
                lease.renew()

                budget_hit = (
                    (budget.max_calls is not None and calls_used >= budget.max_calls)
                    or (budget.max_cost is not None and total_cost >= budget.max_cost)
                )

                call_uuid = uuid.uuid4()
                req_obj: ModelRequest | None = None
                res_obj: ModelResult | None = None
                err_code: ErrorCode | None = None

                if budget_hit:
                    err_code = ErrorCode.EVAL_BUDGET_EXCEEDED
                    outcome = LlmSampleOutcome(
                        sample_id=sample.sample_id,
                        combination_key=combo_key,
                        succeeded=False,
                        error_code=err_code,
                    )
                    errors.append(
                        ErrorItem(
                            scope=ErrorScope.SAMPLE,
                            ref_id=sample.sample_id,
                            code=err_code,
                            retryable=False,
                        )
                    )
                elif is_ext_parser and sample.sensitivity_level == SensitivityLevel.SENSITIVE:
                    err_code = ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE
                    outcome = LlmSampleOutcome(
                        sample_id=sample.sample_id,
                        combination_key=combo_key,
                        succeeded=False,
                        error_code=err_code,
                    )
                    errors.append(
                        ErrorItem(
                            scope=ErrorScope.PROVIDER,
                            ref_id=combo.parser_version,
                            code=err_code,
                            retryable=False,
                        )
                    )
                else:
                    outcome, req_obj, res_obj, err_code = self._run_regression_sample(
                        task_id=task_id,
                        call_id=str(call_uuid),
                        sample=sample,
                        combo=combo,
                        combo_key=combo_key,
                        input_refs=inputs_by_sample[sample.sample_id],
                        is_external_parser=is_ext_parser,
                        ir_cache=ir_cache,
                    )
                    if not outcome.succeeded and err_code is not None:
                        errors.append(
                            ErrorItem(
                                scope=ErrorScope.SAMPLE,
                                ref_id=sample.sample_id,
                                code=err_code,
                                retryable=False,
                            )
                        )

                calls_used += 1
                total_cost += outcome.cost
                outcomes_by_sample[sample.sample_id] = outcome
                if not outcome.succeeded:
                    failed_units += 1
                else:
                    for path, pred_val in outcome.predictions.items():
                        if (
                            path in _KEY_NUMBER_PATHS
                            and pred_val is not None
                            and not outcome.evidence_supported.get(path, True)
                        ):
                            ungrounded_key_number_count += 1

                sample_judge_res: JudgeEvaluationResult | None = None
                sample_judge_err: ErrorCode | None = None
                sample_judge_retryable = False
                if (
                    blind_judge is not None
                    and outcome.succeeded
                    and res_obj is not None
                    and req_obj is not None
                    and sample.sensitivity_level == SensitivityLevel.NON_SENSITIVE
                ):
                    judge_attempted_count += 1
                    approved_ev: list[EvidenceRef] = [
                        ev for cand in res_obj.candidates for ev in cand.evidence
                    ]
                    if not approved_ev:
                        for doc_id_key, allowed_items in sample.allowed_evidence.items():
                            for item in allowed_items:
                                approved_ev.append(
                                    EvidenceRef(
                                        doc_id=str(item.get("doc_id") or doc_id_key),
                                        page=int(item.get("page") or 1),
                                        evidence_snippet=item.get("snippet"),
                                    )
                                )
                    if not approved_ev:
                        judge_failed_count += 1
                        combo_judge_failed += 1
                        sample_judge_err = ErrorCode.FIELD_EVIDENCE_INVALID
                        errors.append(
                            ErrorItem(
                                scope=ErrorScope.SAMPLE,
                                ref_id=sample.sample_id,
                                code=sample_judge_err,
                                retryable=False,
                            )
                        )
                    else:
                        cand_out: dict[str, Any] = {
                            cand.field_path: cand.value for cand in res_obj.candidates
                        } or dict(res_obj.structured_output)
                        try:
                            sample_judge_res = blind_judge.evaluate_judge(
                                JudgeEvaluationRequest(
                                    judge_request_id=f"jreq-{uuid.uuid4().hex[:12]}",
                                    run_id=task_id,
                                    target_call_id=str(call_uuid),
                                    target_purpose=combo.purpose,  # type: ignore[arg-type]
                                    sensitivity_level=SensitivityLevel.NON_SENSITIVE,
                                    source_refs=list(req_obj.source_refs),
                                    candidate_alias=f"slot-{combo.model_name}",
                                    prompt_text=(
                                        f"Evaluate {combo.purpose.value} outputs for "
                                        f"sample {sample.sample_ref}."
                                    ),
                                    approved_evidence=approved_ev,
                                    candidate_output=cand_out,
                                    allow_external_egress=True,
                                )
                            )
                            combo_judge_results.append(sample_judge_res)
                            all_judge_results.append(sample_judge_res)
                        except ApdContractError as j_exc:
                            judge_failed_count += 1
                            combo_judge_failed += 1
                            sample_judge_err = j_exc.code
                            errors.append(
                                ErrorItem(
                                    scope=ErrorScope.SAMPLE,
                                    ref_id=sample.sample_id,
                                    code=j_exc.code,
                                    retryable=False,
                                )
                            )
                        except Exception:
                            judge_failed_count += 1
                            combo_judge_failed += 1
                            sample_judge_err = ErrorCode.SYS_UNAVAILABLE
                            sample_judge_retryable = True
                            errors.append(
                                ErrorItem(
                                    scope=ErrorScope.SAMPLE,
                                    ref_id=sample.sample_id,
                                    code=ErrorCode.SYS_UNAVAILABLE,
                                    retryable=True,
                                )
                            )

                # Compute per-sample R, G, total_score and persist ModelCall + LlmEvalScore
                sample_item, _ = aggregate_llm_metrics(
                    combination_key=combo_key,
                    parser_version=combo.parser_version,
                    prompt_version=combo.prompt_version,
                    model_name=combo.model_name,
                    purpose=combo.purpose,
                    samples=[sample],
                    outcomes_by_sample={sample.sample_id: outcome},
                    has_gold=True,
                )
                s_rule = sample_item.rule_score if sample_item.rule_score is not None else 0.0
                s_gold = sample_item.golden_score
                s_judge = sample_judge_res.judge_score if sample_judge_res is not None else None
                s_total = compute_llm_total_score(s_rule, s_gold, s_judge)
                score_details = {
                    "purpose": combo.purpose.value,
                    "parser_version": combo.parser_version,
                    "prompt_version": combo.prompt_version,
                    "model_name": combo.model_name,
                    "model_revision": combo.model_revision or "rev-1",
                    "rule_breakdown": {
                        "input_integrity": outcome.input_integrity,
                        "schema_validity": outcome.schema_validity,
                        "type_format": outcome.type_format,
                        "cross_field_logic": outcome.cross_field_logic,
                        "evidence_grounding": outcome.evidence_grounding,
                    },
                    "exact_match": _metric_to_dict(sample_item.exact_match),
                    "normalized_match": _metric_to_dict(sample_item.normalized_match),
                    "abstention_precision": _metric_to_dict(sample_item.abstention_precision),
                    "hallucination_rate": _metric_to_dict(sample_item.hallucination_rate),
                    "grounding_accuracy": _metric_to_dict(sample_item.grounding_accuracy),
                }
                if sample_judge_res is not None:
                    score_details["judge"] = {
                        "judge_call_id": sample_judge_res.judge_call_id,
                        "judge_score": sample_judge_res.judge_score,
                        "rubric_version": sample_judge_res.rubric_version,
                    }
                elif sample_judge_err is not None:
                    score_details["judge_error"] = sample_judge_err.value

                with session_scope(self._session_factory) as session:
                    prompt_row = _ensure_prompt_row(
                        session,
                        purpose=combo.purpose,
                        prompt_version=combo.prompt_version,
                        output_schema=(
                            req_obj.output_schema if req_obj else {"type": "object"}
                        ),
                    )
                    in_bytes = json.dumps(
                        {
                            "sample_id": sample.sample_id,
                            "combo_key": combo_key,
                        },
                        sort_keys=True,
                    ).encode("utf-8")
                    in_obj = _ensure_trace_object(
                        session,
                        object_id=uuid.uuid4(),
                        task_id=task_id,
                        call_id=str(call_uuid),
                        direction="input",
                        payload_bytes=in_bytes,
                        sensitivity_level=sample.sensitivity_level,
                        purpose=ObjectPurpose.MODEL_INPUT,
                    )
                    out_obj_id: uuid.UUID | None = None
                    out_hash: bytes | None = None
                    if res_obj is not None:
                        out_bytes = json.dumps(
                            {"candidate_count": len(res_obj.candidates)},
                            sort_keys=True,
                        ).encode("utf-8")
                        out_obj = _ensure_trace_object(
                            session,
                            object_id=uuid.uuid4(),
                            task_id=task_id,
                            call_id=str(call_uuid),
                            direction="output",
                            payload_bytes=out_bytes,
                            sensitivity_level=sample.sensitivity_level,
                            purpose=ObjectPurpose.MODEL_OUTPUT,
                        )
                        out_obj_id = out_obj.id
                        out_hash = hex_to_bytes32(hashlib.sha256(out_bytes).hexdigest())

                    masking = (
                        res_obj.masking_mode
                        if res_obj is not None
                        else (
                            MaskingMode.PII_MASKED
                            if sample.sensitivity_level == SensitivityLevel.SENSITIVE
                            else MaskingMode.NONE
                        )
                    )
                    call_row = ModelCallModel(
                        id=call_uuid,
                        task_id=task_uuid,
                        purpose=combo.purpose.value,
                        prompt_id=prompt_row.id,
                        parser_version=combo.parser_version,
                        model_name=res_obj.model_name if res_obj else combo.model_name,
                        model_revision=(
                            res_obj.model_revision
                            if res_obj
                            else (combo.model_revision or "rev-1")
                        ),
                        attempt=res_obj.attempt if res_obj else 1,
                        input_object_id=in_obj.id,
                        output_object_id=out_obj_id,
                        input_hash=hex_to_bytes32(hashlib.sha256(in_bytes).hexdigest()),
                        output_hash=out_hash,
                        masking_mode=masking.value,
                        input_tokens=outcome.input_tokens,
                        output_tokens=outcome.output_tokens,
                        duration_ms=int(outcome.duration_ms),
                        cost=outcome.cost,
                        currency=outcome.currency,
                        error_code=err_code.value if err_code else None,
                        parameters=dict(combo.parameters),
                    )
                    session.add(call_row)
                    session.flush()

                    judge_call_uuid: uuid.UUID | None = None
                    if sample_judge_res is not None:
                        try:
                            cand_juuid = uuid.UUID(sample_judge_res.judge_call_id)
                            if session.get(ModelCallModel, cand_juuid) is not None:
                                judge_call_uuid = cand_juuid
                        except ValueError:
                            judge_call_uuid = None

                    effective_score_err = err_code or sample_judge_err
                    session.add(
                        LlmEvalScoreModel(
                            run_id=task_uuid,
                            sample_id=uuid.UUID(sample.sample_id),
                            call_id=call_uuid,
                            judge_call_id=judge_call_uuid,
                            combination_key=combo_key,
                            rule_score=Decimal(str(s_rule)),
                            golden_score=Decimal(str(s_gold)) if s_gold is not None else None,
                            judge_score=(
                                Decimal(str(s_judge)) if s_judge is not None else None
                            ),
                            total_score=Decimal(str(s_total)) if s_total is not None else None,
                            details=score_details,
                            error_code=effective_score_err.value if effective_score_err else None,
                        )
                    )

                completed_units += 1
                evt_list: list[TaskEventData] = [
                    EvalProgressEventData(
                        task_id=task_id,
                        revision=lease.revision + 1,
                        completed_units=completed_units,
                        total_units=total_units,
                        failed_units=failed_units,
                    )
                ]
                if err_code is not None:
                    evt_list.append(
                        ErrorEventData(
                            task_id=task_id,
                            revision=lease.revision + 1,
                            code=err_code,
                            scope=ErrorScope.SAMPLE,
                            ref_id=sample.sample_id,
                            retryable=False,
                        )
                    )
                if sample_judge_err is not None:
                    evt_list.append(
                        ErrorEventData(
                            task_id=task_id,
                            revision=lease.revision + 1,
                            code=sample_judge_err,
                            scope=ErrorScope.SAMPLE,
                            ref_id=sample.sample_id,
                            retryable=sample_judge_retryable,
                        )
                    )
                lease.commit_events(
                    status=TaskStatus.RUNNING,
                    stage=TaskStage.SCORE,
                    completed_units=completed_units,
                    total_units=total_units,
                    event_datas=evt_list,
                )

            agg_item, agg_cov = aggregate_llm_metrics(
                combination_key=combo_key,
                parser_version=combo.parser_version,
                prompt_version=combo.prompt_version,
                model_name=combo.model_name,
                purpose=combo.purpose,
                samples=sample_specs,
                outcomes_by_sample=outcomes_by_sample,
                has_gold=True,
            )
            target_strategy = resolved_policy.coverage_strategy
            effective_combo_judges = (
                combo_judge_results
                if target_strategy == CoverageStrategy.FULL_THREE_LAYER
                and combo_judge_failed == 0
                and len(combo_judge_results) == len(sample_specs)
                else []
            )
            agg_item = apply_judge_results_to_llm_item(
                agg_item,
                effective_combo_judges,
                coverage_strategy=target_strategy,
            )
            llm_items.append(agg_item)
            report_items.append(
                LlmReportItemView(
                    combination_key=agg_item.combination_key,
                    parser_version=agg_item.parser_version,
                    prompt_version=agg_item.prompt_version,
                    model_name=agg_item.model_name,
                    purpose=agg_item.purpose,
                    rule_score=agg_item.rule_score,
                    golden_score=agg_item.golden_score,
                    judge_score=agg_item.judge_score,
                    total_score=agg_item.total_score,
                    exact_match=agg_item.exact_match.value if agg_item.exact_match else None,
                    normalized_match=(
                        agg_item.normalized_match.value if agg_item.normalized_match else None
                    ),
                    abstention_precision=(
                        agg_item.abstention_precision.value
                        if agg_item.abstention_precision
                        else None
                    ),
                    hallucination_rate=(
                        agg_item.hallucination_rate.value if agg_item.hallucination_rate else None
                    ),
                    grounding_accuracy=(
                        agg_item.grounding_accuracy.value if agg_item.grounding_accuracy else None
                    ),
                    input_tokens=agg_item.input_tokens,
                    output_tokens=agg_item.output_tokens,
                    p95_ms=agg_item.p95_ms,
                    cost=agg_item.cost,
                    currency=agg_item.currency,
                    gate_status=GateStatus.PENDING,
                    reasons=list(agg_item.reasons),
                    metrics_detail={
                        "exact_match": _metric_to_dict(agg_item.exact_match),
                        "normalized_match": _metric_to_dict(agg_item.normalized_match),
                        "abstention_precision": _metric_to_dict(agg_item.abstention_precision),
                        "hallucination_rate": _metric_to_dict(agg_item.hallucination_rate),
                        "grounding_accuracy": _metric_to_dict(agg_item.grounding_accuracy),
                    },
                )
            )
            total_attempted += agg_cov.attempted
            total_paired += agg_cov.paired
            total_failed += agg_cov.failed

        valid_scores = [it.total_score for it in llm_items if it.total_score is not None]
        run_total_score = (
            min(valid_scores) if len(valid_scores) == len(llm_items) and valid_scores else None
        )
        baseline_delta: dict[str, float | None] = {}
        baseline_eval_report: EvalReport | None = None
        if baseline_report_obj_id is not None:
            with session_scope(self._session_factory) as session:
                base_obj = session.get(ObjectModel, baseline_report_obj_id)
                if base_obj is not None:
                    base_ref = SourceRef(
                        object_id=str(base_obj.id),
                        version_id=base_obj.version_id,
                        sha256=bytes32_to_hex(base_obj.sha256),
                        media_type=base_obj.media_type,
                        sensitivity_level=SensitivityLevel(base_obj.sensitivity_level),
                        size_bytes=base_obj.size_bytes,
                    )
                    base_data = LlmEvalReportData.model_validate(
                        json.loads(self._object_store.open_version(base_ref).decode("utf-8"))
                    )
                    baseline_eval_report = _llm_report_data_to_eval_report(base_data)
                    if run_total_score is not None and base_data.total_score is not None:
                        baseline_delta["total_score"] = round(
                            run_total_score - base_data.total_score, 3
                        )

        final_status = LocalEvaluationService._resolve_eval_task_status(
            attempted=total_attempted,
            paired=total_paired,
            failed=total_failed,
        )

        # Evaluate QualityGateVerdict via QualityGateEvaluator (no hardcoded stub).
        if resolved_policy.coverage_strategy == CoverageStrategy.RULE_ONLY:
            required_layers_ok = bool(llm_items) and all(
                it.rule_score is not None for it in llm_items
            )
        elif resolved_policy.coverage_strategy == CoverageStrategy.RULE_AND_GOLDEN:
            required_layers_ok = bool(llm_items) and all(
                it.rule_score is not None and it.golden_score is not None for it in llm_items
            )
        else:
            required_layers_ok = (
                bool(llm_items)
                and judge_failed_count == 0
                and all(
                    it.rule_score is not None
                    and it.golden_score is not None
                    and it.judge_score is not None
                    for it in llm_items
                )
            )

        blind_judge_completed = (
            resolved_policy.coverage_strategy == CoverageStrategy.FULL_THREE_LAYER
            and blind_judge is not None
            and judge_failed_count == 0
            and judge_attempted_count == total_units
            and len(all_judge_results) == total_units
            and bool(llm_items)
            and all(it.judge_score is not None for it in llm_items)
        )
        observed_critical_counts = [
            int(
                max(
                    0.0,
                    (it.normalized_match.denominator or 0.0)
                    - (it.abstention_precision.denominator or 0.0),
                )
            )
            if it.normalized_match is not None and it.abstention_precision is not None
            else 0
            for it in llm_items
        ]
        observed_abstention_counts = [
            int(it.abstention_precision.denominator or 0.0)
            if it.abstention_precision is not None
            else 0
            for it in llm_items
        ]
        missing_denoms: list[str] = []
        if resolved_policy.coverage_strategy in {
            CoverageStrategy.RULE_AND_GOLDEN,
            CoverageStrategy.FULL_THREE_LAYER,
        }:
            for it in llm_items:
                for m_name, m_val in (
                    ("normalized_match", it.normalized_match),
                    ("abstention_precision", it.abstention_precision),
                    ("grounding_accuracy", it.grounding_accuracy),
                ):
                    if (m_val is None or not m_val.applicable) and m_name not in missing_denoms:
                        missing_denoms.append(m_name)

        prior_check = QualityGatePriorCheck(
            regression_tasks_all_succeeded=(
                final_status == TaskStatus.SUCCEEDED and total_failed == 0
            ),
            required_layers_present=required_layers_ok,
            baseline_present=baseline_eval_report is not None,
            blind_judge_completed=blind_judge_completed,
            min_observed_critical_field_count=(
                min(observed_critical_counts) if observed_critical_counts else 0
            ),
            observed_abstention_count=(
                min(observed_abstention_counts) if observed_abstention_counts else 0
            ),
            missing_denominator_metrics=missing_denoms,
            unauthorized_egress_detected=any(
                err.code
                in {ErrorCode.POLICY_EGRESS_DENIED, ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE}
                for err in errors
            ),
            ungrounded_key_number_count=ungrounded_key_number_count,
        )
        eval_report = EvalReport(
            task_id=task_id,
            eval_kind=TaskKind.LLM_EVAL,
            status=final_status,
            gate_mode=resolved_policy.mode,
            coverage_strategy=resolved_policy.coverage_strategy,
            total_score=run_total_score,
            coverage=EvalCoverage(
                attempted=total_attempted,
                paired=total_paired,
                failed=total_failed,
            ),
            llm_items=llm_items,
            total_cost=total_cost,
            currency=budget.currency,
            errors=errors,
        )
        if self._quality_gate_service is not None:
            verdict = self._quality_gate_service.evaluate_gate(
                eval_report,
                resolved_policy,
                prior_check,
                baseline=baseline_eval_report,
                eval_mode=LlmEvalMode.REGRESSION,
            )
        else:
            verdict = QualityGateEvaluator().evaluate_gate(
                eval_report,
                resolved_policy,
                prior_check,
                baseline=baseline_eval_report,
                eval_mode=LlmEvalMode.REGRESSION,
            )
            PostgresQualityRepository(
                self._session_factory, audit_repo=self._audit_repo
            ).record_verdict(verdict)

        for r_item in report_items:
            r_item.gate_status = verdict.gate_status

        if blind_judge_completed:
            judge_reason = "BLIND_JUDGE_EXECUTED"
        elif judge_failed_count > 0 or (
            resolved_policy.coverage_strategy == CoverageStrategy.FULL_THREE_LAYER
            and blind_judge is not None
        ):
            judge_reason = "BLIND_JUDGE_INCOMPLETE"
        else:
            judge_reason = "EXTERNAL_JUDGE_NOT_ENABLED"
        reasons: list[str] = [judge_reason]
        for r in (
            *verdict.hard_failure_reasons,
            *verdict.threshold_failure_reasons,
            *verdict.insufficient_reasons,
        ):
            if r not in reasons:
                reasons.append(r)
        if total_failed > 0:
            reasons.append("SAMPLE_FAILURES_INCLUDED_AS_ZERO")

        resolved_policy_dict = resolved_policy.model_dump(mode="json")
        report_data = LlmEvalReportData(
            task_id=task_id,
            mode=LlmEvalMode.REGRESSION,
            status=final_status,
            gate_mode=verdict.gate_mode,
            gate_status=verdict.gate_status,
            gate_policy=resolved_policy_dict,
            total_score=run_total_score,
            baseline_run_id=baseline_run_id,
            baseline_delta=baseline_delta,
            coverage=EvalCoverage(
                attempted=total_attempted,
                paired=total_paired,
                failed=total_failed,
            ),
            total_cost=total_cost,
            currency=budget.currency,
            purpose_breakdown={
                purpose.value: {
                    "combination_count": len(report_items),
                    "min_total_score": run_total_score,
                }
            },
            items=report_items,
            gate_verdict=verdict,
            reasons=reasons,
        )
        report_bytes = report_data.model_dump_json().encode("utf-8")
        report_ref = _store_eval_bytes(
            self._object_store,
            task_id=task_id,
            kind="llm-report",
            data=report_bytes,
            media_type="application/json",
            sensitivity_level=SensitivityLevel.NON_SENSITIVE,
            purpose=ObjectPurpose.EVAL_REPORT,
        )

        with session_scope(self._session_factory) as session:
            session.execute(
                sa.update(LlmEvalRunModel)
                .where(LlmEvalRunModel.task_id == task_uuid)
                .values(
                    gate_policy=resolved_policy_dict,
                    gate_status=verdict.gate_status.value,
                    total_score=(
                        Decimal(str(run_total_score)) if run_total_score is not None else None
                    ),
                    report_object_id=uuid.UUID(report_ref.object_id),
                )
            )
            self._audit_repo.append(
                session,
                request_id=uuid.uuid4(),
                action=AuditAction.EVAL_EXECUTED.value,
                resource_type="LLM_EVAL_RUN",
                resource_id=task_uuid,
                sensitivity_level=max_sens.value,
                decision="ALLOW",
                reason_code=verdict.gate_status.value,
                context={
                    "mode": LlmEvalMode.REGRESSION.value,
                    "gate_mode": verdict.gate_mode.value,
                    "gate_status": verdict.gate_status.value,
                    "can_cutover": verdict.can_cutover,
                    "total_score": run_total_score,
                },
            )

        return lease.commit_events(
            status=final_status,
            stage=TaskStage.REPORT,
            completed_units=completed_units,
            total_units=total_units,
            error_code=errors[0].code if final_status == TaskStatus.FAILED and errors else None,
            errors=errors,
        )

    def _run_regression_sample(
        self,
        *,
        task_id: str,
        call_id: str,
        sample: EvalSampleSpec,
        combo: LlmMatrixItem,
        combo_key: str,
        input_refs: list[tuple[str, SourceRef]],
        is_external_parser: bool,
        ir_cache: dict[tuple[str, str], dict[str, ParseIR]],
    ) -> tuple[LlmSampleOutcome, ModelRequest | None, ModelResult | None, ErrorCode | None]:
        cache_key = (sample.sample_id, combo.parser_version)
        try:
            ir_by_doc = ir_cache.get(cache_key)
            if ir_by_doc is None:
                adapter: ParserAdapter
                route: ParseRoute
                if is_external_parser:
                    if self._external_parser is None:
                        raise ApdContractError(
                            ErrorCode.SYS_UNAVAILABLE,
                            f"External parser {combo.parser_version} unavailable",
                        )
                    adapter = self._external_parser
                    route = ParseRoute.EXTERNAL
                else:
                    adapter = self._local_parser
                    route = ParseRoute.LOCAL
                ir_by_doc = {}
                for doc_id, sref in input_refs:
                    ir_doc = adapter.parse(
                        ParseRequest(
                            doc_id=doc_id,
                            source_ref=sref,
                            route=route,
                            parser_version=combo.parser_version,
                        )
                    )
                    if not ir_doc.pages:
                        raise ApdContractError(
                            ErrorCode.PARSE_PAGE_FAILED,
                            f"Parser {combo.parser_version} produced zero pages",
                        )
                    ir_by_doc[doc_id] = ir_doc
                ir_cache[cache_key] = ir_by_doc

            if self._sample_predictor is not None:
                model_req, model_res = self._sample_predictor(sample, combo, ir_by_doc)
            else:
                model_req, model_res = self._invoke_gateway_for_sample(
                    task_id=task_id,
                    call_id=call_id,
                    sample=sample,
                    combo=combo,
                    input_refs=input_refs,
                    ir_by_doc=ir_by_doc,
                )

            if model_res.error_code is not None:
                return (
                    LlmSampleOutcome(
                        sample_id=sample.sample_id,
                        combination_key=combo_key,
                        succeeded=False,
                        error_code=model_res.error_code,
                        input_tokens=model_res.usage.input_tokens,
                        output_tokens=model_res.usage.output_tokens,
                        duration_ms=float(model_res.usage.duration_ms),
                        cost=model_res.usage.cost,
                        currency=model_res.usage.currency,
                    ),
                    model_req,
                    model_res,
                    model_res.error_code,
                )

            breakdown = compute_online_rule_breakdown(
                model_req, model_res, ir_by_doc_id=ir_by_doc
            )
            predictions: dict[str, Any] = {}
            evidence_by_path: dict[str, list[Any]] = {}
            for cand in model_res.candidates:
                predictions[cand.field_path] = cand.value
                evidence_by_path[cand.field_path] = list(cand.evidence)

            evidence_supported, grounding_hits = evaluate_llm_prediction_against_sample(
                sample=sample,
                predictions=predictions,
                evidence_by_path=evidence_by_path,
                ir_by_doc_id=ir_by_doc,
            )
            return (
                LlmSampleOutcome(
                    sample_id=sample.sample_id,
                    combination_key=combo_key,
                    succeeded=True,
                    input_tokens=model_res.usage.input_tokens,
                    output_tokens=model_res.usage.output_tokens,
                    duration_ms=float(model_res.usage.duration_ms),
                    cost=model_res.usage.cost,
                    currency=model_res.usage.currency,
                    input_integrity=breakdown["input_integrity"],
                    schema_validity=breakdown["schema_validity"],
                    type_format=breakdown["type_format"],
                    cross_field_logic=breakdown["cross_field_logic"],
                    evidence_grounding=breakdown["evidence_grounding"],
                    predictions=predictions,
                    grounding_hits=grounding_hits,
                    evidence_supported=evidence_supported,
                ),
                model_req,
                model_res,
                None,
            )
        except ApdContractError as exc:
            return (
                LlmSampleOutcome(
                    sample_id=sample.sample_id,
                    combination_key=combo_key,
                    succeeded=False,
                    error_code=exc.code,
                ),
                None,
                None,
                exc.code,
            )

    def _invoke_gateway_for_sample(
        self,
        *,
        task_id: str,
        call_id: str,
        sample: EvalSampleSpec,
        combo: LlmMatrixItem,
        input_refs: list[tuple[str, SourceRef]],
        ir_by_doc: dict[str, ParseIR],
    ) -> tuple[ModelRequest, ModelResult]:
        if self._model_gateway is None:
            raise ApdContractError(
                ErrorCode.SYS_UNAVAILABLE,
                "ModelGateway is not configured for LLM_EVAL",
            )
        ir_context = [
            {
                "doc_id": doc_id,
                "pages": [
                    {"page": p.page, "text": p.markdown}
                    for p in ir_doc.pages
                ],
            }
            for doc_id, ir_doc in ir_by_doc.items()
        ]
        is_sensitive = sample.sensitivity_level == SensitivityLevel.SENSITIVE
        allow_egress = bool(combo.parameters.get("allow_external_egress", not is_sensitive))
        if combo.purpose == ModelPurpose.EXTRACT:
            default_schema: dict[str, Any] = {
                "type": "object",
                "required": ["fields"],
                "properties": {"fields": {"type": "array"}},
            }
        elif combo.purpose == ModelPurpose.MAP:
            default_schema = {
                "type": "object",
                "required": ["field_id", "field_paths", "transform_id", "reason"],
                "properties": {
                    "field_id": {"type": "string"},
                    "field_paths": {"type": "array"},
                    "transform_id": {"type": ["string", "null"]},
                    "reason": {"type": "string"},
                },
            }
        else:
            default_schema = {
                "type": "object",
                "required": ["category", "confidence"],
                "properties": {
                    "category": {"type": ["string", "null"]},
                    "confidence": {"type": "number"},
                },
            }
        model_req = ModelRequest(
            call_id=call_id,
            task_id=task_id,
            purpose=combo.purpose,
            source_refs=[ref for _, ref in input_refs],
            sensitivity_level=sample.sensitivity_level,
            prompt_version=combo.prompt_version,
            model_alias=combo.model_name,
            output_schema=default_schema,
            payload={
                "documents": ir_context,
                "field_paths": sorted(sample.gold_fields.keys()),
                "parser_version": combo.parser_version,
            },
            budget=ModelBudget(max_input_tokens=4096, max_output_tokens=1024),
            masking_mode=MaskingMode.PII_MASKED if is_sensitive else MaskingMode.NONE,
            allow_external_egress=allow_egress,
            temperature=float(combo.parameters.get("temperature", 0.0)),
        )
        model_res = self._model_gateway.invoke(model_req)
        return model_req, model_res


__all__ = [
    "LlmEvalRunner",
    "ParserEvalRunner",
    "load_template_schema_and_source",
]
