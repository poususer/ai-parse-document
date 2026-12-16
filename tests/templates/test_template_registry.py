"""Tests for TemplateRegistry: 166-field inspection, overlay mode, /TU semantics, 4-tier."""

from __future__ import annotations

import hashlib
import io
import re
from collections import Counter
from datetime import date
from pathlib import Path

import pymupdf
import pypdf
import pytest
from pypdf.generic import ArrayObject, DictionaryObject, NameObject, NumberObject, TextStringObject

from apd.contracts import (
    AdHocFieldSpec,
    AlertLevel,
    ApdContractError,
    AuthorityLevel,
    BaseProfile,
    CompanyResolution,
    ConfirmationStatus,
    ConflictCandidate,
    ConflictDecision,
    ConflictRecord,
    DocumentCategory,
    ErrorCode,
    EvidenceRef,
    MappingStatus,
    ProfileField,
    ResolutionMethod,
    RuleSnapshot,
    SensitivityLevel,
    SourceRef,
    TaskContext,
    TaskContextEntry,
    TemplateFieldMapping,
    TemplateMode,
    TemplateRegistry,
    TemplateSource,
    TemplateStatus,
    ValueSourceTier,
)
from apd.templates import InMemoryObjectStore, LocalTemplateRegistry
from tests.conftest import BLANK_TEMPLATE_SHA256, compute_sha256_file


def _make_template_source(
    store: InMemoryObjectStore,
    pdf_bytes: bytes,
    *,
    template_id: str = "tpl-test-1",
    template_key: str = "customs-bond",
    object_id: str = "obj-tpl-1",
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
        template_key=template_key,
        version_no=1,
        mode=TemplateMode.ACROFORM,
        source_ref=ref,
    )


def _sample_profile(
    *,
    formation_date: str = "2020-05-15",
    legal_name_status: ConfirmationStatus = ConfirmationStatus.AUTO_CONFIRMED,
    legal_name_score: float = 0.96,
    legal_name_alert: AlertLevel = AlertLevel.GREEN,
    conflicts: list[ConflictRecord] | None = None,
) -> BaseProfile:
    ev = EvidenceRef(doc_id="doc-1", page=1, evidence_snippet="SYNTHETIC EXAMPLE LOGISTICS LLC")
    fields = [
        ProfileField(
            profile_field_id="pf-name",
            field_path="company.legal_name",
            raw_value="SYNTHETIC EXAMPLE LOGISTICS LLC",
            normalized_value="SYNTHETIC EXAMPLE LOGISTICS LLC",
            value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
            confidence_score=legal_name_score,
            alert_level=legal_name_alert,
            confirmation_status=legal_name_status,
            evidence=[ev],
            conflicts=conflicts or [],
        ),
        ProfileField(
            profile_field_id="pf-ein",
            field_path="company.ein",
            raw_value="00-0000001",
            normalized_value="00-0000001",
            value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
            confidence_score=0.98,
            alert_level=AlertLevel.GREEN,
            confirmation_status=ConfirmationStatus.AUTO_CONFIRMED,
            evidence=[EvidenceRef(doc_id="doc-1", page=1, evidence_snippet="EIN: 00-0000001")],
        ),
        ProfileField(
            profile_field_id="pf-fdate",
            field_path="company.formation_date",
            raw_value=formation_date,
            normalized_value=formation_date,
            value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
            confidence_score=0.95,
            alert_level=AlertLevel.GREEN,
            confirmation_status=ConfirmationStatus.AUTO_CONFIRMED,
            evidence=[EvidenceRef(doc_id="doc-2", page=1, evidence_snippet=formation_date)],
        ),
        ProfileField(
            profile_field_id="pf-state",
            field_path="company.registration_state",
            raw_value="CA",
            normalized_value="CA",
            value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
            confidence_score=0.95,
            alert_level=AlertLevel.GREEN,
            confirmation_status=ConfirmationStatus.AUTO_CONFIRMED,
            evidence=[EvidenceRef(doc_id="doc-2", page=1, evidence_snippet="State: CA")],
        ),
        ProfileField(
            profile_field_id="pf-country",
            field_path="company.registration_country",
            raw_value="USA",
            normalized_value="USA",
            value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
            confidence_score=0.95,
            alert_level=AlertLevel.GREEN,
            confirmation_status=ConfirmationStatus.AUTO_CONFIRMED,
            evidence=[EvidenceRef(doc_id="doc-2", page=1, evidence_snippet="USA")],
        ),
        ProfileField(
            profile_field_id="pf-street",
            field_path="address.physical.street",
            raw_value="100 SYNTHETIC PLAZA",
            normalized_value="100 SYNTHETIC PLAZA",
            value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
            confidence_score=0.93,
            alert_level=AlertLevel.GREEN,
            confirmation_status=ConfirmationStatus.AUTO_CONFIRMED,
            evidence=[EvidenceRef(doc_id="doc-3", page=1, evidence_snippet="100 SYNTHETIC PLAZA")],
        ),
        ProfileField(
            profile_field_id="pf-city",
            field_path="address.physical.city",
            raw_value="EXAMPLEVILLE",
            normalized_value="EXAMPLEVILLE",
            value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
            confidence_score=0.93,
            alert_level=AlertLevel.GREEN,
            confirmation_status=ConfirmationStatus.AUTO_CONFIRMED,
            evidence=[EvidenceRef(doc_id="doc-3", page=1, evidence_snippet="EXAMPLEVILLE")],
        ),
        ProfileField(
            profile_field_id="pf-addr-state",
            field_path="address.physical.state",
            raw_value="CA",
            normalized_value="CA",
            value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
            confidence_score=0.93,
            alert_level=AlertLevel.GREEN,
            confirmation_status=ConfirmationStatus.AUTO_CONFIRMED,
            evidence=[EvidenceRef(doc_id="doc-3", page=1, evidence_snippet="CA")],
        ),
        ProfileField(
            profile_field_id="pf-zip",
            field_path="address.physical.zip",
            raw_value="90001",
            normalized_value="90001",
            value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
            confidence_score=0.93,
            alert_level=AlertLevel.GREEN,
            confirmation_status=ConfirmationStatus.AUTO_CONFIRMED,
            evidence=[EvidenceRef(doc_id="doc-3", page=1, evidence_snippet="90001")],
        ),
        ProfileField(
            profile_field_id="pf-signer",
            field_path="people.authorized_signer.name",
            raw_value="SYNTHETIC SIGNER",
            normalized_value="SYNTHETIC SIGNER",
            value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
            confidence_score=0.92,
            alert_level=AlertLevel.GREEN,
            confirmation_status=ConfirmationStatus.AUTO_CONFIRMED,
            evidence=[EvidenceRef(doc_id="doc-4", page=1, evidence_snippet="SYNTHETIC SIGNER")],
        ),
    ]
    return BaseProfile(
        company_id="comp-syn-1",
        resolution=CompanyResolution(method=ResolutionMethod.EIN),
        profile_version_id="pv-syn-1",
        version_no=1,
        rule_version="rules@synthetic-1",
        as_of_date=date(2026, 5, 14),
        sensitivity_level=SensitivityLevel.SENSITIVE,
        fields=fields,
        conflicts=conflicts or [],
    )


def test_inspect_real_blank_pdf_166_fields_and_hash_unchanged(
    blank_template_pdf_path: Path,
    blank_template_bytes: bytes,
) -> None:
    store = InMemoryObjectStore()
    registry = LocalTemplateRegistry(store)
    assert isinstance(registry, TemplateRegistry)

    source = _make_template_source(store, blank_template_bytes, template_id="tpl-bond-1")
    schema = registry.inspect(source)

    assert schema.mode == TemplateMode.ACROFORM
    assert schema.status == TemplateStatus.DRAFT
    assert schema.page_count == 11
    assert schema.source_hash == BLANK_TEMPLATE_SHA256
    assert len(schema.fields) == 166
    assert all(f.ft == "/Tx" for f in schema.fields)
    assert all(f.tu and f.tu.strip() for f in schema.fields)
    assert all(1 <= f.page <= 11 for f in schema.fields)
    assert all(f.rect[2] > f.rect[0] and f.rect[3] > f.rect[1] for f in schema.fields)
    assert all(len(f.widgets) == 1 for f in schema.fields)

    group_counts = Counter(f.field_id[0] for f in schema.fields)
    assert [group_counts[c] for c in "abcdefghij"] == [12, 25, 20, 29, 14, 14, 11, 18, 9, 14]

    bilingual_count = sum(
        1
        for f in schema.fields
        if f.tu and re.search(r"[A-Za-z]", f.tu) and re.search(r"[\u4e00-\u9fff]", f.tu)
    )
    no_cjk_count = sum(
        1 for f in schema.fields if f.tu and not re.search(r"[\u4e00-\u9fff]", f.tu)
    )
    assert bilingual_count == 132
    assert no_cjk_count == 34

    # Blank original file hash must remain unchanged
    assert compute_sha256_file(blank_template_pdf_path) == BLANK_TEMPLATE_SHA256


def test_inspect_no_field_pdf_registers_coordinate_overlay(
    synthetic_rule_snapshot: RuleSnapshot,
) -> None:
    doc = pymupdf.open()
    try:
        page = doc.new_page(width=612, height=792)
        page.insert_text((72, 72), "Flattened Form Without AcroForm", fontsize=12)
        flat_bytes = doc.tobytes()
    finally:
        doc.close()

    store = InMemoryObjectStore()
    registry = LocalTemplateRegistry(store)
    source = _make_template_source(store, flat_bytes, template_id="tpl-flat-1")
    schema = registry.inspect(source)

    assert schema.mode == TemplateMode.COORDINATE_OVERLAY
    assert schema.status == TemplateStatus.DRAFT
    assert schema.page_count == 1
    assert schema.fields == []

    profile = _sample_profile()
    ctx = TaskContext(resolution=CompanyResolution(method=ResolutionMethod.EIN))
    with pytest.raises(ApdContractError) as exc_info:
        registry.resolve(schema, profile, ctx, synthetic_rule_snapshot, date(2026, 5, 15))
    assert exc_info.value.code == ErrorCode.TEMPLATE_UNSUPPORTED


def test_renamed_field_ids_still_resolve_via_tu_semantics_and_inheritance(
    blank_template_bytes: bytes,
    synthetic_rule_snapshot: RuleSnapshot,
) -> None:
    # Build a synthetic PDF with arbitrary obfuscated field_ids + inherited parent attributes
    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=612, height=792)
    page_ref = writer.pages[0].indirect_reference

    def _add_widget(
        name: str,
        tu: str,
        y: int,
        *,
        ft: str = "/Tx",
        parent_ref: pypdf.generic.IndirectObject | None = None,
    ) -> pypdf.generic.IndirectObject:
        d = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Annot"),
                NameObject("/Subtype"): NameObject("/Widget"),
                NameObject("/Rect"): ArrayObject(
                    [NumberObject(50), NumberObject(y), NumberObject(350), NumberObject(y + 18)]
                ),
                NameObject("/T"): TextStringObject(name),
                NameObject("/TU"): TextStringObject(tu),
                NameObject("/P"): page_ref,
                NameObject("/DA"): TextStringObject("/Helv 9 Tf 0 g"),
            }
        )
        if parent_ref is None:
            d[NameObject("/FT")] = NameObject(ft)
        else:
            d[NameObject("/Parent")] = parent_ref
        return writer._add_object(d)

    # Hierarchical parent inheriting /FT = /Tx
    parent = DictionaryObject(
        {
            NameObject("/FT"): NameObject("/Tx"),
            NameObject("/T"): TextStringObject("sec_renamed"),
            NameObject("/Kids"): ArrayObject([]),
        }
    )
    parent_ref = writer._add_object(parent)
    w_name = _add_widget(
        "fld_alpha",
        "Exact legal entity / 完整法律公司名称（与州注册一致）",
        700,
        parent_ref=parent_ref,
    )
    w_years = _add_widget("fld_beta", "Years in business / 已经营年数", 670, parent_ref=parent_ref)
    parent[NameObject("/Kids")] = ArrayObject([w_name, w_years])

    w_city_state = _add_widget(
        "fld_gamma", "City, state, ZIP, country / 城市、州、邮编、国家", 640
    )
    w_req_amt = _add_widget(
        "fld_delta", "Requested bond limit (USD) / 申请保额 ($)", 610
    )
    w_cbp = _add_widget(
        "fld_epsilon", "CBP importer number (if different) / 海关进口商编码", 580
    )
    w_default = _add_widget(
        "fld_zeta",
        "Current or previous business/owner bankruptcy? (Y/N)",
        550,
    )

    annots = ArrayObject([w_name, w_years, w_city_state, w_req_amt, w_cbp, w_default])
    writer.pages[0][NameObject("/Annots")] = annots
    writer._root_object[NameObject("/AcroForm")] = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Fields"): ArrayObject(
                    [parent_ref, w_city_state, w_req_amt, w_cbp, w_default]
                )
            }
        )
    )
    buf = io.BytesIO()
    writer.write(buf)
    custom_bytes = buf.getvalue()

    store = InMemoryObjectStore()
    registry = LocalTemplateRegistry(store)
    schema = registry.inspect(_make_template_source(store, custom_bytes, template_id="tpl-renamed"))

    by_id = {f.field_id: f for f in schema.fields}
    assert set(by_id.keys()) == {
        "sec_renamed.fld_alpha",
        "sec_renamed.fld_beta",
        "fld_gamma",
        "fld_delta",
        "fld_epsilon",
        "fld_zeta",
    }
    assert by_id["sec_renamed.fld_alpha"].ft == "/Tx"
    assert by_id["sec_renamed.fld_alpha"].mapping_status == MappingStatus.PROPOSED

    profile = _sample_profile(formation_date="2020-05-15")
    ctx = TaskContext(
        resolution=CompanyResolution(method=ResolutionMethod.EIN),
        checklist_doc_categories=[DocumentCategory.IRS_CP575_EIN],
    )

    # Before anniversary (2026-05-14): 5 years; defaults_applied=False -> default stays ABSTAIN_NULL
    plan_before = registry.resolve(
        schema, profile, ctx, synthetic_rule_snapshot, date(2026, 5, 14), defaults_applied=False
    )
    res_before = {f.field_id: f for f in plan_before.fields}
    assert res_before["sec_renamed.fld_alpha"].output_value == "SYNTHETIC EXAMPLE LOGISTICS LLC"
    assert (
        res_before["sec_renamed.fld_alpha"].value_source_tier
        == ValueSourceTier.DOCUMENT_EXTRACTED
    )
    assert res_before["sec_renamed.fld_beta"].output_value == "5"
    assert res_before["sec_renamed.fld_beta"].value_source_tier == ValueSourceTier.RULE_DERIVED
    assert res_before["fld_gamma"].output_value == "EXAMPLEVILLE, CA 90001"
    assert res_before["fld_epsilon"].output_value == "00-000000100"
    assert res_before["fld_epsilon"].value_source_tier == ValueSourceTier.RULE_DERIVED
    # Missing dynamic item stays ABSTAIN_NULL with reason
    assert res_before["fld_delta"].value_source_tier == ValueSourceTier.ABSTAIN_NULL
    assert res_before["fld_delta"].output_value is None
    assert res_before["fld_delta"].reason
    # Default compliance item stays ABSTAIN_NULL on first fill
    assert res_before["fld_zeta"].value_source_tier == ValueSourceTier.ABSTAIN_NULL

    # On anniversary (2026-05-15): 6 years
    plan_on = registry.resolve(
        schema, profile, ctx, synthetic_rule_snapshot, date(2026, 5, 15), defaults_applied=False
    )
    res_on = {f.field_id: f for f in plan_on.fields}
    assert res_on["sec_renamed.fld_beta"].output_value == "6"

    # Explicit confirmation with enabled default rule writes TEMPLATE_DEFAULT (no BaseProfile leak)
    rules_enabled = synthetic_rule_snapshot.model_copy(update={"default_rules_enabled": True})
    plan_defaults = registry.resolve(
        schema, profile, ctx, rules_enabled, date(2026, 5, 15), defaults_applied=True
    )
    res_def = {f.field_id: f for f in plan_defaults.fields}
    assert res_def["fld_zeta"].value_source_tier == ValueSourceTier.TEMPLATE_DEFAULT
    assert res_def["fld_zeta"].output_value == "N"
    assert res_def["fld_zeta"].confidence_score == 0.0
    assert res_def["fld_zeta"].alert_level == AlertLevel.YELLOW
    # BaseProfile remains clean (no TEMPLATE_DEFAULT or dynamic fields)
    assert all(f.value_source_tier != ValueSourceTier.TEMPLATE_DEFAULT for f in profile.fields)


def test_resolve_low_confidence_conflict_checkbox_and_adhoc(
    blank_template_bytes: bytes,
    synthetic_rule_snapshot: RuleSnapshot,
) -> None:
    store = InMemoryObjectStore()
    registry = LocalTemplateRegistry(store)
    schema = registry.inspect(
        _make_template_source(store, blank_template_bytes, template_id="tpl-bond")
    )

    conflict = ConflictRecord(
        field_path="company.legal_name",
        decision=ConflictDecision.FALLBACK,
        reason="AUTHORITY_LEVEL_1_PREFERRED",
        selected_value="SYNTHETIC EXAMPLE LOGISTICS LLC",
        candidates=[
            ConflictCandidate(
                normalized_value="SYNTHETIC EXAMPLE LOGISTICS LLC",
                authority_level=AuthorityLevel.LEVEL_1,
                doc_id="doc-1",
                page=1,
                evidence_snippet="SYNTHETIC EXAMPLE LOGISTICS LLC",
            ),
            ConflictCandidate(
                normalized_value="SYNTHETIC EXAMPLE CO",
                authority_level=AuthorityLevel.LEVEL_4,
                doc_id="doc-4",
                page=1,
                evidence_snippet="SYNTHETIC EXAMPLE CO",
            ),
        ],
    )
    profile = _sample_profile(
        legal_name_status=ConfirmationStatus.CONFLICT,
        legal_name_score=0.68,
        legal_name_alert=AlertLevel.YELLOW,
        conflicts=[conflict],
    )
    ctx = TaskContext(
        resolution=CompanyResolution(method=ResolutionMethod.EIN),
        application={
            "application.service_requested": TaskContextEntry(
                field_path="application.service_requested",
                value="New",
                confidence_score=0.95,
                alert_level=AlertLevel.GREEN,
                evidence=[EvidenceRef(doc_id="doc-1", page=1, evidence_snippet="New")],
            )
        },
        checklist_doc_categories=[
            DocumentCategory.IRS_CP575_EIN,
            DocumentCategory.ARTICLES_OF_ORG,
        ],
    )

    plan = registry.resolve(
        schema, profile, ctx, synthetic_rule_snapshot, date(2026, 5, 15), defaults_applied=False
    )
    assert len(plan.fields) == 166
    by_id = {f.field_id: f for f in plan.fields}

    # Conflict / low-confidence field must STILL be straight-filled with full conflict metadata
    name_plan = by_id["b001"]
    assert name_plan.output_value == "SYNTHETIC EXAMPLE LOGISTICS LLC"
    assert name_plan.confidence_score == 0.68
    assert name_plan.alert_level == AlertLevel.YELLOW
    assert len(name_plan.conflicts) == 1

    # Dynamic application item resolved strictly from TaskContext
    assert by_id["a001"].output_value == "New"
    assert by_id["a001"].inputs[0].profile_field_id is None

    # Checklist rules derived from uploaded document categories
    assert by_id["j001"].output_value == "Y"
    assert by_id["j001"].value_source_tier == ValueSourceTier.RULE_DERIVED
    assert by_id["j002"].output_value == "Y"
    assert by_id["j005"].value_source_tier == ValueSourceTier.ABSTAIN_NULL


def test_checkbox_option_mapping_and_ad_hoc_extraction(
    synthetic_rule_snapshot: RuleSnapshot,
) -> None:
    doc = pymupdf.open()
    try:
        page = doc.new_page(width=500, height=400)
        cb = pymupdf.Widget()
        cb.field_type = pymupdf.PDF_WIDGET_TYPE_CHECKBOX
        cb.field_name = "cb_confirm"
        cb.field_label = "Applicant confirms answers truthful, estimates reasonable? (Yes/No)"
        cb.rect = pymupdf.Rect(50, 50, 70, 70)
        cb.field_value = False
        page.add_widget(cb)

        adhoc = pymupdf.Widget()
        adhoc.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
        adhoc.field_name = "custom_note"
        adhoc.field_label = "Custom Broker Internal Code"
        adhoc.rect = pymupdf.Rect(50, 100, 300, 120)
        page.add_widget(adhoc)
        pdf_bytes = doc.tobytes()
    finally:
        doc.close()

    store = InMemoryObjectStore()
    registry = LocalTemplateRegistry(store)
    schema = registry.inspect(_make_template_source(store, pdf_bytes, template_id="tpl-cb"))
    # Admin attaches ad_hoc spec on the unmapped custom field
    for f in schema.fields:
        if f.field_id == "custom_note":
            f.mapping_status = MappingStatus.APPROVED
            f.mappings = [
                TemplateFieldMapping(
                    position=1,
                    ad_hoc=AdHocFieldSpec(
                        field_path="custom.broker_code",
                        value_type="string",
                        description="Custom broker internal code",
                    ),
                )
            ]

    profile = _sample_profile()
    ctx = TaskContext(
        resolution=CompanyResolution(method=ResolutionMethod.EIN),
        application={
            "application.truthful_confirmation": TaskContextEntry(
                field_path="application.truthful_confirmation",
                value="true",
                confidence_score=0.95,
                alert_level=AlertLevel.GREEN,
            )
        },
        ad_hoc={
            "custom.broker_code": TaskContextEntry(
                field_path="custom.broker_code",
                value="BRK-900",
                confidence_score=0.9,
                alert_level=AlertLevel.GREEN,
            )
        },
    )
    plan = registry.resolve(schema, profile, ctx, synthetic_rule_snapshot, date(2026, 5, 15))
    by_id = {f.field_id: f for f in plan.fields}
    assert by_id["cb_confirm"].output_value == "Yes"
    assert by_id["custom_note"].output_value == "BRK-900"


def test_rejects_non_blank_template_and_future_formation_date(
    blank_template_bytes: bytes,
    synthetic_rule_snapshot: RuleSnapshot,
) -> None:
    doc = pymupdf.open(stream=blank_template_bytes, filetype="pdf")
    try:
        page0 = doc[0]
        w0 = next(page0.widgets())
        w0.field_value = "PREFILLED"
        w0.update()
        non_blank_bytes = doc.tobytes()
    finally:
        doc.close()

    store = InMemoryObjectStore()
    registry = LocalTemplateRegistry(store)
    non_blank_src = _make_template_source(
        store, non_blank_bytes, template_id="tpl-nonblank", object_id="obj-nb"
    )
    with pytest.raises(ApdContractError) as exc_info:
        registry.inspect(non_blank_src)
    assert exc_info.value.code == ErrorCode.TEMPLATE_UNSUPPORTED

    # Future formation_date must be rejected on years_in_business derivation
    blank_src = _make_template_source(store, blank_template_bytes, template_id="tpl-ok")
    schema = registry.inspect(blank_src)
    future_profile = _sample_profile(formation_date="2030-01-01")
    ctx = TaskContext(resolution=CompanyResolution(method=ResolutionMethod.EIN))
    plan = registry.resolve(schema, future_profile, ctx, synthetic_rule_snapshot, date(2026, 5, 15))
    by_id = {f.field_id: f for f in plan.fields}
    assert by_id["b007"].value_source_tier == ValueSourceTier.ABSTAIN_NULL
    assert by_id["b007"].reason == "FUTURE_FORMATION_DATE_REJECTED"
    assert by_id["b007"].alert_level == AlertLevel.RED

    # Contrary evidence (static trade.* or dynamic compliance.*) blocks defaults
    contrary_fields = list(future_profile.fields) + [
        ProfileField(
            profile_field_id="pf-special",
            field_path="trade.special_category",
            raw_value="Tobacco",
            normalized_value="Tobacco",
            value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
            confidence_score=0.9,
            alert_level=AlertLevel.YELLOW,
            confirmation_status=ConfirmationStatus.AUTO_CONFIRMED,
            evidence=[EvidenceRef(doc_id="doc-9", page=1, evidence_snippet="Tobacco")],
        )
    ]
    contrary_profile = future_profile.model_copy(update={"fields": contrary_fields})
    contrary_ctx = TaskContext(
        resolution=CompanyResolution(method=ResolutionMethod.EIN),
        ad_hoc={
            "compliance.bankruptcy": TaskContextEntry(
                field_path="compliance.bankruptcy",
                value="Y",
                confidence_score=0.95,
                alert_level=AlertLevel.RED,
                evidence=[EvidenceRef(doc_id="doc-9", page=1, evidence_snippet="bankruptcy: Y")],
            )
        },
    )
    rules_enabled = synthetic_rule_snapshot.model_copy(update={"default_rules_enabled": True})
    plan_def = registry.resolve(
        schema,
        contrary_profile,
        contrary_ctx,
        rules_enabled,
        date(2026, 5, 15),
        defaults_applied=True,
    )
    by_id_def = {f.field_id: f for f in plan_def.fields}
    assert by_id_def["e011"].value_source_tier == ValueSourceTier.ABSTAIN_NULL
    assert by_id_def["e011"].reason == "DEFAULT_BLOCKED_BY_EVIDENCE:trade.special_category"
    assert by_id_def["f009"].value_source_tier == ValueSourceTier.ABSTAIN_NULL
    assert by_id_def["f009"].reason == "DEFAULT_BLOCKED_BY_CONTEXT:compliance.bankruptcy"
    assert by_id_def["f010"].value_source_tier == ValueSourceTier.TEMPLATE_DEFAULT
    assert by_id_def["f010"].output_value == "N"


def test_composite_field_deduplicates_shared_block_evidence(
    synthetic_rule_snapshot: RuleSnapshot,
    blank_template_bytes: bytes,
) -> None:
    """Composite template fields like b019 deduplicate repeated block evidence across inputs."""
    store = InMemoryObjectStore()
    registry = LocalTemplateRegistry(store)
    blank_src = _make_template_source(store, blank_template_bytes, template_id="tpl-dedup")
    schema = registry.inspect(blank_src)

    ev_block_1 = EvidenceRef(
        doc_id="doc-ein",
        page=1,
        element_id="p1-e4",
        evidence_snippet="SAN DIEGO, CA 92101",
    )
    ev_block_2 = EvidenceRef(
        doc_id="doc-art",
        page=1,
        element_id="p1-e8",
        evidence_snippet="Principal Address: San Diego, CA 92101",
    )
    base = _sample_profile()
    addr_fields = [
        ProfileField(
            profile_field_id=f"pf-addr-{part}",
            field_path=f"address.physical.{part}",
            raw_value=val,
            normalized_value=val,
            value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
            confidence_score=0.95,
            alert_level=AlertLevel.GREEN,
            confirmation_status=ConfirmationStatus.AUTO_CONFIRMED,
            evidence=[ev_block_1, ev_block_2],
        )
        for part, val in (
            ("city", "SAN DIEGO"),
            ("state", "CA"),
            ("zip", "92101"),
            ("country", "US"),
        )
    ]
    existing_paths = {f.field_path for f in addr_fields}
    updated_fields = [f for f in base.fields if f.field_path not in existing_paths] + addr_fields
    profile = base.model_copy(update={"fields": updated_fields})
    ctx = TaskContext(resolution=CompanyResolution(method=ResolutionMethod.EIN))
    plan = registry.resolve(schema, profile, ctx, synthetic_rule_snapshot, date(2026, 5, 15))
    b019 = next(f for f in plan.fields if f.field_id == "b019")
    assert b019.output_value == "SAN DIEGO, CA 92101, US"
    assert len(b019.evidence) == 2
    assert {(ev.doc_id, ev.element_id) for ev in b019.evidence} == {
        ("doc-ein", "p1-e4"),
        ("doc-art", "p1-e8"),
    }
