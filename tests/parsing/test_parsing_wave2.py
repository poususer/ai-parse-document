"""Wave 2 parsing tests: DOCX/XLSX, hybrid PDF OCR, MRZ/PDF417 decode & fallback, bad-page."""

from __future__ import annotations

import hashlib
import io
import time
import zipfile
from typing import Any

import docx
import openpyxl
import pymupdf
import pytest
from PIL import Image, PngImagePlugin

from apd.contracts import (
    ApdContractError,
    DocumentCategory,
    ErrorCode,
    PageKind,
    ParseRequest,
    SensitivityLevel,
    SourceRef,
)
from apd.parsing import (
    REDACTED_TOKEN,
    DefaultSpecializedDecoder,
    InMemoryObjectStore,
    LocalParserAdapter,
    PageClassificationResult,
    ParsedOcrElement,
    ParsedOcrPage,
    compute_mrz_check_digit,
    parse_aamva_pdf417,
)


def _make_ref(
    data: bytes,
    *,
    media_type: str,
    doc_id: str,
    object_id: str,
    sensitivity: SensitivityLevel = SensitivityLevel.SENSITIVE,
) -> SourceRef:
    return SourceRef(
        object_id=object_id,
        version_id="v1",
        sha256=hashlib.sha256(data).hexdigest(),
        media_type=media_type,
        sensitivity_level=sensitivity,
        doc_id=doc_id,
        batch_id="batch-w2-parse",
        size_bytes=len(data),
    )


def _make_png(
    *,
    width: int = 160,
    height: int = 100,
    metadata: dict[str, str] | None = None,
) -> bytes:
    img = Image.new("RGB", (width, height), color=(235, 240, 245))
    buf = io.BytesIO()
    pnginfo = PngImagePlugin.PngInfo()
    if metadata:
        for k, v in metadata.items():
            pnginfo.add_text(k, v)
    img.save(buf, format="PNG", pnginfo=pnginfo)
    return buf.getvalue()


def _valid_td3_mrz() -> tuple[str, str]:
    l1 = "P<USASYNTHETIC<<PERSON<<<<<<<<<<<<<<<<<<<<<<"
    doc_no = "000000001"
    dob = "850907"
    exp = "300117"
    pers = "<<<<<<<<<<<<<<"
    c1 = compute_mrz_check_digit(doc_no)
    c2 = compute_mrz_check_digit(dob)
    c3 = compute_mrz_check_digit(exp)
    c4 = compute_mrz_check_digit(pers)
    comp = compute_mrz_check_digit(doc_no + c1 + dob + c2 + exp + c3 + pers + c4)
    l2 = f"{doc_no}{c1}USA{dob}{c2}F{exp}{c3}{pers}{c4}{comp}"
    return l1, l2


def test_docx_logical_pages_tables_redaction_and_macro_rejection() -> None:
    doc = docx.Document()
    doc.add_heading("ARTICLES OF ORGANIZATION", level=1)
    doc.add_paragraph("Legal Name: SYNTHETIC DOCX LOGISTICS LLC")
    doc.add_paragraph("Registration State: CA")
    doc.add_paragraph("Registered Agent: Synthetic Agent LLC")
    doc.add_paragraph("Notice Contact: contact@example.invalid----demoCred99----")
    tbl = doc.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "Field"
    tbl.cell(0, 1).text = "Value"
    tbl.cell(1, 0).text = "Entity"
    tbl.cell(1, 1).text = "<LLC>"
    doc.add_page_break()
    doc.add_paragraph("SECRETARY OF STATE\nFiling Approval Notice\nFile No: 20260001")

    buf = io.BytesIO()
    doc.save(buf)
    docx_bytes = buf.getvalue()

    store = InMemoryObjectStore()
    mt = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    ref = _make_ref(docx_bytes, media_type=mt, doc_id="doc-docx-1", object_id="obj-docx-1")
    store.put_verified(ref, docx_bytes)

    ir = LocalParserAdapter(store).parse(
        ParseRequest(doc_id="doc-docx-1", source_ref=ref, parser_version="local-cpu@1")
    )
    assert ir.page_count == 2
    assert ir.failed_pages == []
    assert all(p.page_kind == PageKind.LOGICAL for p in ir.pages)
    assert "SYNTHETIC DOCX LOGISTICS LLC" in ir.pages[0].markdown
    assert "demoCred99" not in ir.model_dump_json()
    assert REDACTED_TOKEN in ir.pages[0].markdown
    assert len(ir.pages[0].tables) == 1
    assert "&lt;LLC&gt;" in ir.pages[0].tables[0].html
    assert "<LLC>" not in ir.pages[0].tables[0].html
    assert ir.classifications[0].category == DocumentCategory.ARTICLES_OF_ORG
    assert ir.classifications[1].category == DocumentCategory.SOS_FILING_APPROVAL

    # Macro-enabled DOCX containing vbaProject.bin must be rejected with UPLOAD_FORMAT.
    macro_buf = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(docx_bytes), "r") as zin,
        zipfile.ZipFile(macro_buf, "w") as zout,
    ):
        for item in zin.infolist():
            zout.writestr(item, zin.read(item.filename))
        zout.writestr("word/vbaProject.bin", b"FAKE_VBA_MACRO")
    macro_bytes = macro_buf.getvalue()
    macro_ref = _make_ref(
        macro_bytes, media_type=mt, doc_id="doc-docx-macro", object_id="obj-macro"
    )
    store.put_verified(macro_ref, macro_bytes)
    with pytest.raises(ApdContractError) as exc_info:
        LocalParserAdapter(store).parse(
            ParseRequest(
                doc_id="doc-docx-macro",
                source_ref=macro_ref,
                parser_version="local-cpu@1",
            )
        )
    assert exc_info.value.code == ErrorCode.UPLOAD_FORMAT


def test_xlsx_logical_sheets_coordinates_and_untrusted_formula_safety() -> None:
    wb = openpyxl.Workbook()
    ws1 = wb.active
    assert ws1 is not None
    ws1.title = "CompanyFacts"
    ws1["A1"] = "Legal Name"
    ws1["B1"] = "SYNTHETIC XLSX IMPORTS INC"
    ws1["A2"] = "EIN"
    ws1["B2"] = "00-0000002"
    ws1["A3"] = "Dangerous"
    ws1["B3"] = "=CMD|' /C calc'!A0"
    ws1["A4"] = "Formula"
    ws1["B4"] = "=SUM(1,2)"

    ws2 = wb.create_sheet("ContactInfo")
    ws2["A1"] = "Primary Contact Email"
    ws2["B1"] = "ops@example.invalid"
    ws2["A2"] = "Phone"
    ws2["B2"] = "+1-555-0122"

    buf = io.BytesIO()
    wb.save(buf)
    xlsx_bytes = buf.getvalue()

    store = InMemoryObjectStore()
    mt = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    ref = _make_ref(xlsx_bytes, media_type=mt, doc_id="doc-xlsx-1", object_id="obj-xlsx-1")
    store.put_verified(ref, xlsx_bytes)

    ir = LocalParserAdapter(store).parse(
        ParseRequest(doc_id="doc-xlsx-1", source_ref=ref, parser_version="local-cpu@1")
    )
    assert ir.page_count == 2
    assert ir.failed_pages == []
    assert ir.pages[0].page_kind == PageKind.LOGICAL
    assert "p1-A1-B1" in {e.element_id for e in ir.pages[0].elements}
    assert "SYNTHETIC XLSX IMPORTS INC" in ir.pages[0].markdown
    assert "[FORMULA_BLOCKED]" in ir.pages[0].markdown
    assert "DANGEROUS_FORMULA_BLOCKED" in ir.pages[0].warnings
    assert "FORMULA_NOT_EVALUATED" in ir.pages[0].warnings
    # Regular formula is never evaluated to "3".
    assert "=SUM(1,2)" in ir.pages[0].markdown
    assert ir.classifications[1].category == DocumentCategory.CLIENT_TEXT_CONTACT


def test_hybrid_pdf_page_merges_ocr_and_flags_number_conflict() -> None:
    open_pdf: Any = pymupdf.open
    doc: Any = open_pdf()
    try:
        p1: Any = doc.new_page(width=612, height=792)
        p1.insert_text((72, 72), "INTERNAL REVENUE SERVICE\nEIN: 00-0000001", fontsize=11)
        p1.insert_image(pymupdf.Rect(72, 200, 500, 500), stream=_make_png(width=400, height=300))
        pdf_bytes = doc.tobytes()
    finally:
        doc.close()

    class _HybridOcr:
        def __init__(self) -> None:
            self.calls = 0

        def extract_page(
            self,
            image_bytes: bytes,
            *,
            page: int,
            category_hint: DocumentCategory | None = None,
        ) -> ParsedOcrPage:
            self.calls += 1
            return ParsedOcrPage(
                elements=(
                    # Duplicate of native text box -> deduped
                    ParsedOcrElement(
                        text="INTERNAL REVENUE SERVICE\nEIN: 00-0000001",
                        bbox=(0.10, 0.07, 0.45, 0.14),
                        confidence=0.95,
                    ),
                    # Overlapping box with conflicting number -> conflict warning
                    ParsedOcrElement(
                        text="EIN: 00-0000009",
                        bbox=(0.10, 0.07, 0.45, 0.14),
                        confidence=0.80,
                    ),
                    # Distinct scanned body line -> merged
                    ParsedOcrElement(
                        text="Address: 300 HYBRID AVE, LOS ANGELES, CA 90001",
                        bbox=(0.12, 0.30, 0.80, 0.36),
                        confidence=0.91,
                    ),
                )
            )

    store = InMemoryObjectStore()
    ref = _make_ref(
        pdf_bytes,
        media_type="application/pdf",
        doc_id="doc-hybrid",
        object_id="obj-hybrid",
    )
    store.put_verified(ref, pdf_bytes)
    ocr = _HybridOcr()
    ir = LocalParserAdapter(store, ocr_backend=ocr).parse(
        ParseRequest(doc_id="doc-hybrid", source_ref=ref, parser_version="local-cpu@1")
    )
    assert ocr.calls == 1
    page = ir.pages[0]
    assert "HYBRID_PAGE_OCR_MERGED" in page.warnings
    assert "HYBRID_OCR_NUMBER_CONFLICT" in page.warnings
    assert "300 HYBRID AVE" in page.markdown
    # Exact duplicate element was not added twice.
    assert sum(1 for e in page.elements if "INTERNAL REVENUE SERVICE" in e.text) == 1


def test_passport_mrz_and_dl_pdf417_decode_and_auto_fallback_exclude_return_address() -> None:
    store = InMemoryObjectStore()
    l1, l2 = _valid_td3_mrz()

    # 1. Valid TD3 MRZ decode succeeds without calling OCR fallback.
    passport_png = _make_png(metadata={"apd_category": "PERSONAL_ID_PASSPORT"})
    passport_ref = _make_ref(
        passport_png,
        media_type="image/png",
        doc_id="doc-mrz-ok",
        object_id="obj-mrz-ok",
    )
    store.put_verified(passport_ref, passport_png)

    class _SpyOcr:
        def __init__(self, text: str) -> None:
            self.calls = 0
            self._text = text

        def extract_page(
            self,
            image_bytes: bytes,
            *,
            page: int,
            category_hint: DocumentCategory | None = None,
        ) -> ParsedOcrPage:
            self.calls += 1
            return ParsedOcrPage(
                elements=(
                    ParsedOcrElement(text=self._text, bbox=(0.1, 0.1, 0.9, 0.5), confidence=0.9),
                )
            )

    ocr_unused = _SpyOcr("UNUSED")
    decoder_ok = DefaultSpecializedDecoder(mrz_reader=lambda _b: f"{l1}\n{l2}")
    ir_ok = LocalParserAdapter(store, ocr_backend=ocr_unused, specialized_decoder=decoder_ok).parse(
        ParseRequest(doc_id="doc-mrz-ok", source_ref=passport_ref, parser_version="local-cpu@1")
    )
    assert ocr_unused.calls == 0
    assert "MRZ_DECODED_VERIFIED" in ir_ok.pages[0].warnings
    assert l2 in ir_ok.pages[0].markdown

    # 2. Invalid check digit or timeout triggers automatic fallback to OCR.
    bad_l2 = l2[:-1] + ("0" if l2[-1] != "0" else "1")
    ocr_fallback = _SpyOcr(f"{l1}\n{l2}")
    decoder_bad_mrz = DefaultSpecializedDecoder(mrz_reader=lambda _b: f"{l1}\n{bad_l2}")
    ir_mrz_fb = LocalParserAdapter(
        store,
        ocr_backend=ocr_fallback,
        specialized_decoder=decoder_bad_mrz,
    ).parse(
        ParseRequest(doc_id="doc-mrz-ok", source_ref=passport_ref, parser_version="local-cpu@1")
    )
    assert ocr_fallback.calls == 1
    assert "MRZ_FALLBACK_TO_OCR" in ir_mrz_fb.pages[0].warnings

    def _slow_reader(_b: bytes) -> str | None:
        time.sleep(0.2)
        return None

    ocr_timeout = _SpyOcr(f"{l1}\n{l2}")
    decoder_timeout = DefaultSpecializedDecoder(mrz_reader=_slow_reader, timeout_seconds=0.02)
    ir_mrz_to = LocalParserAdapter(
        store,
        ocr_backend=ocr_timeout,
        specialized_decoder=decoder_timeout,
    ).parse(
        ParseRequest(doc_id="doc-mrz-ok", source_ref=passport_ref, parser_version="local-cpu@1")
    )
    assert ocr_timeout.calls == 1
    assert "MRZ_FALLBACK_TO_OCR" in ir_mrz_to.pages[0].warnings

    # 3. Driver License Back PDF417 decode excludes return address on BOTH decode and OCR paths.
    aamva_payload = (
        "@\n\x1e\rANSI 636026090002DL00410278\n"
        "DLDAQ990001122\n"
        "DCSHOLDER\n"
        "DACSYNTHETIC\n"
        "DBB05151985\n"
        "DBA05152030\n"
        "DAG123 HOLDER ST\n"
        "DAISAMPLEVILLE\n"
        "DAJCA\n"
        "DAK900010000\n"
        "DCGUSA\n"
        "DDFIf found, return to Harrisburg, PA 17101\n"
    )
    parsed_aamva = parse_aamva_pdf417(aamva_payload)
    assert parsed_aamva is not None
    assert parsed_aamva.full_name == "SYNTHETIC HOLDER"
    assert parsed_aamva.license_number == "990001122"

    dl_png = _make_png(metadata={"apd_category": "PERSONAL_ID_DL_BACK"})
    dl_ref = _make_ref(
        dl_png,
        media_type="image/png",
        doc_id="doc-dl-pdf417",
        object_id="obj-dl-pdf417",
    )
    store.put_verified(dl_ref, dl_png)

    dl_ocr_unused = _SpyOcr("UNUSED")
    dl_decoder = DefaultSpecializedDecoder(pdf417_reader=lambda _b: aamva_payload)
    ir_dl = LocalParserAdapter(
        store,
        ocr_backend=dl_ocr_unused,
        specialized_decoder=dl_decoder,
    ).parse(
        ParseRequest(doc_id="doc-dl-pdf417", source_ref=dl_ref, parser_version="local-cpu@1")
    )
    assert dl_ocr_unused.calls == 0
    assert "PDF417_DECODED_HOLDER_ONLY" in ir_dl.pages[0].warnings
    assert "SYNTHETIC HOLDER" in ir_dl.pages[0].markdown
    assert "Harrisburg" not in ir_dl.pages[0].markdown
    assert "17101" not in ir_dl.pages[0].markdown

    # OCR fallback path also suppresses return address.
    dl_ocr_fb = _SpyOcr(
        "DL Holder: SYNTHETIC HOLDER\nMail To: P.O. Box 68272 Harrisburg, PA 17106"
    )
    dl_failing_decoder = DefaultSpecializedDecoder(pdf417_reader=lambda _b: "CORRUPT_BARCODE")
    ir_dl_fb = LocalParserAdapter(
        store,
        ocr_backend=dl_ocr_fb,
        specialized_decoder=dl_failing_decoder,
    ).parse(
        ParseRequest(doc_id="doc-dl-pdf417", source_ref=dl_ref, parser_version="local-cpu@1")
    )
    assert dl_ocr_fb.calls == 1
    assert "PDF417_FALLBACK_TO_OCR" in ir_dl_fb.pages[0].warnings
    assert "DL_BACK_RETURN_ADDRESS_EXCLUDED" in ir_dl_fb.pages[0].warnings
    assert "Harrisburg" not in ir_dl_fb.pages[0].markdown
    assert "SYNTHETIC HOLDER" in ir_dl_fb.pages[0].markdown


def test_single_page_ocr_failure_continues_rest_of_document() -> None:
    open_pdf: Any = pymupdf.open
    doc: Any = open_pdf()
    try:
        p1: Any = doc.new_page(width=612, height=792)
        p1.insert_text((72, 72), "INTERNAL REVENUE SERVICE\nEIN: 00-0000001", fontsize=11)

        p2: Any = doc.new_page(width=612, height=792)
        p2.insert_image(pymupdf.Rect(50, 50, 300, 300), stream=_make_png())

        p3: Any = doc.new_page(width=612, height=792)
        p3.insert_image(pymupdf.Rect(50, 50, 300, 300), stream=_make_png())
        pdf_bytes = doc.tobytes()
    finally:
        doc.close()

    class _PartialFailOcr:
        def extract_page(
            self,
            image_bytes: bytes,
            *,
            page: int,
            category_hint: DocumentCategory | None = None,
        ) -> ParsedOcrPage:
            if page == 2:
                raise RuntimeError("Simulated OCR crash on page 2")
            return ParsedOcrPage(
                elements=(
                    ParsedOcrElement(
                        text="USPS Address Verification\n100 MAIN ST, CA 90001-0001",
                        bbox=(0.1, 0.1, 0.8, 0.3),
                        confidence=0.93,
                    ),
                )
            )

    class _NoVisualClassifier:
        def classify(
            self,
            image_bytes: bytes,
            *,
            source_ref: SourceRef,
            page: int,
        ) -> PageClassificationResult | None:
            return None

    store = InMemoryObjectStore()
    ref = _make_ref(
        pdf_bytes,
        media_type="application/pdf",
        doc_id="doc-partial-ocr",
        object_id="obj-partial-ocr",
    )
    store.put_verified(ref, pdf_bytes)
    ir = LocalParserAdapter(
        store,
        ocr_backend=_PartialFailOcr(),
        image_pre_classifier=_NoVisualClassifier(),
    ).parse(
        ParseRequest(doc_id="doc-partial-ocr", source_ref=ref, parser_version="local-cpu@1")
    )
    assert ir.page_count == 3
    assert [p.page for p in ir.pages] == [1, 3]
    assert [fp.page for fp in ir.failed_pages] == [2]
    assert ir.failed_pages[0].error_code == ErrorCode.PARSE_PAGE_FAILED
    assert "100 MAIN ST" in ir.pages[1].markdown


def test_empty_decorative_table_grid_does_not_suppress_inner_text() -> None:
    """Drawn form boxes with no cell text must not hide inner PyMuPDF text blocks."""
    open_pdf: Any = pymupdf.open
    doc: Any = open_pdf()
    try:
        page: Any = doc.new_page(width=612, height=792)
        # Draw a 2x2 border grid detected as an empty table if text misses tolerance
        for x in (50, 300, 550):
            page.draw_line((x, 80), (x, 260))
        for y in (80, 170, 260):
            page.draw_line((50, y), (550, y))
        page.insert_text(
            (70, 110),
            "Limited Liability Company Name\nSynthetic Grid LLC",
            fontsize=11,
        )
        page.insert_text((70, 205), "Agent Name\nJONES SYNTHETIC", fontsize=11)
        pdf_bytes = doc.tobytes()
    finally:
        doc.close()

    store = InMemoryObjectStore()
    ref = _make_ref(
        pdf_bytes,
        media_type="application/pdf",
        doc_id="doc-empty-grid",
        object_id="obj-empty-grid",
    )
    store.put_verified(ref, pdf_bytes)
    ir = LocalParserAdapter(store).parse(
        ParseRequest(doc_id="doc-empty-grid", source_ref=ref, parser_version="local-cpu@1")
    )
    ir_page = ir.pages[0]
    assert "Synthetic Grid LLC" in ir_page.markdown
    assert "JONES SYNTHETIC" in ir_page.markdown
    assert all(any(c.text.strip() for c in tbl.cells) for tbl in ir_page.tables)
