"""Native UTF-8 / charset-verified TXT parser producing logical ir.v1 pages."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass

from charset_normalizer import from_bytes

from apd.contracts import (
    VISUAL_EVIDENCE_CATEGORIES,
    ApdContractError,
    CredentialRedactionEvent,
    DocumentCategory,
    DocumentClassification,
    ElementKind,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    IRElement,
    IRFailedPage,
    IRPage,
    PageKind,
    ParseRequest,
)
from apd.parsing.classifier import (
    PageClassificationResult,
    classify_page_text,
    merge_page_classifications,
)
from apd.parsing.common import detect_languages
from apd.parsing.redaction import CredentialCleaner, CredentialIsolationError

_EMAIL_LINE_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE_LINE_RE = re.compile(r"(?:\+?\d[\d\s().-]{6,}\d)")


@dataclass(frozen=True)
class ParsedDocumentBody:
    """Intermediate parsed pages, failed pages, classifications, redactions, and languages."""

    page_count: int
    pages: list[IRPage]
    failed_pages: list[IRFailedPage]
    classifications: list[DocumentClassification]
    redaction_events: list[CredentialRedactionEvent]
    language: list[str]


def _decode_txt_bytes(raw_bytes: bytes, doc_id: str) -> str:
    if b"\x00" in raw_bytes:
        raise ApdContractError(
            ErrorCode.UPLOAD_FORMAT,
            "Binary null bytes detected in text/plain document",
            errors=[
                ErrorItem(
                    scope=ErrorScope.DOCUMENT,
                    ref_id=doc_id,
                    code=ErrorCode.UPLOAD_FORMAT,
                    retryable=False,
                )
            ],
        )
    try:
        return raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        best = from_bytes(raw_bytes).best()
        if best is None or best.encoding is None:
            raise ApdContractError(
                ErrorCode.UPLOAD_FORMAT,
                "Unable to decode text/plain document encoding",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.DOCUMENT,
                        ref_id=doc_id,
                        code=ErrorCode.UPLOAD_FORMAT,
                        retryable=False,
                    )
                ],
            ) from None
        return str(best)


def _split_logical_pages(text: str) -> list[str]:
    if not text:
        return [""]
    chunks = text.split("\f")
    if len(chunks) > 1 and chunks[-1] == "":
        chunks.pop()
    return chunks


def _retain_contact_lines(text: str) -> str:
    lines = [line for line in text.splitlines() if line.strip()]
    contact_lines = [
        line
        for line in lines
        if _EMAIL_LINE_RE.search(line) or _PHONE_LINE_RE.search(line)
    ]
    return "\n".join(contact_lines) if contact_lines else text


def parse_txt_bytes(
    raw_bytes: bytes,
    request: ParseRequest,
    *,
    cleaner: CredentialCleaner,
) -> ParsedDocumentBody:
    """Parse a text/plain document into logical IR pages with credential cleaning."""
    decoded = _decode_txt_bytes(raw_bytes, request.doc_id)
    raw_pages = _split_logical_pages(decoded)
    page_count = len(raw_pages)

    if request.pages is not None and (
        any(p > page_count for p in request.pages)
        or set(request.pages) != set(range(1, page_count + 1))
    ):
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                "Requested pages do not match document page count",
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

    for page_num, page_text in enumerate(raw_pages, start=1):
        t0 = time.perf_counter()
        try:
            clean_res = cleaner.clean_text(page_text)
        except CredentialIsolationError:
            failed_pages.append(
                IRFailedPage(page=page_num, error_code=ErrorCode.PARSE_PAGE_FAILED)
            )
            continue

        if clean_res.redaction_count > 0:
            redaction_events.append(
                cleaner.build_event(
                    doc_id=request.doc_id,
                    redaction_count=clean_res.redaction_count,
                    page=page_num,
                    target="TEXT",
                )
            )

        cls_result = classify_page_text(clean_res.cleaned_text, media_type="text/plain")
        page_classes.append((page_num, cls_result))

        if cls_result.category in VISUAL_EVIDENCE_CATEGORIES:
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

        effective_text = clean_res.cleaned_text
        if cls_result.category == DocumentCategory.CLIENT_TEXT_CONTACT:
            effective_text = _retain_contact_lines(effective_text)

        lines = [line.strip() for line in effective_text.splitlines() if line.strip()]
        elements: list[IRElement] = []
        for idx, line in enumerate(lines, start=1):
            elements.append(
                IRElement(
                    element_id=f"p{page_num}-e{idx}",
                    kind=ElementKind.TEXT,
                    order=idx,
                    bbox=None,
                    text=line,
                    confidence=None,
                )
            )

        markdown = "\n".join(lines)
        cleaned_texts.append(markdown)
        warnings = ["LOGICAL_PAGE_NO_BBOX"] if lines else ["BLANK_PAGE"]
        pages.append(
            IRPage(
                page=page_num,
                page_kind=PageKind.LOGICAL,
                width=612.0,
                height=792.0,
                rotation=0,
                source_ref=f"{request.source_ref.object_id}-p{page_num}",
                markdown=markdown,
                elements=elements,
                tables=[],
                duration_ms=max(0, int((time.perf_counter() - t0) * 1000)),
                warnings=warnings,
            )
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
