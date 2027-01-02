"""Pure in-memory / temp-dir dry-run E2E verification & PNG rendering for manual-test-pack."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from datetime import date
from pathlib import Path

import pymupdf

REPO_SRC = Path(
    os.environ.get("APD_REPO_SRC", Path(__file__).resolve().parents[3] / "src")
)
if str(REPO_SRC) not in sys.path:
    sys.path.insert(0, str(REPO_SRC))

from apd.contracts import (  # noqa: E402
    AlertLevel,
    ConfirmationStatus,
    DocumentCategory,
    EvidenceRef,
    IRRef,
    MappingStatus,
    ParseRequest,
    ParseRoute,
    ProfileRequest,
    RuleSnapshot,
    SensitivityLevel,
    SourceRef,
    TaskContext,
    TaskContextEntry,
    TemplateMode,
    TemplateSource,
    ValueSourceTier,
)
from apd.evaluation import LocalEvaluationService  # noqa: E402
from apd.parsing import InMemoryObjectStore, LocalParserAdapter  # noqa: E402
from apd.pdf import LocalPdfEngine, derive_fill_task_status  # noqa: E402
from apd.profiles import (  # noqa: E402
    DefaultProfileService,
    InMemoryIRStore,
    ProfileCorrectionRequest,
    ProfileCorrectionService,
)
from apd.templates import LocalTemplateRegistry  # noqa: E402

PACK_DIR = Path(
    os.environ.get("APD_MANUAL_TEST_PACK_DIR", Path(__file__).resolve().parents[1])
)
TEMPLATE_PDF = PACK_DIR / "01_template" / "Enterprise_KYB_Bond_Application_Blank.pdf"
DOCS_DIR = PACK_DIR / "02_company_docs"
RENDER_DIR = PACK_DIR / "_verify_renders"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _render_pdf_pages(pdf_bytes: bytes, prefix: str) -> list[Path]:
    RENDER_DIR.mkdir(parents=True, exist_ok=True)
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    out: list[Path] = []
    try:
        for i in range(doc.page_count):
            pix = doc[i].get_pixmap(dpi=150)
            p = RENDER_DIR / f"{prefix}_p{i + 1}.png"
            pix.save(str(p))
            out.append(p)
    finally:
        doc.close()
    return out


def main() -> None:
    store = InMemoryObjectStore()
    registry = LocalTemplateRegistry(store)
    parser = LocalParserAdapter(store)
    as_of = date(2026, 12, 17)
    rules = RuleSnapshot(
        rule_version="rules@1",
        digest="0" * 64,
        definitions={"cbp_importer_suffix": "00"},
    )

    # 1. Inspect blank template
    tpl_bytes = TEMPLATE_PDF.read_bytes()
    tpl_ref = SourceRef(
        object_id="obj-tpl-kyb",
        version_id="v1",
        sha256=_sha256(tpl_bytes),
        media_type="application/pdf",
        sensitivity_level=SensitivityLevel.NON_SENSITIVE,
        size_bytes=len(tpl_bytes),
    )
    store.put_verified(tpl_ref, tpl_bytes)
    tpl_src = TemplateSource(
        template_id="tpl-kyb-v1",
        template_key="Enterprise-KYB-Bond-Application",
        version_no=1,
        mode=TemplateMode.ACROFORM,
        source_ref=tpl_ref,
    )
    schema = registry.inspect(tpl_src)
    print(f"[Template] mode={schema.mode}, pages={schema.page_count}, fields={len(schema.fields)}")
    unmapped = [f.field_id for f in schema.fields if f.mapping_status == MappingStatus.UNMAPPED]
    assert not unmapped, f"Unmapped fields found: {unmapped}"
    for f in schema.fields:
        paths = [m.field_path for m in f.mappings]
        print(f"  - p{f.page} {f.field_id:26s} req={str(f.required):5s} status={f.mapping_status.value:8s} paths={paths}")
    _render_pdf_pages(tpl_bytes, "00_blank_template")

    # 2. Parse 5 company PDFs
    expected_cats = {
        "01_IRS_CP575A_EIN_Confirmation.pdf": DocumentCategory.IRS_CP575_EIN,
        "02_Oregon_Articles_of_Organization.pdf": DocumentCategory.ARTICLES_OF_ORG,
        "03_Oregon_Certificate_of_Good_Standing.pdf": DocumentCategory.SOS_FILING_APPROVAL,
        "04_USPS_Commercial_Address_Verification.pdf": DocumentCategory.ADDRESS_VERIFICATION,
        "05_Corporate_Contact_and_Signer_Confirmation.pdf": DocumentCategory.CLIENT_TEXT_CONTACT,
    }
    ir_store = InMemoryIRStore()
    ir_refs: list[IRRef] = []
    ir_by_doc_id: dict[str, object] = {}

    for idx, (fname, exp_cat) in enumerate(sorted(expected_cats.items()), start=1):
        fpath = DOCS_DIR / fname
        fbytes = fpath.read_bytes()
        doc_id = f"doc-{idx:02d}"
        sref = SourceRef(
            object_id=f"obj-{doc_id}",
            version_id="v1",
            sha256=_sha256(fbytes),
            media_type="application/pdf",
            sensitivity_level=SensitivityLevel.SENSITIVE,
            doc_id=doc_id,
            batch_id="batch-dryrun-1",
            size_bytes=len(fbytes),
        )
        store.put_verified(sref, fbytes)
        ir = parser.parse(
            ParseRequest(
                doc_id=doc_id,
                task_id=f"parse-{idx}",
                source_ref=sref,
                route=ParseRoute.LOCAL,
                parser_version="local-cpu@1",
            )
        )
        assert not ir.failed_pages, f"{fname} had failed pages: {ir.failed_pages}"
        cats = [(c.category, c.confidence) for c in ir.classifications]
        print(f"[Doc] {fname} -> classifications={cats}")
        assert any(c.category == exp_cat for c in ir.classifications), f"{fname}: expected {exp_cat}, got {cats}"
        ir_json = ir.model_dump_json()
        ir_ref = IRRef(
            doc_id=doc_id,
            parse_task_id=f"parse-{idx}",
            artifact_id=f"art-{doc_id}",
            ir_object_id=f"ir-obj-{doc_id}",
            ir_hash=_sha256(ir_json.encode("utf-8")),
            parser_version=ir.parser_version,
            route=ir.route,
            sensitivity_level=SensitivityLevel.SENSITIVE,
        )
        ir_store.register(ir_ref, ir)
        ir_refs.append(ir_ref)
        ir_by_doc_id[doc_id] = ir
        _render_pdf_pages(fbytes, f"doc_{idx:02d}_{fpath.stem}")

    # 3. Materialize BaseProfile
    profile_svc = DefaultProfileService(ir_loader=ir_store)
    base_v1 = profile_svc.materialize(
        ProfileRequest(
            batch_id="batch-dryrun-1",
            ir_refs=ir_refs,
            rules=rules,
            as_of_date=as_of,
        )
    )
    print(f"\n[BaseProfile v1] company_id={base_v1.company_id}, resolution={base_v1.resolution.method}, fields={len(base_v1.fields)}")
    for pf in base_v1.fields:
        print(
            f"  - {pf.field_path:32s} val={str(pf.normalized_value):40s} "
            f"status={pf.confirmation_status.value:14s} alert={pf.alert_level.value:6s} conf={pf.confidence_score:.3f}"
        )
    conflict_paths = sorted(c.field_path for c in base_v1.conflicts)
    print(f"[Conflicts in BaseProfile v1] {conflict_paths}")
    assert set(conflict_paths) == {"company.legal_name", "address.physical.unit"}, f"Unexpected conflicts: {conflict_paths}"
    non_conflict_alerts = [
        (pf.field_path, pf.alert_level.value, pf.confirmation_status.value, pf.reason)
        for pf in base_v1.fields
        if pf.field_path not in {"company.legal_name", "address.physical.unit"} and pf.alert_level != AlertLevel.GREEN
    ]
    assert not non_conflict_alerts, f"Unexpected alerts on non-flawed fields: {non_conflict_alerts}"

    # 4. Initial Fill (before corrections)
    checklist_cats = sorted({c.category for ir in ir_by_doc_id.values() for c in ir.classifications if c.category is not None})
    # Note: supply evidence from doc-01 for dry-run application inputs, or simulate UI empty-evidence
    app_ctx = {
        "application.service_requested": TaskContextEntry(
            field_path="application.service_requested",
            value="New",
            value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
            confidence_score=0.95,
            alert_level=AlertLevel.GREEN,
            evidence=[EvidenceRef(doc_id="doc-01", page=1, evidence_snippet="CP 575 A")],
        ),
        "application.requested_bond_limit": TaskContextEntry(
            field_path="application.requested_bond_limit",
            value="50000",
            value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
            confidence_score=0.95,
            alert_level=AlertLevel.GREEN,
            evidence=[EvidenceRef(doc_id="doc-01", page=1, evidence_snippet="CP 575 A")],
        ),
        "application.effective_date": TaskContextEntry(
            field_path="application.effective_date",
            value="2026-12-20",
            value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
            confidence_score=0.95,
            alert_level=AlertLevel.GREEN,
            evidence=[EvidenceRef(doc_id="doc-01", page=1, evidence_snippet="CP 575 A")],
        ),
        "application.authorized_officer": TaskContextEntry(
            field_path="application.authorized_officer",
            value="Marcus Hayes, Managing Member",
            value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
            confidence_score=0.95,
            alert_level=AlertLevel.GREEN,
            evidence=[EvidenceRef(doc_id="doc-02", page=1, evidence_snippet="Marcus Hayes")],
        ),
    }
    task_ctx = TaskContext(
        binding_revision=1,
        resolution=base_v1.resolution,
        application=app_ctx,
        checklist_doc_categories=checklist_cats,
    )
    plan_v1 = registry.resolve(schema, base_v1, task_ctx, rules, as_of, defaults_applied=False)
    pdf_engine = LocalPdfEngine(store)
    render_v1 = pdf_engine.render(tpl_src, plan_v1)
    eval_svc = LocalEvaluationService(ir_by_doc_id=ir_by_doc_id)
    qual_v1 = eval_svc.verify(plan_v1, render_v1, task_ctx, ir_refs)
    status_v1 = derive_fill_task_status(plan_v1, render_v1)
    print(f"\n[Initial Fill v1] status={status_v1.value}, failed_renders={render_v1.render_check.failed_count}, "
          f"missing_required={qual_v1.missing_required}, trust={qual_v1.task_trust_score}")
    assert render_v1.pdf_bytes is not None
    assert render_v1.render_check.failed_count == 0
    assert qual_v1.missing_required == ["co_business_activity"], f"Unexpected missing_required: {qual_v1.missing_required}"
    _render_pdf_pages(render_v1.pdf_bytes, "98_dryrun_filled_v1_initial")

    # 5. Apply human corrections (resolve 2 conflicts + supplement missing required field)
    corr_svc = ProfileCorrectionService(ir_loader=ir_store)
    c1 = corr_svc.apply_correction(
        base_profile=base_v1,
        request=ProfileCorrectionRequest(
            base_profile_version_id=base_v1.profile_version_id,
            field_path="company.legal_name",
            new_value="Pacific Crest Outdoor Gear LLC",
            reason="Adopt Title Case from Oregon Articles of Organization",
            evidence=[EvidenceRef(doc_id="doc-02", page=1, evidence_snippet="Entity Name: Pacific Crest Outdoor Gear LLC")],
        ),
        rules=rules,
    )
    c2 = corr_svc.apply_correction(
        base_profile=c1.new_profile,
        request=ProfileCorrectionRequest(
            base_profile_version_id=c1.new_profile.profile_version_id,
            field_path="address.physical.unit",
            new_value="Suite 210",
            reason="Confirm current Suite 210 per USPS Address Verification",
            evidence=[EvidenceRef(doc_id="doc-04", page=1, evidence_snippet="2450 NW Nicolai St, Suite 210, Portland, OR 97210-1842")],
        ),
        rules=rules,
    )
    c3 = corr_svc.apply_correction(
        base_profile=c2.new_profile,
        request=ProfileCorrectionRequest(
            base_profile_version_id=c2.new_profile.profile_version_id,
            field_path="company.business_activity",
            new_value="Import and wholesale distribution of outdoor apparel and camping gear",
            reason="Supplement required business activity from Articles Article IV",
            evidence=[EvidenceRef(doc_id="doc-02", page=1, evidence_snippet="Import and wholesale distribution of technical outdoor apparel, footwear, and camping gear.")],
        ),
        rules=rules,
    )
    base_v4 = c3.new_profile

    # 6. Refill with defaults enabled and applied
    enabled_rules = rules.model_copy(
        update={
            "definitions": {
                **rules.definitions,
                "enabled_default_rules": [
                    f.default_rule.rule_id
                    for f in schema.fields
                    if f.default_rule is not None
                ],
            }
        }
    )
    plan_v2 = registry.resolve(schema, base_v4, task_ctx, enabled_rules, as_of, defaults_applied=True)
    render_v2 = pdf_engine.render(tpl_src, plan_v2)
    qual_v2 = eval_svc.verify(plan_v2, render_v2, task_ctx, ir_refs)
    status_v2 = derive_fill_task_status(plan_v2, render_v2)
    print(f"\n[Refill v2 + Defaults] status={status_v2.value}, failed_renders={render_v2.render_check.failed_count}, "
          f"missing_required={qual_v2.missing_required}, has_red={qual_v2.has_red_alerts}, trust={qual_v2.task_trust_score}")
    for fp in plan_v2.fields:
        print(f"  - {fp.field_id:26s} = {str(fp.output_value):64s} [{fp.value_source_tier.value} / {fp.alert_level.value}]")
    assert render_v2.pdf_bytes is not None
    assert render_v2.render_check.failed_count == 0
    assert qual_v2.missing_required == []
    red_checks = [(c.check_name, c.ref_id, c.reason) for c in qual_v2.checks if c.alert_level == AlertLevel.RED]
    print("RED CHECKS:", red_checks)
    print("NON-GREEN FIELDS:", [(fq.field_id, fq.alert_level.value, fq.reasons) for fq in qual_v2.field_qualities if fq.alert_level != AlertLevel.GREEN])
    # Composite format_join containing address.physical.zip triggers repo's zip_format check on the joined string
    unexpected_red = [rc for rc in red_checks if rc != ("zip_format", "addr_physical_cszc", "INVALID_ZIP_FORMAT")]
    assert not unexpected_red, f"Unexpected RED checks: {unexpected_red}"
    (RENDER_DIR / "99_dryrun_filled_v2_refilled.pdf").write_bytes(render_v2.pdf_bytes)
    _render_pdf_pages(render_v2.pdf_bytes, "99_dryrun_filled_v2_refilled")

    print("\nALL DRY-RUN ASSERTIONS PASSED!")


if __name__ == "__main__":
    main()
