"""Wave 1 end-to-end smoke tests: 166-field blank PDF + 10-class real pipeline + gates."""

from __future__ import annotations

import io
import json
import re
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

import pymupdf
import pypdf
import pytest
from PIL import Image
from PIL.PngImagePlugin import PngInfo
from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    IndirectObject,
    NameObject,
    NumberObject,
    TextStringObject,
)

from apd.contracts import (
    AlertLevel,
    ConflictDecision,
    DocumentCategory,
    ErrorCode,
    EvaluationService,
    IRRef,
    MappingStatus,
    ModelRequest,
    ModelResult,
    ModelUsage,
    ParseIR,
    ParserAdapter,
    ParseRequest,
    ParseRoute,
    PdfEngine,
    ProfileRequest,
    ProfileService,
    RenderStatus,
    ResolutionMethod,
    RuleSnapshot,
    SensitivityLevel,
    SourceRef,
    TaskContext,
    TaskContextEntry,
    TaskStatus,
    TemplateFieldMapping,
    TemplateMode,
    TemplateRegistry,
    TemplateSource,
    TemplateStatus,
    ValueSourceTier,
)
from apd.evaluation import (
    LocalEvaluationService,
    compute_mrz_check_digit,
    compute_task_trust_score,
)
from apd.parsing import InMemoryObjectStore, LocalParserAdapter, ParsedOcrPage
from apd.pdf import LocalPdfEngine, derive_fill_task_status
from apd.profiles import DefaultProfileService, InMemoryIRStore
from apd.templates import LocalTemplateRegistry
from tests.conftest import (
    BLANK_TEMPLATE_SHA256,
    compute_sha256_bytes,
    compute_sha256_file,
    resolve_blank_template_path,
)


def _store_bytes(
    store: InMemoryObjectStore,
    data: bytes,
    *,
    object_id: str,
    media_type: str,
    sensitivity_level: SensitivityLevel,
    doc_id: str | None = None,
    batch_id: str | None = None,
) -> SourceRef:
    digest = compute_sha256_bytes(data)
    ref = SourceRef(
        object_id=object_id,
        version_id="v1",
        sha256=digest,
        media_type=media_type,
        sensitivity_level=sensitivity_level,
        doc_id=doc_id,
        batch_id=batch_id,
        size_bytes=len(data),
    )
    return store.put_verified(ref, data)


def _build_text_pdf_bytes(lines: list[str]) -> bytes:
    doc = pymupdf.open()
    try:
        page = doc.new_page(width=612, height=792)
        page.insert_text((54, 72), "\n".join(lines), fontsize=10)
        return doc.tobytes()
    finally:
        doc.close()


def _build_png_with_category(category: DocumentCategory) -> bytes:
    img = Image.new("RGB", (64, 64), color=(120, 140, 160))
    info = PngInfo()
    info.add_text("apd_category", category.value)
    buf = io.BytesIO()
    img.save(buf, format="PNG", pnginfo=info)
    return buf.getvalue()


def _build_jpg_with_exif_category(category: DocumentCategory) -> bytes:
    img = Image.new("RGB", (64, 64), color=(180, 150, 130))
    exif = Image.Exif()
    # 270 = ImageDescription
    exif[270] = category.value
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif.tobytes())
    return buf.getvalue()


def _build_valid_td3_mrz(
    *, surname: str, given: str, dob_yymmdd: str, exp_yymmdd: str
) -> tuple[str, str]:
    line1_body = f"{surname}<<{given}".upper().ljust(39, "<")[:39]
    line1 = f"P<USA{line1_body}"
    doc_num = "502013534"
    c1 = compute_mrz_check_digit(doc_num)
    c2 = compute_mrz_check_digit(dob_yymmdd)
    c3 = compute_mrz_check_digit(exp_yymmdd)
    personal = "<<<<<<<<<<<<<<"
    c4 = compute_mrz_check_digit(personal)
    composite_src = f"{doc_num}{c1}{dob_yymmdd}{c2}{exp_yymmdd}{c3}{personal}{c4}"
    c5 = compute_mrz_check_digit(composite_src)
    line2 = f"{doc_num}{c1}USA{dob_yymmdd}{c2}M{exp_yymmdd}{c3}{personal}{c4}{c5}"
    assert len(line1) == 44
    assert len(line2) == 44
    return line1, line2


class _SpyOcrBackend:
    """Spy OCR backend that must never be called for visual evidence images."""

    def __init__(self) -> None:
        self.calls: list[tuple[int, DocumentCategory | None]] = []

    def extract_page(
        self,
        page_image_bytes: bytes,
        *,
        page: int,
        category_hint: DocumentCategory | None = None,
    ) -> ParsedOcrPage:
        self.calls.append((page, category_hint))
        raise AssertionError("OCR must not run on visual evidence images")


class _FailingModelGateway:
    """Stub ModelGateway simulating upstream timeout to verify deterministic fallback."""

    def __init__(self) -> None:
        self.requests: list[ModelRequest] = []

    def invoke(self, request: ModelRequest) -> ModelResult:
        self.requests.append(request)
        return ModelResult(
            call_id=f"call-{len(self.requests)}",
            purpose=request.purpose,
            model_name=request.model_alias,
            model_revision="test-timeout@1",
            prompt_version=request.prompt_version,
            masking_mode=request.masking_mode,
            usage=ModelUsage(),
            error_code=ErrorCode.UPSTREAM_TIMEOUT,
        )


def _walk_pypdf_fields(
    nodes: list[Any],
    *,
    parent_name: str = "",
    inherited_ft: str | None = None,
    inherited_tu: str | None = None,
    out: list[tuple[str, str | None, str | None, int]] | None = None,
) -> list[tuple[str, str | None, str | None, int]]:
    if out is None:
        out = []
    for node_ref in nodes:
        node = node_ref.get_object() if isinstance(node_ref, IndirectObject) else node_ref
        if not isinstance(node, DictionaryObject):
            continue
        local_t = str(node.get("/T")) if node.get("/T") is not None else ""
        full_name = (
            f"{parent_name}.{local_t}"
            if parent_name and local_t
            else (local_t or parent_name)
        )
        ft = str(node["/FT"]) if "/FT" in node else inherited_ft
        tu = str(node["/TU"]) if "/TU" in node else inherited_tu
        kids = node.get("/Kids")
        if isinstance(kids, IndirectObject):
            kids = kids.get_object()
        if isinstance(kids, list) and kids:
            kid_objs = [
                k.get_object() if isinstance(k, IndirectObject) else k for k in kids
            ]
            has_subfields = any(
                isinstance(ko, DictionaryObject) and ko.get("/T") is not None
                for ko in kid_objs
            )
            if has_subfields:
                _walk_pypdf_fields(
                    kids,
                    parent_name=full_name,
                    inherited_ft=ft,
                    inherited_tu=tu,
                    out=out,
                )
            else:
                out.append((full_name, ft, tu, len(kid_objs)))
        else:
            out.append((full_name, ft, tu, 1))
    return out


def test_blank_template_sha256_and_dual_acroform_widget_inspection(
    blank_template_pdf_path: Path,
    blank_template_bytes: bytes,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Assertions 1 & 2: controlled blank PDF SHA-256, dual tree+widget inspection, 166 fields."""
    assert compute_sha256_file(blank_template_pdf_path) == BLANK_TEMPLATE_SHA256

    # Verify APD_BLANK_PDF override + checksum guard
    copied_ok = tmp_path / "controlled_blank.pdf"
    copied_ok.write_bytes(blank_template_bytes)
    monkeypatch.setenv("APD_BLANK_PDF", str(copied_ok))
    assert resolve_blank_template_path() == copied_ok

    tampered = tmp_path / "tampered_blank.pdf"
    tampered.write_bytes(blank_template_bytes + b"tamper")
    monkeypatch.setenv("APD_BLANK_PDF", str(tampered))
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        resolve_blank_template_path()

    monkeypatch.setenv("APD_BLANK_PDF", str(tmp_path / "nonexistent.pdf"))
    with pytest.raises(FileNotFoundError):
        resolve_blank_template_path()
    monkeypatch.delenv("APD_BLANK_PDF", raising=False)

    # 1. Direct pypdf AcroForm /Fields tree check
    reader = pypdf.PdfReader(io.BytesIO(blank_template_bytes))
    assert len(reader.pages) == 11
    root = reader.trailer["/Root"].get_object()
    assert isinstance(root, DictionaryObject)
    acroform = root["/AcroForm"].get_object()
    assert isinstance(acroform, DictionaryObject)
    top_fields = acroform["/Fields"].get_object()
    assert isinstance(top_fields, list)
    tree_fields = _walk_pypdf_fields(top_fields)
    assert len(tree_fields) == 166
    assert len({name for name, _, _, _ in tree_fields}) == 166
    assert all(ft == "/Tx" for _, ft, _, _ in tree_fields)
    assert all(tu is not None and tu.strip() != "" for _, _, tu, _ in tree_fields)
    assert sum(w_cnt for _, _, _, w_cnt in tree_fields) == 166

    # 2. Direct PyMuPDF page widget check
    fitz_doc = pymupdf.open(stream=blank_template_bytes, filetype="pdf")
    try:
        assert fitz_doc.page_count == 11
        fitz_widgets = [
            (page_idx + 1, w.field_name, w.rect)
            for page_idx in range(fitz_doc.page_count)
            for w in fitz_doc[page_idx].widgets()
        ]
        assert len(fitz_widgets) == 166
        assert all(1 <= p <= 11 for p, _, _ in fitz_widgets)
        assert all(r.width > 0 and r.height > 0 for _, _, r in fitz_widgets)
    finally:
        fitz_doc.close()

    # 3. TemplateRegistry.inspect contract check
    store = InMemoryObjectStore()
    registry = LocalTemplateRegistry(store)
    assert isinstance(registry, TemplateRegistry)

    source_ref = _store_bytes(
        store,
        blank_template_bytes,
        object_id="obj-blank-166",
        media_type="application/pdf",
        sensitivity_level=SensitivityLevel.NON_SENSITIVE,
    )
    schema = registry.inspect(
        TemplateSource(
            template_id="tpl-customs-bond-166",
            template_key="customs-bond-v1",
            version_no=1,
            mode=TemplateMode.ACROFORM,
            source_ref=source_ref,
        )
    )
    assert schema.mode == TemplateMode.ACROFORM
    assert schema.status == TemplateStatus.DRAFT
    assert schema.page_count == 11
    assert schema.source_hash == BLANK_TEMPLATE_SHA256
    assert len(schema.fields) == 166
    assert len({f.field_id for f in schema.fields}) == 166
    assert all(f.ft == "/Tx" for f in schema.fields)
    assert all(f.tu is not None and f.tu.strip() != "" for f in schema.fields)
    assert sum(len(f.widgets) for f in schema.fields) == 166
    assert all(1 <= f.page <= 11 for f in schema.fields)
    assert all(f.rect[2] > f.rect[0] and f.rect[3] > f.rect[1] for f in schema.fields)

    counts = Counter(f.field_id[0] for f in schema.fields)
    assert [counts[ch] for ch in "abcdefghij"] == [12, 25, 20, 29, 14, 14, 11, 18, 9, 14]

    bilingual = sum(
        1
        for f in schema.fields
        if f.tu and re.search(r"[A-Za-z]", f.tu) and re.search(r"[\u4e00-\u9fff]", f.tu)
    )
    no_cjk = sum(1 for f in schema.fields if f.tu and not re.search(r"[\u4e00-\u9fff]", f.tu))
    assert bilingual == 132
    assert no_cjk == 34

    assert compute_sha256_file(blank_template_pdf_path) == BLANK_TEMPLATE_SHA256


def test_end_to_end_10_class_parsing_redaction_profiling_and_166_fill_verify(
    blank_template_pdf_path: Path,
    blank_template_bytes: bytes,
    synthetic_rule_snapshot: RuleSnapshot,
    tmp_path: Path,
) -> None:
    """Assertions 3, 4 & 6: full real pipeline across all ports with zero mocks."""
    store = InMemoryObjectStore()
    audit_events: list[dict[str, Any]] = []
    spy_ocr = _SpyOcrBackend()
    parser = LocalParserAdapter(
        store,
        ocr_backend=spy_ocr,
        audit_hook=audit_events.append,
    )
    assert isinstance(parser, ParserAdapter)

    mrz_l1, mrz_l2 = _build_valid_td3_mrz(
        surname="SYNTHETIC",
        given="JORDAN",
        dob_yymmdd="850907",
        exp_yymmdd="230117",  # Expired relative to 2026-05-15
    )

    secret_pwd = "SyntheticSecret99!"
    secret_key = f"{'sk'}-synthetic1234567890abcd"
    secret_bearer = "synthetic-bearer-token-9999"

    doc_payloads: list[tuple[str, str, bytes, DocumentCategory]] = [
        (
            "doc-irs",
            "application/pdf",
            _build_text_pdf_bytes(
                [
                    "INTERNAL REVENUE SERVICE - NOTICE CP 575 A",
                    "Employer Identification Number: 00-0000001",
                    "Exact Legal Entity: SYNTHETIC HORIZON LOGISTICS LLC",
                    "Formation Date: 2020-05-15",
                    "Address: 100 SYNTHETIC PLAZA, EXAMPLEVILLE, CA 90001",
                    "Requested Bond Limit: 999999",
                ]
            ),
            DocumentCategory.IRS_CP575_EIN,
        ),
        (
            "doc-articles",
            "application/pdf",
            _build_text_pdf_bytes(
                [
                    "ARTICLES OF ORGANIZATION - LLC-1",
                    "Legal Name: SYNTHETIC HORIZON LOGISTICS CO",
                    "Entity Type: Limited Liability Company",
                    "State of Formation: California",
                    "File Number: CA-2020-998877",
                    "Formation Date: 2020-05-15",
                    "Address: 100 SYNTHETIC PLAZA, EXAMPLVILLE, CA 90001",
                    "Registered Agent Address: 500 AGENT BLVD, SACRAMENTO, CA 95814",
                    "Mailing Address: PO BOX 777, EXAMPLEVILLE, CA 90002",
                    "Authorized Signer: JORDAN SYNTHETIC",
                ]
            ),
            DocumentCategory.ARTICLES_OF_ORG,
        ),
        (
            "doc-sos",
            "application/pdf",
            _build_text_pdf_bytes(
                [
                    "SECRETARY OF STATE - CERTIFICATE OF GOOD STANDING",
                    "Notice of Filing Confirmation",
                    "Legal Name: SYNTHETIC HORIZON LOGISTICS LLC",
                    "File Number: CA-2020-998877",
                ]
            ),
            DocumentCategory.SOS_FILING_APPROVAL,
        ),
        (
            "doc-usps",
            "application/pdf",
            _build_text_pdf_bytes(
                [
                    "UNITED STATES POSTAL SERVICE - ADDRESS VERIFICATION",
                    "Standardized Address ZIP+4 Lookup",
                    "100 SYNTHETIC PLAZA",
                    "EXAMPLEVILLE, CA 90001-1234",
                ]
            ),
            DocumentCategory.ADDRESS_VERIFICATION,
        ),
        (
            "doc-passport",
            "application/pdf",
            _build_text_pdf_bytes(
                [
                    "PASSPORT - ICAO 9303",
                    "Nationality: USA",
                    "Date of Expiry: 2023-01-17",
                    mrz_l1,
                    mrz_l2,
                ]
            ),
            DocumentCategory.PERSONAL_ID_PASSPORT,
        ),
        (
            "doc-dl-back",
            "application/pdf",
            _build_text_pdf_bytes(
                [
                    "DRIVER LICENSE BACK - AAMVA PDF417",
                    "Endorsements: NONE",
                    "If found return to: 999 RETURN RD, HARRISBURG, PA 17101",
                ]
            ),
            DocumentCategory.PERSONAL_ID_DL_BACK,
        ),
        (
            "doc-pii-note",
            "text/plain",
            (
                "Shareholder: JORDAN SYNTHETIC\n"
                "DOB: 07/09/1985\n"
                "Residential Address: 200 PLACEHOLDER RD, SAMPLETOWN, MI 49000\n"
                f"password: {secret_pwd}\n"
                f"api_key: {secret_key}\n"
            ).encode(),
            DocumentCategory.CLIENT_TEXT_NOTE_PII,
        ),
        (
            "doc-contact-note",
            "text/plain",
            (
                "Primary Contact Email: contact@example.invalid\n"
                "Phone: +1-555-0100\n"
                f"Authorization: Bearer {secret_bearer}\n"
            ).encode(),
            DocumentCategory.CLIENT_TEXT_CONTACT,
        ),
        (
            "doc-streetview",
            "image/png",
            _build_png_with_category(DocumentCategory.VISUAL_EVIDENCE_STREETVIEW),
            DocumentCategory.VISUAL_EVIDENCE_STREETVIEW,
        ),
        (
            "doc-selfie",
            "image/jpeg",
            _build_jpg_with_exif_category(DocumentCategory.VISUAL_EVIDENCE_SELFIE),
            DocumentCategory.VISUAL_EVIDENCE_SELFIE,
        ),
    ]

    ir_store = InMemoryIRStore()
    ir_refs: list[IRRef] = []
    ir_by_doc_id: dict[str, ParseIR] = {}
    observed_categories: set[DocumentCategory] = set()

    for idx, (doc_id, media_type, raw_bytes, expected_cat) in enumerate(doc_payloads, start=1):
        source_ref = _store_bytes(
            store,
            raw_bytes,
            object_id=f"obj-{doc_id}",
            media_type=media_type,
            sensitivity_level=SensitivityLevel.SENSITIVE,
            doc_id=doc_id,
            batch_id="batch-smoke-1",
        )
        ir = parser.parse(
            ParseRequest(
                doc_id=doc_id,
                task_id=f"parse-{idx}",
                source_ref=source_ref,
                route=ParseRoute.LOCAL,
                parser_version="local-cpu@1",
            )
        )
        assert ir.schema_version == "ir.v1"
        assert ir.failed_pages == []
        doc_cats = {c.category for c in ir.classifications if c.category is not None}
        assert expected_cat in doc_cats, f"{doc_id} expected {expected_cat}, got {doc_cats}"
        observed_categories.update(doc_cats)

        # Cleaned IR and redaction events must contain zero raw secret strings
        ir_json = ir.model_dump_json()
        for raw_secret in (secret_pwd, secret_key, secret_bearer):
            assert raw_secret not in ir_json
        if doc_id == "doc-pii-note":
            assert "[REDACTED]" in ir_json
        if doc_id in {"doc-pii-note", "doc-contact-note"}:
            assert len(ir.redaction_events) >= 1

        if expected_cat in {
            DocumentCategory.VISUAL_EVIDENCE_STREETVIEW,
            DocumentCategory.VISUAL_EVIDENCE_SELFIE,
        }:
            assert len(ir.pages) == 1
            assert ir.pages[0].markdown == ""
            assert ir.pages[0].elements == []
            assert ir.pages[0].tables == []
            assert "VISUAL_EVIDENCE_ARCHIVED_NO_OCR" in ir.pages[0].warnings

        if expected_cat == DocumentCategory.PERSONAL_ID_DL_BACK:
            assert expected_cat in doc_cats

        ir_ref = IRRef(
            doc_id=doc_id,
            parse_task_id=f"parse-{idx}",
            artifact_id=f"art-{doc_id}",
            ir_object_id=f"ir-obj-{doc_id}",
            ir_hash=compute_sha256_bytes(ir_json.encode("utf-8")),
            parser_version=ir.parser_version,
            route=ir.route,
            sensitivity_level=SensitivityLevel.SENSITIVE,
        )
        ir_store.register(ir_ref, ir)
        ir_refs.append(ir_ref)
        ir_by_doc_id[doc_id] = ir

    assert observed_categories == set(DocumentCategory)
    assert spy_ocr.calls == []
    audit_json = json.dumps(audit_events, ensure_ascii=False)
    for raw_secret in (secret_pwd, secret_key, secret_bearer):
        assert raw_secret not in audit_json

    # Materialize BaseProfile via DefaultProfileService (also test conflict arbitration fallback)
    failing_gateway = _FailingModelGateway()
    profile_svc: ProfileService = DefaultProfileService(
        ir_loader=ir_store,
        model_gateway=failing_gateway,
    )
    assert isinstance(profile_svc, ProfileService)

    before_anniv = date(2026, 5, 14)
    on_anniv = date(2026, 5, 15)

    base_before = profile_svc.materialize(
        ProfileRequest(
            batch_id="batch-smoke-before",
            ir_refs=ir_refs,
            rules=synthetic_rule_snapshot,
            as_of_date=before_anniv,
        )
    )
    assert base_before.schema_version == "profile.v1"
    assert base_before.resolution.method == ResolutionMethod.CREATED
    # Subsequent materialize with same EIN resolves deterministically via EIN
    base_on = profile_svc.materialize(
        ProfileRequest(
            batch_id="batch-smoke-on",
            ir_refs=ir_refs,
            rules=synthetic_rule_snapshot,
            as_of_date=on_anniv,
        )
    )
    assert base_on.resolution.method == ResolutionMethod.EIN
    assert base_on.company_id == base_before.company_id

    # BaseProfile must contain zero dynamic application.* or TEMPLATE_DEFAULT fields
    assert not any(f.field_path.startswith("application.") for f in base_on.fields)
    assert not any(f.value_source_tier == ValueSourceTier.TEMPLATE_DEFAULT for f in base_on.fields)

    fields_before = {f.field_path: f for f in base_before.fields}
    fields_on = {f.field_path: f for f in base_on.fields}

    # Frozen business date anniversary boundary in BaseProfile
    assert fields_before["company.years_in_business"].normalized_value == 5
    assert fields_on["company.years_in_business"].normalized_value == 6

    # Address slot isolation & DL back suppression
    assert fields_on["address.physical.street"].normalized_value == "100 SYNTHETIC PLAZA"
    assert fields_on["address.physical.city"].normalized_value == "EXAMPLEVILLE"
    assert fields_on["address.physical.zip"].normalized_value == "90001-1234"
    assert fields_on["address.registered.street"].normalized_value == "500 AGENT BLVD"
    assert fields_on["address.mailing.street"].normalized_value == "PO BOX 777"
    assert fields_on["people.person_1.residential.street"].normalized_value == "200 PLACEHOLDER RD"
    assert not any("HARRISBURG" in str(f.normalized_value or "").upper() for f in base_on.fields)

    # City typo normalization corroborated by IRS + USPS
    assert any(
        "city_typo_normalized:EXAMPLVILLE->EXAMPLEVILLE" in t
        for t in fields_on["address.physical.city"].provenance.normalization_trace
    )

    # Ambiguous date arbitrated by verified passport MRZ (1985-09-07)
    assert fields_on["people.person_1.birth_date"].normalized_value == "1985-09-07"
    birth_conflict = next(
        c for c in base_on.conflicts if c.field_path == "people.person_1.birth_date"
    )
    assert birth_conflict.reason == "MRZ_ARBITRATED_SAME_DOC_DATE_AMBIGUITY"
    assert len(birth_conflict.candidates) >= 2

    # Conflict fallback on company.legal_name (ModelGateway timed out -> Level 1 IRS wins)
    legal_field = fields_on["company.legal_name"]
    assert legal_field.normalized_value == "SYNTHETIC HORIZON LOGISTICS LLC"
    assert legal_field.alert_level == AlertLevel.YELLOW
    assert len(legal_field.conflicts) == 1
    assert legal_field.conflicts[0].decision == ConflictDecision.FALLBACK
    assert "UPSTREAM_TIMEOUT" in legal_field.conflicts[0].reason
    assert len(legal_field.conflicts[0].candidates) == 3
    assert len(failing_gateway.requests) >= 1

    # Expired passport date flagged RED in BaseProfile
    expiry_field = fields_on["people.person_1.id_expiry_date"]
    assert expiry_field.normalized_value == "2023-01-17"
    assert expiry_field.alert_level == AlertLevel.RED
    assert expiry_field.reason == "ID_EXPIRED"

    # Template inspection + semantic resolution on 166-field blank PDF
    tpl_ref = _store_bytes(
        store,
        blank_template_bytes,
        object_id="obj-tpl-bond",
        media_type="application/pdf",
        sensitivity_level=SensitivityLevel.NON_SENSITIVE,
    )
    tpl_source = TemplateSource(
        template_id="tpl-bond-166",
        template_key="customs-bond",
        version_no=1,
        mode=TemplateMode.ACROFORM,
        source_ref=tpl_ref,
    )
    registry = LocalTemplateRegistry(store)
    schema = registry.inspect(tpl_source)
    by_tu_lookup = {
        f.field_id: f for f in schema.fields
    }

    def _find_id_by_tu_substr(substr: str) -> str:
        matches = [
            f.field_id
            for f in schema.fields
            if f.tu and substr.lower() in f.tu.lower()
        ]
        assert len(matches) == 1, f"Expected 1 match for {substr!r}, got {matches}"
        return matches[0]

    fid_legal_name = _find_id_by_tu_substr("exact legal entity")
    fid_formation_date = _find_id_by_tu_substr("formation date")
    fid_years = _find_id_by_tu_substr("years in business")
    fid_ein = _find_id_by_tu_substr("ein / fein")
    fid_cbp = _find_id_by_tu_substr("cbp importer number")
    fid_nonres = _find_id_by_tu_substr("nonresident importer")
    fid_city_state_zip = _find_id_by_tu_substr("city, state, zip, country")
    fid_req_limit = _find_id_by_tu_substr("requested bond limit")
    fid_service_req = _find_id_by_tu_substr("service requested")
    fid_bankruptcy = _find_id_by_tu_substr("business/owner bankruptcy")
    fid_sanction = _find_id_by_tu_substr("cbp immediate delivery suspended")
    fid_signer = _find_id_by_tu_substr("authorized signer name")
    assert len(by_tu_lookup) == 166

    task_ctx = TaskContext(
        resolution=base_on.resolution,
        application={
            "application.service_requested": TaskContextEntry(
                field_path="application.service_requested",
                value="New",
                confidence_score=0.96,
                alert_level=AlertLevel.GREEN,
            ),
            # Omit application.requested_bond_limit -> missing required -> PARTIAL_SUCCESS
        },
        checklist_doc_categories=[
            DocumentCategory.IRS_CP575_EIN,
            DocumentCategory.ARTICLES_OF_ORG,
            DocumentCategory.ADDRESS_VERIFICATION,
        ],
    )

    # First fill before anniversary: defaults_applied=False -> default field stays ABSTAIN_NULL
    plan_before = registry.resolve(
        schema, base_before, task_ctx, synthetic_rule_snapshot, before_anniv, defaults_applied=False
    )
    p_before = {fp.field_id: fp for fp in plan_before.fields}
    assert p_before[fid_years].output_value == "5"
    assert p_before[fid_years].value_source_tier == ValueSourceTier.RULE_DERIVED
    assert p_before[fid_bankruptcy].value_source_tier == ValueSourceTier.ABSTAIN_NULL
    assert p_before[fid_bankruptcy].reason == "DEFAULTS_NOT_APPLIED"
    assert p_before[fid_req_limit].value_source_tier == ValueSourceTier.ABSTAIN_NULL
    assert p_before[fid_req_limit].output_value is None
    assert p_before[fid_req_limit].reason == "NO_CURRENT_EVIDENCE:application.requested_bond_limit"

    # Explicit confirmation redraw on anniversary enabling ONE applicable default rule
    one_default_rules = synthetic_rule_snapshot.model_copy(
        update={
            "definitions": {
                **synthetic_rule_snapshot.definitions,
                "enabled_default_rules": ["default.no_bankruptcy"],
            }
        }
    )
    plan_on = registry.resolve(
        schema, base_on, task_ctx, one_default_rules, on_anniv, defaults_applied=True
    )
    assert len(plan_on.fields) == 166
    p_on = {fp.field_id: fp for fp in plan_on.fields}

    # Verify all 4 ValueSourceTier values appear
    tiers_present = {fp.value_source_tier for fp in plan_on.fields}
    assert tiers_present == {
        ValueSourceTier.DOCUMENT_EXTRACTED,
        ValueSourceTier.RULE_DERIVED,
        ValueSourceTier.TEMPLATE_DEFAULT,
        ValueSourceTier.ABSTAIN_NULL,
    }

    assert p_on[fid_legal_name].output_value == "SYNTHETIC HORIZON LOGISTICS LLC"
    assert p_on[fid_legal_name].value_source_tier == ValueSourceTier.DOCUMENT_EXTRACTED
    assert p_on[fid_legal_name].alert_level == AlertLevel.YELLOW
    assert len(p_on[fid_legal_name].conflicts) == 1
    assert len(p_on[fid_legal_name].evidence) >= 1
    assert p_on[fid_legal_name].inputs[0].field_path == "company.legal_name"

    assert p_on[fid_formation_date].output_value == "2020-05-15"
    assert p_on[fid_years].output_value == "6"
    assert p_on[fid_ein].output_value == "00-0000001"
    assert p_on[fid_cbp].output_value == "00-000000100"
    assert p_on[fid_cbp].value_source_tier == ValueSourceTier.RULE_DERIVED
    assert p_on[fid_nonres].output_value == "N"
    assert p_on[fid_city_state_zip].output_value == "EXAMPLEVILLE, CA 90001-1234, US"
    assert p_on[fid_signer].output_value == "JORDAN SYNTHETIC"
    assert p_on[fid_service_req].output_value == "New"
    assert p_on[fid_bankruptcy].value_source_tier == ValueSourceTier.TEMPLATE_DEFAULT
    assert p_on[fid_bankruptcy].output_value == "N"
    assert p_on[fid_sanction].value_source_tier == ValueSourceTier.ABSTAIN_NULL
    # BaseProfile remains unpolluted after explicit defaults redraw
    assert not any(f.value_source_tier == ValueSourceTier.TEMPLATE_DEFAULT for f in base_on.fields)

    # Render PDF via LocalPdfEngine and write to tmp_path
    engine = LocalPdfEngine(store)
    assert isinstance(engine, PdfEngine)
    render_result = engine.render(tpl_source, plan_on)

    assert render_result.render_check.page_count == 11
    assert render_result.render_check.failed_count == 0
    assert len(render_result.field_results) == 166
    assert render_result.pdf_bytes is not None
    assert derive_fill_task_status(plan_on, render_result) == TaskStatus.PARTIAL_SUCCESS
    assert any(err.code == ErrorCode.FIELD_REQUIRED_MISSING for err in render_result.errors)

    out_pdf_path = tmp_path / "filled_166_output.pdf"
    out_pdf_path.write_bytes(render_result.pdf_bytes)

    # Independent reopen from disk & pixel render diff against blank template
    blank_doc = pymupdf.open(stream=blank_template_bytes, filetype="pdf")
    reopened_doc = pymupdf.open(out_pdf_path)
    try:
        assert reopened_doc.page_count == 11
        reopened_values: dict[str, str] = {}
        reopened_widgets: dict[str, tuple[int, Any]] = {}
        for p_idx in range(reopened_doc.page_count):
            for w in reopened_doc[p_idx].widgets():
                reopened_values[w.field_name] = str(w.field_value or "")
                reopened_widgets[w.field_name] = (p_idx, w)

        expected_filled = {
            fp.field_id: fp.output_value
            for fp in plan_on.fields
            if fp.output_value is not None
        }
        assert expected_filled[fid_legal_name] == "SYNTHETIC HORIZON LOGISTICS LLC"
        assert expected_filled[fid_years] == "6"
        assert expected_filled[fid_bankruptcy] == "N"

        for fid, expected_val in expected_filled.items():
            assert reopened_values[fid] == expected_val
            p_idx, widget = reopened_widgets[fid]
            ap_type, _ = reopened_doc.xref_get_key(widget.xref, "AP/N")
            assert ap_type != "null"
            b_pix = blank_doc[p_idx].get_pixmap(clip=widget.rect, dpi=120, alpha=False)
            r_pix = reopened_doc[p_idx].get_pixmap(clip=widget.rect, dpi=120, alpha=False)
            assert b_pix.samples != r_pix.samples, f"Expected visible pixel diff for {fid}"
    finally:
        blank_doc.close()
        reopened_doc.close()

    for rf in render_result.field_results:
        assert rf.glyph_coverage_ok is True
        assert rf.clipped is False
        if rf.output_value is not None:
            assert rf.render_status == RenderStatus.VERIFIED
            assert rf.ap_present is True
            assert rf.pixel_diff_detected is True

    # Deterministic zero-model EvaluationService.verify
    eval_svc = LocalEvaluationService(ir_by_doc_id=ir_by_doc_id)
    assert isinstance(eval_svc, EvaluationService)
    quality = eval_svc.verify(plan_on, render_result, task_ctx, ir_refs)

    assert len(quality.field_qualities) == 166
    assert fid_req_limit in quality.missing_required
    scored_ids = {
        fp.field_id for fp in plan_on.fields if fp.required or fp.output_value is not None
    }
    assert quality.task_trust_score == compute_task_trust_score(quality.field_qualities, scored_ids)
    assert not any(
        chk.check_name == "ir_credential_clean" and not chk.passed for chk in quality.checks
    )

    qual_by_id = {fq.field_id: fq for fq in quality.field_qualities}
    assert qual_by_id[fid_legal_name].alert_level == AlertLevel.YELLOW
    assert qual_by_id[fid_legal_name].confidence_score == p_on[fid_legal_name].confidence_score
    assert qual_by_id[fid_bankruptcy].alert_level == AlertLevel.YELLOW
    assert qual_by_id[fid_bankruptcy].confidence_score == 0.0

    quality_json = quality.model_dump_json()
    for raw_secret in (secret_pwd, secret_key, secret_bearer):
        assert raw_secret not in quality_json
    report_path = tmp_path / "task_quality_report.json"
    report_path.write_text(quality_json, encoding="utf-8")
    loaded_report = json.loads(report_path.read_text(encoding="utf-8"))
    assert loaded_report["task_trust_score"] == quality.task_trust_score
    assert loaded_report["has_red_alerts"] == quality.has_red_alerts

    assert compute_sha256_file(blank_template_pdf_path) == BLANK_TEMPLATE_SHA256


def test_renamed_field_ids_expired_cert_red_and_render_failure_gate(
    blank_template_pdf_path: Path,
    synthetic_rule_snapshot: RuleSnapshot,
    tmp_path: Path,
) -> None:
    """Assertions 3, 4 & 6: renamed IDs via /TU, expired cert RED, fail blocks PDF."""
    store = InMemoryObjectStore()
    parser = LocalParserAdapter(store)
    mrz_l1, mrz_l2 = _build_valid_td3_mrz(
        surname="SIGNER",
        given="ALEX",
        dob_yymmdd="880102",
        exp_yymmdd="230117",
    )
    passport_pdf = _build_text_pdf_bytes(
        [
            "PASSPORT - ICAO 9303",
            "Legal Name: SYNTHETIC RENAMED CORP",
            "Date of Expiry: 2023-01-17",
            mrz_l1,
            mrz_l2,
        ]
    )
    irs_pdf = _build_text_pdf_bytes(
        [
            "INTERNAL REVENUE SERVICE - NOTICE CP 575 A",
            "Employer Identification Number: 00-0000002",
            "Exact Legal Entity: SYNTHETIC RENAMED CORP",
            "Formation Date: 2020-05-15",
            "Address: 100 SYNTHETIC WAY, TESTVILLE, CA 90001",
        ]
    )

    ir_store = InMemoryIRStore()
    ir_refs: list[IRRef] = []
    ir_by_doc: dict[str, ParseIR] = {}
    for doc_id, raw in (("doc-irs-r", irs_pdf), ("doc-pass-r", passport_pdf)):
        sref = _store_bytes(
            store,
            raw,
            object_id=f"obj-{doc_id}",
            media_type="application/pdf",
            sensitivity_level=SensitivityLevel.SENSITIVE,
            doc_id=doc_id,
        )
        ir = parser.parse(
            ParseRequest(
                doc_id=doc_id,
                task_id=f"parse-{doc_id}",
                source_ref=sref,
                route=ParseRoute.LOCAL,
                parser_version="local-cpu@1",
            )
        )
        ir_ref = IRRef(
            doc_id=doc_id,
            parse_task_id=f"parse-{doc_id}",
            artifact_id=f"art-{doc_id}",
            ir_object_id=f"ir-obj-{doc_id}",
            ir_hash=compute_sha256_bytes(ir.model_dump_json().encode("utf-8")),
            parser_version="local-cpu@1",
            route=ParseRoute.LOCAL,
            sensitivity_level=SensitivityLevel.SENSITIVE,
        )
        ir_store.register(ir_ref, ir)
        ir_refs.append(ir_ref)
        ir_by_doc[doc_id] = ir

    base_profile = DefaultProfileService(ir_loader=ir_store).materialize(
        ProfileRequest(
            batch_id="batch-renamed",
            ir_refs=ir_refs,
            rules=synthetic_rule_snapshot,
            as_of_date=date(2026, 5, 15),
        )
    )

    # Build a synthetic template with completely obfuscated /T field names keeping /TU labels
    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=612, height=792)
    page_ref = writer.pages[0].indirect_reference
    widget_specs = [
        ("obf_alpha", "Exact legal entity / 完整法律公司名称（与州注册一致）", 700),
        ("obf_beta", "Years in business / 已经营年数", 670),
        ("obf_gamma", "Authorized signer ID expiry date", 640),
    ]
    widget_refs: list[IndirectObject] = []
    for name, tu, y in widget_specs:
        d = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Annot"),
                NameObject("/Subtype"): NameObject("/Widget"),
                NameObject("/FT"): NameObject("/Tx"),
                NameObject("/Rect"): ArrayObject(
                    [NumberObject(50), NumberObject(y), NumberObject(350), NumberObject(y + 18)]
                ),
                NameObject("/T"): TextStringObject(name),
                NameObject("/TU"): TextStringObject(tu),
                NameObject("/P"): page_ref,
                NameObject("/DA"): TextStringObject("/Helv 9 Tf 0 g"),
            }
        )
        widget_refs.append(writer._add_object(d))
    writer.pages[0][NameObject("/Annots")] = ArrayObject(widget_refs)
    writer._root_object[NameObject("/AcroForm")] = writer._add_object(
        DictionaryObject({NameObject("/Fields"): ArrayObject(widget_refs)})
    )
    buf = io.BytesIO()
    writer.write(buf)
    renamed_tpl_bytes = buf.getvalue()

    tpl_ref = _store_bytes(
        store,
        renamed_tpl_bytes,
        object_id="obj-tpl-renamed",
        media_type="application/pdf",
        sensitivity_level=SensitivityLevel.NON_SENSITIVE,
    )
    tpl_source = TemplateSource(
        template_id="tpl-renamed-e2e",
        template_key="renamed-e2e",
        version_no=1,
        mode=TemplateMode.ACROFORM,
        source_ref=tpl_ref,
    )

    registry = LocalTemplateRegistry(store)
    schema = registry.inspect(tpl_source)
    # Attach explicit mapping for the expired ID field (simulating published schema mapping)
    for f in schema.fields:
        if f.field_id == "obf_gamma":
            f.mapping_status = MappingStatus.APPROVED
            f.mappings = [
                TemplateFieldMapping(
                    position=1,
                    field_path="people.person_1.id_expiry_date",
                    mapping_source="PUBLISHED_MAP",
                    confidence=0.95,
                )
            ]

    ctx = TaskContext(resolution=base_profile.resolution)
    plan = registry.resolve(
        schema, base_profile, ctx, synthetic_rule_snapshot, date(2026, 5, 15)
    )
    by_id = {fp.field_id: fp for fp in plan.fields}
    assert by_id["obf_alpha"].output_value == "SYNTHETIC RENAMED CORP"
    assert by_id["obf_beta"].output_value == "6"
    assert by_id["obf_gamma"].output_value == "2023-01-17"

    engine = LocalPdfEngine(store)
    render_res = engine.render(tpl_source, plan)
    assert render_res.render_check.failed_count == 0
    assert render_res.pdf_bytes is not None

    eval_svc = LocalEvaluationService(ir_by_doc_id=ir_by_doc)
    quality = eval_svc.verify(plan, render_res, ctx, ir_refs)
    assert quality.has_red_alerts is True
    q_by_id = {fq.field_id: fq for fq in quality.field_qualities}
    assert q_by_id["obf_gamma"].alert_level == AlertLevel.RED
    assert "DOCUMENT_EXPIRED" in q_by_id["obf_gamma"].reasons
    scored_ids = {fp.field_id for fp in plan.fields if fp.required or fp.output_value is not None}
    assert quality.task_trust_score == compute_task_trust_score(quality.field_qualities, scored_ids)
    # Expired RED field contributes 0.0 -> (0.9 + 0.9 + 0.0) / 3
    assert q_by_id["obf_gamma"].confidence_score == 0.0

    # Fault case: verification failure (clipped overflow) blocks PDF publication
    overflow_plan = plan.model_copy(
        update={
            "fields": [
                fp.model_copy(update={"output_value": "X" * 300})
                if fp.field_id == "obf_alpha"
                else fp
                for fp in plan.fields
            ]
        }
    )
    failed_render = engine.render(tpl_source, overflow_plan)
    assert failed_render.render_check.failed_count == 1
    assert failed_render.pdf_bytes is None
    assert failed_render.pdf_sha256 is None
    assert derive_fill_task_status(overflow_plan, failed_render) == TaskStatus.FAILED
    assert any(err.code == ErrorCode.PDF_VERIFY_FAILED for err in failed_render.errors)

    assert compute_sha256_file(blank_template_pdf_path) == BLANK_TEMPLATE_SHA256
