"""Comprehensive Wave 1 tests for apd.parsing."""

from __future__ import annotations

import hashlib
import io
from collections.abc import Callable, Sequence
from typing import Any

import pymupdf
import pytest
from PIL import Image, PngImagePlugin

from apd.contracts import (
    ApdContractError,
    AuditAction,
    DocumentCategory,
    ElementKind,
    ErrorCode,
    ExpandLimits,
    PageKind,
    ParseIR,
    ParserAdapter,
    ParseRequest,
    ParseRoute,
    SensitivityLevel,
    SourceRef,
)
from apd.parsing import (
    ISOLATED_TOKEN,
    REDACTED_TOKEN,
    CredentialCleaner,
    InMemoryObjectStore,
    LocalParserAdapter,
    PageClassificationResult,
    ParsedOcrElement,
    ParsedOcrPage,
    UnsupportedPackageExpander,
    compute_mrz_check_digit,
    parse_and_verify_td3_mrz,
)
from tests.conftest import SyntheticArtifact


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_source_ref(
    data: bytes,
    *,
    media_type: str,
    sensitivity: SensitivityLevel = SensitivityLevel.SENSITIVE,
    doc_id: str = "doc-parse-1",
    object_id: str = "obj-parse-1",
) -> SourceRef:
    return SourceRef(
        object_id=object_id,
        version_id="v1",
        sha256=_sha256(data),
        media_type=media_type,
        sensitivity_level=sensitivity,
        doc_id=doc_id,
        batch_id="batch-parse-1",
        size_bytes=len(data),
    )


def _make_png_bytes(
    *,
    width: int = 120,
    height: int = 80,
    metadata: dict[str, str] | None = None,
    exif_description: str | None = None,
    as_jpeg: bool = False,
) -> bytes:
    img = Image.new("RGB", (width, height), color=(210, 220, 230))
    buf = io.BytesIO()
    if as_jpeg:
        exif = img.getexif()
        if exif_description is not None:
            exif[270] = exif_description  # ImageDescription
        exif[274] = 6  # Orientation: 90 deg CW correction needed
        img.save(buf, format="JPEG", exif=exif)
    else:
        pnginfo = PngImagePlugin.PngInfo()
        if metadata:
            for k, v in metadata.items():
                pnginfo.add_text(k, v)
        img.save(buf, format="PNG", pnginfo=pnginfo)
    return buf.getvalue()


class _SpyOcrBackend:
    def __init__(self, pages: dict[int, ParsedOcrPage] | None = None) -> None:
        self.calls: list[tuple[int, DocumentCategory | None]] = []
        self._pages = pages or {}

    def extract_page(
        self,
        image_bytes: bytes,
        *,
        page: int,
        category_hint: DocumentCategory | None = None,
    ) -> ParsedOcrPage:
        self.calls.append((page, category_hint))
        return self._pages.get(
            page,
            ParsedOcrPage(
                elements=(
                    ParsedOcrElement(
                        text="SYNTHETIC OCR TEXT",
                        bbox=(0.1, 0.1, 0.8, 0.2),
                        confidence=0.92,
                    ),
                )
            ),
        )


class _SpyDecoder:
    def __init__(self, result: ParsedOcrPage | None = None) -> None:
        self.call_count = 0
        self._result = result

    def decode(self, image_bytes: bytes, *, category: DocumentCategory) -> ParsedOcrPage | None:
        self.call_count += 1
        return self._result


class _SpyExternalAdapter:
    def __init__(self, response_ir: ParseIR | None = None) -> None:
        self.call_count = 0
        self._response_ir = response_ir

    def parse(self, request: ParseRequest) -> ParseIR:
        self.call_count += 1
        assert self._response_ir is not None
        return self._response_ir


def test_parse_real_txt_and_text_pdf_to_valid_ir_v1(
    synthetic_txt_factory: Callable[[str, str | None], SyntheticArtifact],
    synthetic_text_pdf_factory: Callable[[str, Sequence[str] | None], SyntheticArtifact],
) -> None:
    store = InMemoryObjectStore()
    adapter = LocalParserAdapter(store)
    assert isinstance(adapter, ParserAdapter)

    # 1. Multi-page synthetic TXT with UTF-8 BOM and form-feed page break.
    txt_content = (
        "\ufeffPrimary Contact Email: contact@example.invalid\n"
        "Phone: +1-555-0100\n"
        "\f"
        "Shareholder: Synthetic Holder A\n"
        "SSN: 000-00-0001\n"
        "Residential Address: 200 PLACEHOLDER RD, SAMPLETOWN, MI 49000\n"
    )
    txt_art = synthetic_txt_factory("multi_page.txt", txt_content)
    txt_ref = _make_source_ref(
        txt_art.raw_bytes,
        media_type="text/plain",
        doc_id="doc-txt-1",
        object_id="obj-txt-1",
    )
    store.put_verified(txt_ref, txt_art.raw_bytes)

    txt_ir = adapter.parse(
        ParseRequest(
            doc_id="doc-txt-1",
            source_ref=txt_ref,
            route=ParseRoute.LOCAL,
            parser_version="local-native@1",
        )
    )
    assert txt_ir.schema_version == "ir.v1"
    assert txt_ir.page_count == 2
    assert len(txt_ir.pages) == 2
    assert txt_ir.failed_pages == []
    assert txt_ir.pages[0].page_kind == PageKind.LOGICAL
    assert "contact@example.invalid" in txt_ir.pages[0].markdown
    assert "200 PLACEHOLDER RD" in txt_ir.pages[1].markdown
    assert txt_ir.classifications[0].category == DocumentCategory.CLIENT_TEXT_CONTACT
    assert txt_ir.classifications[1].category == DocumentCategory.CLIENT_TEXT_NOTE_PII

    # 2. Text-layer synthetic PDF (with IRS CP575 content) -> bbox & snippet verification.
    pdf_art = synthetic_text_pdf_factory("cp575.pdf", None)
    pdf_ref = _make_source_ref(
        pdf_art.raw_bytes,
        media_type="application/pdf",
        doc_id="doc-pdf-1",
        object_id="obj-pdf-1",
    )
    store.put_verified(pdf_ref, pdf_art.raw_bytes)

    pdf_ir = adapter.parse(
        ParseRequest(
            doc_id="doc-pdf-1",
            source_ref=pdf_ref,
            route=ParseRoute.LOCAL,
            parser_version="local-native@1",
        )
    )
    assert pdf_ir.schema_version == "ir.v1"
    assert pdf_ir.page_count == 1
    assert len(pdf_ir.pages) == 1
    page1 = pdf_ir.pages[0]
    assert page1.page == 1
    assert page1.page_kind == PageKind.PHYSICAL
    assert page1.width == 612.0
    assert page1.height == 792.0
    assert "SYNTHETIC EXAMPLE LOGISTICS LLC" in page1.markdown
    assert "00-0000001" in page1.markdown
    assert len(page1.elements) >= 1
    for elem in page1.elements:
        assert elem.bbox is not None
        x0, y0, x1, y1 = elem.bbox
        assert 0.0 <= x0 < x1 <= 1.0
        assert 0.0 <= y0 < y1 <= 1.0
    assert pdf_ir.classifications[0].category == DocumentCategory.IRS_CP575_EIN


def test_pdf_rotation_and_table_extraction_with_escaped_html() -> None:
    open_pdf: Any = pymupdf.open
    doc: Any = open_pdf()
    try:
        for page_idx in range(2):
            page: Any = doc.new_page(width=612, height=792)
            if page_idx == 0:
                page.insert_text((72, 60), "ARTICLES OF ORGANIZATION", fontsize=14)
                page.set_rotation(90)
            else:
                # Draw a real 2x2 table grid with text + malicious HTML payload test
                y_top, y_mid, y_bot = 100, 130, 160
                x0, x1, x2 = 72, 260, 480
                for y in (y_top, y_mid, y_bot):
                    page.draw_line((x0, y), (x2, y))
                for x in (x0, x1, x2):
                    page.draw_line((x, y_top), (x, y_bot))
                page.insert_text((80, 120), "Field", fontsize=10)
                page.insert_text((270, 120), "Value", fontsize=10)
                page.insert_text((80, 150), "State", fontsize=10)
                page.insert_text((270, 150), "<CA>", fontsize=10)
        pdf_bytes = doc.tobytes()
    finally:
        doc.close()

    store = InMemoryObjectStore()
    ref = _make_source_ref(
        pdf_bytes,
        media_type="application/pdf",
        doc_id="doc-rot-tbl",
        object_id="obj-rot-tbl",
    )
    store.put_verified(ref, pdf_bytes)
    adapter = LocalParserAdapter(store)
    ir = adapter.parse(
        ParseRequest(
            doc_id="doc-rot-tbl",
            source_ref=ref,
            route=ParseRoute.LOCAL,
            parser_version="local-native@1",
        )
    )
    assert ir.page_count == 2
    assert ir.pages[0].rotation == 90
    assert ir.pages[0].width == 792.0
    assert ir.pages[0].height == 612.0
    elem0 = ir.pages[0].elements[0]
    assert elem0.bbox is not None
    assert 0.0 <= elem0.bbox[0] < elem0.bbox[2] <= 1.0
    assert 0.0 <= elem0.bbox[1] < elem0.bbox[3] <= 1.0

    assert len(ir.pages[1].tables) == 1
    tbl = ir.pages[1].tables[0]
    assert tbl.element_id in {
        e.element_id for e in ir.pages[1].elements if e.kind == ElementKind.TABLE
    }
    assert "&lt;CA&gt;" in tbl.html
    assert "<CA>" not in tbl.html


def test_ten_category_routing_and_contiguous_merging(
    synthetic_text_pdf_factory: Callable[[str, Sequence[str] | None], SyntheticArtifact],
    synthetic_txt_factory: Callable[[str, str | None], SyntheticArtifact],
) -> None:
    store = InMemoryObjectStore()
    adapter = LocalParserAdapter(store)

    # Multi-page PDF spanning 3 text categories + contiguous pages 1 & 2 merged
    multi_pdf = synthetic_text_pdf_factory(
        "multi_cat.pdf",
        [
            "INTERNAL REVENUE SERVICE\nNotice CP 575\nEIN: 00-0000001",
            "Department of the Treasury\nInternal Revenue Service\nSole Mbr: Example LLC",
            "ARTICLES OF ORGANIZATION\nLimited Liability Company\nFile No: 2020001",
            "SECRETARY OF STATE\nFiling Approval Notice\nCertificate of Good Standing",
            "USPS Address Verification\nStandardized Address\nLOS ANGELES CA 90001-0001",
            "Completely unrelated generic memorandum with no anchor keywords.",
        ],
    )
    pdf_ref = _make_source_ref(
        multi_pdf.raw_bytes,
        media_type="application/pdf",
        doc_id="doc-cat-pdf",
        object_id="obj-cat-pdf",
    )
    store.put_verified(pdf_ref, multi_pdf.raw_bytes)
    ir = adapter.parse(
        ParseRequest(
            doc_id="doc-cat-pdf",
            source_ref=pdf_ref,
            route=ParseRoute.LOCAL,
            parser_version="local-native@1",
        )
    )
    assert [(c.pages, c.category) for c in ir.classifications] == [
        ([1, 2], DocumentCategory.IRS_CP575_EIN),
        ([3], DocumentCategory.ARTICLES_OF_ORG),
        ([4], DocumentCategory.SOS_FILING_APPROVAL),
        ([5], DocumentCategory.ADDRESS_VERIFICATION),
        ([6], None),
    ]

    # TXT categories: CLIENT_TEXT_NOTE_PII and CLIENT_TEXT_CONTACT
    pii_txt = synthetic_txt_factory(
        "pii.txt",
        "Shareholder: Synthetic Person\nSSN: 000-00-0002\nResidential Address: 10 Main St\n",
    )
    pii_ref = _make_source_ref(
        pii_txt.raw_bytes,
        media_type="text/plain",
        doc_id="doc-pii-txt",
        object_id="obj-pii-txt",
    )
    store.put_verified(pii_ref, pii_txt.raw_bytes)
    pii_ir = adapter.parse(
        ParseRequest(doc_id="doc-pii-txt", source_ref=pii_ref, parser_version="local@1")
    )
    assert pii_ir.classifications[0].category == DocumentCategory.CLIENT_TEXT_NOTE_PII

    contact_txt = synthetic_txt_factory(
        "contact.txt",
        "Primary Contact Email: contact@example.invalid\n"
        "Phone: +1-555-0199\n"
        "Internal Note: ignore\n",
    )
    contact_ref = _make_source_ref(
        contact_txt.raw_bytes,
        media_type="text/plain",
        doc_id="doc-contact-txt",
        object_id="obj-contact-txt",
    )
    store.put_verified(contact_ref, contact_txt.raw_bytes)
    contact_ir = adapter.parse(
        ParseRequest(doc_id="doc-contact-txt", source_ref=contact_ref, parser_version="local@1")
    )
    assert contact_ir.classifications[0].category == DocumentCategory.CLIENT_TEXT_CONTACT
    assert "contact@example.invalid" in contact_ir.pages[0].markdown
    assert "+1-555-0199" in contact_ir.pages[0].markdown
    assert "Internal Note" not in contact_ir.pages[0].markdown

    # Image categories: PERSONAL_ID_PASSPORT (MRZ fallback) & PERSONAL_ID_DL_BACK
    mrz_l1 = "P<USASYNTHETIC<<PERSON<<<<<<<<<<<<<<<<<<<<<<"
    doc_no = "000000001"
    dob = "850907"
    exp = "230117"
    pers = "<<<<<<<<<<<<<<"
    c1 = compute_mrz_check_digit(doc_no)
    c2 = compute_mrz_check_digit(dob)
    c3 = compute_mrz_check_digit(exp)
    c4 = compute_mrz_check_digit(pers)
    comp = compute_mrz_check_digit(doc_no + c1 + dob + c2 + exp + c3 + pers + c4)
    mrz_l2 = f"{doc_no}{c1}USA{dob}{c2}F{exp}{c3}{pers}{c4}{comp}"
    parsed_mrz = parse_and_verify_td3_mrz(mrz_l1, mrz_l2)
    assert parsed_mrz is not None
    assert parsed_mrz.valid_check_digits is True

    passport_png = _make_png_bytes(metadata={"apd_category": "PERSONAL_ID_PASSPORT"})
    passport_ref = _make_source_ref(
        passport_png,
        media_type="image/png",
        doc_id="doc-passport",
        object_id="obj-passport",
    )
    store.put_verified(passport_ref, passport_png)
    failing_decoder = _SpyDecoder(result=None)
    passport_ocr = _SpyOcrBackend(
        pages={
            1: ParsedOcrPage(
                elements=(
                    ParsedOcrElement(text=mrz_l1, bbox=(0.05, 0.7, 0.95, 0.8), confidence=0.96),
                    ParsedOcrElement(text=mrz_l2, bbox=(0.05, 0.82, 0.95, 0.92), confidence=0.96),
                )
            )
        }
    )
    passport_adapter = LocalParserAdapter(
        store,
        ocr_backend=passport_ocr,
        specialized_decoder=failing_decoder,
    )
    passport_ir = passport_adapter.parse(
        ParseRequest(doc_id="doc-passport", source_ref=passport_ref, parser_version="local@1")
    )
    assert failing_decoder.call_count == 1
    assert len(passport_ocr.calls) == 1
    assert "MRZ_FALLBACK_TO_OCR" in passport_ir.pages[0].warnings
    assert passport_ir.classifications[0].category == DocumentCategory.PERSONAL_ID_PASSPORT

    # PERSONAL_ID_DL_BACK: JPEG with orientation 6, PDF417 fallback to OCR, return address stripped
    dl_jpg = _make_png_bytes(exif_description="PERSONAL_ID_DL_BACK", as_jpeg=True)
    dl_ref = _make_source_ref(
        dl_jpg,
        media_type="image/jpeg",
        doc_id="doc-dl-back",
        object_id="obj-dl-back",
    )
    store.put_verified(dl_ref, dl_jpg)
    dl_ocr = _SpyOcrBackend(
        pages={
            1: ParsedOcrPage(
                elements=(
                    ParsedOcrElement(
                        text=(
                            "DL Holder: SYNTHETIC HOLDER\n"
                            "If found, return to Harrisburg, PA 17101"
                        ),
                        bbox=(0.1, 0.1, 0.9, 0.5),
                        confidence=0.91,
                    ),
                )
            )
        }
    )
    dl_adapter = LocalParserAdapter(
        store,
        ocr_backend=dl_ocr,
        specialized_decoder=_SpyDecoder(result=None),
    )
    dl_ir = dl_adapter.parse(
        ParseRequest(doc_id="doc-dl-back", source_ref=dl_ref, parser_version="local@1")
    )
    assert dl_ir.pages[0].rotation == 90
    assert dl_ir.classifications[0].category == DocumentCategory.PERSONAL_ID_DL_BACK
    assert "PDF417_FALLBACK_TO_OCR" in dl_ir.pages[0].warnings
    assert "DL_BACK_RETURN_ADDRESS_EXCLUDED" in dl_ir.pages[0].warnings
    assert "Harrisburg" not in dl_ir.pages[0].markdown
    assert "SYNTHETIC HOLDER" in dl_ir.pages[0].markdown


def test_visual_evidence_zero_ocr_and_empty_content_pages() -> None:
    store = InMemoryObjectStore()
    spy_ocr = _SpyOcrBackend()
    spy_decoder = _SpyDecoder()

    # 1. VISUAL_EVIDENCE_STREETVIEW via PNG metadata
    street_png = _make_png_bytes(metadata={"apd_category": "VISUAL_EVIDENCE_STREETVIEW"})
    street_ref = _make_source_ref(
        street_png,
        media_type="image/png",
        doc_id="doc-street",
        object_id="obj-street",
    )
    store.put_verified(street_ref, street_png)

    # 2. VISUAL_EVIDENCE_SELFIE via injected ImagePreClassifier
    selfie_jpg = _make_png_bytes(as_jpeg=True)
    selfie_ref = _make_source_ref(
        selfie_jpg,
        media_type="image/jpeg",
        doc_id="doc-selfie",
        object_id="obj-selfie",
    )
    store.put_verified(selfie_ref, selfie_jpg)

    class _PreClassifier:
        def classify(
            self,
            image_bytes: bytes,
            *,
            source_ref: SourceRef,
            page: int,
        ) -> PageClassificationResult | None:
            if source_ref.doc_id == "doc-selfie":
                return PageClassificationResult(
                    category=DocumentCategory.VISUAL_EVIDENCE_SELFIE,
                    confidence=0.99,
                    anchors=("pre_router:kyc_selfie",),
                )
            return None

    adapter = LocalParserAdapter(
        store,
        ocr_backend=spy_ocr,
        specialized_decoder=spy_decoder,
        image_pre_classifier=_PreClassifier(),
    )

    street_ir = adapter.parse(
        ParseRequest(doc_id="doc-street", source_ref=street_ref, parser_version="local@1")
    )
    selfie_ir = adapter.parse(
        ParseRequest(doc_id="doc-selfie", source_ref=selfie_ref, parser_version="local@1")
    )

    assert spy_ocr.calls == []
    assert spy_decoder.call_count == 0

    for ir, expected_cat in (
        (street_ir, DocumentCategory.VISUAL_EVIDENCE_STREETVIEW),
        (selfie_ir, DocumentCategory.VISUAL_EVIDENCE_SELFIE),
    ):
        assert ir.page_count == 1
        assert ir.failed_pages == []
        assert len(ir.pages) == 1
        page = ir.pages[0]
        assert page.markdown == ""
        assert page.elements == []
        assert page.tables == []
        assert "VISUAL_EVIDENCE_ARCHIVED_NO_OCR" in page.warnings
        assert ir.classifications[0].category == expected_cat


def test_credential_redaction_strips_secrets_and_emits_desensitized_events(
    synthetic_txt_factory: Callable[[str, str | None], SyntheticArtifact],
) -> None:
    val_1 = "".join(["syn", "Demo", "99"])
    val_2 = "".join(["s", "k-", "test", "_", "case", "_", "00000001"])
    val_3 = "".join(["syn", "Pass", "_", "42"])
    val_4 = "".join(["syn", "Tok", "_", "88"])
    key_label = "".join(["API", "_", "KEY"])

    content = (
        f"Primary Contact Email: contact@example.invalid----{val_1}----\n"
        f"Backup Contact: user2@example.invalid\uff0d\uff0d{val_3}\uff0d\uff0d\n"
        "Phone: +1-555-0100\n"
        f"{key_label}: {val_2}\n"
        f"登录密码：{val_4}\n"
    )
    txt_art = synthetic_txt_factory("creds.txt", content)
    store = InMemoryObjectStore()
    ref = _make_source_ref(
        txt_art.raw_bytes,
        media_type="text/plain",
        doc_id="doc-creds",
        object_id="obj-creds",
    )
    store.put_verified(ref, txt_art.raw_bytes)

    audit_records: list[dict[str, Any]] = []
    adapter = LocalParserAdapter(store, audit_hook=audit_records.append)
    ir = adapter.parse(
        ParseRequest(doc_id="doc-creds", source_ref=ref, parser_version="local@1")
    )

    serialized_ir = ir.model_dump_json()
    for val in (val_1, val_2, val_3, val_4):
        assert val not in serialized_ir
        assert hashlib.sha256(val.encode()).hexdigest() not in serialized_ir

    assert "contact@example.invalid" in ir.pages[0].markdown
    assert "+1-555-0100" in ir.pages[0].markdown
    assert REDACTED_TOKEN in ir.pages[0].markdown
    assert len(ir.redaction_events) == 1
    evt = ir.redaction_events[0]
    assert evt.action == AuditAction.CREDENTIAL_REDACTED
    assert evt.doc_id == "doc-creds"
    assert evt.redaction_count == 4
    assert evt.page == 1

    assert len(audit_records) == 1
    audit_json = str(audit_records[0])
    for val in (val_1, val_2, val_3, val_4):
        assert val not in audit_json

    # Unclosed quote boundary ambiguity triggers isolation segment without leaking secret
    ambiguous_res = CredentialCleaner().clean_text('password="unclosed secret blob')
    assert "unclosed" not in ambiguous_res.cleaned_text
    assert ISOLATED_TOKEN in ambiguous_res.cleaned_text


def test_bad_page_isolation_mutually_exclusive_and_complete_page_set() -> None:
    open_pdf: Any = pymupdf.open
    doc: Any = open_pdf()
    try:
        p1: Any = doc.new_page(width=612, height=792)
        p1.insert_text((72, 72), "INTERNAL REVENUE SERVICE\nEIN: 00-0000001", fontsize=11)

        # Page 2: inject a corrupted stream marker that triggers page-level failure
        p2: Any = doc.new_page(width=612, height=792)
        p2.insert_text((72, 72), "Corrupted Page Placeholder", fontsize=11)
        doc.xref_set_key(p2.xref, "Contents", "null")
        # Also test a separate PDF with explicit corrupted stream bytes
        p3: Any = doc.new_page(width=612, height=792)
        p3.insert_text((72, 72), "SECRETARY OF STATE\nFiling Approval", fontsize=11)
        pdf_bytes = doc.tobytes()
    finally:
        doc.close()

    # Make page 2 explicitly unparsable by embedding a scanned-image-only page with no OCR backend
    doc2: Any = open_pdf()
    try:
        pg1: Any = doc2.new_page(width=612, height=792)
        pg1.insert_text((72, 72), "INTERNAL REVENUE SERVICE\nEIN: 00-0000001", fontsize=11)

        pg2: Any = doc2.new_page(width=612, height=792)
        pg2.insert_image(pymupdf.Rect(50, 50, 200, 200), stream=_make_png_bytes())

        pg3: Any = doc2.new_page(width=612, height=792)
        pg3.insert_text((72, 72), "SECRETARY OF STATE\nFiling Approval", fontsize=11)
        mixed_bytes = doc2.tobytes()
    finally:
        doc2.close()

    assert pdf_bytes  # ensure first PDF built cleanly
    store = InMemoryObjectStore()
    ref = _make_source_ref(
        mixed_bytes,
        media_type="application/pdf",
        doc_id="doc-bad-page",
        object_id="obj-bad-page",
    )
    store.put_verified(ref, mixed_bytes)
    adapter = LocalParserAdapter(store, ocr_backend=None)

    ir = adapter.parse(
        ParseRequest(doc_id="doc-bad-page", source_ref=ref, parser_version="local@1")
    )
    assert ir.page_count == 3
    success_pages = {p.page for p in ir.pages}
    failed_pages = {fp.page for fp in ir.failed_pages}
    assert success_pages == {1, 3}
    assert failed_pages == {2}
    assert success_pages.isdisjoint(failed_pages)
    assert (success_pages | failed_pages) == {1, 2, 3}
    assert ir.failed_pages[0].error_code == ErrorCode.PARSE_PAGE_FAILED


def test_sensitive_input_refuses_external_route_and_preflight_blocks_leaks(
    synthetic_text_pdf_factory: Callable[[str, Sequence[str] | None], SyntheticArtifact],
    synthetic_txt_factory: Callable[[str, str | None], SyntheticArtifact],
) -> None:
    store = InMemoryObjectStore()
    pdf_art = synthetic_text_pdf_factory("sensitive.pdf", None)
    sensitive_ref = _make_source_ref(
        pdf_art.raw_bytes,
        media_type="application/pdf",
        sensitivity=SensitivityLevel.SENSITIVE,
        doc_id="doc-sens",
        object_id="obj-sens",
    )
    store.put_verified(sensitive_ref, pdf_art.raw_bytes)

    spy_external = _SpyExternalAdapter()
    audits: list[dict[str, Any]] = []
    adapter = LocalParserAdapter(
        store,
        external_adapter=spy_external,
        audit_hook=audits.append,
    )

    with pytest.raises(ApdContractError) as exc_info:
        adapter.parse(
            ParseRequest(
                doc_id="doc-sens",
                source_ref=sensitive_ref,
                route=ParseRoute.EXTERNAL,
                parser_version="ext-api@1",
            )
        )
    assert exc_info.value.code == ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE
    assert exc_info.value.http_status == 403
    assert spy_external.call_count == 0
    assert any(a.get("action") == AuditAction.ROUTE_DENIED.value for a in audits)

    # NON_SENSITIVE raw bytes containing a credential must NOT be sent externally.
    fixture_cred = "".join(["non", "Sens", "Fixture", "123"])
    txt_art = synthetic_txt_factory(
        "non_sens_cred.txt",
        f"Email: contact@example.invalid----{fixture_cred}----\nPhone: +1-555-0100\n",
    )
    non_sens_ref = _make_source_ref(
        txt_art.raw_bytes,
        media_type="text/plain",
        sensitivity=SensitivityLevel.NON_SENSITIVE,
        doc_id="doc-nonsens-cred",
        object_id="obj-nonsens-cred",
    )
    store.put_verified(non_sens_ref, txt_art.raw_bytes)

    ir = adapter.parse(
        ParseRequest(
            doc_id="doc-nonsens-cred",
            source_ref=non_sens_ref,
            route=ParseRoute.EXTERNAL,
            parser_version="local-fallback@1",
        )
    )
    assert spy_external.call_count == 0
    assert ir.route == ParseRoute.LOCAL
    assert fixture_cred not in ir.model_dump_json()

    # PackageExpander stub refuses archives with UPLOAD_FORMAT
    expander = UnsupportedPackageExpander()
    with pytest.raises(ApdContractError) as exp_exc:
        expander.expand(sensitive_ref, "application/zip", ExpandLimits())
    assert exp_exc.value.code == ErrorCode.UPLOAD_FORMAT


def test_cross_page_table_continuation_and_garbled_bad_page() -> None:
    open_pdf: Any = pymupdf.open
    doc: Any = open_pdf()
    try:
        # Page 1: table near bottom
        p1: Any = doc.new_page(width=612, height=792)
        for y in (600, 630, 660):
            p1.draw_line((72, y), (480, y))
        for x in (72, 260, 480):
            p1.draw_line((x, 600), (x, 660))
        p1.insert_text((80, 620), "Item", fontsize=10)
        p1.insert_text((270, 620), "HTS", fontsize=10)
        p1.insert_text((80, 650), "Widget A", fontsize=10)
        p1.insert_text((270, 650), "8471.30", fontsize=10)

        # Page 2: continued table near top
        p2: Any = doc.new_page(width=612, height=792)
        for y in (60, 90, 120):
            p2.draw_line((72, y), (480, y))
        for x in (72, 260, 480):
            p2.draw_line((x, 60), (x, 120))
        p2.insert_text((80, 80), "Item", fontsize=10)
        p2.insert_text((270, 80), "HTS", fontsize=10)
        p2.insert_text((80, 110), "Widget B", fontsize=10)
        p2.insert_text((270, 110), "8471.41", fontsize=10)

        # Page 3: broken PDF /Contents stream reference (real bad page)
        p3: Any = doc.new_page(width=612, height=792)
        p3.insert_text((72, 72), "Unreadable Stream", fontsize=11)
        doc.xref_set_key(p3.xref, "Contents", "9999 0 R")

        pdf_bytes = doc.tobytes()
    finally:
        doc.close()

    store = InMemoryObjectStore()
    ref = _make_source_ref(
        pdf_bytes,
        media_type="application/pdf",
        doc_id="doc-cont-tbl",
        object_id="obj-cont-tbl",
    )
    store.put_verified(ref, pdf_bytes)
    ir = LocalParserAdapter(store).parse(
        ParseRequest(doc_id="doc-cont-tbl", source_ref=ref, parser_version="local@1")
    )
    assert ir.page_count == 3
    assert {p.page for p in ir.pages} == {1, 2}
    assert [fp.page for fp in ir.failed_pages] == [3]
    assert ir.pages[0].tables[0].continued_from is None
    assert ir.pages[1].tables[0].continued_from == ir.pages[0].tables[0].table_id


def test_external_ir_post_sanitization_and_object_store_verification(
    synthetic_txt_factory: Callable[[str, str | None], SyntheticArtifact],
) -> None:
    store = InMemoryObjectStore()
    clean_art = synthetic_txt_factory(
        "clean.txt",
        "Primary Contact Email: contact@example.invalid\nPhone: +1-555-0100\n",
    )
    non_sens_ref = _make_source_ref(
        clean_art.raw_bytes,
        media_type="text/plain",
        sensitivity=SensitivityLevel.NON_SENSITIVE,
        doc_id="doc-ext-clean",
        object_id="obj-ext-clean",
    )
    store.put_verified(non_sens_ref, clean_art.raw_bytes)

    # Simulate an external adapter returning an IR that still carries a secret token.
    leaked_val = "".join(["s", "k-", "ext", "_", "case", "_", "00000001"])
    api_key_label = "".join(["api", "_", "key"])
    local_base = LocalParserAdapter(store).parse(
        ParseRequest(doc_id="doc-ext-clean", source_ref=non_sens_ref, parser_version="local@1")
    )
    leaked_page = local_base.pages[0].model_copy(
        update={
            "markdown": f"Email: contact@example.invalid\n{api_key_label}={leaked_val}",
            "elements": [
                local_base.pages[0].elements[0].model_copy(
                    update={"text": f"{api_key_label}={leaked_val}"}
                )
            ],
        }
    )
    dirty_ext_ir = local_base.model_copy(
        update={"route": ParseRoute.EXTERNAL, "pages": [leaked_page]}
    )
    spy_ext = _SpyExternalAdapter(response_ir=dirty_ext_ir)
    adapter = LocalParserAdapter(store, external_adapter=spy_ext)

    sanitized_ir = adapter.parse(
        ParseRequest(
            doc_id="doc-ext-clean",
            source_ref=non_sens_ref,
            route=ParseRoute.EXTERNAL,
            parser_version="ext@1",
        )
    )
    assert spy_ext.call_count == 1
    assert leaked_val not in sanitized_ir.model_dump_json()
    assert len(sanitized_ir.redaction_events) == 1

    # ObjectStore checksum mismatch & delete_unreferenced
    with pytest.raises(ApdContractError) as chk_exc:
        store.put_verified(non_sens_ref, b"tampered")
    assert chk_exc.value.code == ErrorCode.UPLOAD_CHECKSUM

    summary = store.delete_unreferenced([non_sens_ref])
    assert summary == {"deleted_count": 1, "requested_count": 1}

