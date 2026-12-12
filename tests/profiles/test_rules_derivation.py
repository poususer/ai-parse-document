"""Tests for rule derivation: years in business, CBP Importer, nonresident, Section 10."""

from __future__ import annotations

import hashlib
from datetime import date

from apd.contracts import (
    AlertLevel,
    ConfirmationStatus,
    DocumentCategory,
    DocumentClassification,
    ElementKind,
    IRElement,
    IRFailedPage,
    IRPage,
    IRRef,
    PageKind,
    ParseIR,
    ParseRoute,
    ProfileRequest,
    RuleSnapshot,
    SensitivityLevel,
    ValueSourceTier,
)
from apd.contracts.errors import ErrorCode
from apd.profiles import (
    DefaultProfileService,
    InMemoryIRStore,
    derive_section10_availability,
)


def _make_doc(
    *,
    doc_id: str,
    text: str,
    category: DocumentCategory | None,
    page_count: int = 1,
    failed_pages: list[int] | None = None,
) -> tuple[IRRef, ParseIR]:
    sha = hashlib.sha256(f"{doc_id}:{text}".encode()).hexdigest()
    fail_set = set(failed_pages or [])
    pages = [
        IRPage(
            page=p,
            page_kind=PageKind.PHYSICAL,
            width=612,
            height=792,
            source_ref=f"page-{doc_id}-{p}",
            markdown=text if p == 1 else f"Page {p}",
            elements=[
                IRElement(
                    element_id=f"e-{doc_id}-{p}",
                    kind=ElementKind.TEXT,
                    order=1,
                    bbox=(0.1, 0.1, 0.8, 0.3),
                    text=text if p == 1 else f"Page {p}",
                    confidence=None,
                )
            ],
            duration_ms=10,
        )
        for p in range(1, page_count + 1)
        if p not in fail_set
    ]
    failed = [
        IRFailedPage(page=p, error_code=ErrorCode.PARSE_PAGE_FAILED) for p in sorted(fail_set)
    ]
    ir = ParseIR(
        doc_id=doc_id,
        sha256=sha,
        media_type="application/pdf",
        page_count=page_count,
        language=["en"],
        parser_version="local-cpu@1",
        route=ParseRoute.LOCAL,
        pages=pages,
        failed_pages=failed,
        classifications=(
            [
                DocumentClassification(
                    doc_id=doc_id,
                    pages=[p for p in range(1, page_count + 1) if p not in fail_set],
                    category=category,
                    confidence=0.95,
                )
            ]
            if category is not None and any(p not in fail_set for p in range(1, page_count + 1))
            else []
        ),
        duration_ms=15,
    )
    ref = IRRef(
        doc_id=doc_id,
        parse_task_id=f"pt-{doc_id}",
        artifact_id=f"art-{doc_id}",
        ir_object_id=f"obj-{doc_id}",
        ir_hash=sha,
        parser_version="local-cpu@1",
        route=ParseRoute.LOCAL,
        sensitivity_level=SensitivityLevel.SENSITIVE,
        failed_pages=tuple(sorted(fail_set)),
    )
    return ref, ir


def test_years_in_business_around_anniversary_and_future_rejection(
    synthetic_rule_snapshot: RuleSnapshot,
) -> None:
    store = InMemoryIRStore()
    ref, ir = _make_doc(
        doc_id="doc-anniv",
        category=DocumentCategory.ARTICLES_OF_ORG,
        text=(
            "Legal Name: SYNTHETIC ANNIVERSARY LLC\n"
            "State: CA\n"
            "Formation Date: 2020-05-15\n"
        ),
    )
    store.register(ref, ir)
    service = DefaultProfileService(ir_loader=store)

    # Day before 6th anniversary -> 5 years
    prof_before = service.materialize(
        ProfileRequest(
            batch_id="b-before",
            ir_refs=[ref],
            rules=synthetic_rule_snapshot,
            as_of_date=date(2026, 5, 14),
        )
    )
    y_before = next(f for f in prof_before.fields if f.field_path == "company.years_in_business")
    assert y_before.normalized_value == 5
    assert y_before.value_source_tier == ValueSourceTier.RULE_DERIVED
    assert y_before.confirmation_status == ConfirmationStatus.AUTO_CONFIRMED
    assert y_before.provenance.as_of_date == date(2026, 5, 14)

    # On 6th anniversary -> 6 years
    prof_on = service.materialize(
        ProfileRequest(
            batch_id="b-on",
            ir_refs=[ref],
            rules=synthetic_rule_snapshot,
            as_of_date=date(2026, 5, 15),
        )
    )
    y_on = next(f for f in prof_on.fields if f.field_path == "company.years_in_business")
    assert y_on.normalized_value == 6

    # Day after 6th anniversary -> 6 years
    prof_after = service.materialize(
        ProfileRequest(
            batch_id="b-after",
            ir_refs=[ref],
            rules=synthetic_rule_snapshot,
            as_of_date=date(2026, 5, 16),
        )
    )
    y_after = next(f for f in prof_after.fields if f.field_path == "company.years_in_business")
    assert y_after.normalized_value == 6

    # Future formation date -> rejected (ABSTAIN_NULL + RED)
    prof_future = service.materialize(
        ProfileRequest(
            batch_id="b-future",
            ir_refs=[ref],
            rules=synthetic_rule_snapshot,
            as_of_date=date(2019, 1, 1),
        )
    )
    y_future = next(f for f in prof_future.fields if f.field_path == "company.years_in_business")
    assert y_future.value_source_tier == ValueSourceTier.ABSTAIN_NULL
    assert y_future.normalized_value is None
    assert y_future.alert_level == AlertLevel.RED
    assert y_future.reason == "FUTURE_FORMATION_DATE"


def test_cbp_importer_number_nonresident_and_suffix_conflict(
    synthetic_rule_snapshot: RuleSnapshot,
) -> None:
    store = InMemoryIRStore()
    ref_ein, ir_ein = _make_doc(
        doc_id="doc-ein-cbp",
        category=DocumentCategory.IRS_CP575_EIN,
        text="Legal Name: SYNTHETIC IMPORTER LLC\nEIN: 00-0000001\n",
    )
    ref_art, ir_art = _make_doc(
        doc_id="doc-art-cbp",
        category=DocumentCategory.ARTICLES_OF_ORG,
        text="Legal Name: SYNTHETIC IMPORTER LLC\nState: CA\nFormation Date: 2021-06-01\n",
    )
    store.register(ref_ein, ir_ein)
    store.register(ref_art, ir_art)
    service = DefaultProfileService(ir_loader=store)

    prof = service.materialize(
        ProfileRequest(
            batch_id="b-cbp-1",
            ir_refs=[ref_ein, ref_art],
            rules=synthetic_rule_snapshot,
            as_of_date=date(2026, 12, 12),
        )
    )
    fmap = {f.field_path: f for f in prof.fields}
    assert fmap["company.ein"].normalized_value == "00-0000001"
    assert fmap["importer.cbp_number"].normalized_value == "00-000000100"
    assert fmap["importer.cbp_number"].value_source_tier == ValueSourceTier.RULE_DERIVED
    assert fmap["importer.nonresident"].normalized_value == "N"
    assert fmap["importer.nonresident"].value_source_tier == ValueSourceTier.RULE_DERIVED

    # Explicit different CBP suffix -> enters conflict
    ref_cbp_diff, ir_cbp_diff = _make_doc(
        doc_id="doc-cbp-diff",
        category=DocumentCategory.SOS_FILING_APPROVAL,
        text="CBP Importer Number: 00-000000101\n",
    )
    store.register(ref_cbp_diff, ir_cbp_diff)
    prof_conf = service.materialize(
        ProfileRequest(
            batch_id="b-cbp-conf",
            ir_refs=[ref_ein, ref_art, ref_cbp_diff],
            rules=synthetic_rule_snapshot,
            as_of_date=date(2026, 12, 12),
        )
    )
    cbp_conf = next(f for f in prof_conf.fields if f.field_path == "importer.cbp_number")
    assert cbp_conf.confirmation_status == ConfirmationStatus.CONFLICT
    assert cbp_conf.alert_level == AlertLevel.YELLOW
    assert len(cbp_conf.conflicts) == 1
    assert {c.normalized_value for c in cbp_conf.conflicts[0].candidates} == {
        "00-000000100",
        "00-000000101",
    }


def test_section10_availability_derivation_never_infers_n_and_isolates_conflicts(
    synthetic_rule_snapshot: RuleSnapshot,
) -> None:
    ref_art, ir_art = _make_doc(
        doc_id="doc-s10-art",
        category=DocumentCategory.ARTICLES_OF_ORG,
        text="Legal Name: SYNTHETIC S10 LLC\nState: CA\n",
        page_count=2,
    )
    ref_ein, ir_ein = _make_doc(
        doc_id="doc-s10-ein",
        category=DocumentCategory.IRS_CP575_EIN,
        text="EIN: 41-4056098\n",
    )
    ref_unid, ir_unid = _make_doc(
        doc_id="doc-s10-unid",
        category=None,
        text="Unclassified notes without document type",
    )

    sec10 = derive_section10_availability(
        [(ref_art, ir_art), (ref_ein, ir_ein), (ref_unid, ir_unid)],
        rules=synthetic_rule_snapshot,
        as_of_date=date(2026, 12, 12),
    )

    assert sec10["checklist.articles_available"].value == "Y"
    assert sec10["checklist.articles_available"].value_source_tier == ValueSourceTier.RULE_DERIVED
    assert sec10["checklist.articles_available"].matched_doc_pages == (("doc-s10-art", (1, 2)),)

    assert sec10["checklist.irs_ein_proof_available"].value == "Y"
    assert (
        sec10["checklist.irs_ein_proof_available"].value_source_tier
        == ValueSourceTier.RULE_DERIVED
    )

    # Missing / unidentified document categories MUST abstain (NEVER infer "N")
    assert sec10["checklist.address_proof_available"].value is None
    assert (
        sec10["checklist.address_proof_available"].value_source_tier
        == ValueSourceTier.ABSTAIN_NULL
    )

    # Entity conflict isolation prevents marking "Y"
    sec10_conflicted = derive_section10_availability(
        [(ref_art, ir_art), (ref_ein, ir_ein)],
        rules=synthetic_rule_snapshot,
        as_of_date=date(2026, 12, 12),
        conflicted_doc_ids={"doc-s10-ein"},
    )
    assert sec10_conflicted["checklist.irs_ein_proof_available"].value is None
    assert (
        sec10_conflicted["checklist.irs_ein_proof_available"].value_source_tier
        == ValueSourceTier.ABSTAIN_NULL
    )
    assert (
        sec10_conflicted["checklist.irs_ein_proof_available"].reason == "ENTITY_CONFLICT_ISOLATED"
    )


def test_leap_day_anniversary_and_foreign_nonresident_and_conflict_propagation(
    synthetic_rule_snapshot: RuleSnapshot,
) -> None:
    store = InMemoryIRStore()
    ref_leap, ir_leap = _make_doc(
        doc_id="doc-leap",
        category=DocumentCategory.ARTICLES_OF_ORG,
        text=(
            "Legal Name: SYNTHETIC LEAP IMPORTS LTD\n"
            "Registration Country: CN\n"
            "Formation Date: 2020-02-29\n"
        ),
    )
    store.register(ref_leap, ir_leap)
    service = DefaultProfileService(ir_loader=store)

    # Default leap-day policy MAR_01: 2025-02-28 is before 5th anniversary -> 4; 2025-03-01 -> 5
    prof_feb28 = service.materialize(
        ProfileRequest(
            batch_id="b-leap-1",
            ir_refs=[ref_leap],
            rules=synthetic_rule_snapshot,
            as_of_date=date(2025, 2, 28),
        )
    )
    f_feb28 = {f.field_path: f for f in prof_feb28.fields}
    assert f_feb28["company.years_in_business"].normalized_value == 4
    assert f_feb28["importer.nonresident"].normalized_value == "Y"

    prof_mar01 = service.materialize(
        ProfileRequest(
            batch_id="b-leap-2",
            ir_refs=[ref_leap],
            rules=synthetic_rule_snapshot,
            as_of_date=date(2025, 3, 1),
        )
    )
    f_mar01 = {f.field_path: f for f in prof_mar01.fields}
    assert f_mar01["company.years_in_business"].normalized_value == 5

    # Conflicted formation_date must propagate ABSTAIN_NULL to years_in_business
    ref_conf_a, ir_conf_a = _make_doc(
        doc_id="doc-conf-a",
        category=DocumentCategory.ARTICLES_OF_ORG,
        text="Legal Name: SYNTHETIC CONFLICT CO\nState: CA\nFormation Date: 2020-01-01\n",
    )
    ref_conf_b, ir_conf_b = _make_doc(
        doc_id="doc-conf-b",
        category=DocumentCategory.IRS_CP575_EIN,
        text="Legal Name: SYNTHETIC CONFLICT CO\nEIN: 55-1234567\nFormation Date: 2021-01-01\n",
    )
    store.register(ref_conf_a, ir_conf_a)
    store.register(ref_conf_b, ir_conf_b)
    prof_prop = service.materialize(
        ProfileRequest(
            batch_id="b-prop",
            ir_refs=[ref_conf_a, ref_conf_b],
            rules=synthetic_rule_snapshot,
            as_of_date=date(2026, 12, 12),
        )
    )
    y_prop = next(f for f in prof_prop.fields if f.field_path == "company.years_in_business")
    assert y_prop.value_source_tier == ValueSourceTier.ABSTAIN_NULL
    assert y_prop.normalized_value is None
    assert y_prop.reason is not None and y_prop.reason.startswith("PREREQUISITE_UNCONFIRMED")
