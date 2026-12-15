"""Unit tests for human-standard gold_pdf pairing, 3D LLM metrics, and online rule scoring."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from apd.contracts import (
    AlertLevel,
    ErrorCode,
    EvalSplit,
    EvidenceRef,
    ExtractedFieldCandidate,
    FillFieldPlan,
    FillPlan,
    IRElement,
    IRPage,
    MappingStatus,
    MaskingMode,
    ModelBudget,
    ModelPurpose,
    ModelRequest,
    ModelResult,
    ModelUsage,
    PageKind,
    ParseIR,
    ParseRoute,
    ProvenanceInput,
    SensitivityLevel,
    SourceRef,
    TemplateSource,
    ValueSourceTier,
)
from apd.contracts.enums import ElementKind
from apd.evaluation import (
    EvalGoldManifest,
    EvalSampleSpec,
    LlmSampleOutcome,
    OnlineEvalScorer,
    aggregate_llm_metrics,
    compare_render_with_gold_pdf,
    compute_llm_total_score,
    evaluate_llm_prediction_against_sample,
    extract_gold_pdf_field_values,
    normalize_field_for_eval,
    pair_gold_pdf_with_template,
)
from apd.parsing import InMemoryObjectStore
from apd.pdf import LocalPdfEngine
from apd.templates import LocalTemplateRegistry
from tests.conftest import compute_sha256_bytes


def test_gold_pdf_extraction_pairing_and_render_comparison(
    blank_template_pdf_path: Path,
) -> None:
    blank_bytes = blank_template_pdf_path.read_bytes()
    store = InMemoryObjectStore()
    tpl_ref = store.put_verified(
        SourceRef(
            object_id="tpl-obj-1",
            version_id="v1",
            sha256=compute_sha256_bytes(blank_bytes),
            media_type="application/pdf",
            sensitivity_level=SensitivityLevel.NON_SENSITIVE,
            size_bytes=len(blank_bytes),
        ),
        blank_bytes,
    )
    tpl_source = TemplateSource(
        template_id="tpl-customs-1",
        template_key="customs-bond",
        version_no=1,
        source_ref=tpl_ref,
    )
    registry = LocalTemplateRegistry(store)
    schema = registry.inspect(tpl_source)
    # Find field mapped to company.legal_name and company.ein
    legal_field = next(
        f
        for f in schema.fields
        if any(m.field_path == "company.legal_name" for m in f.mappings)
    )
    ein_field = next(
        f for f in schema.fields if any(m.field_path == "company.ein" for m in f.mappings)
    )

    # Approve single-path mappings for deterministic pairing
    legal_field.mapping_status = MappingStatus.APPROVED
    ein_field.mapping_status = MappingStatus.APPROVED

    fill_plan = FillPlan(
        template_id=schema.template_id,
        template_key=schema.template_key,
        template_version_no=schema.version_no,
        base_profile_version_id="pv-synth-1",
        company_id="comp-synth-1",
        as_of_date=date(2026, 12, 12),
        rule_version="rules@1",
        fields=[
            FillFieldPlan(
                field_id=legal_field.field_id,
                required=True,
                inputs=[ProvenanceInput(position=1, field_path="company.legal_name")],
                value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                output_value="SYNTHETIC GOLD LOGISTICS LLC",
                confidence_score=0.96,
                alert_level=AlertLevel.GREEN,
            ),
            FillFieldPlan(
                field_id=ein_field.field_id,
                required=True,
                inputs=[ProvenanceInput(position=1, field_path="company.ein")],
                value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                output_value="00-0000042",
                confidence_score=0.98,
                alert_level=AlertLevel.GREEN,
            ),
        ],
    )
    render_result = LocalPdfEngine(store).render(tpl_source, fill_plan)
    assert render_result.pdf_bytes is not None

    # Extract human-standard values from the filled PDF
    pdf_values = extract_gold_pdf_field_values(render_result.pdf_bytes)
    assert pdf_values[legal_field.field_id] == "SYNTHETIC GOLD LOGISTICS LLC"
    assert pdf_values[ein_field.field_id] == "00-0000042"

    # Pair gold_pdf with template schema + explicit expected_nulls override
    paired = pair_gold_pdf_with_template(
        pdf_values,
        schema,
        EvalGoldManifest(expected_nulls=["application.bond_amount"]),
    )
    assert paired.fields["company.legal_name"] == "SYNTHETIC GOLD LOGISTICS LLC"
    assert paired.fields["company.ein"] == "00-0000042"
    assert "application.bond_amount" in paired.expected_nulls
    assert paired.merged_fields()["application.bond_amount"] is None

    # Compare rendered PDF output against paired gold manifest
    pred_fields, pred_tiers, rendered_ok, diag = compare_render_with_gold_pdf(
        gold_manifest=paired,
        fill_plan=fill_plan,
        render_result=render_result,
        template_schema=schema,
    )
    assert pred_fields["company.legal_name"] == "SYNTHETIC GOLD LOGISTICS LLC"
    assert pred_fields["company.ein"] == "00-0000042"
    assert pred_tiers["company.ein"] == ValueSourceTier.DOCUMENT_EXTRACTED
    assert "company.legal_name" in rendered_ok
    assert diag["pdf_pair_hits"] == 2
    assert diag["pdf_pair_total"] == 2
    assert diag["non_null_hits"] == 2
    assert diag["non_null_total"] == 2


def test_llm_normalizer_grounding_hallucination_and_abstention_metrics() -> None:
    # Verify production normalizer equivalence for normalized_match
    assert normalize_field_for_eval("company.ein", "000000042") == normalize_field_for_eval(
        "company.ein", "00-0000042"
    )
    assert normalize_field_for_eval(
        "company.registration_state", "California"
    ) == normalize_field_for_eval("company.registration_state", "CA")
    assert normalize_field_for_eval(
        "company.formation_date", "05/15/2020"
    ) == normalize_field_for_eval("company.formation_date", "2020-05-15")

    ir_doc = ParseIR(
        doc_id="doc-1",
        sha256="a" * 64,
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
                source_ref="p1",
                markdown="EIN: 00-0000042\nState: California",
                elements=[
                    IRElement(
                        element_id="e1",
                        kind=ElementKind.TEXT,
                        order=1,
                        text="EIN: 00-0000042\nState: California",
                    )
                ],
                duration_ms=10,
            )
        ],
        duration_ms=10,
    )
    sample = EvalSampleSpec(
        sample_id="s-llm-1",
        sample_ref="ref-s-llm-1",
        sensitivity_level=SensitivityLevel.NON_SENSITIVE,
        split=EvalSplit.HOLDOUT,
        input_ref=SourceRef(
            object_id="obj-1",
            version_id="v1",
            sha256="b" * 64,
            media_type="application/pdf",
            sensitivity_level=SensitivityLevel.NON_SENSITIVE,
        ),
        gold_fields={
            "company.ein": "00-0000042",
            "company.registration_state": "CA",
            "application.bond_amount": None,
            "company.trade_name": "SYNTHETIC DBA",
        },
        gold_required_evidence={"company.ein": [("doc-1", 1)]},
        allowed_evidence={
            "company.registration_state": [{"doc_id": "doc-1", "page": 1, "snippet": "California"}]
        },
        sample_hash="c" * 64,
    )

    # Prediction:
    # - company.ein: normalized match ("000000042" vs "00-0000042"), valid evidence on doc-1 p1
    # - company.registration_state: normalized match ("California" vs "CA"), valid allowed_evidence
    # - application.bond_amount: explicit None (correct abstention)
    # - company.trade_name: missing key (NOT counted as null, misses exact & norm), plus extra
    #   hallucinated field with fabricated snippet not in IR!
    predictions = {
        "company.ein": "000000042",
        "company.registration_state": "California",
        "application.bond_amount": None,
        "company.website": "https://hallucinated.invalid",
    }
    evidence_by_path = {
        "company.ein": [EvidenceRef(doc_id="doc-1", page=1, evidence_snippet="00-0000042")],
        "company.registration_state": [
            EvidenceRef(doc_id="doc-1", page=1, evidence_snippet="California")
        ],
        "company.website": [EvidenceRef(doc_id="doc-1", page=1, evidence_snippet="NOT IN IR")],
    }
    ev_supported, grounding_hits = evaluate_llm_prediction_against_sample(
        sample=sample,
        predictions=predictions,
        evidence_by_path=evidence_by_path,
        ir_by_doc_id={"doc-1": ir_doc},
    )
    assert ev_supported["company.ein"] is True
    assert ev_supported["company.website"] is False
    assert grounding_hits["company.ein"] is True
    assert grounding_hits["company.registration_state"] is True
    assert grounding_hits["company.website"] is False

    outcome = LlmSampleOutcome(
        sample_id=sample.sample_id,
        combination_key="local-cpu@1|extract@1|model-a|EXTRACT",
        succeeded=True,
        predictions=predictions,
        evidence_supported=ev_supported,
        grounding_hits=grounding_hits,
    )
    item, cov = aggregate_llm_metrics(
        combination_key="local-cpu@1|extract@1|model-a|EXTRACT",
        parser_version="local-cpu@1",
        prompt_version="extract@1",
        model_name="model-a",
        purpose=ModelPurpose.EXTRACT,
        samples=[sample],
        outcomes_by_sample={sample.sample_id: outcome},
        has_gold=True,
    )
    assert cov.attempted == 1
    assert item.judge_score is None
    # Exact match: only application.bond_amount (None == None) => 1/4 = 0.25
    assert item.exact_match is not None and item.exact_match.value == 0.25
    # Normalized match: ein + state + bond_amount(None) => 3/4 = 0.75
    assert item.normalized_match is not None and item.normalized_match.value == 0.75
    # Null precision: 1/1 = 1.0
    assert item.abstention_precision is not None and item.abstention_precision.value == 1.0
    # Grounding: ein + state hit out of 2 non-null gold items predicted => 2/2 = 1.0
    assert item.grounding_accuracy is not None and item.grounding_accuracy.value == 1.0
    assert item.total_score == compute_llm_total_score(item.rule_score, item.golden_score, None)


def test_online_eval_scorer_deterministic_rules() -> None:
    ir_doc = ParseIR(
        doc_id="doc-online-1",
        sha256="d" * 64,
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
                source_ref="p1",
                markdown="Company EIN: 00-0000001\nZIP: 90001",
                duration_ms=5,
            )
        ],
        duration_ms=5,
    )
    src_ref = SourceRef(
        object_id="obj-online-1",
        version_id="v1",
        sha256="d" * 64,
        media_type="application/pdf",
        sensitivity_level=SensitivityLevel.SENSITIVE,
    )
    req = ModelRequest(
        call_id="call-online-1",
        task_id="task-fill-1",
        purpose=ModelPurpose.EXTRACT,
        source_refs=[src_ref],
        sensitivity_level=SensitivityLevel.SENSITIVE,
        prompt_version="extract@1",
        model_alias="local-llm",
        output_schema={"type": "object"},
        budget=ModelBudget(max_input_tokens=1000, max_output_tokens=500),
        masking_mode=MaskingMode.PII_MASKED,
        allow_external_egress=True,
    )
    good_res = ModelResult(
        call_id="call-online-1",
        purpose=ModelPurpose.EXTRACT,
        model_name="local-llm",
        model_revision="rev-1",
        prompt_version="extract@1",
        masking_mode=MaskingMode.PII_MASKED,
        candidates=[
            ExtractedFieldCandidate(
                field_path="company.ein",
                value="00-0000001",
                value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                evidence=[
                    EvidenceRef(doc_id="doc-online-1", page=1, evidence_snippet="00-0000001")
                ],
            )
        ],
        usage=ModelUsage(input_tokens=100, output_tokens=20, duration_ms=45, cost=Decimal("0.001")),
    )
    scorer = OnlineEvalScorer()
    good_summary = scorer.record_online_eval(
        actor_user_id=__import__("uuid").uuid4(),
        request=req,
        result=good_res,
        ir_by_doc_id={"doc-online-1": ir_doc},
    )
    assert good_summary["rule_score"] == 1.0
    assert good_summary["golden_score"] is None
    assert good_summary["judge_score"] is None
    assert good_summary["total_score"] == 100.0
    assert good_summary["gate_status"] == "NOT_APPLICABLE"
    assert good_summary["details"]["judge_executed"] is False

    # Bad EIN format lowers type_format score
    bad_res = good_res.model_copy(
        update={
            "candidates": [
                ExtractedFieldCandidate(
                    field_path="company.ein",
                    value="BAD-EIN",
                    value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                    evidence=[
                        EvidenceRef(doc_id="doc-online-1", page=1, evidence_snippet="00-0000001")
                    ],
                )
            ]
        }
    )
    bad_summary = scorer.record_online_eval(
        actor_user_id=__import__("uuid").uuid4(),
        request=req,
        result=bad_res,
        ir_by_doc_id={"doc-online-1": ir_doc},
    )
    assert bad_summary["details"]["type_format"] == 0.0
    assert bad_summary["rule_score"] == 0.8

    # Failed call scores 0.0
    err_res = good_res.model_copy(update={"error_code": ErrorCode.MODEL_SCHEMA_INVALID})
    err_summary = scorer.record_online_eval(
        actor_user_id=__import__("uuid").uuid4(),
        request=req,
        result=err_res,
    )
    assert err_summary["rule_score"] == 0.0
    assert err_summary["total_score"] == 0.0
