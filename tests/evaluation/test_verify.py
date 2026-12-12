"""Unit tests for deterministic zero-model EvaluationService.verify."""

from __future__ import annotations

from datetime import date

from apd.contracts import (
    AlertLevel,
    CompanyResolution,
    ErrorCode,
    EvaluationService,
    EvidenceRef,
    FieldProvenance,
    FillFieldPlan,
    FillPlan,
    IRElement,
    IRPage,
    IRRef,
    PageKind,
    ParseIR,
    ParseRoute,
    ProvenanceInput,
    RenderCheck,
    RenderFieldResult,
    RenderResult,
    RenderStatus,
    ResolutionMethod,
    SensitivityLevel,
    TaskContext,
    ValueSourceTier,
)
from apd.contracts.enums import ElementKind
from apd.evaluation import (
    LocalEvaluationService,
    compute_mrz_check_digit,
    compute_recomputable_confidence,
    compute_task_trust_score,
)


def _make_ir_ref(doc_id: str = "doc-1", failed_pages: tuple[int, ...] = ()) -> IRRef:
    return IRRef(
        doc_id=doc_id,
        parse_task_id="parse-1",
        artifact_id=f"art-{doc_id}",
        ir_object_id=f"obj-{doc_id}",
        ir_hash="a" * 64,
        parser_version="local-cpu@1",
        route=ParseRoute.LOCAL,
        sensitivity_level=SensitivityLevel.SENSITIVE,
        failed_pages=failed_pages,
    )


def _make_render_result(fields: list[FillFieldPlan]) -> RenderResult:
    r_fields: list[RenderFieldResult] = []
    verified = 0
    blank = 0
    for fp in fields:
        if fp.output_value is None:
            status = RenderStatus.BLANK
            blank += 1
            ap = False
        else:
            status = RenderStatus.VERIFIED
            verified += 1
            ap = True
        r_fields.append(
            RenderFieldResult(
                field_id=fp.field_id,
                value_source_tier=fp.value_source_tier,
                output_value=fp.output_value,
                confidence_score=fp.confidence_score,
                alert_level=fp.alert_level,
                inputs=fp.inputs,
                provenance=fp.provenance,
                reason=fp.reason,
                render_status=status,
                ap_present=ap,
            )
        )
    return RenderResult(
        template_id="tpl-1",
        field_results=r_fields,
        render_check=RenderCheck(
            page_count=1,
            verified_count=verified,
            blank_count=blank,
            failed_count=0,
        ),
    )


def test_verify_all_green_and_recomputable_trust_score() -> None:
    svc = LocalEvaluationService()
    assert isinstance(svc, EvaluationService)

    ev = EvidenceRef(doc_id="doc-1", page=1, evidence_snippet="00-0000001")
    fields = [
        FillFieldPlan(
            field_id="a001",
            required=True,
            inputs=[ProvenanceInput(position=1, field_path="company.ein")],
            value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
            output_value="00-0000001",
            confidence_score=0.95,
            alert_level=AlertLevel.GREEN,
            evidence=[ev],
        ),
        FillFieldPlan(
            field_id="a002",
            required=True,
            inputs=[ProvenanceInput(position=1, field_path="importer.cbp_number")],
            value_source_tier=ValueSourceTier.RULE_DERIVED,
            output_value="00-000000100",
            confidence_score=0.95,
            alert_level=AlertLevel.GREEN,
        ),
        # Optional ABSTAIN_NULL field must appear in field_qualities but NOT dilute trust score
        FillFieldPlan(
            field_id="a003",
            required=False,
            value_source_tier=ValueSourceTier.ABSTAIN_NULL,
            output_value=None,
            confidence_score=0.0,
            alert_level=AlertLevel.GREEN,
            reason="OPTIONAL_NOT_PRESENT",
        ),
    ]
    plan = FillPlan(
        template_id="tpl-1",
        template_key="customs-bond",
        template_version_no=1,
        base_profile_version_id="pv-1",
        company_id="comp-1",
        as_of_date=date(2026, 12, 12),
        rule_version="rules@1",
        fields=fields,
    )
    render = _make_render_result(fields)
    ctx = TaskContext(resolution=CompanyResolution(method=ResolutionMethod.EIN))

    quality = svc.verify(plan, render, ctx, [_make_ir_ref("doc-1")])

    assert not quality.has_red_alerts
    assert quality.missing_required == []
    assert [fq.alert_level for fq in quality.field_qualities] == [
        AlertLevel.GREEN,
        AlertLevel.GREEN,
        AlertLevel.GREEN,
    ]
    assert quality.task_trust_score == 0.95
    assert quality.task_trust_score == compute_task_trust_score(
        quality.field_qualities, {"a001", "a002"}
    )

    # Verify recomputable field confidence formula (AI design §4.2)
    raw = compute_recomputable_confidence(
        authority_level=1,
        ocr_quality=1.0,
        evidence_match_score=1.0,
        validation_pass_ratio=1.0,
        independent_support_count=1,
        has_conflict=False,
    )
    assert raw == 0.9


def test_verify_expired_certificate_and_check_digit_failures_trigger_red() -> None:
    svc = LocalEvaluationService()
    ev_passport = EvidenceRef(doc_id="doc-pass", page=1, evidence_snippet="2023-01-17")
    ev_mrz = EvidenceRef(doc_id="doc-pass", page=1, evidence_snippet="MRZ")
    ev_aba = EvidenceRef(doc_id="doc-bank", page=1, evidence_snippet="123456789")

    # Build a valid TD3 MRZ line 2 and then corrupt one check digit
    doc_num = "502013534"
    c1 = compute_mrz_check_digit(doc_num)
    dob = "850907"
    c2 = compute_mrz_check_digit(dob)
    exp = "230117"
    c3 = compute_mrz_check_digit(exp)
    personal = "<<<<<<<<<<<<<<"
    c4 = compute_mrz_check_digit(personal)
    composite_src = f"{doc_num}{c1}{dob}{c2}{exp}{c3}{personal}{c4}"
    c5 = compute_mrz_check_digit(composite_src)
    valid_mrz = f"{doc_num}{c1}USA{dob}{c2}F{exp}{c3}{personal}{c4}{c5}"
    assert len(valid_mrz) == 44
    bad_mrz = valid_mrz[:-1] + str((int(valid_mrz[-1]) + 1) % 10)

    fields = [
        FillFieldPlan(
            field_id="a001",
            required=True,
            inputs=[ProvenanceInput(position=1, field_path="people.p1.passport_expiry")],
            value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
            output_value="2023-01-17",  # Expired relative to as_of_date=2026-12-12
            confidence_score=0.98,
            alert_level=AlertLevel.GREEN,
            evidence=[ev_passport],
        ),
        FillFieldPlan(
            field_id="a002",
            required=True,
            inputs=[ProvenanceInput(position=1, field_path="people.p1.passport_mrz")],
            value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
            output_value=bad_mrz,
            confidence_score=0.96,
            alert_level=AlertLevel.GREEN,
            provenance=FieldProvenance(algorithm="mrz_td3"),
            evidence=[ev_mrz],
        ),
        FillFieldPlan(
            field_id="a003",
            required=True,
            inputs=[ProvenanceInput(position=1, field_path="company.aba_routing")],
            value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
            output_value="123456789",  # Invalid ABA checksum
            confidence_score=0.94,
            alert_level=AlertLevel.GREEN,
            evidence=[ev_aba],
        ),
        FillFieldPlan(
            field_id="a004",
            required=True,
            inputs=[ProvenanceInput(position=1, field_path="company.legal_name")],
            value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
            output_value="SYNTHETIC LOGISTICS LLC",
            confidence_score=0.96,
            alert_level=AlertLevel.GREEN,
            evidence=[EvidenceRef(doc_id="doc-pass", page=1, evidence_snippet="SYNTHETIC")],
        ),
    ]
    plan = FillPlan(
        template_id="tpl-1",
        template_key="customs-bond",
        template_version_no=1,
        base_profile_version_id="pv-1",
        company_id="comp-1",
        as_of_date=date(2026, 12, 12),
        rule_version="rules@1",
        fields=fields,
    )
    render = _make_render_result(fields)
    ctx = TaskContext(resolution=CompanyResolution(method=ResolutionMethod.EIN))

    quality = svc.verify(
        plan, render, ctx, [_make_ir_ref("doc-pass"), _make_ir_ref("doc-bank")]
    )

    assert quality.has_red_alerts is True
    by_id = {fq.field_id: fq for fq in quality.field_qualities}
    assert by_id["a001"].alert_level == AlertLevel.RED
    assert "DOCUMENT_EXPIRED" in by_id["a001"].reasons
    assert by_id["a002"].alert_level == AlertLevel.RED
    assert "MRZ_CHECK_DIGIT_FAILED" in by_id["a002"].reasons
    assert by_id["a003"].alert_level == AlertLevel.RED
    assert "CHECK_DIGIT_FAILED" in by_id["a003"].reasons
    assert by_id["a004"].alert_level == AlertLevel.GREEN
    # RED fields count 0.0 -> (0 + 0 + 0 + 0.96) / 4 = 0.24
    assert quality.task_trust_score == 0.24


def test_verify_yellow_alerts_missing_required_and_ir_hallucination_red() -> None:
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
                markdown="Legal Name: SYNTHETIC REAL CO",
                elements=[
                    IRElement(
                        element_id="e1",
                        kind=ElementKind.TEXT,
                        order=1,
                        text="Legal Name: SYNTHETIC REAL CO",
                    )
                ],
                duration_ms=10,
            )
        ],
        duration_ms=10,
    )
    svc = LocalEvaluationService(ir_by_doc_id={"doc-1": ir_doc})

    fields = [
        # Hallucinated evidence snippet not present in IR -> RED
        FillFieldPlan(
            field_id="a001",
            required=True,
            inputs=[ProvenanceInput(position=1, field_path="company.legal_name")],
            value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
            output_value="FABRICATED NAME LLC",
            confidence_score=0.92,
            alert_level=AlertLevel.GREEN,
            evidence=[
                EvidenceRef(
                    doc_id="doc-1",
                    page=1,
                    evidence_snippet="FABRICATED NAME LLC",
                )
            ],
        ),
        # Valid low-confidence key number -> YELLOW
        FillFieldPlan(
            field_id="a002",
            required=True,
            inputs=[ProvenanceInput(position=1, field_path="company.ein")],
            value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
            output_value="00-0000001",
            confidence_score=0.82,
            alert_level=AlertLevel.GREEN,
            evidence=[
                EvidenceRef(
                    doc_id="doc-1",
                    page=1,
                    evidence_snippet="SYNTHETIC REAL CO",
                )
            ],
        ),
        # Required missing -> YELLOW + missing_required + FIELD_REQUIRED_MISSING
        FillFieldPlan(
            field_id="a003",
            required=True,
            value_source_tier=ValueSourceTier.ABSTAIN_NULL,
            output_value=None,
            confidence_score=0.0,
            alert_level=AlertLevel.YELLOW,
            reason="NO_CURRENT_EVIDENCE",
        ),
    ]
    plan = FillPlan(
        template_id="tpl-1",
        template_key="customs-bond",
        template_version_no=1,
        base_profile_version_id="pv-1",
        company_id="comp-1",
        as_of_date=date(2026, 12, 12),
        rule_version="rules@1",
        fields=fields,
    )
    render = _make_render_result(fields)
    ctx = TaskContext(
        resolution=CompanyResolution(
            method=ResolutionMethod.NAME_STATE,
            alert_level=AlertLevel.YELLOW,
        )
    )

    quality = svc.verify(plan, render, ctx, [_make_ir_ref("doc-1")])

    assert quality.has_red_alerts is True
    assert quality.missing_required == ["a003"]
    assert any(err.code == ErrorCode.FIELD_REQUIRED_MISSING for err in quality.errors)
    assert any(
        c.check_name == "company_resolution" and c.alert_level == AlertLevel.YELLOW
        for c in quality.checks
    )

    by_id = {fq.field_id: fq for fq in quality.field_qualities}
    assert by_id["a001"].alert_level == AlertLevel.RED
    assert "EVIDENCE_SNIPPET_NOT_IN_IR" in by_id["a001"].reasons
    assert by_id["a002"].alert_level == AlertLevel.YELLOW
    assert by_id["a003"].alert_level == AlertLevel.YELLOW
    # Recomputable trust score: (0.0 + 0.82 + 0.0) / 3 = 0.27333
    assert quality.task_trust_score == round((0.0 + 0.82 + 0.0) / 3, 5)
