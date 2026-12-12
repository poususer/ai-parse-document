"""Tests for auto entity resolution, static/dynamic isolation, and address slot separation."""

from __future__ import annotations

import hashlib
from datetime import date

import pytest

from apd.contracts import (
    DYNAMIC_FIELD_PREFIXES,
    AlertLevel,
    ApdContractError,
    DocumentCategory,
    DocumentClassification,
    ElementKind,
    ErrorCode,
    IRElement,
    IRPage,
    IRRef,
    PageKind,
    ParseIR,
    ParseRoute,
    ProfileRequest,
    ProfileService,
    ResolutionMethod,
    RuleSnapshot,
    SensitivityLevel,
    ValueSourceTier,
)
from apd.profiles import (
    CompanyRecord,
    DefaultProfileService,
    InMemoryCompanyDirectory,
    InMemoryIRStore,
)


def _make_ir_and_ref(
    *,
    doc_id: str,
    text: str,
    category: DocumentCategory | None,
    sensitivity: SensitivityLevel = SensitivityLevel.SENSITIVE,
    media_type: str = "application/pdf",
    page_kind: PageKind = PageKind.PHYSICAL,
) -> tuple[IRRef, ParseIR]:
    sha = hashlib.sha256(f"{doc_id}:{text}".encode()).hexdigest()
    art_id = f"art-{doc_id}"
    ir = ParseIR(
        doc_id=doc_id,
        sha256=sha,
        media_type=media_type,
        page_count=1,
        language=["en"],
        parser_version="local-cpu@1",
        route=ParseRoute.LOCAL,
        pages=[
            IRPage(
                page=1,
                page_kind=page_kind,
                width=612,
                height=792,
                source_ref=f"page-{doc_id}-1",
                markdown=text,
                elements=(
                    [
                        IRElement(
                            element_id=f"e-{doc_id}-1",
                            kind=ElementKind.TEXT,
                            order=1,
                            bbox=(0.1, 0.1, 0.8, 0.3),
                            text=text,
                            confidence=None,
                        )
                    ]
                    if text
                    else []
                ),
                duration_ms=10,
            )
        ],
        classifications=(
            [
                DocumentClassification(
                    doc_id=doc_id,
                    pages=[1],
                    category=category,
                    confidence=0.98,
                )
            ]
            if category is not None
            else []
        ),
        duration_ms=15,
    )
    ref = IRRef(
        doc_id=doc_id,
        parse_task_id=f"pt-{doc_id}",
        artifact_id=art_id,
        ir_object_id=f"obj-ir-{doc_id}",
        ir_hash=sha,
        parser_version="local-cpu@1",
        route=ParseRoute.LOCAL,
        sensitivity_level=sensitivity,
    )
    return ref, ir


def test_ein_exact_vs_name_state_yellow_and_distinct_ein_isolation(
    synthetic_rule_snapshot: RuleSnapshot,
) -> None:
    directory = InMemoryCompanyDirectory(
        [
            CompanyRecord(
                company_id="comp-ein-1",
                legal_name="SYNTHETIC EXAMPLE LOGISTICS LLC",
                ein="00-0000001",
                registration_state="CA",
                latest_version_no=2,
            ),
            CompanyRecord(
                company_id="comp-ns-2",
                legal_name="SYNTHETIC NORTHBOUND CORP",
                ein=None,
                registration_state="MI",
                latest_version_no=1,
            ),
        ]
    )
    store = InMemoryIRStore()
    service = DefaultProfileService(ir_loader=store, company_directory=directory)
    assert isinstance(service, ProfileService)

    # 1. Exact EIN match when company_id is omitted
    ref1, ir1 = _make_ir_and_ref(
        doc_id="doc-ein-1",
        category=DocumentCategory.IRS_CP575_EIN,
        text=(
            "Legal Name: SYNTHETIC EXAMPLE LOGISTICS LLC\n"
            "EIN: 000000001\n"
            "Formation Date: 2020-05-15\n"
            "State: California\n"
        ),
    )
    store.register(ref1, ir1)
    prof_ein = service.materialize(
        ProfileRequest(
            company_id=None,
            batch_id="batch-ein",
            ir_refs=[ref1],
            rules=synthetic_rule_snapshot,
            as_of_date=date(2026, 12, 12),
        )
    )
    assert prof_ein.company_id == "comp-ein-1"
    assert prof_ein.resolution.method == ResolutionMethod.EIN
    assert prof_ein.resolution.alert_level is None
    assert prof_ein.version_no == 3
    ein_field = next(f for f in prof_ein.fields if f.field_path == "company.ein")
    assert ein_field.normalized_value == "00-0000001"

    # 2. Name + State match without EIN -> YELLOW resolution
    ref2, ir2 = _make_ir_and_ref(
        doc_id="doc-ns-2",
        category=DocumentCategory.ARTICLES_OF_ORG,
        text=(
            "Legal Name:  synthetic   northbound   corp \n"
            "State of Formation: Michigan\n"
            "Formation Date: 2019-03-10\n"
        ),
    )
    store.register(ref2, ir2)
    prof_ns = service.materialize(
        ProfileRequest(
            company_id=None,
            batch_id="batch-ns",
            ir_refs=[ref2],
            rules=synthetic_rule_snapshot,
            as_of_date=date(2026, 12, 12),
        )
    )
    assert prof_ns.company_id == "comp-ns-2"
    assert prof_ns.resolution.method == ResolutionMethod.NAME_STATE
    assert prof_ns.resolution.alert_level == AlertLevel.YELLOW

    # 3. Same legal name + state, DIFFERENT valid EIN -> must NOT merge into comp-ein-1!
    ref3, ir3 = _make_ir_and_ref(
        doc_id="doc-diff-ein",
        category=DocumentCategory.IRS_CP575_EIN,
        text=(
            "Legal Name: SYNTHETIC EXAMPLE LOGISTICS LLC\n"
            "EIN: 99-9999999\n"
            "State: CA\n"
        ),
    )
    store.register(ref3, ir3)
    prof_new = service.materialize(
        ProfileRequest(
            company_id=None,
            batch_id="batch-new",
            ir_refs=[ref3],
            rules=synthetic_rule_snapshot,
            as_of_date=date(2026, 12, 12),
        )
    )
    assert prof_new.company_id != "comp-ein-1"
    assert prof_new.resolution.method == ResolutionMethod.CREATED
    assert prof_new.resolution.alert_level is None

    # 4. Insufficient identity -> TASK_STATE_CONFLICT
    ref4, ir4 = _make_ir_and_ref(
        doc_id="doc-insufficient",
        category=DocumentCategory.CLIENT_TEXT_CONTACT,
        text="Email: contact@example.invalid\nPhone: +1-555-0100\n",
        media_type="text/plain",
        page_kind=PageKind.LOGICAL,
    )
    store.register(ref4, ir4)
    with pytest.raises(ApdContractError) as exc_info:
        service.materialize(
            ProfileRequest(
                company_id=None,
                batch_id="batch-insuff",
                ir_refs=[ref4],
                rules=synthetic_rule_snapshot,
                as_of_date=date(2026, 12, 12),
            )
        )
    assert exc_info.value.code == ErrorCode.TASK_STATE_CONFLICT


def test_static_dynamic_isolation_and_address_slot_separation(
    synthetic_rule_snapshot: RuleSnapshot,
) -> None:
    store = InMemoryIRStore()
    service = DefaultProfileService(ir_loader=store)

    ref_ein, ir_ein = _make_ir_and_ref(
        doc_id="doc-cp575",
        category=DocumentCategory.IRS_CP575_EIN,
        text=(
            "Legal Name: SYNTHETIC HARBOR FREIGHT LLC\n"
            "EIN: 41-4056098\n"
            "Physical Address: 524 E 11TH ST, LOS ANGELES, CA 90015\n"
            "Service Requested: Continuous\n"
            "Requested Bond Limit (USD): 50000\n"
            "Effective Date Requested: 2026-12-20\n"
            "Reason for replacement: Renewal\n"
            "Credit requested: Y\n"
            "5106 filing: Y\n"
        ),
    )
    ref_usps, ir_usps = _make_ir_and_ref(
        doc_id="doc-usps",
        category=DocumentCategory.ADDRESS_VERIFICATION,
        text="524 E 11TH ST\nLOS ANGELES, CA 90015-2309",
        media_type="image/png",
    )
    ref_articles, ir_articles = _make_ir_and_ref(
        doc_id="doc-articles",
        category=DocumentCategory.ARTICLES_OF_ORG,
        text=(
            "Legal Name: SYNTHETIC HARBOR FREIGHT LLC\n"
            "File No.: 202100001234\n"
            "Formation Date: 2021-01-10\n"
            "State of Formation: CA\n"
            "Registered Agent Address: 300 AGENT WAY, SACRAMENTO, CA 95814\n"
        ),
    )
    ref_pii, ir_pii = _make_ir_and_ref(
        doc_id="doc-pii",
        category=DocumentCategory.CLIENT_TEXT_NOTE_PII,
        text=(
            "Shareholder: Synthetic Holder A\n"
            "DOB: 1985-09-07\n"
            "Residential Address: 6505 S BLUEBIRD AVE, FREMONT, MI 49412-7600\n"
        ),
        media_type="text/plain",
        page_kind=PageKind.LOGICAL,
    )
    ref_dl_back, ir_dl_back = _make_ir_and_ref(
        doc_id="doc-dl-back",
        category=DocumentCategory.PERSONAL_ID_DL_BACK,
        text="Return Address: 999 PENNDOT RETURN BLVD, HARRISBURG, PA 17101\n",
        media_type="image/jpeg",
    )
    ref_contact, ir_contact = _make_ir_and_ref(
        doc_id="doc-contact",
        category=DocumentCategory.CLIENT_TEXT_CONTACT,
        text="Email: contact@example.invalid----synthetic-secret-pw----\nPhone: 5550199\n",
        media_type="text/plain",
        page_kind=PageKind.LOGICAL,
    )
    ref_street, ir_street = _make_ir_and_ref(
        doc_id="doc-street",
        category=DocumentCategory.VISUAL_EVIDENCE_STREETVIEW,
        text="",
        media_type="image/jpeg",
    )
    ref_selfie, ir_selfie = _make_ir_and_ref(
        doc_id="doc-selfie",
        category=DocumentCategory.VISUAL_EVIDENCE_SELFIE,
        text="",
        media_type="image/jpeg",
    )

    for ref, ir in (
        (ref_ein, ir_ein),
        (ref_usps, ir_usps),
        (ref_articles, ir_articles),
        (ref_pii, ir_pii),
        (ref_dl_back, ir_dl_back),
        (ref_contact, ir_contact),
        (ref_street, ir_street),
        (ref_selfie, ir_selfie),
    ):
        store.register(ref, ir)

    profile = service.materialize(
        ProfileRequest(
            batch_id="batch-iso-1",
            ir_refs=[
                ref_ein,
                ref_usps,
                ref_articles,
                ref_pii,
                ref_dl_back,
                ref_contact,
                ref_street,
                ref_selfie,
            ],
            rules=synthetic_rule_snapshot,
            as_of_date=date(2026, 12, 12),
        )
    )

    field_map = {f.field_path: f for f in profile.fields}

    # Static/dynamic isolation: no dynamic paths, no PDF IDs, no TEMPLATE_DEFAULT
    for f in profile.fields:
        assert not f.field_path.startswith(DYNAMIC_FIELD_PREFIXES)
        assert f.value_source_tier != ValueSourceTier.TEMPLATE_DEFAULT
    for c in profile.conflicts:
        assert not c.field_path.startswith(DYNAMIC_FIELD_PREFIXES)

    # Strict slot separation: company physical vs registered vs shareholder residential
    assert field_map["address.physical.street"].normalized_value == "524 E 11TH ST"
    assert field_map["address.physical.city"].normalized_value == "LOS ANGELES"
    assert field_map["address.physical.state"].normalized_value == "CA"
    assert field_map["address.physical.zip"].normalized_value == "90015-2309"

    assert field_map["address.registered.street"].normalized_value == "300 AGENT WAY"
    assert field_map["address.registered.city"].normalized_value == "SACRAMENTO"

    assert field_map["people.person_1.residential.street"].normalized_value == "6505 S BLUEBIRD AVE"
    assert field_map["people.person_1.residential.city"].normalized_value == "FREMONT"
    assert field_map["people.person_1.residential.state"].normalized_value == "MI"
    assert field_map["people.person_1.residential.zip"].normalized_value == "49412-7600"

    # DL Back return address must never leak into any address slot
    for path, fld in field_map.items():
        if "address" in path or "residential" in path:
            assert "HARRISBURG" not in str(fld.normalized_value)
            assert str(fld.normalized_value) != "PA"

    # Contact email stripped of credential tail
    assert field_map["contact.email"].normalized_value == "contact@example.invalid"
    assert "synthetic-secret-pw" not in str(field_map["contact.email"].raw_value)
