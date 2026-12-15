"""Tests for contract model validation, extra='forbid', Refs, and v1.1 invariants."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError

from apd.contracts import (
    AlertLevel,
    AuthorityLevel,
    BaseProfile,
    CompanyResolution,
    ConfirmationStatus,
    ConflictCandidate,
    ConflictDecision,
    ConflictRecord,
    CredentialRedactionEvent,
    DocumentCategory,
    DocumentClassification,
    ElementKind,
    ErrorCode,
    ErrorScope,
    EvalDatasetKind,
    EvalDatasetRef,
    EvalDatasetStatus,
    EvalRequest,
    EvidenceRef,
    FieldQualityResult,
    FillFieldPlan,
    FillPlan,
    FixedPipelineConfig,
    IRElement,
    IRFailedPage,
    IRPage,
    LlmEvalMode,
    LlmMatrixItem,
    MaskingMode,
    ModelBudget,
    ModelPurpose,
    ModelRequest,
    PageKind,
    ParseIR,
    ParserEvalMode,
    ParseRoute,
    PdfReadyEventData,
    ProfileField,
    QualityCheckItem,
    RenderCheck,
    RenderFieldResult,
    RenderResult,
    RenderStatus,
    ResolutionMethod,
    SensitivityLevel,
    SourceRef,
    SseEventType,
    TaskContext,
    TaskContextEntry,
    TaskEvent,
    TaskKind,
    TaskQuality,
    TaskSnapshot,
    TaskStage,
    TaskStatus,
    TemplateFieldMapping,
    TemplateMode,
    TemplateSchema,
    TemplateStatus,
    ValueSourceTier,
)


def _valid_source_ref(sensitivity: SensitivityLevel = SensitivityLevel.SENSITIVE) -> SourceRef:
    return SourceRef(
        object_id="obj-1",
        version_id="v1",
        sha256="a" * 64,
        media_type="application/pdf",
        sensitivity_level=sensitivity,
        doc_id="doc-1",
    )


def test_ref_forbids_urls_paths_and_mutation() -> None:
    ref = _valid_source_ref()
    with pytest.raises(ValidationError):
        ref.object_id = "obj-2"  # type: ignore[misc]

    for bad_id in ("https://example.invalid/file", "bucket/key", "../secret", "eval(1)"):
        with pytest.raises(ValidationError):
            SourceRef(
                object_id=bad_id,
                version_id="v1",
                sha256="a" * 64,
                media_type="application/pdf",
                sensitivity_level=SensitivityLevel.SENSITIVE,
            )


def test_parse_ir_invariants_and_visual_evidence_skip() -> None:
    valid_ir = ParseIR(
        doc_id="doc-1",
        sha256="b" * 64,
        media_type="application/pdf",
        page_count=2,
        language=["en"],
        parser_version="local-cpu@1",
        route=ParseRoute.LOCAL,
        pages=[
            IRPage(
                page=1,
                page_kind=PageKind.PHYSICAL,
                width=612,
                height=792,
                source_ref="page-ref-1",
                markdown="Example Company",
                elements=[
                    IRElement(
                        element_id="e1",
                        kind=ElementKind.TEXT,
                        order=1,
                        bbox=(0.1, 0.1, 0.5, 0.2),
                        text="Example Company",
                        confidence=0.98,
                    )
                ],
                duration_ms=25,
            )
        ],
        failed_pages=[IRFailedPage(page=2, error_code=ErrorCode.PARSE_PAGE_FAILED)],
        redaction_events=[
            CredentialRedactionEvent(
                doc_id="doc-1",
                rule_version="redact@1",
                redaction_count=1,
                page=1,
            )
        ],
        duration_ms=40,
        cost=Decimal("0.000000"),
    )
    assert valid_ir.schema_version == "ir.v1"

    # Overlapping pages and failed_pages must fail
    with pytest.raises(ValidationError):
        ParseIR(
            doc_id="doc-1",
            sha256="b" * 64,
            media_type="application/pdf",
            page_count=1,
            parser_version="local-cpu@1",
            route=ParseRoute.LOCAL,
            pages=[
                IRPage(
                    page=1,
                    page_kind=PageKind.PHYSICAL,
                    width=612,
                    height=792,
                    source_ref="page-ref-1",
                    duration_ms=10,
                )
            ],
            failed_pages=[IRFailedPage(page=1, error_code=ErrorCode.PARSE_PAGE_FAILED)],
            duration_ms=10,
        )

    # Visual evidence page with non-empty markdown must fail
    with pytest.raises(ValidationError):
        ParseIR(
            doc_id="doc-2",
            sha256="c" * 64,
            media_type="image/jpeg",
            page_count=1,
            parser_version="local-cpu@1",
            route=ParseRoute.LOCAL,
            pages=[
                IRPage(
                    page=1,
                    page_kind=PageKind.PHYSICAL,
                    width=800,
                    height=600,
                    source_ref="page-ref-1",
                    markdown="SHOULD BE EMPTY",
                    duration_ms=5,
                )
            ],
            classifications=[
                DocumentClassification(
                    doc_id="doc-2",
                    pages=[1],
                    category=DocumentCategory.VISUAL_EVIDENCE_STREETVIEW,
                    confidence=0.99,
                )
            ],
            duration_ms=5,
        )


def test_model_request_sensitivity_and_judge_egress_policy() -> None:
    budget = ModelBudget(max_input_tokens=4000, max_output_tokens=1000)
    with pytest.raises(ValidationError):
        ModelRequest(
            task_id="task-1",
            purpose=ModelPurpose.JUDGE,
            source_refs=[_valid_source_ref(SensitivityLevel.SENSITIVE)],
            sensitivity_level=SensitivityLevel.SENSITIVE,
            prompt_version="judge@1",
            model_alias="judge-external",
            output_schema={"type": "object"},
            budget=budget,
            masking_mode=MaskingMode.PII_MASKED,
            allow_external_egress=True,
        )

    with pytest.raises(ValidationError):
        ModelRequest(
            task_id="task-2",
            purpose=ModelPurpose.EXTRACT,
            source_refs=[_valid_source_ref(SensitivityLevel.SENSITIVE)],
            sensitivity_level=SensitivityLevel.SENSITIVE,
            prompt_version="extract@1",
            model_alias="extract-external",
            output_schema={"type": "object"},
            budget=budget,
            masking_mode=MaskingMode.NONE,
            allow_external_egress=True,
        )


def test_profile_and_task_context_static_dynamic_isolation() -> None:
    evidence = EvidenceRef(doc_id="doc-1", page=1, evidence_snippet="SYNTHETIC LOGISTICS LLC")
    conflict = ConflictRecord(
        field_path="company.legal_name",
        decision=ConflictDecision.MODEL,
        reason="AUTHORITY_LEVEL_1",
        selected_value="SYNTHETIC LOGISTICS LLC",
        candidates=[
            ConflictCandidate(
                normalized_value="SYNTHETIC LOGISTICS LLC",
                authority_level=AuthorityLevel.LEVEL_1,
                doc_id="doc-1",
                page=1,
                evidence_snippet="SYNTHETIC LOGISTICS LLC",
            )
        ],
    )
    profile = BaseProfile(
        company_id="comp-1",
        resolution=CompanyResolution(
            method=ResolutionMethod.NAME_STATE,
            alert_level=AlertLevel.YELLOW,
        ),
        profile_version_id="pv-1",
        version_no=1,
        rule_version="rules@1",
        as_of_date=date(2026, 12, 12),
        sensitivity_level=SensitivityLevel.SENSITIVE,
        fields=[
            ProfileField(
                profile_field_id="pf-1",
                field_path="company.legal_name",
                raw_value="SYNTHETIC LOGISTICS LLC",
                normalized_value="SYNTHETIC LOGISTICS LLC",
                value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                confidence_score=0.95,
                alert_level=AlertLevel.YELLOW,
                confirmation_status=ConfirmationStatus.AUTO_CONFIRMED,
                evidence=[evidence],
                conflicts=[conflict],
            )
        ],
        conflicts=[conflict],
    )
    assert profile.fields[0].field_path == "company.legal_name"

    # Reject PDF field ID as field_path
    with pytest.raises(ValidationError):
        ProfileField(
            field_path="a001",
            normalized_value="SYNTHETIC LOGISTICS LLC",
            value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
            confidence_score=0.9,
            alert_level=AlertLevel.GREEN,
            confirmation_status=ConfirmationStatus.AUTO_CONFIRMED,
        )

    # Reject dynamic path in BaseProfile
    with pytest.raises(ValidationError):
        ProfileField(
            field_path="application.amount",
            normalized_value="50000",
            value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
            confidence_score=0.9,
            alert_level=AlertLevel.GREEN,
            confirmation_status=ConfirmationStatus.AUTO_CONFIRMED,
        )

    # Reject TEMPLATE_DEFAULT in BaseProfile
    with pytest.raises(ValidationError):
        ProfileField(
            field_path="bond.ad_cvd",
            normalized_value="N",
            value_source_tier=ValueSourceTier.TEMPLATE_DEFAULT,
            confidence_score=0.0,
            alert_level=AlertLevel.YELLOW,
            confirmation_status=ConfirmationStatus.AUTO_CONFIRMED,
        )

    # TaskContext rejects static prefixes in ad_hoc and non-application keys in application
    with pytest.raises(ValidationError):
        TaskContext(
            resolution=CompanyResolution(method=ResolutionMethod.EIN),
            ad_hoc={
                "company.legal_name": TaskContextEntry(
                    field_path="company.legal_name",
                    value="OVERWRITE_ATTEMPT",
                    confidence_score=0.9,
                    alert_level=AlertLevel.GREEN,
                )
            },
        )


def test_template_fill_plan_render_result_and_task_quality_invariants() -> None:
    with pytest.raises(ValidationError):
        TemplateSchema(
            template_id="tpl-1",
            template_key="customs-bond",
            mode=TemplateMode.COORDINATE_OVERLAY,
            status=TemplateStatus.PUBLISHED,
            page_count=1,
            source_hash="d" * 64,
        )

    with pytest.raises(ValidationError):
        TemplateFieldMapping(position=1, field_path=None, ad_hoc=None)

    # defaults_applied=False forbids TEMPLATE_DEFAULT
    with pytest.raises(ValidationError):
        FillPlan(
            template_id="tpl-1",
            template_key="customs-bond",
            template_version_no=1,
            base_profile_version_id="pv-1",
            company_id="comp-1",
            as_of_date=date(2026, 12, 12),
            defaults_applied=False,
            rule_version="rules@1",
            fields=[
                FillFieldPlan(
                    field_id="e001",
                    value_source_tier=ValueSourceTier.TEMPLATE_DEFAULT,
                    output_value="N",
                    confidence_score=0.0,
                    alert_level=AlertLevel.YELLOW,
                )
            ],
        )

    # failed_count > 0 forbids publishable pdf_bytes
    with pytest.raises(ValidationError):
        RenderResult(
            template_id="tpl-1",
            field_results=[
                RenderFieldResult(
                    field_id="a001",
                    value_source_tier=ValueSourceTier.ABSTAIN_NULL,
                    output_value=None,
                    confidence_score=0.0,
                    alert_level=AlertLevel.RED,
                    reason="RENDER_CLIPPED",
                    render_status=RenderStatus.FAILED,
                )
            ],
            render_check=RenderCheck(
                page_count=1,
                verified_count=0,
                blank_count=0,
                failed_count=1,
            ),
            pdf_bytes=b"%PDF-1.4 fake",
        )

    # RED field alert forces has_red_alerts=True
    with pytest.raises(ValidationError):
        TaskQuality(
            task_trust_score=0.5,
            has_red_alerts=False,
            field_qualities=[
                FieldQualityResult(
                    field_id="a002",
                    confidence_score=0.0,
                    alert_level=AlertLevel.RED,
                    checks=[
                        QualityCheckItem(
                            check_name="passport_expiry",
                            scope=ErrorScope.FIELD,
                            ref_id="a002",
                            alert_level=AlertLevel.RED,
                            passed=False,
                            code=ErrorCode.FIELD_EVIDENCE_INVALID,
                        )
                    ],
                )
            ],
        )


def test_task_snapshot_events_and_eval_request_validation() -> None:
    snap = TaskSnapshot(
        task_id="task-fill-1",
        kind=TaskKind.FILL,
        status=TaskStatus.RUNNING,
        stage=TaskStage.VERIFY,
        completed_units=10,
        total_units=166,
        revision=3,
        last_event_id="5",
    )
    assert snap.last_event_id == "5"

    with pytest.raises(ValidationError):
        TaskSnapshot(
            task_id="task-fill-2",
            kind=TaskKind.PARSE,
            status=TaskStatus.RUNNING,
            stage=TaskStage.VERIFY,
            completed_units=1,
            total_units=2,
            revision=1,
        )

    evt = TaskEvent(
        task_id="task-fill-1",
        id=6,
        event=SseEventType.PDF_READY,
        data=PdfReadyEventData(
            task_id="task-fill-1",
            revision=4,
            base_profile_version_id="pv-1",
            pdf_available=True,
            has_red_alerts=True,
        ),
    )
    assert evt.data.has_red_alerts is True

    # PARSER_EVAL BENCHMARK requires NON_SENSITIVE frozen dataset
    with pytest.raises(ValidationError):
        EvalRequest(
            eval_kind=TaskKind.PARSER_EVAL,
            parser_eval_mode=ParserEvalMode.BENCHMARK,
            parser_versions=["local-cpu@1"],
            fixed_pipeline=FixedPipelineConfig(
                prompt_version="extract@1",
                model_name="synthetic-model",
                model_revision="rev-1",
                template_id="tpl-1",
                rule_version="rules@1",
                as_of_date=date(2026, 12, 12),
            ),
            dataset=EvalDatasetRef(
                dataset_id="ds-1",
                dataset_key="bench-1",
                version_no=1,
                kind=EvalDatasetKind.GOLDEN,
                status=EvalDatasetStatus.FROZEN,
                manifest_hash="e" * 64,
                sample_count=10,
                sensitivity_level=SensitivityLevel.SENSITIVE,
            ),
        )

    # LLM_EVAL matrix must share one purpose
    with pytest.raises(ValidationError):
        EvalRequest(
            eval_kind=TaskKind.LLM_EVAL,
            llm_eval_mode=LlmEvalMode.ONLINE,
            matrix=[
                LlmMatrixItem(
                    parser_version="local-cpu@1",
                    prompt_version="extract@1",
                    model_name="m1",
                    purpose=ModelPurpose.EXTRACT,
                ),
                LlmMatrixItem(
                    parser_version="local-cpu@1",
                    prompt_version="map@1",
                    model_name="m1",
                    purpose=ModelPurpose.MAP,
                ),
            ],
        )
