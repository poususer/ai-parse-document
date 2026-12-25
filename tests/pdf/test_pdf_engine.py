"""Tests for PdfEngine: AcroForm fill, /AP & pixel verification, CJK/ASCII, and gates."""

from __future__ import annotations

import hashlib
import random
from datetime import date
from pathlib import Path

import pymupdf

from apd.contracts import (
    AlertLevel,
    BaseProfile,
    CompanyResolution,
    ConfirmationStatus,
    DocumentCategory,
    ErrorCode,
    EvidenceRef,
    FillFieldPlan,
    FillPlan,
    PdfEngine,
    ProfileField,
    RenderStatus,
    ResolutionMethod,
    RuleSnapshot,
    SensitivityLevel,
    SourceRef,
    TaskContext,
    TaskContextEntry,
    TaskStatus,
    TemplateMode,
    TemplateSource,
    ValueSourceTier,
)
from apd.pdf import LocalPdfEngine, derive_fill_task_status
from apd.pdf.engine import _pixels_changed
from apd.templates import InMemoryObjectStore, LocalTemplateRegistry
from tests.conftest import BLANK_TEMPLATE_SHA256, compute_sha256_file


def _make_source(
    store: InMemoryObjectStore,
    pdf_bytes: bytes,
    *,
    template_id: str = "tpl-pdf-1",
    object_id: str = "obj-pdf-1",
) -> TemplateSource:
    digest = hashlib.sha256(pdf_bytes).hexdigest()
    ref = store.put_verified(
        SourceRef(
            object_id=object_id,
            version_id="v1",
            sha256=digest,
            media_type="application/pdf",
            sensitivity_level=SensitivityLevel.NON_SENSITIVE,
            size_bytes=len(pdf_bytes),
        ),
        pdf_bytes,
    )
    return TemplateSource(
        template_id=template_id,
        template_key="customs-bond",
        version_no=1,
        mode=TemplateMode.ACROFORM,
        source_ref=ref,
    )


def _sample_profile_with_low_conf() -> BaseProfile:
    return BaseProfile(
        company_id="comp-1",
        resolution=CompanyResolution(method=ResolutionMethod.EIN),
        profile_version_id="pv-1",
        version_no=1,
        rule_version="rules@synthetic-1",
        as_of_date=date(2026, 5, 15),
        sensitivity_level=SensitivityLevel.SENSITIVE,
        fields=[
            ProfileField(
                profile_field_id="pf-1",
                field_path="company.legal_name",
                raw_value="SYNTHETIC EXAMPLE LOGISTICS LLC",
                normalized_value="SYNTHETIC EXAMPLE LOGISTICS LLC",
                value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                confidence_score=0.72,
                alert_level=AlertLevel.YELLOW,
                confirmation_status=ConfirmationStatus.LOW_CONFIDENCE,
                evidence=[
                    EvidenceRef(
                        doc_id="doc-1", page=1, evidence_snippet="SYNTHETIC EXAMPLE LOGISTICS LLC"
                    )
                ],
                reason="LOW_CONFIDENCE_OCR",
            ),
            ProfileField(
                profile_field_id="pf-2",
                field_path="company.ein",
                raw_value="00-0000001",
                normalized_value="00-0000001",
                value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                confidence_score=0.98,
                alert_level=AlertLevel.GREEN,
                confirmation_status=ConfirmationStatus.AUTO_CONFIRMED,
                evidence=[EvidenceRef(doc_id="doc-1", page=1, evidence_snippet="00-0000001")],
            ),
            ProfileField(
                profile_field_id="pf-3",
                field_path="company.formation_date",
                raw_value="2020-05-15",
                normalized_value="2020-05-15",
                value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                confidence_score=0.96,
                alert_level=AlertLevel.GREEN,
                confirmation_status=ConfirmationStatus.AUTO_CONFIRMED,
                evidence=[EvidenceRef(doc_id="doc-1", page=1, evidence_snippet="2020-05-15")],
            ),
        ],
    )


def test_render_real_blank_pdf_reopen_ap_and_pixel_diff(
    blank_template_pdf_path: Path,
    blank_template_bytes: bytes,
    synthetic_rule_snapshot: RuleSnapshot,
    tmp_path: Path,
) -> None:
    store = InMemoryObjectStore()
    registry = LocalTemplateRegistry(store)
    engine = LocalPdfEngine(store)
    assert isinstance(engine, PdfEngine)

    source = _make_source(store, blank_template_bytes, template_id="tpl-bond-render")
    schema = registry.inspect(source)
    profile = _sample_profile_with_low_conf()
    ctx = TaskContext(
        resolution=CompanyResolution(method=ResolutionMethod.EIN),
        application={
            "application.service_requested": TaskContextEntry(
                field_path="application.service_requested",
                value="New",
                confidence_score=0.95,
                alert_level=AlertLevel.GREEN,
            ),
            "application.requested_bond_limit": TaskContextEntry(
                field_path="application.requested_bond_limit",
                value="50000",
                confidence_score=0.95,
                alert_level=AlertLevel.GREEN,
            ),
        },
        checklist_doc_categories=[DocumentCategory.IRS_CP575_EIN],
    )

    plan = registry.resolve(schema, profile, ctx, synthetic_rule_snapshot, date(2026, 5, 15))
    result = engine.render(source, plan)

    assert result.render_check.page_count == 11
    assert result.render_check.failed_count == 0
    assert result.render_check.verified_count > 0
    assert (
        result.render_check.verified_count + result.render_check.blank_count
        == len(result.field_results)
        == 166
    )
    assert result.pdf_bytes is not None
    assert result.pdf_sha256 == hashlib.sha256(result.pdf_bytes).hexdigest()

    # Save rendered output to tmp_path and reopen independently to verify /V & /AP
    out_pdf = tmp_path / "filled_output.pdf"
    out_pdf.write_bytes(result.pdf_bytes)
    reopened = pymupdf.open(out_pdf)
    try:
        assert reopened.page_count == 11
        values: dict[str, str] = {}
        for page in reopened:
            for w in page.widgets():
                values[w.field_name] = str(w.field_value or "")
        assert values["b001"] == "SYNTHETIC EXAMPLE LOGISTICS LLC"
        assert values["b006"] == "2020-05-15"
        assert values["b007"] == "6"
        assert values["b010"] == "00-0000001"
        assert values["b011"] == "00-000000100"
        assert values["a001"] == "New"
        assert values["j002"] == "Y"
    finally:
        reopened.close()

    by_id = {r.field_id: r for r in result.field_results}
    assert by_id["b001"].render_status == RenderStatus.VERIFIED
    assert by_id["b001"].ap_present is True
    assert by_id["b001"].pixel_diff_detected is True
    assert by_id["b001"].alert_level == AlertLevel.YELLOW

    # Required missing fields (e.g. physical street/city, signer) yield PARTIAL_SUCCESS
    assert any(err.code == ErrorCode.FIELD_REQUIRED_MISSING for err in result.errors)
    assert derive_fill_task_status(plan, result) == TaskStatus.PARTIAL_SUCCESS

    # Source blank PDF hash must never change
    assert compute_sha256_file(blank_template_pdf_path) == BLANK_TEMPLATE_SHA256


def test_render_rejects_cjk_in_english_field_and_allows_when_enabled(
    blank_template_bytes: bytes,
) -> None:
    store = InMemoryObjectStore()
    source = _make_source(store, blank_template_bytes, template_id="tpl-cjk")
    cjk_plan = FillPlan(
        template_id="tpl-cjk",
        template_key="customs-bond",
        template_version_no=1,
        base_profile_version_id="pv-1",
        company_id="comp-1",
        as_of_date=date(2026, 5, 15),
        defaults_applied=False,
        rule_version="rules@synthetic-1",
        fields=[
            FillFieldPlan(
                field_id="a001",
                value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                output_value="会变动",
                confidence_score=0.9,
                alert_level=AlertLevel.GREEN,
            )
        ],
    )

    strict_engine = LocalPdfEngine(store, allow_cjk=False)
    failed_res = strict_engine.render(source, cjk_plan)
    assert failed_res.render_check.failed_count == 1
    assert failed_res.pdf_bytes is None
    assert failed_res.pdf_sha256 is None
    assert failed_res.field_results[0].render_status == RenderStatus.FAILED
    assert failed_res.field_results[0].glyph_coverage_ok is False
    assert any(e.code == ErrorCode.PDF_VERIFY_FAILED for e in failed_res.errors)

    cjk_engine = LocalPdfEngine(store, cjk_allowed_fields={"a001"})
    ok_res = cjk_engine.render(source, cjk_plan)
    assert ok_res.render_check.failed_count == 0
    assert ok_res.render_check.verified_count == 1
    assert ok_res.pdf_bytes is not None
    assert ok_res.field_results[0].ap_present is True
    assert ok_res.field_results[0].glyph_coverage_ok is True
    assert ok_res.field_results[0].pixel_diff_detected is True


def test_render_blocks_publication_on_clipping_and_invisible_failure(
    blank_template_bytes: bytes,
) -> None:
    store = InMemoryObjectStore()
    source = _make_source(store, blank_template_bytes, template_id="tpl-fail")
    engine = LocalPdfEngine(store)

    # 1. Exceed /MaxLen (100) / widget box -> clipped failure, no publishable PDF
    overflow_plan = FillPlan(
        template_id="tpl-fail",
        template_key="customs-bond",
        template_version_no=1,
        base_profile_version_id="pv-1",
        company_id="comp-1",
        as_of_date=date(2026, 5, 15),
        defaults_applied=False,
        rule_version="rules@synthetic-1",
        fields=[
            FillFieldPlan(
                field_id="a001",
                value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                output_value="X" * 160,
                confidence_score=0.95,
                alert_level=AlertLevel.GREEN,
            )
        ],
    )
    clip_res = engine.render(source, overflow_plan)
    assert clip_res.render_check.failed_count == 1
    assert clip_res.field_results[0].render_status == RenderStatus.FAILED
    assert clip_res.field_results[0].clipped is True
    assert clip_res.pdf_bytes is None
    assert derive_fill_task_status(overflow_plan, clip_res) == TaskStatus.FAILED

    # 2. Tamper PDF so /V is set but /AP is deleted (simulating invisible appearance)
    doc = pymupdf.open(stream=blank_template_bytes, filetype="pdf")
    try:
        page0 = doc[0]
        w = next(page0.widgets())
        w.field_value = "VISIBLE_CHECK"
        w.update()
        doc.xref_set_key(w.xref, "AP", "null")
        tampered_bytes = doc.tobytes()
    finally:
        doc.close()

    normal_plan = FillPlan(
        template_id="tpl-fail",
        template_key="customs-bond",
        template_version_no=1,
        base_profile_version_id="pv-1",
        company_id="comp-1",
        as_of_date=date(2026, 5, 15),
        defaults_applied=False,
        rule_version="rules@synthetic-1",
        fields=[
            FillFieldPlan(
                field_id="a001",
                value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                output_value="VISIBLE_CHECK",
                confidence_score=0.95,
                alert_level=AlertLevel.GREEN,
            )
        ],
    )
    invis_res = engine.verify_rendered_bytes(
        template_id="tpl-fail",
        blank_bytes=blank_template_bytes,
        rendered_bytes=tampered_bytes,
        fill_plan=normal_plan,
    )
    assert invis_res.render_check.failed_count == 1
    assert invis_res.field_results[0].render_status == RenderStatus.FAILED
    assert invis_res.field_results[0].ap_present is False
    assert invis_res.pdf_bytes is None
    assert any(e.code == ErrorCode.PDF_VERIFY_FAILED for e in invis_res.errors)


def test_render_checkbox_verifies_v_as_ap_and_pixels() -> None:
    doc = pymupdf.open()
    try:
        page = doc.new_page(width=400, height=300)
        cb = pymupdf.Widget()
        cb.field_type = pymupdf.PDF_WIDGET_TYPE_CHECKBOX
        cb.field_name = "agree_cb"
        cb.rect = pymupdf.Rect(50, 50, 72, 72)
        cb.field_value = False
        page.add_widget(cb)
        blank_cb_bytes = doc.tobytes()
    finally:
        doc.close()

    store = InMemoryObjectStore()
    source = _make_source(store, blank_cb_bytes, template_id="tpl-cb-render")
    engine = LocalPdfEngine(store)
    plan = FillPlan(
        template_id="tpl-cb-render",
        template_key="cb-form",
        template_version_no=1,
        base_profile_version_id="pv-1",
        company_id="comp-1",
        as_of_date=date(2026, 5, 15),
        defaults_applied=False,
        rule_version="rules@1",
        fields=[
            FillFieldPlan(
                field_id="agree_cb",
                value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                output_value="Yes",
                confidence_score=0.99,
                alert_level=AlertLevel.GREEN,
            )
        ],
    )
    res = engine.render(source, plan)
    assert res.render_check.failed_count == 0
    assert res.render_check.verified_count == 1
    assert res.pdf_bytes is not None
    assert res.field_results[0].ap_present is True
    assert res.field_results[0].pixel_diff_detected is True
    assert derive_fill_task_status(plan, res) == TaskStatus.SUCCEEDED


def test_render_rejects_invisible_zero_pixel_diff_field() -> None:
    doc = pymupdf.open()
    try:
        page = doc.new_page(width=400, height=300)
        w = pymupdf.Widget()
        w.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
        w.field_name = "invisible_txt"
        w.rect = pymupdf.Rect(50, 50, 250, 72)
        w.fill_color = (1.0, 1.0, 1.0)
        w.text_color = (1.0, 1.0, 1.0)
        page.add_widget(w)
        blank_white_bytes = doc.tobytes()

        # Render white text on white background -> /V and /AP exist, but zero pixel diff!
        doc2 = pymupdf.open(stream=blank_white_bytes, filetype="pdf")
        try:
            p2 = doc2[0]
            w2 = next(p2.widgets())
            w2.field_value = "HIDDEN_WHITE_TEXT"
            w2.update()
            white_on_white_bytes = doc2.tobytes()
        finally:
            doc2.close()
    finally:
        doc.close()

    store = InMemoryObjectStore()
    engine = LocalPdfEngine(store)
    plan = FillPlan(
        template_id="tpl-invis",
        template_key="invis-form",
        template_version_no=1,
        base_profile_version_id="pv-1",
        company_id="comp-1",
        as_of_date=date(2026, 5, 15),
        defaults_applied=False,
        rule_version="rules@1",
        fields=[
            FillFieldPlan(
                field_id="invisible_txt",
                value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                output_value="HIDDEN_WHITE_TEXT",
                confidence_score=0.95,
                alert_level=AlertLevel.GREEN,
            )
        ],
    )
    res = engine.verify_rendered_bytes(
        template_id="tpl-invis",
        blank_bytes=blank_white_bytes,
        rendered_bytes=white_on_white_bytes,
        fill_plan=plan,
    )
    assert res.render_check.failed_count == 1
    assert res.field_results[0].render_status == RenderStatus.FAILED
    assert res.field_results[0].pixel_diff_detected is False
    assert res.pdf_bytes is None
    assert any(e.code == ErrorCode.PDF_VERIFY_FAILED for e in res.errors)

def test_pixel_visibility_matches_rgb_threshold() -> None:
    rng = random.Random(166)
    assert _pixels_changed(b"", bytes(3))
    for pixels in (0, 1, 31, 1024):
        for _ in range(100):
            before = rng.randbytes(pixels * 3)
            after = bytearray(before)
            if pixels:
                index = rng.randrange(len(after))
                delta = rng.choice((-11, -10, 0, 10, 11))
                after[index] = min(255, max(0, after[index] + delta))
            expected = any(
                max(abs(before[i + c] - after[i + c]) for c in range(3)) > 10
                for i in range(0, len(before), 3)
            )
            assert _pixels_changed(before, bytes(after)) == expected
