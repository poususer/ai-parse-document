"""Native DOCX and XLSX parsers producing logical ir.v1 pages with macro/link blocks."""

from __future__ import annotations

import io
import time
import xml.etree.ElementTree as ET
import zipfile
from typing import Any

import docx
import openpyxl  # type: ignore[import-untyped]
from docx.oxml.ns import qn
from docx.table import Table as DocxTable
from docx.text.paragraph import Paragraph as DocxParagraph
from openpyxl.utils import get_column_letter  # type: ignore[import-untyped]

from apd.contracts import (
    VISUAL_EVIDENCE_CATEGORIES,
    ApdContractError,
    CredentialRedactionEvent,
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
from apd.parsing.common import build_table_html, detect_languages
from apd.parsing.redaction import CredentialCleaner, CredentialIsolationError
from apd.parsing.txt_parser import ParsedDocumentBody

_MAX_OOXML_UNCOMPRESSED_BYTES = 524_288_000
_MAX_OOXML_INFLATION_RATIO = 20.0
_DANGEROUS_FORMULA_PREFIXES = ("=cmd|", "=exec(", "=system(", "=shell(", "=hyperlink(")


def _raise_upload_format(doc_id: str, message: str) -> None:
    raise ApdContractError(
        ErrorCode.UPLOAD_FORMAT,
        message,
        errors=[
            ErrorItem(
                scope=ErrorScope.DOCUMENT,
                ref_id=doc_id,
                code=ErrorCode.UPLOAD_FORMAT,
                retryable=False,
            )
        ],
    )


def _validate_ooxml_zip(
    raw_bytes: bytes,
    *,
    doc_id: str,
    required_prefix: str,
) -> list[str]:
    """Validate OOXML ZIP integrity, reject macros/zip-bombs, and detect external links."""
    if not raw_bytes:
        _raise_upload_format(doc_id, "Empty Office document payload")

    warnings: list[str] = []
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            infos = zf.infolist()
            total_uncompressed = sum(max(0, info.file_size) for info in infos)
            if total_uncompressed > _MAX_OOXML_UNCOMPRESSED_BYTES:
                raise ApdContractError(
                    ErrorCode.UPLOAD_LIMIT,
                    "Office archive uncompressed size exceeds safety limit",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.DOCUMENT,
                            ref_id=doc_id,
                            code=ErrorCode.UPLOAD_LIMIT,
                            retryable=False,
                        )
                    ],
                )
            compressed_size = max(1, len(raw_bytes))
            if (
                total_uncompressed > 1_048_576
                and (total_uncompressed / compressed_size) > _MAX_OOXML_INFLATION_RATIO
            ):
                raise ApdContractError(
                    ErrorCode.UPLOAD_LIMIT,
                    "Office archive inflation ratio exceeds safety limit",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.DOCUMENT,
                            ref_id=doc_id,
                            code=ErrorCode.UPLOAD_LIMIT,
                            retryable=False,
                        )
                    ],
                )

            names = [info.filename for info in infos]
            lowered_names = [n.lower() for n in names]
            if any(
                "vbaproject.bin" in n or (n.endswith(".bin") and "vba" in n)
                for n in lowered_names
            ):
                _raise_upload_format(doc_id, "Macro-enabled Office documents are forbidden")
            if "[content_types].xml" not in lowered_names or not any(
                n.startswith(required_prefix) for n in lowered_names
            ):
                _raise_upload_format(
                    doc_id,
                    f"Missing required OOXML container entries for {required_prefix}",
                )

            # Inspect relationships and Content_Types for macros or external links.
            for info in infos:
                lname = info.filename.lower()
                if lname == "[content_types].xml":
                    ct_bytes = zf.read(info)
                    if b"macroEnabled" in ct_bytes or b"vbaProject" in ct_bytes:
                        _raise_upload_format(doc_id, "Macro-enabled Office content type forbidden")
                elif lname.endswith(".rels"):
                    rels_bytes = zf.read(info)
                    try:
                        root = ET.fromstring(rels_bytes)
                        for elem in root:
                            if (
                                elem.attrib.get("TargetMode", "").lower() == "external"
                                and "EXTERNAL_LINKS_BLOCKED" not in warnings
                            ):
                                warnings.append("EXTERNAL_LINKS_BLOCKED")
                    except ET.ParseError:
                        _raise_upload_format(doc_id, "Corrupt OOXML relationship descriptor")
    except ApdContractError:
        raise
    except zipfile.BadZipFile:
        _raise_upload_format(doc_id, "Invalid OOXML ZIP container")
    return warnings


def _table_to_markdown(cells: list[IRTableCell]) -> str:
    rows_map: dict[int, list[IRTableCell]] = {}
    for cell in cells:
        rows_map.setdefault(cell.row, []).append(cell)
    lines: list[str] = []
    for row_idx in sorted(rows_map):
        row_cells = sorted(rows_map[row_idx], key=lambda c: c.col)
        lines.append("| " + " | ".join(c.text for c in row_cells) + " |")
    return "\n".join(lines)


def _split_paragraph_on_explicit_breaks(para: DocxParagraph) -> list[str]:
    """Split a paragraph into segments separated by explicit `<w:br w:type="page"/>` breaks."""
    segments: list[str] = []
    current_parts: list[str] = []
    saw_break = False
    for child in para._element:
        if child.tag == qn("w:r"):
            for sub in child:
                if sub.tag == qn("w:br") and sub.get(qn("w:type")) == "page":
                    segments.append("".join(current_parts).strip())
                    current_parts = []
                    saw_break = True
                elif sub.tag == qn("w:t") and sub.text:
                    current_parts.append(sub.text)
                elif sub.tag == qn("w:tab"):
                    current_parts.append(" ")
    tail = "".join(current_parts).strip()
    if tail or not segments or saw_break:
        segments.append(tail)
    return segments


def _iter_docx_body_items(
    doc: Any,
) -> list[tuple[str, DocxParagraph | DocxTable]]:
    items: list[tuple[str, DocxParagraph | DocxTable]] = []
    for child in doc.element.body:
        if child.tag == qn("w:p"):
            items.append(("p", DocxParagraph(child, doc)))
        elif child.tag == qn("w:tbl"):
            items.append(("tbl", DocxTable(child, doc)))
    return items


def parse_docx_bytes(
    raw_bytes: bytes,
    request: ParseRequest,
    *,
    cleaner: CredentialCleaner,
) -> ParsedDocumentBody:
    """Parse a DOCX document into logical ir.v1 pages preserving paragraphs and tables."""
    container_warnings = _validate_ooxml_zip(
        raw_bytes,
        doc_id=request.doc_id,
        required_prefix="word/",
    )
    try:
        doc = docx.Document(io.BytesIO(raw_bytes))
    except Exception as exc:
        raise ApdContractError(
            ErrorCode.PARSE_INVALID_IR,
            f"Unable to open DOCX document: {type(exc).__name__}",
            errors=[
                ErrorItem(
                    scope=ErrorScope.DOCUMENT,
                    ref_id=request.doc_id,
                    code=ErrorCode.PARSE_INVALID_IR,
                    retryable=False,
                )
            ],
        ) from exc

    # Build logical page buckets: each bucket holds ("text", kind, text) or ("table", rows).
    logical_buckets: list[list[tuple[str, Any, Any]]] = [[]]
    for kind_tag, obj in _iter_docx_body_items(doc):
        if kind_tag == "p":
            assert isinstance(obj, DocxParagraph)
            if obj.paragraph_format.page_break_before and logical_buckets[-1]:
                logical_buckets.append([])
            style_name = str(obj.style.name or "") if obj.style is not None else ""
            elem_kind = (
                ElementKind.TITLE
                if style_name.lower().startswith(("heading", "title"))
                else ElementKind.TEXT
            )
            segments = _split_paragraph_on_explicit_breaks(obj)
            for seg_idx, seg in enumerate(segments):
                if seg_idx > 0:
                    logical_buckets.append([])
                if seg:
                    logical_buckets[-1].append(("text", elem_kind, seg))
        elif kind_tag == "tbl":
            assert isinstance(obj, DocxTable)
            rows_data = [[cell.text.strip() for cell in row.cells] for row in obj.rows]
            if rows_data:
                logical_buckets[-1].append(("table", ElementKind.TABLE, rows_data))

    if len(logical_buckets) > 1 and not logical_buckets[-1]:
        logical_buckets.pop()

    page_count = len(logical_buckets)
    if request.pages is not None and (
        any(p > page_count for p in request.pages)
        or set(request.pages) != set(range(1, page_count + 1))
    ):
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            "Requested pages do not match DOCX logical page count",
            errors=[
                ErrorItem(
                    scope=ErrorScope.DOCUMENT,
                    ref_id=request.doc_id,
                    code=ErrorCode.REQ_INVALID,
                    retryable=False,
                )
            ],
        )

    pages: list[IRPage] = []
    failed_pages: list[IRFailedPage] = []
    redaction_events: list[CredentialRedactionEvent] = []
    page_classes: list[tuple[int, PageClassificationResult]] = []
    cleaned_texts: list[str] = []
    table_counter = 0

    for page_num, bucket in enumerate(logical_buckets, start=1):
        t0 = time.perf_counter()
        try:
            ir_elements: list[IRElement] = []
            ir_tables: list[IRTable] = []
            md_parts: list[str] = []
            text_redactions = 0
            table_redactions = 0

            for order_idx, (entry_type, elem_kind, payload) in enumerate(bucket, start=1):
                elem_id = f"p{page_num}-e{order_idx}"
                if entry_type == "text":
                    res = cleaner.clean_text(str(payload))
                    text_redactions += res.redaction_count
                    cleaned_txt = res.cleaned_text.strip()
                    if not cleaned_txt:
                        continue
                    ir_elements.append(
                        IRElement(
                            element_id=elem_id,
                            kind=elem_kind,
                            order=len(ir_elements) + 1,
                            bbox=None,
                            text=cleaned_txt,
                            confidence=None,
                        )
                    )
                    md_parts.append(cleaned_txt)
                elif entry_type == "table":
                    raw_rows: list[list[str]] = payload
                    col_count = max((len(r) for r in raw_rows), default=0)
                    if col_count == 0:
                        continue
                    cells: list[IRTableCell] = []
                    for r_idx, row_vals in enumerate(raw_rows):
                        for c_idx in range(col_count):
                            raw_val = row_vals[c_idx] if c_idx < len(row_vals) else ""
                            c_res = cleaner.clean_text(raw_val)
                            table_redactions += c_res.redaction_count
                            cells.append(
                                IRTableCell(
                                    row=r_idx,
                                    col=c_idx,
                                    rowspan=1,
                                    colspan=1,
                                    text=c_res.cleaned_text.strip(),
                                    bbox=None,
                                    confidence=None,
                                )
                            )
                    table_counter += 1
                    table_id = f"t{table_counter}"
                    tbl_md = _table_to_markdown(cells)
                    ir_tables.append(
                        IRTable(
                            element_id=elem_id,
                            table_id=table_id,
                            continued_from=None,
                            html=build_table_html(cells),
                            cells=cells,
                        )
                    )
                    ir_elements.append(
                        IRElement(
                            element_id=elem_id,
                            kind=ElementKind.TABLE,
                            order=len(ir_elements) + 1,
                            bbox=None,
                            text=tbl_md,
                            confidence=None,
                        )
                    )
                    md_parts.append(tbl_md)

            if text_redactions > 0:
                redaction_events.append(
                    cleaner.build_event(
                        doc_id=request.doc_id,
                        redaction_count=text_redactions,
                        page=page_num,
                        target="TEXT",
                    )
                )
            if table_redactions > 0:
                redaction_events.append(
                    cleaner.build_event(
                        doc_id=request.doc_id,
                        redaction_count=table_redactions,
                        page=page_num,
                        target="TABLE",
                    )
                )

            markdown = "\n\n".join(md_parts)
            cls_res = classify_page_text(
                markdown,
                media_type=request.source_ref.media_type,
            )
            page_classes.append((page_num, cls_res))

            if cls_res.category in VISUAL_EVIDENCE_CATEGORIES:
                pages.append(
                    IRPage(
                        page=page_num,
                        page_kind=PageKind.LOGICAL,
                        width=612.0,
                        height=792.0,
                        rotation=0,
                        source_ref=f"{request.source_ref.object_id}-p{page_num}",
                        markdown="",
                        elements=[],
                        tables=[],
                        duration_ms=max(0, int((time.perf_counter() - t0) * 1000)),
                        warnings=["VISUAL_EVIDENCE_ARCHIVED_NO_OCR"],
                    )
                )
                continue

            page_warnings = list(container_warnings)
            if ir_elements:
                page_warnings.append("LOGICAL_PAGE_NO_BBOX")
            else:
                page_warnings.append("BLANK_PAGE")

            cleaned_texts.append(markdown)
            pages.append(
                IRPage(
                    page=page_num,
                    page_kind=PageKind.LOGICAL,
                    width=612.0,
                    height=792.0,
                    rotation=0,
                    source_ref=f"{request.source_ref.object_id}-p{page_num}",
                    markdown=markdown,
                    elements=ir_elements,
                    tables=ir_tables,
                    duration_ms=max(0, int((time.perf_counter() - t0) * 1000)),
                    warnings=list(dict.fromkeys(page_warnings)),
                )
            )
        except (CredentialIsolationError, Exception):
            failed_pages.append(
                IRFailedPage(page=page_num, error_code=ErrorCode.PARSE_PAGE_FAILED)
            )

    return ParsedDocumentBody(
        page_count=page_count,
        pages=pages,
        failed_pages=failed_pages,
        classifications=merge_page_classifications(request.doc_id, page_classes),
        redaction_events=redaction_events,
        language=detect_languages(cleaned_texts),
    )


def _sanitize_xlsx_cell_value(raw_val: Any) -> tuple[str, bool, bool]:
    """Convert cell value to string without evaluating untrusted formulas.

    Returns `(text_value, formula_unevaluated, dangerous_formula_blocked)`.
    """
    if raw_val is None:
        return "", False, False
    txt = str(raw_val).strip()
    if not txt:
        return "", False, False
    if txt.startswith("="):
        lowered = txt.lower()
        if any(lowered.startswith(prefix) for prefix in _DANGEROUS_FORMULA_PREFIXES):
            return "[FORMULA_BLOCKED]", True, True
        return txt, True, False
    return txt, False, False


def parse_xlsx_bytes(
    raw_bytes: bytes,
    request: ParseRequest,
    *,
    cleaner: CredentialCleaner,
) -> ParsedDocumentBody:
    """Parse an XLSX workbook into per-sheet logical ir.v1 pages without formula execution."""
    container_warnings = _validate_ooxml_zip(
        raw_bytes,
        doc_id=request.doc_id,
        required_prefix="xl/",
    )
    try:
        wb = openpyxl.load_workbook(
            io.BytesIO(raw_bytes),
            data_only=False,
            read_only=True,
        )
    except Exception as exc:
        raise ApdContractError(
            ErrorCode.PARSE_INVALID_IR,
            f"Unable to open XLSX workbook: {type(exc).__name__}",
            errors=[
                ErrorItem(
                    scope=ErrorScope.DOCUMENT,
                    ref_id=request.doc_id,
                    code=ErrorCode.PARSE_INVALID_IR,
                    retryable=False,
                )
            ],
        ) from exc

    try:
        sheet_names = list(wb.sheetnames)
        if not sheet_names:
            raise ApdContractError(
                ErrorCode.PARSE_INVALID_IR,
                "XLSX workbook has zero worksheets",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.DOCUMENT,
                        ref_id=request.doc_id,
                        code=ErrorCode.PARSE_INVALID_IR,
                        retryable=False,
                    )
                ],
            )
        page_count = len(sheet_names)
        if request.pages is not None and (
            any(p > page_count for p in request.pages)
            or set(request.pages) != set(range(1, page_count + 1))
        ):
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                "Requested pages do not match XLSX worksheet count",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.DOCUMENT,
                        ref_id=request.doc_id,
                        code=ErrorCode.REQ_INVALID,
                        retryable=False,
                    )
                ],
            )

        pages: list[IRPage] = []
        failed_pages: list[IRFailedPage] = []
        redaction_events: list[CredentialRedactionEvent] = []
        page_classes: list[tuple[int, PageClassificationResult]] = []
        cleaned_texts: list[str] = []

        for page_num, sheet_name in enumerate(sheet_names, start=1):
            t0 = time.perf_counter()
            try:
                ws = wb[sheet_name]
                page_warnings = list(container_warnings)
                title_res = cleaner.clean_text(sheet_name)
                text_redactions = title_res.redaction_count
                table_redactions = 0
                formula_seen = False
                formula_blocked = False

                non_empty_rows: list[tuple[int, list[tuple[int, str, str]]]] = []
                max_col = 0
                for r_idx, row_vals in enumerate(ws.iter_rows(values_only=True), start=1):
                    row_cells: list[tuple[int, str, str]] = []
                    for c_idx, val in enumerate(row_vals, start=1):
                        raw_str, is_formula, is_blocked = _sanitize_xlsx_cell_value(val)
                        if is_formula:
                            formula_seen = True
                        if is_blocked:
                            formula_blocked = True
                        if raw_str:
                            c_res = cleaner.clean_text(raw_str)
                            table_redactions += c_res.redaction_count
                            cleaned_cell = c_res.cleaned_text.strip()
                            if cleaned_cell:
                                coord = f"{get_column_letter(c_idx)}{r_idx}"
                                row_cells.append((c_idx, coord, cleaned_cell))
                                max_col = max(max_col, c_idx)
                    if row_cells:
                        non_empty_rows.append((r_idx, row_cells))

                if formula_seen:
                    page_warnings.append("FORMULA_NOT_EVALUATED")
                if formula_blocked:
                    page_warnings.append("DANGEROUS_FORMULA_BLOCKED")

                ir_elements: list[IRElement] = []
                ir_tables: list[IRTable] = []
                md_parts: list[str] = []

                if not non_empty_rows:
                    page_warnings.append("EMPTY_SHEET")
                    page_classes.append(
                        (page_num, PageClassificationResult(category=None, confidence=None))
                    )
                    pages.append(
                        IRPage(
                            page=page_num,
                            page_kind=PageKind.LOGICAL,
                            width=612.0,
                            height=792.0,
                            rotation=0,
                            source_ref=f"{request.source_ref.object_id}-sheet{page_num}",
                            markdown="",
                            elements=[],
                            tables=[],
                            duration_ms=max(0, int((time.perf_counter() - t0) * 1000)),
                            warnings=list(dict.fromkeys(page_warnings)),
                        )
                    )
                    continue

                sheet_title_elem = IRElement(
                    element_id=f"p{page_num}-sheet-title",
                    kind=ElementKind.TITLE,
                    order=1,
                    bbox=None,
                    text=f"Sheet: {title_res.cleaned_text.strip()}",
                    confidence=None,
                )
                ir_elements.append(sheet_title_elem)
                md_parts.append(sheet_title_elem.text)

                table_cells: list[IRTableCell] = []
                for rel_r, (_excel_r, row_cells) in enumerate(non_empty_rows):
                    cell_by_col = {c_idx: val for c_idx, _coord, val in row_cells}
                    for c_idx in range(1, max_col + 1):
                        table_cells.append(
                            IRTableCell(
                                row=rel_r,
                                col=c_idx - 1,
                                rowspan=1,
                                colspan=1,
                                text=cell_by_col.get(c_idx, ""),
                                bbox=None,
                                confidence=None,
                            )
                        )

                tbl_elem_id = f"p{page_num}-t1-elem"
                tbl_md = _table_to_markdown(table_cells)
                ir_tables.append(
                    IRTable(
                        element_id=tbl_elem_id,
                        table_id=f"t{page_num}",
                        continued_from=None,
                        html=build_table_html(table_cells),
                        cells=table_cells,
                    )
                )
                ir_elements.append(
                    IRElement(
                        element_id=tbl_elem_id,
                        kind=ElementKind.TABLE,
                        order=2,
                        bbox=None,
                        text=tbl_md,
                        confidence=None,
                    )
                )
                md_parts.append(tbl_md)

                # Emit deterministic coordinate-anchored row elements so downstream extraction
                # can reference exact cell coordinates (e.g. p1-A1-B1) and key-value pairs.
                for _excel_r, row_cells in non_empty_rows:
                    if len(row_cells) == 2:
                        (_, coord_k, val_k), (_, coord_v, val_v) = row_cells
                        elem_id = f"p{page_num}-{coord_k}-{coord_v}"
                        row_text = f"{val_k}: {val_v}"
                    elif len(row_cells) == 1:
                        _, coord, val = row_cells[0]
                        elem_id = f"p{page_num}-{coord}"
                        row_text = val
                    else:
                        coords_tag = "-".join(c for _, c, _ in row_cells)
                        elem_id = f"p{page_num}-{coords_tag}"
                        row_text = " | ".join(f"[{c}] {v}" for _, c, v in row_cells)

                    ir_elements.append(
                        IRElement(
                            element_id=elem_id,
                            kind=ElementKind.TEXT,
                            order=len(ir_elements) + 1,
                            bbox=None,
                            text=row_text,
                            confidence=None,
                        )
                    )

                if text_redactions > 0:
                    redaction_events.append(
                        cleaner.build_event(
                            doc_id=request.doc_id,
                            redaction_count=text_redactions,
                            page=page_num,
                            target="TEXT",
                        )
                    )
                if table_redactions > 0:
                    redaction_events.append(
                        cleaner.build_event(
                            doc_id=request.doc_id,
                            redaction_count=table_redactions,
                            page=page_num,
                            target="TABLE",
                        )
                    )

                # Classify using the row text lines as well so key-value sheets match cleanly.
                classify_input = "\n".join(elem.text for elem in ir_elements)
                cls_res = classify_page_text(
                    classify_input,
                    media_type=request.source_ref.media_type,
                )
                page_classes.append((page_num, cls_res))

                if cls_res.category in VISUAL_EVIDENCE_CATEGORIES:
                    pages.append(
                        IRPage(
                            page=page_num,
                            page_kind=PageKind.LOGICAL,
                            width=612.0,
                            height=792.0,
                            rotation=0,
                            source_ref=f"{request.source_ref.object_id}-sheet{page_num}",
                            markdown="",
                            elements=[],
                            tables=[],
                            duration_ms=max(0, int((time.perf_counter() - t0) * 1000)),
                            warnings=["VISUAL_EVIDENCE_ARCHIVED_NO_OCR"],
                        )
                    )
                    continue

                page_warnings.append("LOGICAL_PAGE_NO_BBOX")
                markdown = "\n\n".join(md_parts)
                cleaned_texts.append(classify_input)
                pages.append(
                    IRPage(
                        page=page_num,
                        page_kind=PageKind.LOGICAL,
                        width=612.0,
                        height=792.0,
                        rotation=0,
                        source_ref=f"{request.source_ref.object_id}-sheet{page_num}",
                        markdown=markdown,
                        elements=ir_elements,
                        tables=ir_tables,
                        duration_ms=max(0, int((time.perf_counter() - t0) * 1000)),
                        warnings=list(dict.fromkeys(page_warnings)),
                    )
                )
            except (CredentialIsolationError, Exception):
                failed_pages.append(
                    IRFailedPage(page=page_num, error_code=ErrorCode.PARSE_PAGE_FAILED)
                )

        return ParsedDocumentBody(
            page_count=page_count,
            pages=pages,
            failed_pages=failed_pages,
            classifications=merge_page_classifications(request.doc_id, page_classes),
            redaction_events=redaction_events,
            language=detect_languages(cleaned_texts),
        )
    finally:
        wb.close()
