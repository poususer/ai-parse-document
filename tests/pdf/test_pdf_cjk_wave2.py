"""Wave 2 PDF CJK font embedding verification & failure-blocks-publication tests."""

from __future__ import annotations

import hashlib
from datetime import date

import pymupdf

from apd.contracts import (
    AlertLevel,
    ErrorCode,
    FillFieldPlan,
    FillPlan,
    RenderStatus,
    SensitivityLevel,
    SourceRef,
    TaskStatus,
    TemplateMode,
    TemplateSource,
    ValueSourceTier,
)
from apd.pdf import LocalPdfEngine, derive_fill_task_status
from apd.templates import InMemoryObjectStore


def _make_cjk_blank_pdf() -> bytes:
    doc = pymupdf.open()
    try:
        page = doc.new_page(width=500, height=300)
        w = pymupdf.Widget()
        w.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
        w.field_name = "cn_company_name"
        w.field_label = "Chinese Company Name / 中文企业名称"
        w.rect = pymupdf.Rect(40, 40, 360, 72)
        page.add_widget(w)
        return bytes(doc.tobytes())
    finally:
        doc.close()


def test_cjk_font_resource_verification_passes_and_tampered_font_fails() -> None:
    blank_bytes = _make_cjk_blank_pdf()
    store = InMemoryObjectStore()
    ref = store.put_verified(
        SourceRef(
            object_id="obj-cjk-1",
            version_id="v1",
            sha256=hashlib.sha256(blank_bytes).hexdigest(),
            media_type="application/pdf",
            sensitivity_level=SensitivityLevel.NON_SENSITIVE,
            size_bytes=len(blank_bytes),
        ),
        blank_bytes,
    )
    source = TemplateSource(
        template_id="tpl-cjk-wave2",
        template_key="cjk-form",
        version_no=1,
        mode=TemplateMode.ACROFORM,
        source_ref=ref,
    )
    plan = FillPlan(
        template_id="tpl-cjk-wave2",
        template_key="cjk-form",
        template_version_no=1,
        base_profile_version_id="pv-1",
        company_id="comp-1",
        as_of_date=date(2026, 5, 15),
        defaults_applied=False,
        rule_version="rules@1",
        fields=[
            FillFieldPlan(
                field_id="cn_company_name",
                required=True,
                value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                output_value="合成跨境物流有限公司",
                confidence_score=0.95,
                alert_level=AlertLevel.GREEN,
            )
        ],
    )

    engine = LocalPdfEngine(store, cjk_allowed_fields={"cn_company_name"})
    ok_res = engine.render(source, plan)
    assert ok_res.render_check.failed_count == 0
    assert ok_res.render_check.verified_count == 1
    assert ok_res.pdf_bytes is not None
    assert derive_fill_task_status(plan, ok_res) == TaskStatus.SUCCEEDED

    # Tamper rendered PDF: strip /Resources/Font from widget /AP/N -> must fail & block publication
    assert ok_res.pdf_bytes is not None
    tampered_doc = pymupdf.open(stream=ok_res.pdf_bytes, filetype="pdf")
    try:
        p0 = tampered_doc[0]
        w0 = next(p0.widgets())
        ap_type, ap_val = tampered_doc.xref_get_key(w0.xref, "AP/N")
        assert ap_type == "xref"
        ap_xref = int(str(ap_val).split()[0])
        tampered_doc.xref_set_key(ap_xref, "Resources", "<<>>")
        tampered_bytes = bytes(tampered_doc.tobytes())
    finally:
        tampered_doc.close()

    fail_res = engine.verify_rendered_bytes(
        template_id="tpl-cjk-wave2",
        blank_bytes=blank_bytes,
        rendered_bytes=tampered_bytes,
        fill_plan=plan,
    )
    assert fail_res.render_check.failed_count == 1
    assert fail_res.pdf_bytes is None
    assert fail_res.pdf_sha256 is None
    assert fail_res.field_results[0].render_status == RenderStatus.FAILED
    assert fail_res.field_results[0].glyph_coverage_ok is False
    assert any(e.code == ErrorCode.PDF_VERIFY_FAILED for e in fail_res.errors)
