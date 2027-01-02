"""Tests for date ambiguity, city typo normalization, Level 1-4 conflicts, and fallback."""

from __future__ import annotations

import hashlib
from datetime import date
from decimal import Decimal

from apd.contracts import (
    AlertLevel,
    AuthorityLevel,
    ConflictDecision,
    ConflictResolutionDecision,
    DocumentCategory,
    DocumentClassification,
    ElementKind,
    ErrorCode,
    IRElement,
    IRPage,
    IRRef,
    MaskingMode,
    ModelRequest,
    ModelResult,
    ModelUsage,
    PageKind,
    ParseIR,
    ParseRoute,
    ProfileRequest,
    RuleSnapshot,
    SensitivityLevel,
    ValueSourceTier,
)
from apd.profiles import DefaultProfileService, InMemoryIRStore, mrz_check_digit


def _make_ir(
    *,
    doc_id: str,
    text: str,
    category: DocumentCategory,
    sensitivity: SensitivityLevel = SensitivityLevel.SENSITIVE,
) -> tuple[IRRef, ParseIR]:
    sha = hashlib.sha256(f"{doc_id}:{text}".encode()).hexdigest()
    ir = ParseIR(
        doc_id=doc_id,
        sha256=sha,
        media_type="application/pdf",
        page_count=1,
        language=["en"],
        parser_version="local-cpu@1",
        route=ParseRoute.LOCAL,
        pages=[
            IRPage(
                page=1,
                page_kind=PageKind.PHYSICAL,
                width=612,
                height=792,
                source_ref=f"page-{doc_id}-1",
                markdown=text,
                elements=[
                    IRElement(
                        element_id=f"e-{doc_id}-1",
                        kind=ElementKind.TEXT,
                        order=1,
                        bbox=(0.1, 0.1, 0.85, 0.3),
                        text=text,
                        confidence=None,
                    )
                ],
                duration_ms=10,
            )
        ],
        classifications=[
            DocumentClassification(
                doc_id=doc_id,
                pages=[1],
                category=category,
                confidence=0.97,
            )
        ],
        duration_ms=12,
    )
    ref = IRRef(
        doc_id=doc_id,
        parse_task_id=f"pt-{doc_id}",
        artifact_id=f"art-{doc_id}",
        ir_object_id=f"obj-{doc_id}",
        ir_hash=sha,
        parser_version="local-cpu@1",
        route=ParseRoute.LOCAL,
        sensitivity_level=sensitivity,
    )
    return ref, ir


def _build_synthetic_td3_mrz(
    *,
    surname: str,
    given: str,
    passport_no: str,
    dob_yymmdd: str,
    exp_yymmdd: str,
) -> str:
    name_block = f"{surname}<<{given}".ljust(39, "<")[:39]
    line1 = f"P<USA{name_block}"
    p_field = passport_no.ljust(9, "<")[:9]
    p_cd = mrz_check_digit(p_field)
    dob_cd = mrz_check_digit(dob_yymmdd)
    exp_cd = mrz_check_digit(exp_yymmdd)
    personal = "<" * 14
    personal_cd = "0"
    comp_src = (
        f"{p_field}{p_cd}{dob_yymmdd}{dob_cd}"
        f"{exp_yymmdd}{exp_cd}{personal}{personal_cd}"
    )
    composite = mrz_check_digit(comp_src)
    line2 = (
        f"{p_field}{p_cd}USA{dob_yymmdd}{dob_cd}F"
        f"{exp_yymmdd}{exp_cd}{personal}{personal_cd}{composite}"
    )
    return f"{line1}\n{line2}"


def test_same_doc_date_ambiguity_resolved_by_mrz_and_expiry_red_alert(
    synthetic_rule_snapshot: RuleSnapshot,
) -> None:
    store = InMemoryIRStore()
    service = DefaultProfileService(ir_loader=store)

    ref_ein, ir_ein = _make_ir(
        doc_id="doc-ein",
        category=DocumentCategory.IRS_CP575_EIN,
        text="Legal Name: SYNTHETIC MRZ TEST LLC\nEIN: 12-3456789\nState: CA\n",
    )
    ref_pii, ir_pii = _make_ir(
        doc_id="doc-pii",
        category=DocumentCategory.CLIENT_TEXT_NOTE_PII,
        text=(
            "Shareholder: Synthetic Holder A\n"
            "09/07/1985\n"
            "DOB: 07/09/1985\n"
        ),
    )
    mrz = _build_synthetic_td3_mrz(
        surname="SYNTHETIC",
        given="HOLDER<A",
        passport_no="502013534",
        dob_yymmdd="850907",
        exp_yymmdd="230117",
    )
    ref_pp, ir_pp = _make_ir(
        doc_id="doc-pp",
        category=DocumentCategory.PERSONAL_ID_PASSPORT,
        text=mrz,
    )
    for r, i in ((ref_ein, ir_ein), (ref_pii, ir_pii), (ref_pp, ir_pp)):
        store.register(r, i)

    profile = service.materialize(
        ProfileRequest(
            batch_id="batch-mrz-1",
            ir_refs=[ref_ein, ref_pii, ref_pp],
            rules=synthetic_rule_snapshot,
            as_of_date=date(2026, 12, 12),
        )
    )
    field_map = {f.field_path: f for f in profile.fields}

    dob_field = field_map["people.person_1.birth_date"]
    assert dob_field.normalized_value == "1985-09-07"
    assert dob_field.alert_level == AlertLevel.YELLOW
    assert len(dob_field.conflicts) == 1
    cand_vals = {c.normalized_value for c in dob_field.conflicts[0].candidates}
    assert {"1985-09-07", "1985-07-09"}.issubset(cand_vals)

    exp_field = field_map["people.person_1.id_expiry_date"]
    assert exp_field.normalized_value == "2023-01-17"
    assert exp_field.alert_level == AlertLevel.RED
    assert exp_field.reason == "ID_EXPIRED"


def test_city_typo_normalized_only_when_ein_and_address_verification_agree(
    synthetic_rule_snapshot: RuleSnapshot,
) -> None:
    store = InMemoryIRStore()
    service = DefaultProfileService(ir_loader=store)

    ref_art, ir_art = _make_ir(
        doc_id="doc-art-typo",
        category=DocumentCategory.ARTICLES_OF_ORG,
        text=(
            "Legal Name: SYNTHETIC TYPO CORP LLC\n"
            "State: CA\n"
            "Principal Address: 1200 NW FLANDERS ST, EXAMPLEVLLE, OR 97209\n"
        ),
    )
    ref_ein, ir_ein = _make_ir(
        doc_id="doc-ein-ok",
        category=DocumentCategory.IRS_CP575_EIN,
        text=(
            "Legal Name: SYNTHETIC TYPO CORP LLC\n"
            "EIN: 11-2233445\n"
            "Address: 1200 NW FLANDERS ST, EXAMPLEVILLE, OR 97209\n"
        ),
    )
    ref_usps, ir_usps = _make_ir(
        doc_id="doc-usps-ok",
        category=DocumentCategory.ADDRESS_VERIFICATION,
        text="1200 NW FLANDERS ST, EXAMPLEVILLE, OR 97209-1234",
    )
    for r, i in ((ref_art, ir_art), (ref_ein, ir_ein), (ref_usps, ir_usps)):
        store.register(r, i)

    profile = service.materialize(
        ProfileRequest(
            batch_id="batch-typo-ok",
            ir_refs=[ref_art, ref_ein, ref_usps],
            rules=synthetic_rule_snapshot,
            as_of_date=date(2026, 12, 12),
        )
    )
    city_field = next(f for f in profile.fields if f.field_path == "address.physical.city")
    assert city_field.normalized_value == "EXAMPLEVILLE"
    assert any(
        "city_typo_normalized:EXAMPLEVLLE->EXAMPLEVILLE" in t
        for t in city_field.provenance.normalization_trace
    )

    # Negative guard: without IRS_CP575_EIN corroboration,
    # Level 3 ADDRESS_VERIFICATION cannot silently rewrite Level 1 ARTICLES_OF_ORG
    store_no_ein = InMemoryIRStore()
    store_no_ein.register(ref_art, ir_art)
    store_no_ein.register(ref_usps, ir_usps)
    service_no_ein = DefaultProfileService(ir_loader=store_no_ein)
    prof_conflict = service_no_ein.materialize(
        ProfileRequest(
            batch_id="batch-typo-no-ein",
            ir_refs=[ref_art, ref_usps],
            rules=synthetic_rule_snapshot,
            as_of_date=date(2026, 12, 12),
        )
    )
    city_conflict = next(f for f in prof_conflict.fields if f.field_path == "address.physical.city")
    assert city_conflict.normalized_value == "EXAMPLEVLLE"
    assert city_conflict.alert_level == AlertLevel.YELLOW
    assert len(city_conflict.conflicts) == 1


def test_level_1_to_4_conflict_fallback_without_model_and_model_gateway_arbitration(
    synthetic_rule_snapshot: RuleSnapshot,
) -> None:
    store = InMemoryIRStore()
    ref_l1, ir_l1 = _make_ir(
        doc_id="doc-l1",
        category=DocumentCategory.IRS_CP575_EIN,
        text="Legal Name: SYNTHETIC ALPHA LOGISTICS LLC\nEIN: 33-4455667\n",
    )
    ref_l2, ir_l2 = _make_ir(
        doc_id="doc-l2",
        category=DocumentCategory.SOS_FILING_APPROVAL,
        text="Legal Name: SYNTHETIC ALPHA LOGISTICS INC\nState: CA\n",
    )
    ref_l4, ir_l4 = _make_ir(
        doc_id="doc-l4",
        category=DocumentCategory.CLIENT_TEXT_NOTE_PII,
        text="Legal Name: SYNTHETIC ALPHA TRADING LLC\n",
    )
    for r, i in ((ref_l1, ir_l1), (ref_l2, ir_l2), (ref_l4, ir_l4)):
        store.register(r, i)

    # 1. No external model -> deterministic FALLBACK preserving ALL candidates, sources, and reason
    svc_no_model = DefaultProfileService(ir_loader=store, model_gateway=None)
    prof_fb = svc_no_model.materialize(
        ProfileRequest(
            batch_id="batch-fb",
            ir_refs=[ref_l1, ref_l2, ref_l4],
            rules=synthetic_rule_snapshot,
            as_of_date=date(2026, 12, 12),
        )
    )
    name_fb = next(f for f in prof_fb.fields if f.field_path == "company.legal_name")
    assert name_fb.normalized_value == "SYNTHETIC ALPHA LOGISTICS LLC"
    assert name_fb.value_source_tier == ValueSourceTier.DOCUMENT_EXTRACTED
    assert name_fb.alert_level == AlertLevel.YELLOW
    assert len(name_fb.conflicts) == 1
    conflict = name_fb.conflicts[0]
    assert conflict.decision == ConflictDecision.FALLBACK
    assert "NO_EXTERNAL_MODEL_DETERMINISTIC_FALLBACK" in conflict.reason
    assert conflict.selected_value == "SYNTHETIC ALPHA LOGISTICS LLC"
    assert len(conflict.candidates) == 3
    assert {c.authority_level for c in conflict.candidates} == {
        AuthorityLevel.LEVEL_1,
        AuthorityLevel.LEVEL_2,
        AuthorityLevel.LEVEL_4,
    }
    assert {c.doc_id for c in conflict.candidates} == {"doc-l1", "doc-l2", "doc-l4"}

    # 2. Failing model gateway -> safely falls back to deterministic FALLBACK
    class _FailingGateway:
        def invoke(self, request: ModelRequest) -> ModelResult:
            return ModelResult(
                call_id="call-fail",
                purpose=request.purpose,
                model_name="synthetic-arbiter",
                model_revision="rev-1",
                prompt_version=request.prompt_version,
                masking_mode=request.masking_mode,
                usage=ModelUsage(input_tokens=10, output_tokens=0, duration_ms=5),
                error_code=ErrorCode.UPSTREAM_TIMEOUT,
            )

    svc_fail_gw = DefaultProfileService(ir_loader=store, model_gateway=_FailingGateway())
    prof_gw_fb = svc_fail_gw.materialize(
        ProfileRequest(
            batch_id="batch-gw-fb",
            ir_refs=[ref_l1, ref_l2, ref_l4],
            rules=synthetic_rule_snapshot,
            as_of_date=date(2026, 12, 12),
        )
    )
    name_gw_fb = next(f for f in prof_gw_fb.fields if f.field_path == "company.legal_name")
    assert name_gw_fb.conflicts[0].decision == ConflictDecision.FALLBACK
    assert "UPSTREAM_TIMEOUT" in name_gw_fb.conflicts[0].reason

    # 3. Working model gateway on SENSITIVE input -> enforces PII_MASKED and keeps conflict details
    class _MockArbiterGateway:
        def __init__(self) -> None:
            self.last_request: ModelRequest | None = None

        def invoke(self, request: ModelRequest) -> ModelResult:
            self.last_request = request
            assert request.masking_mode == MaskingMode.PII_MASKED
            # Verify raw company name is NOT leaked in masked payload
            assert "SYNTHETIC ALPHA" not in str(request.payload)
            return ModelResult(
                call_id="call-ok",
                purpose=request.purpose,
                model_name="synthetic-arbiter",
                model_revision="rev-2",
                prompt_version=request.prompt_version,
                masking_mode=request.masking_mode,
                conflict_decisions=[
                    ConflictResolutionDecision(
                        field_path="company.legal_name",
                        selected_candidate_id="cand-1",
                        decision=ConflictDecision.MODEL,
                        reason="IRS_CP575_LEVEL_1_AUTHORITATIVE",
                    )
                ],
                usage=ModelUsage(
                    input_tokens=50,
                    output_tokens=20,
                    duration_ms=15,
                    cost=Decimal("0.000100"),
                ),
            )

    gw = _MockArbiterGateway()
    svc_gw = DefaultProfileService(ir_loader=store, model_gateway=gw)
    prof_gw = svc_gw.materialize(
        ProfileRequest(
            batch_id="batch-gw-ok",
            ir_refs=[ref_l1, ref_l2, ref_l4],
            rules=synthetic_rule_snapshot,
            as_of_date=date(2026, 12, 12),
        )
    )
    name_gw = next(f for f in prof_gw.fields if f.field_path == "company.legal_name")
    assert name_gw.conflicts[0].decision == ConflictDecision.MODEL
    assert name_gw.alert_level == AlertLevel.YELLOW
    assert len(name_gw.conflicts[0].candidates) == 3


def test_uncoloned_cp575_and_articles_table_extraction(
    synthetic_rule_snapshot: RuleSnapshot,
) -> None:
    """Verify IRS CP575G and table-formatted Articles extract without colons or pipe leaks."""
    from apd.contracts import ElementKind, IRElement

    cp_text = (
        "IRS Notice CP575G\n"
        "SYNTHETIC HARBOR LLC\n"
        "PAT MORGAN SOLE MBR\n"
        "100 HARBOR BLVD\n"
        "SAN DIEGO, CA 92101\n"
        "Employer ID Number 98-7654321\n"
    )
    ref_cp, ir_cp = _make_ir(
        doc_id="doc-cp575",
        category=DocumentCategory.IRS_CP575_EIN,
        text=cp_text,
    )

    art_md = (
        "| Limited Liability Company Name\n"
        "Limited Liability Company Name Synthetic Harbor LLC |\n"
        "| Agent Name PAT MORGAN |\n"
        "| Date Filed: 9/9/2026 |"
    )
    art_sha = hashlib.sha256(art_md.encode()).hexdigest()
    art_ir = ParseIR(
        doc_id="doc-art-tbl",
        sha256=art_sha,
        media_type="application/pdf",
        parser_version="local-cpu@1",
        route=ParseRoute.LOCAL,
        page_count=1,
        duration_ms=1,
        classifications=[
            DocumentClassification(
                doc_id="doc-art-tbl",
                category=DocumentCategory.ARTICLES_OF_ORG,
                pages=[1],
                confidence=0.95,
            )
        ],
        pages=[
            IRPage(
                page=1,
                page_kind=PageKind.LOGICAL,
                width=612.0,
                height=792.0,
                source_ref="obj-art-tbl-p1",
                markdown=art_md,
                elements=[
                    IRElement(
                        element_id="p1-t1",
                        kind=ElementKind.TABLE,
                        order=1,
                        text=art_md,
                        confidence=0.98,
                    )
                ],
                tables=[],
                duration_ms=1,
            )
        ],
    )
    ref_art = IRRef(
        doc_id="doc-art-tbl",
        parse_task_id="parse-doc-art-tbl",
        artifact_id="art-doc-art-tbl",
        ir_object_id="ir-doc-art-tbl",
        ir_hash=art_sha,
        parser_version="local-cpu@1",
        route=ParseRoute.LOCAL,
        sensitivity_level=SensitivityLevel.SENSITIVE,
    )

    store = InMemoryIRStore()
    store.register(ref_cp, ir_cp)
    store.register(ref_art, art_ir)
    prof = DefaultProfileService(ir_loader=store).materialize(
        ProfileRequest(
            batch_id="batch-uncoloned",
            ir_refs=[ref_cp, ref_art],
            rules=synthetic_rule_snapshot,
            as_of_date=date(2026, 12, 16),
        )
    )
    by_path = {f.field_path: f.normalized_value for f in prof.fields}
    assert by_path["company.ein"] == "98-7654321"
    assert by_path["address.physical.street"] == "100 HARBOR BLVD"
    assert by_path["address.physical.city"] == "SAN DIEGO"
    assert by_path["address.registered.agent"] == "PAT MORGAN"
    assert by_path["company.formation_date"] == "2026-09-09"
    assert "|" not in str(by_path["company.legal_name"])


def test_same_element_multiple_rule_hits_dedup_keeps_cleanest_snippet(
    synthetic_rule_snapshot: RuleSnapshot,
) -> None:
    """Multiple regex/line hits in the same element block dedup to one clean snippet."""
    from apd.profiles.extractor import extract_batch_candidates

    element_text = (
        "Legal Name: SYNTHETIC DEDUP LLC\n"
        "State: CA\n"
        "1500 11th Street Date Filed: 9/9/2026\n"
        "Date Filed: 9/9/2026\n"
        "File Date:\n"
        "09/09/2026\n"
    )
    sha = hashlib.sha256(element_text.encode()).hexdigest()
    ir = ParseIR(
        doc_id="doc-dedup",
        sha256=sha,
        media_type="application/pdf",
        page_count=1,
        language=["en"],
        parser_version="local-cpu@1",
        route=ParseRoute.LOCAL,
        pages=[
            IRPage(
                page=1,
                page_kind=PageKind.PHYSICAL,
                width=612,
                height=792,
                source_ref="page-dedup-1",
                markdown=element_text,
                elements=[
                    IRElement(
                        element_id="p1-e7",
                        kind=ElementKind.TEXT,
                        order=1,
                        bbox=(0.1, 0.1, 0.85, 0.3),
                        text=element_text,
                        confidence=0.98,
                    )
                ],
                duration_ms=5,
            )
        ],
        classifications=[
            DocumentClassification(
                doc_id="doc-dedup",
                pages=[1],
                category=DocumentCategory.SOS_FILING_APPROVAL,
                confidence=0.97,
            )
        ],
        duration_ms=6,
    )
    ref = IRRef(
        doc_id="doc-dedup",
        parse_task_id="pt-dedup",
        artifact_id="art-dedup",
        ir_object_id="obj-dedup",
        ir_hash=sha,
        parser_version="local-cpu@1",
        route=ParseRoute.LOCAL,
        sensitivity_level=SensitivityLevel.SENSITIVE,
    )

    extraction = extract_batch_candidates([(ref, ir)], date(2026, 12, 16))
    formation_cands = [
        c for c in extraction.candidates if c.field_path == "company.formation_date"
    ]
    assert len(formation_cands) == 1
    assert formation_cands[0].normalized_value == "2026-09-09"
    assert formation_cands[0].evidence.element_id == "p1-e7"
    assert formation_cands[0].evidence.evidence_snippet == "Date Filed: 9/9/2026"

    store = InMemoryIRStore()
    store.register(ref, ir)
    prof = DefaultProfileService(ir_loader=store).materialize(
        ProfileRequest(
            batch_id="batch-dedup",
            ir_refs=[ref],
            rules=synthetic_rule_snapshot,
            as_of_date=date(2026, 12, 16),
        )
    )
    formation_field = next(f for f in prof.fields if f.field_path == "company.formation_date")
    assert len(formation_field.evidence) == 1
    assert formation_field.evidence[0].evidence_snippet == "Date Filed: 9/9/2026"
