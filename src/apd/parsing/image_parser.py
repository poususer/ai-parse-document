"""Image parser (PNG/JPG) with pre-OCR visual evidence gate and OCR/decoder fallback."""

from __future__ import annotations

import io
import time
from typing import Any, Literal, Protocol, runtime_checkable

from PIL import ExifTags, Image, ImageOps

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
    PageKind,
    ParseRequest,
)
from apd.parsing.classifier import (
    PageClassificationResult,
    classify_page_text,
    merge_page_classifications,
    pre_classify_image_metadata,
)
from apd.parsing.common import (
    ImagePreClassifier,
    OcrBackend,
    ParsedOcrPage,
    detect_languages,
    filter_dl_back_return_address,
    parse_and_verify_td3_mrz,
)
from apd.parsing.redaction import CredentialCleaner, CredentialIsolationError
from apd.parsing.txt_parser import ParsedDocumentBody

_MAX_IMAGE_PIXELS = 50_000_000

_EXIF_ORIENTATION_TO_ROTATION: dict[int, Literal[0, 90, 180, 270]] = {
    1: 0,
    3: 180,
    6: 90,
    8: 270,
}


@runtime_checkable
class SpecializedDecoder(Protocol):
    """Optional pluggable decoder for passport MRZ or driver license PDF417."""

    def decode(self, image_bytes: bytes, *, category: DocumentCategory) -> ParsedOcrPage | None:
        """Attempt specialized decoding; return None on failure to trigger OCR fallback."""
        ...


def _extract_exif_dict(img: Image.Image) -> dict[str, Any]:
    exif_raw = img.getexif()
    if not exif_raw:
        return {}
    out: dict[str, Any] = {}
    for tag_id, value in exif_raw.items():
        tag_name = ExifTags.TAGS.get(tag_id, str(tag_id))
        out[str(tag_name)] = value
    return out


def parse_image_bytes(
    raw_bytes: bytes,
    request: ParseRequest,
    *,
    cleaner: CredentialCleaner,
    ocr_backend: OcrBackend | None = None,
    image_pre_classifier: ImagePreClassifier | None = None,
    specialized_decoder: SpecializedDecoder | None = None,
) -> ParsedDocumentBody:
    """Parse a PNG/JPG image, skipping OCR completely for visual evidence categories."""
    t0 = time.perf_counter()
    old_max_pixels = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = _MAX_IMAGE_PIXELS
    try:
        try:
            with Image.open(io.BytesIO(raw_bytes)) as opened:
                fmt = (opened.format or "").upper()
                if fmt not in {"PNG", "JPEG"}:
                    raise ApdContractError(
                        ErrorCode.UPLOAD_FORMAT,
                        f"Unsupported image format: {fmt or 'UNKNOWN'}",
                        errors=[
                            ErrorItem(
                                scope=ErrorScope.DOCUMENT,
                                ref_id=request.doc_id,
                                code=ErrorCode.UPLOAD_FORMAT,
                                retryable=False,
                            )
                        ],
                    )
                info_dict = dict(opened.info)
                exif_dict = _extract_exif_dict(opened)
                orientation_val = int(opened.getexif().get(274, 1) or 1)
                rotation = _EXIF_ORIENTATION_TO_ROTATION.get(orientation_val, 0)
                transposed = ImageOps.exif_transpose(opened)
                width = float(transposed.width)
                height = float(transposed.height)
                if width <= 0.0 or height <= 0.0 or (width * height) > _MAX_IMAGE_PIXELS:
                    raise ApdContractError(
                        ErrorCode.UPLOAD_LIMIT,
                        "Image dimensions out of allowed bounds",
                        errors=[
                            ErrorItem(
                                scope=ErrorScope.DOCUMENT,
                                ref_id=request.doc_id,
                                code=ErrorCode.UPLOAD_LIMIT,
                                retryable=False,
                            )
                        ],
                    )
                buf = io.BytesIO()
                transposed.save(buf, format="PNG")
                upright_png = buf.getvalue()
        except ApdContractError:
            raise
        except Image.DecompressionBombError as exc:
            raise ApdContractError(
                ErrorCode.UPLOAD_LIMIT,
                "Image exceeds maximum pixel limit",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.DOCUMENT,
                        ref_id=request.doc_id,
                        code=ErrorCode.UPLOAD_LIMIT,
                        retryable=False,
                    )
                ],
            ) from exc
        except Exception as exc:
            raise ApdContractError(
                ErrorCode.UPLOAD_FORMAT,
                f"Invalid image payload: {type(exc).__name__}",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.DOCUMENT,
                        ref_id=request.doc_id,
                        code=ErrorCode.UPLOAD_FORMAT,
                        retryable=False,
                    )
                ],
            ) from exc
    finally:
        Image.MAX_IMAGE_PIXELS = old_max_pixels

    if request.pages is not None and request.pages != [1]:
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            "Image documents only contain page 1",
            errors=[
                ErrorItem(
                    scope=ErrorScope.DOCUMENT,
                    ref_id=request.doc_id,
                    code=ErrorCode.REQ_INVALID,
                    retryable=False,
                )
            ],
        )

    pre_cls: PageClassificationResult | None = None
    if image_pre_classifier is not None:
        pre_cls = image_pre_classifier.classify(
            raw_bytes,
            source_ref=request.source_ref,
            page=1,
        )
    if pre_cls is None:
        pre_cls = pre_classify_image_metadata(info_dict, exif_dict)

    # Visual evidence gate: skip OCR, text extraction, and specialized decoders entirely.
    if pre_cls is not None and pre_cls.category in VISUAL_EVIDENCE_CATEGORIES:
        return ParsedDocumentBody(
            page_count=1,
            pages=[
                IRPage(
                    page=1,
                    page_kind=PageKind.PHYSICAL,
                    width=width,
                    height=height,
                    rotation=rotation,
                    source_ref=f"{request.source_ref.object_id}-p1",
                    markdown="",
                    elements=[],
                    tables=[],
                    duration_ms=max(0, int((time.perf_counter() - t0) * 1000)),
                    warnings=["VISUAL_EVIDENCE_ARCHIVED_NO_OCR"],
                )
            ],
            failed_pages=[],
            classifications=merge_page_classifications(request.doc_id, [(1, pre_cls)]),
            redaction_events=[],
            language=[],
        )

    category_hint = pre_cls.category if pre_cls is not None else None
    warnings: list[str] = []
    ocr_page: ParsedOcrPage | None = None

    if specialized_decoder is not None and category_hint in {
        DocumentCategory.PERSONAL_ID_PASSPORT,
        DocumentCategory.PERSONAL_ID_DL_BACK,
    }:
        try:
            ocr_page = specialized_decoder.decode(upright_png, category=category_hint)
        except Exception:
            ocr_page = None
        if ocr_page is not None and category_hint == DocumentCategory.PERSONAL_ID_PASSPORT:
            mrz_lines = [
                el.text.strip()
                for el in ocr_page.elements
                if len(el.text.strip()) == 44
            ]
            if len(mrz_lines) >= 2:
                mrz_check = parse_and_verify_td3_mrz(mrz_lines[-2], mrz_lines[-1])
                if mrz_check is None or not mrz_check.valid_check_digits:
                    warnings.append("MRZ_CHECK_DIGIT_INVALID")
                    ocr_page = None
        if ocr_page is None:
            fallback_warn = (
                "MRZ_FALLBACK_TO_OCR"
                if category_hint == DocumentCategory.PERSONAL_ID_PASSPORT
                else "PDF417_FALLBACK_TO_OCR"
            )
            warnings.append(fallback_warn)

    if ocr_page is None:
        if ocr_backend is None:
            return ParsedDocumentBody(
                page_count=1,
                pages=[],
                failed_pages=[IRFailedPage(page=1, error_code=ErrorCode.PARSE_PAGE_FAILED)],
                classifications=[],
                redaction_events=[],
                language=[],
            )
        try:
            ocr_page = ocr_backend.extract_page(
                upright_png,
                page=1,
                category_hint=category_hint,
            )
        except Exception:
            return ParsedDocumentBody(
                page_count=1,
                pages=[],
                failed_pages=[IRFailedPage(page=1, error_code=ErrorCode.PARSE_PAGE_FAILED)],
                classifications=[],
                redaction_events=[],
                language=[],
            )

    warnings.extend(ocr_page.warnings)

    cleaned_entries: list[
        tuple[tuple[float, float, float, float] | None, ElementKind, str, float | None]
    ] = []
    redaction_hits = 0

    try:
        for elem in ocr_page.elements:
            res = cleaner.clean_text(elem.text)
            redaction_hits += res.redaction_count
            if res.cleaned_text.strip():
                cleaned_entries.append(
                    (elem.bbox, elem.kind, res.cleaned_text.strip(), elem.confidence)
                )
    except CredentialIsolationError:
        return ParsedDocumentBody(
            page_count=1,
            pages=[],
            failed_pages=[IRFailedPage(page=1, error_code=ErrorCode.PARSE_PAGE_FAILED)],
            classifications=[],
            redaction_events=[],
            language=[],
        )

    redaction_events: list[CredentialRedactionEvent] = []
    if redaction_hits > 0:
        redaction_events.append(
            cleaner.build_event(
                doc_id=request.doc_id,
                redaction_count=redaction_hits,
                page=1,
                target="TEXT",
            )
        )

    markdown = "\n".join(item[2] for item in cleaned_entries)
    final_cls = (
        pre_cls
        if pre_cls is not None and pre_cls.category is not None
        else classify_page_text(markdown, media_type=request.source_ref.media_type)
    )

    if final_cls.category in VISUAL_EVIDENCE_CATEGORIES:
        return ParsedDocumentBody(
            page_count=1,
            pages=[
                IRPage(
                    page=1,
                    page_kind=PageKind.PHYSICAL,
                    width=width,
                    height=height,
                    rotation=rotation,
                    source_ref=f"{request.source_ref.object_id}-p1",
                    markdown="",
                    elements=[],
                    tables=[],
                    duration_ms=max(0, int((time.perf_counter() - t0) * 1000)),
                    warnings=["VISUAL_EVIDENCE_ARCHIVED_NO_OCR"],
                )
            ],
            failed_pages=[],
            classifications=merge_page_classifications(request.doc_id, [(1, final_cls)]),
            redaction_events=redaction_events,
            language=[],
        )

    if final_cls.category == DocumentCategory.PERSONAL_ID_DL_BACK:
        filtered_entries = []
        dl_filtered = False
        for bbox, kind, text, conf in cleaned_entries:
            filtered_text, hit = filter_dl_back_return_address(text)
            if hit:
                dl_filtered = True
            filtered_entries.append((bbox, kind, filtered_text, conf))
        cleaned_entries = filtered_entries
        markdown = "\n".join(item[2] for item in cleaned_entries)
        if dl_filtered:
            warnings.append("DL_BACK_RETURN_ADDRESS_EXCLUDED")

    if final_cls.category == DocumentCategory.PERSONAL_ID_PASSPORT:
        lines = [line.strip() for line in markdown.splitlines() if len(line.strip()) == 44]
        if len(lines) >= 2:
            mrz = parse_and_verify_td3_mrz(lines[-2], lines[-1])
            if mrz is not None and not mrz.valid_check_digits:
                warnings.append("MRZ_CHECK_DIGIT_INVALID")

    elements = [
        IRElement(
            element_id=f"p1-e{idx}",
            kind=kind,
            order=idx,
            bbox=bbox,
            text=txt,
            confidence=conf,
        )
        for idx, (bbox, kind, txt, conf) in enumerate(cleaned_entries, start=1)
    ]

    return ParsedDocumentBody(
        page_count=1,
        pages=[
            IRPage(
                page=1,
                page_kind=PageKind.PHYSICAL,
                width=width,
                height=height,
                rotation=rotation,
                source_ref=f"{request.source_ref.object_id}-p1",
                markdown=markdown,
                elements=elements,
                tables=[],
                duration_ms=max(0, int((time.perf_counter() - t0) * 1000)),
                warnings=list(dict.fromkeys(warnings)),
            )
        ],
        failed_pages=[],
        classifications=merge_page_classifications(request.doc_id, [(1, final_cls)]),
        redaction_events=redaction_events,
        language=detect_languages([markdown]) if markdown else [],
    )
