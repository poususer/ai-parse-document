"""Native text-layer PDF parser (PyMuPDF + pdfplumber) producing ir.v1 pages."""

from __future__ import annotations

import io
import time
from dataclasses import dataclass
from typing import Any

import pdfplumber
import pymupdf

from apd.contracts import (
    VISUAL_EVIDENCE_CATEGORIES,
    ApdContractError,
    CredentialRedactionEvent,
    DocumentCategory,
    ElementKind,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    IRElement,
    IRFailedPage,
    IRPage,
    IRTable,
    IRTableCell,
    PageKind,
    ParseRequest,
)
from apd.parsing.classifier import (
    PageClassificationResult,
    classify_page_text,
    merge_page_classifications,
)
from apd.parsing.common import (
    ImagePreClassifier,
    OcrBackend,
    ParsedOcrPage,
    build_table_html,
    detect_languages,
    filter_dl_back_return_address,
    normalize_bbox,
    normalize_rotation,
    parse_and_verify_td3_mrz,
)
from apd.parsing.image_parser import SpecializedDecoder
from apd.parsing.redaction import CredentialCleaner, CredentialIsolationError
from apd.parsing.txt_parser import ParsedDocumentBody


@dataclass(frozen=True)
class _PrevTableState:
    page: int
    table_id: str
    col_count: int
    bbox: tuple[float, float, float, float]
    header_row: tuple[str, ...]


def _is_garbled_text(text: str) -> bool:
    non_ws = [ch for ch in text if not ch.isspace()]
    if not non_ws:
        return False
    bad = sum(
        1
        for ch in non_ws
        if ch == "\ufffd" or (ord(ch) < 32) or (0xE000 <= ord(ch) <= 0xF8FF)
    )
    return (bad / len(non_ws)) >= 0.30


def _bbox_overlap_ratio(
    inner: tuple[float, float, float, float],
    outer: tuple[float, float, float, float],
) -> float:
    ix0 = max(inner[0], outer[0])
    iy0 = max(inner[1], outer[1])
    ix1 = min(inner[2], outer[2])
    iy1 = min(inner[3], outer[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter = (ix1 - ix0) * (iy1 - iy0)
    area = (inner[2] - inner[0]) * (inner[3] - inner[1])
    return inter / area if area > 0.0 else 0.0


def _extract_block_text_and_style(block: dict[str, Any]) -> tuple[str, float, bool]:
    lines_out: list[str] = []
    max_font_size = 0.0
    has_bold = False
    for line in block.get("lines", []):
        spans_text: list[str] = []
        for span in line.get("spans", []):
            txt = str(span.get("text", ""))
            if txt:
                spans_text.append(txt)
            size = float(span.get("size", 0.0) or 0.0)
            if size > max_font_size:
                max_font_size = size
            flags = int(span.get("flags", 0) or 0)
            if flags & 16:  # PyMuPDF bold bit
                has_bold = True
        joined_line = "".join(spans_text).strip()
        if joined_line:
            lines_out.append(joined_line)
    return "\n".join(lines_out), max_font_size, has_bold


def _classify_text_kind(
    text: str,
    bbox: tuple[float, float, float, float] | None,
    max_font_size: float,
    has_bold: bool,
) -> ElementKind:
    if bbox is not None:
        _, y0, _, y1 = bbox
        if y1 <= 0.07 and len(text) <= 120:
            return ElementKind.HEADER
        if y0 >= 0.93 and len(text) <= 120:
            return ElementKind.FOOTER
    if (max_font_size >= 13.5 or (has_bold and len(text) <= 100 and "\n" not in text)) and (
        bbox is None or bbox[1] <= 0.30
    ):
        return ElementKind.TITLE
    return ElementKind.TEXT


def _table_to_markdown(cells: list[IRTableCell]) -> str:
    rows_map: dict[int, list[IRTableCell]] = {}
    for cell in cells:
        rows_map.setdefault(cell.row, []).append(cell)
    lines: list[str] = []
    for row_idx in sorted(rows_map):
        row_cells = sorted(rows_map[row_idx], key=lambda c: c.col)
        lines.append("| " + " | ".join(c.text for c in row_cells) + " |")
    return "\n".join(lines)


def _extract_tables_from_plumber(
    plumber_page: Any,
    *,
    page_num: int,
    width: float,
    height: float,
    cleaner: CredentialCleaner,
    doc_id: str,
    prev_table: _PrevTableState | None,
    redaction_events: list[CredentialRedactionEvent],
    table_counter_start: int,
) -> tuple[
    list[tuple[IRTable, tuple[float, float, float, float] | None, str]],
    _PrevTableState | None,
    int,
]:
    extracted: list[tuple[IRTable, tuple[float, float, float, float] | None, str]] = []
    latest_state = prev_table
    counter = table_counter_start

    found_tables = plumber_page.find_tables()
    for tbl in found_tables:
        raw_rows = tbl.extract()
        if not raw_rows:
            continue
        col_count = max(len(r) for r in raw_rows)
        if col_count == 0:
            continue

        norm_tbl_bbox = normalize_bbox(tuple(tbl.bbox), width, height)
        cells: list[IRTableCell] = []
        page_table_redactions = 0

        # Resolve per-row/cell coordinates when available in tbl.rows
        tbl_rows_objs = getattr(tbl, "rows", [])
        for r_idx, row in enumerate(raw_rows):
            row_cells_objs = (
                tbl_rows_objs[r_idx].cells if r_idx < len(tbl_rows_objs) else []
            )
            for c_idx in range(col_count):
                raw_val = row[c_idx] if c_idx < len(row) and row[c_idx] is not None else ""
                clean_res = cleaner.clean_text(str(raw_val).strip())
                page_table_redactions += clean_res.redaction_count

                cell_bbox: tuple[float, float, float, float] | None = None
                if c_idx < len(row_cells_objs) and row_cells_objs[c_idx] is not None:
                    cell_bbox = normalize_bbox(tuple(row_cells_objs[c_idx]), width, height)

                cells.append(
                    IRTableCell(
                        row=r_idx,
                        col=c_idx,
                        rowspan=1,
                        colspan=1,
                        text=clean_res.cleaned_text,
                        bbox=cell_bbox,
                        confidence=None,
                    )
                )

        if page_table_redactions > 0:
            redaction_events.append(
                cleaner.build_event(
                    doc_id=doc_id,
                    redaction_count=page_table_redactions,
                    page=page_num,
                    target="TABLE",
                )
            )

        # Skip decorative form-border boxes whose extracted cells contain no text,
        # otherwise their bounding boxes suppress real text blocks inside the form.
        if not any(c.text.strip() for c in cells):
            continue

        counter += 1
        table_id = f"t{counter}"
        continued_from: str | None = None
        first_row = tuple(c.text for c in cells if c.row == 0)

        if (
            prev_table is not None
            and prev_table.page == page_num - 1
            and prev_table.col_count == col_count
            and norm_tbl_bbox is not None
            and abs(norm_tbl_bbox[0] - prev_table.bbox[0]) <= 0.08
            and abs(norm_tbl_bbox[2] - prev_table.bbox[2]) <= 0.08
            and (
                (norm_tbl_bbox[1] <= 0.25 and prev_table.bbox[3] >= 0.70)
                or first_row == prev_table.header_row
            )
        ):
            continued_from = prev_table.table_id

        table_obj = IRTable(
            element_id="pending",
            table_id=table_id,
            continued_from=continued_from,
            html=build_table_html(cells),
            cells=cells,
        )
        table_md = _table_to_markdown(cells)
        extracted.append((table_obj, norm_tbl_bbox, table_md))

        if norm_tbl_bbox is not None:
            latest_state = _PrevTableState(
                page=page_num,
                table_id=table_id,
                col_count=col_count,
                bbox=norm_tbl_bbox,
                header_row=first_row,
            )

    return extracted, latest_state, counter


def _normalize_compare_text(text: str) -> str:
    return " ".join(text.split()).strip().lower()


def _digits_signature(text: str) -> tuple[str, ...]:
    import re

    return tuple(re.findall(r"\d+(?:\.\d+)?", text))


def parse_pdf_bytes(
    raw_bytes: bytes,
    request: ParseRequest,
    *,
    cleaner: CredentialCleaner,
    ocr_backend: OcrBackend | None = None,
    image_pre_classifier: ImagePreClassifier | None = None,
    specialized_decoder: SpecializedDecoder | None = None,
) -> ParsedDocumentBody:
    """Parse a PDF document into per-page ir.v1 records with bad-page isolation."""
    if not raw_bytes.lstrip().startswith(b"%PDF"):
        raise ApdContractError(
            ErrorCode.UPLOAD_FORMAT,
            "Invalid PDF header",
            errors=[
                ErrorItem(
                    scope=ErrorScope.DOCUMENT,
                    ref_id=request.doc_id,
                    code=ErrorCode.UPLOAD_FORMAT,
                    retryable=False,
                )
            ],
        )

    open_pdf: Any = pymupdf.open
    try:
        doc: Any = open_pdf(stream=raw_bytes, filetype="pdf")
    except Exception as exc:
        raise ApdContractError(
            ErrorCode.PARSE_INVALID_IR,
            f"Unable to open PDF document: {type(exc).__name__}",
            errors=[
                ErrorItem(
                    scope=ErrorScope.DOCUMENT,
                    ref_id=request.doc_id,
                    code=ErrorCode.PARSE_INVALID_IR,
                    retryable=False,
                )
            ],
        ) from exc

    plumber_doc: Any = None
    try:
        if doc.is_encrypted and not doc.authenticate(""):
            raise ApdContractError(
                ErrorCode.UPLOAD_FORMAT,
                "Encrypted PDF cannot be parsed without credentials",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.DOCUMENT,
                        ref_id=request.doc_id,
                        code=ErrorCode.UPLOAD_FORMAT,
                        retryable=False,
                    )
                ],
            )

        page_count = int(doc.page_count)
        if page_count < 1:
            raise ApdContractError(
                ErrorCode.PARSE_INVALID_IR,
                "PDF document has zero pages",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.DOCUMENT,
                        ref_id=request.doc_id,
                        code=ErrorCode.PARSE_INVALID_IR,
                        retryable=False,
                    )
                ],
            )

        if request.pages is not None and (
            any(p > page_count for p in request.pages)
            or set(request.pages) != set(range(1, page_count + 1))
        ):
                raise ApdContractError(
                    ErrorCode.REQ_INVALID,
                    "Requested pages do not match PDF page count",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.DOCUMENT,
                            ref_id=request.doc_id,
                            code=ErrorCode.REQ_INVALID,
                            retryable=False,
                        )
                    ],
                )

        try:
            plumber_doc = pdfplumber.open(io.BytesIO(raw_bytes))
        except Exception:
            plumber_doc = None

        pages: list[IRPage] = []
        failed_pages: list[IRFailedPage] = []
        redaction_events: list[CredentialRedactionEvent] = []
        page_classes: list[tuple[int, PageClassificationResult]] = []
        cleaned_texts: list[str] = []
        prev_table: _PrevTableState | None = None
        table_counter = 0

        for page_num in range(1, page_count + 1):
            t0 = time.perf_counter()
            try:
                fitz_page: Any = doc.load_page(page_num - 1)
                rect = fitz_page.rect
                width = float(rect.width)
                height = float(rect.height)
                if width <= 0.0 or height <= 0.0:
                    raise ValueError("Invalid PDF page dimensions")

                rotation = normalize_rotation(fitz_page.rotation)
                fitz_page.read_contents()

                text_dict = fitz_page.get_text("dict")
                blocks: list[dict[str, Any]] = list(text_dict.get("blocks", []))
                text_blocks = [b for b in blocks if b.get("type") == 0]
                image_blocks = [b for b in blocks if b.get("type") == 1]

                raw_plain_parts: list[str] = []
                for tb in text_blocks:
                    txt, _, _ = _extract_block_text_and_style(tb)
                    if txt:
                        raw_plain_parts.append(txt)
                raw_plain = "\n".join(raw_plain_parts)

                warnings: list[str] = []
                garbled_text = _is_garbled_text(raw_plain)
                if garbled_text and ocr_backend is None:
                    raise RuntimeError("Garbled PDF text layer")

                # Scanned / image-only / garbled-with-OCR PDF page handling.
                if (not raw_plain.strip() and image_blocks) or (
                    garbled_text and ocr_backend is not None
                ):
                    if garbled_text:
                        warnings.append("GARBLED_TEXT_FALLBACK_TO_OCR")
                    rendered_png = fitz_page.get_pixmap(dpi=150).tobytes("png")
                    pre_cls: PageClassificationResult | None = None
                    if image_pre_classifier is not None:
                        pre_cls = image_pre_classifier.classify(
                            rendered_png,
                            source_ref=request.source_ref,
                            page=page_num,
                        )
                        if pre_cls is not None and pre_cls.category in VISUAL_EVIDENCE_CATEGORIES:
                            page_classes.append((page_num, pre_cls))
                            pages.append(
                                IRPage(
                                    page=page_num,
                                    page_kind=PageKind.PHYSICAL,
                                    width=width,
                                    height=height,
                                    rotation=rotation,
                                    source_ref=f"{request.source_ref.object_id}-p{page_num}",
                                    markdown="",
                                    elements=[],
                                    tables=[],
                                    duration_ms=max(0, int((time.perf_counter() - t0) * 1000)),
                                    warnings=["VISUAL_EVIDENCE_ARCHIVED_NO_OCR"],
                                )
                            )
                            continue

                    category_hint = pre_cls.category if pre_cls is not None else None
                    ocr_page: ParsedOcrPage | None = None
                    if specialized_decoder is not None and category_hint in {
                        DocumentCategory.PERSONAL_ID_PASSPORT,
                        DocumentCategory.PERSONAL_ID_DL_BACK,
                    }:
                        try:
                            ocr_page = specialized_decoder.decode(
                                rendered_png,
                                category=category_hint,
                            )
                        except Exception:
                            ocr_page = None
                        if (
                            ocr_page is not None
                            and category_hint == DocumentCategory.PERSONAL_ID_PASSPORT
                        ):
                            mrz_lines = [
                                el.text.strip()
                                for el in ocr_page.elements
                                if len(el.text.strip()) == 44
                            ]
                            if len(mrz_lines) >= 2:
                                mrz_chk = parse_and_verify_td3_mrz(mrz_lines[-2], mrz_lines[-1])
                                if mrz_chk is None or not mrz_chk.valid_check_digits:
                                    warnings.append("MRZ_CHECK_DIGIT_INVALID")
                                    ocr_page = None
                        if ocr_page is None:
                            warnings.append(
                                "MRZ_FALLBACK_TO_OCR"
                                if category_hint == DocumentCategory.PERSONAL_ID_PASSPORT
                                else "PDF417_FALLBACK_TO_OCR"
                            )

                    if ocr_page is None:
                        if ocr_backend is None:
                            raise RuntimeError("Scanned PDF page without text layer or OCR backend")

                        ocr_page = ocr_backend.extract_page(
                            rendered_png,
                            page=page_num,
                            category_hint=category_hint,
                        )
                    warnings.extend(ocr_page.warnings)
                    ocr_items: list[
                        tuple[
                            tuple[float, float, float, float] | None,
                            ElementKind,
                            str,
                            float | None,
                        ]
                    ] = []
                    page_redactions = 0
                    for elem in ocr_page.elements:
                        clean_res = cleaner.clean_text(elem.text)
                        page_redactions += clean_res.redaction_count
                        if clean_res.cleaned_text.strip():
                            ocr_items.append(
                                (
                                    elem.bbox,
                                    elem.kind,
                                    clean_res.cleaned_text.strip(),
                                    elem.confidence,
                                )
                            )
                    if page_redactions > 0:
                        redaction_events.append(
                            cleaner.build_event(
                                doc_id=request.doc_id,
                                redaction_count=page_redactions,
                                page=page_num,
                                target="TEXT",
                            )
                        )
                    ocr_markdown = "\n".join(item[2] for item in ocr_items)
                    cls_res = (
                        pre_cls
                        if pre_cls is not None and pre_cls.category is not None
                        else classify_page_text(ocr_markdown, media_type="application/pdf")
                    )
                    if cls_res.category == DocumentCategory.PERSONAL_ID_DL_BACK:
                        filtered_items = []
                        dl_filtered = False
                        for b, k, t, c in ocr_items:
                            ft, hit = filter_dl_back_return_address(t)
                            if hit:
                                dl_filtered = True
                            filtered_items.append((b, k, ft, c))
                        ocr_items = filtered_items
                        ocr_markdown = "\n".join(item[2] for item in ocr_items)
                        if dl_filtered:
                            warnings.append("DL_BACK_RETURN_ADDRESS_EXCLUDED")

                    page_classes.append((page_num, cls_res))
                    if cls_res.category in VISUAL_EVIDENCE_CATEGORIES:
                        pages.append(
                            IRPage(
                                page=page_num,
                                page_kind=PageKind.PHYSICAL,
                                width=width,
                                height=height,
                                rotation=rotation,
                                source_ref=f"{request.source_ref.object_id}-p{page_num}",
                                markdown="",
                                elements=[],
                                tables=[],
                                duration_ms=max(0, int((time.perf_counter() - t0) * 1000)),
                                warnings=["VISUAL_EVIDENCE_ARCHIVED_NO_OCR"],
                            )
                        )
                        continue

                    ocr_elements = [
                        IRElement(
                            element_id=f"p{page_num}-e{idx}",
                            kind=kind,
                            order=idx,
                            bbox=bbox,
                            text=txt,
                            confidence=conf,
                        )
                        for idx, (bbox, kind, txt, conf) in enumerate(ocr_items, start=1)
                    ]
                    cleaned_texts.append(ocr_markdown)
                    pages.append(
                        IRPage(
                            page=page_num,
                            page_kind=PageKind.PHYSICAL,
                            width=width,
                            height=height,
                            rotation=rotation,
                            source_ref=f"{request.source_ref.object_id}-p{page_num}",
                            markdown=ocr_markdown,
                            elements=ocr_elements,
                            tables=[],
                            duration_ms=max(0, int((time.perf_counter() - t0) * 1000)),
                            warnings=list(dict.fromkeys(warnings)),
                        )
                    )
                    continue

                # Extract tables safely with pdfplumber.
                extracted_tables: list[
                    tuple[IRTable, tuple[float, float, float, float] | None, str]
                ] = []
                if plumber_doc is not None and page_num - 1 < len(plumber_doc.pages):
                    try:
                        extracted_tables, prev_table, table_counter = _extract_tables_from_plumber(
                            plumber_doc.pages[page_num - 1],
                            page_num=page_num,
                            width=width,
                            height=height,
                            cleaner=cleaner,
                            doc_id=request.doc_id,
                            prev_table=prev_table,
                            redaction_events=redaction_events,
                            table_counter_start=table_counter,
                        )
                    except Exception:
                        warnings.append("TABLE_EXTRACTION_SKIPPED")

                table_bboxes = [tb for _, tb, _ in extracted_tables if tb is not None]

                # Collect candidate text elements + table elements for reading-order sorting.
                pending_entries: list[
                    tuple[
                        tuple[float, float, float, float] | None,
                        ElementKind,
                        str,
                        IRTable | None,
                        str | None,
                    ]
                ] = []

                for tbl_obj, tbl_bbox, tbl_md in extracted_tables:
                    pending_entries.append((tbl_bbox, ElementKind.TABLE, tbl_md, tbl_obj, tbl_md))

                text_redactions = 0
                rot_matrix: Any = fitz_page.rotation_matrix
                rect_factory: Any = pymupdf.Rect
                missing_bbox_warned = False

                for tb in text_blocks:
                    block_text, max_font, is_bold = _extract_block_text_and_style(tb)
                    if not block_text.strip():
                        continue

                    raw_box = tb.get("bbox")
                    norm_box: tuple[float, float, float, float] | None = None
                    if raw_box is not None and len(raw_box) == 4:
                        transformed = rect_factory(raw_box) * rot_matrix
                        norm_box = normalize_bbox(
                            (transformed.x0, transformed.y0, transformed.x1, transformed.y1),
                            width,
                            height,
                        )
                    if norm_box is None and not missing_bbox_warned:
                        warnings.append("MISSING_OR_DEGENERATE_BBOX")
                        missing_bbox_warned = True

                    if norm_box is not None and any(
                        _bbox_overlap_ratio(norm_box, tbox) >= 0.60 for tbox in table_bboxes
                    ):
                        continue

                    clean_res = cleaner.clean_text(block_text)
                    text_redactions += clean_res.redaction_count
                    cleaned_block = clean_res.cleaned_text.strip()
                    if not cleaned_block:
                        continue

                    kind = _classify_text_kind(cleaned_block, norm_box, max_font, is_bold)
                    pending_entries.append((norm_box, kind, cleaned_block, None, cleaned_block))

                if text_redactions > 0:
                    redaction_events.append(
                        cleaner.build_event(
                            doc_id=request.doc_id,
                            redaction_count=text_redactions,
                            page=page_num,
                            target="TEXT",
                        )
                    )

                # Hybrid page OCR: when a page has both text and embedded raster images,
                # run directional CPU OCR if an OCR backend is provided and merge with dedup.
                if image_blocks and ocr_backend is not None:
                    has_large_image = False
                    for ib in image_blocks:
                        ib_box = ib.get("bbox")
                        if ib_box is not None and len(ib_box) == 4:
                            norm_ib = normalize_bbox(
                                (
                                    float(ib_box[0]),
                                    float(ib_box[1]),
                                    float(ib_box[2]),
                                    float(ib_box[3]),
                                ),
                                width,
                                height,
                            )
                            if norm_ib is not None:
                                area = (norm_ib[2] - norm_ib[0]) * (norm_ib[3] - norm_ib[1])
                                if area >= 0.05:
                                    has_large_image = True
                                    break
                    if has_large_image:
                        rendered_png = fitz_page.get_pixmap(dpi=150).tobytes("png")
                        skip_hybrid_ocr = False
                        if image_pre_classifier is not None:
                            pre_cls = image_pre_classifier.classify(
                                rendered_png,
                                source_ref=request.source_ref,
                                page=page_num,
                            )
                            if (
                                pre_cls is not None
                                and pre_cls.category in VISUAL_EVIDENCE_CATEGORIES
                            ):
                                skip_hybrid_ocr = True
                                warnings.append("HYBRID_IMAGE_VISUAL_SKIPPED")
                        if not skip_hybrid_ocr:
                            try:
                                hybrid_ocr = ocr_backend.extract_page(
                                    rendered_png,
                                    page=page_num,
                                    category_hint=None,
                                )
                                warnings.extend(hybrid_ocr.warnings)
                                warnings.append("HYBRID_PAGE_OCR_MERGED")
                                hybrid_redactions = 0
                                existing_entries = [
                                    (b, _normalize_compare_text(t), _digits_signature(t))
                                    for b, _k, t, _tr, _mp in pending_entries
                                ]
                                for elem in hybrid_ocr.elements:
                                    c_res = cleaner.clean_text(elem.text)
                                    hybrid_redactions += c_res.redaction_count
                                    c_txt = c_res.cleaned_text.strip()
                                    if not c_txt:
                                        continue
                                    norm_c = _normalize_compare_text(c_txt)
                                    c_digits = _digits_signature(c_txt)
                                    duplicate = False
                                    for ex_box, ex_norm, ex_digits in existing_entries:
                                        if elem.bbox is not None and ex_box is not None:
                                            overlap = max(
                                                _bbox_overlap_ratio(elem.bbox, ex_box),
                                                _bbox_overlap_ratio(ex_box, elem.bbox),
                                            )
                                            if overlap >= 0.50:
                                                if norm_c == ex_norm:
                                                    duplicate = True
                                                    break
                                                if c_digits and ex_digits and c_digits != ex_digits:
                                                    warnings.append("HYBRID_OCR_NUMBER_CONFLICT")
                                        elif norm_c == ex_norm:
                                            duplicate = True
                                            break
                                    if not duplicate:
                                        pending_entries.append(
                                            (elem.bbox, elem.kind, c_txt, None, c_txt)
                                        )
                                if hybrid_redactions > 0:
                                    redaction_events.append(
                                        cleaner.build_event(
                                            doc_id=request.doc_id,
                                            redaction_count=hybrid_redactions,
                                            page=page_num,
                                            target="TEXT",
                                        )
                                    )
                            except Exception:
                                warnings.append("HYBRID_OCR_DEGRADED")

                pending_entries.sort(
                    key=lambda item: (
                        item[0][1] if item[0] is not None else 1.0,
                        item[0][0] if item[0] is not None else 1.0,
                    )
                )

                ir_elements: list[IRElement] = []
                ir_tables: list[IRTable] = []
                md_parts: list[str] = []

                for order_idx, (bbox, kind, elem_text, tbl_ref, md_piece) in enumerate(
                    pending_entries, start=1
                ):
                    elem_id = f"p{page_num}-e{order_idx}"
                    ir_elements.append(
                        IRElement(
                            element_id=elem_id,
                            kind=kind,
                            order=order_idx,
                            bbox=bbox,
                            text=elem_text,
                            confidence=None,
                        )
                    )
                    if tbl_ref is not None:
                        ir_tables.append(tbl_ref.model_copy(update={"element_id": elem_id}))
                    if md_piece:
                        md_parts.append(md_piece)

                markdown = "\n\n".join(md_parts)
                cls_res = classify_page_text(markdown, media_type="application/pdf")
                page_classes.append((page_num, cls_res))

                if cls_res.category in VISUAL_EVIDENCE_CATEGORIES:
                    pages.append(
                        IRPage(
                            page=page_num,
                            page_kind=PageKind.PHYSICAL,
                            width=width,
                            height=height,
                            rotation=rotation,
                            source_ref=f"{request.source_ref.object_id}-p{page_num}",
                            markdown="",
                            elements=[],
                            tables=[],
                            duration_ms=max(0, int((time.perf_counter() - t0) * 1000)),
                            warnings=["VISUAL_EVIDENCE_ARCHIVED_NO_OCR"],
                        )
                    )
                    continue

                if not ir_elements and not warnings:
                    warnings.append("BLANK_PAGE")

                cleaned_texts.append(markdown)
                pages.append(
                    IRPage(
                        page=page_num,
                        page_kind=PageKind.PHYSICAL,
                        width=width,
                        height=height,
                        rotation=rotation,
                        source_ref=f"{request.source_ref.object_id}-p{page_num}",
                        markdown=markdown,
                        elements=ir_elements,
                        tables=ir_tables,
                        duration_ms=max(0, int((time.perf_counter() - t0) * 1000)),
                        warnings=warnings,
                    )
                )
            except (CredentialIsolationError, Exception):
                failed_pages.append(
                    IRFailedPage(page=page_num, error_code=ErrorCode.PARSE_PAGE_FAILED)
                )

        classifications = merge_page_classifications(request.doc_id, page_classes)
        return ParsedDocumentBody(
            page_count=page_count,
            pages=pages,
            failed_pages=failed_pages,
            classifications=classifications,
            redaction_events=redaction_events,
            language=detect_languages(cleaned_texts),
        )
    finally:
        if plumber_doc is not None:
            plumber_doc.close()
        doc.close()
