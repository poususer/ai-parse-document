"""Server-side per-page raster preview rendering, safe degradation, and watermarking."""

from __future__ import annotations

import hashlib
import io
import textwrap
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

import pypdfium2 as pdfium  # type: ignore[import-untyped]
from PIL import Image, ImageDraw, ImageFont, ImageOps, UnidentifiedImageError

from apd.contracts import (
    ApdContractError,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    ParseRequest,
    ParseRoute,
    SensitivityLevel,
    SourceRef,
)
from apd.parsing.office_parser import parse_docx_bytes, parse_xlsx_bytes
from apd.parsing.redaction import CredentialCleaner, CredentialIsolationError
from apd.parsing.txt_parser import ParsedDocumentBody, parse_txt_bytes

DEFAULT_PREVIEW_DPI = 150
MIN_PREVIEW_DPI = 72
MAX_PREVIEW_DPI = 300
SUPPORTED_PREVIEW_FORMATS: tuple[str, ...] = ("png", "jpeg")

_DOCX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_PDFIUM_LOCK = threading.Lock()
_IMAGE_MEDIA_TYPES: frozenset[str] = frozenset({"image/png", "image/jpeg", "image/jpg"})
_TEXT_OR_OFFICE_MEDIA_TYPES: frozenset[str] = frozenset(
    {"text/plain", _DOCX_MEDIA_TYPE, _XLSX_MEDIA_TYPE}
)

_MAX_IMAGE_PIXELS = 25_000_000
_DEGRADED_LINES_PER_PAGE = 42
_DEGRADED_WRAP_WIDTH = 84
_MAX_DEGRADED_PAGES = 100

PreviewRenderMode = Literal["PDF_RASTER", "IMAGE_RASTER", "TEXT_DEGRADED", "UNSUPPORTED"]


@dataclass(frozen=True)
class PreviewPageMeta:
    """Pixel dimensions of a single previewable page at default DPI."""

    page: int
    width: int
    height: int


@dataclass(frozen=True)
class PreviewInspectionResult:
    """Preview capability and page metadata for a filled PDF or uploaded source document."""

    preview_supported: bool
    render_mode: PreviewRenderMode
    page_count: int | None
    pages: list[PreviewPageMeta]
    unsupported_reason: str | None = None


@dataclass(frozen=True)
class RenderedPreviewPage:
    """Watermarked single-page raster image bytes and metadata."""

    image_bytes: bytes
    media_type: str
    width: int
    height: int
    page: int
    page_count: int
    render_mode: PreviewRenderMode
    watermark_text: str


def validate_preview_params(
    *,
    page: int,
    dpi: int,
    fmt: str,
) -> tuple[int, str]:
    """Validate page, dpi, and output raster format parameters."""
    if page < 1:
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            "page must be >= 1",
            errors=[
                ErrorItem(
                    scope=ErrorScope.PAGE,
                    ref_id=str(page),
                    code=ErrorCode.REQ_INVALID,
                    retryable=False,
                )
            ],
        )
    if dpi < MIN_PREVIEW_DPI or dpi > MAX_PREVIEW_DPI:
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            f"dpi must be between {MIN_PREVIEW_DPI} and {MAX_PREVIEW_DPI}",
            errors=[
                ErrorItem(
                    scope=ErrorScope.REQUEST,
                    ref_id="dpi",
                    code=ErrorCode.REQ_INVALID,
                    retryable=False,
                )
            ],
        )
    fmt_norm = fmt.strip().lower()
    if fmt_norm == "jpg":
        fmt_norm = "jpeg"
    if fmt_norm not in SUPPORTED_PREVIEW_FORMATS:
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            "format must be one of: png, jpeg",
            errors=[
                ErrorItem(
                    scope=ErrorScope.REQUEST,
                    ref_id="format",
                    code=ErrorCode.REQ_INVALID,
                    retryable=False,
                )
            ],
        )
    return dpi, fmt_norm


def _doc_error(
    code: ErrorCode,
    resource_id: str,
    message: str,
    *,
    page: int | None = None,
) -> ApdContractError:
    return ApdContractError(
        code,
        message,
        errors=[
            ErrorItem(
                scope=ErrorScope.DOCUMENT if page is None else ErrorScope.PAGE,
                ref_id=resource_id,
                code=code,
                retryable=False,
                page=page,
            )
        ],
    )


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def burn_preview_watermark(
    image: Image.Image,
    *,
    user_label: str,
    resource_id: str,
    timestamp: datetime | None = None,
) -> tuple[Image.Image, str]:
    """Burn a semi-transparent anti-leakage watermark (user + UTC time + resource ID)."""
    ts = (timestamp or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    clean_user = user_label.strip() or "unknown"
    wm_text = f"CONFIDENTIAL | {clean_user} | {ts} | {resource_id}"

    base_rgba = image.convert("RGBA")
    width, height = base_rgba.size
    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))

    font_size = max(11, min(26, width // 44))
    font = _load_font(font_size)

    probe_draw = ImageDraw.Draw(overlay)
    bbox = probe_draw.textbbox((0, 0), wm_text, font=font)
    text_w = max(1, int(bbox[2] - bbox[0]))
    text_h = max(1, int(bbox[3] - bbox[1]))

    pad = 12
    tile = Image.new("RGBA", (text_w + pad * 2, text_h + pad * 2), (0, 0, 0, 0))
    tile_draw = ImageDraw.Draw(tile)
    tile_draw.text((pad, pad), wm_text, font=font, fill=(168, 28, 28, 84))
    rotated = tile.rotate(30, expand=True, resample=Image.Resampling.BICUBIC)

    step_x = max(rotated.width + 48, width // 2)
    step_y = max(rotated.height + 64, height // 4)
    for row_idx, y in enumerate(range(-rotated.height // 3, height, step_y)):
        x_offset = (step_x // 2) if (row_idx % 2 == 1) else 0
        for x in range(-rotated.width // 3 + x_offset, width, step_x):
            overlay.alpha_composite(rotated, dest=(x, y))

    # Ensure even small images receive a centered diagonal stamp + upright footer strip.
    center_x = max(0, (width - rotated.width) // 2)
    center_y = max(0, (height - rotated.height) // 2)
    overlay.alpha_composite(rotated, dest=(center_x, center_y))

    if height >= 48 and width >= 120:
        footer_font = _load_font(max(10, min(16, font_size - 2)))
        f_bbox = probe_draw.textbbox((0, 0), wm_text, font=footer_font)
        f_h = max(10, int(f_bbox[3] - f_bbox[1]))
        bar_y = max(0, height - f_h - 12)
        probe_draw.rectangle(
            [(0, bar_y), (width, height)],
            fill=(245, 245, 248, 128),
        )
        probe_draw.text((12, bar_y + 5), wm_text, font=footer_font, fill=(120, 24, 24, 150))

    composited = Image.alpha_composite(base_rgba, overlay)
    return composited, wm_text


def _encode_pil_image(image: Image.Image, fmt: str) -> bytes:
    buf = io.BytesIO()
    if fmt == "jpeg":
        rgb = Image.new("RGB", image.size, (255, 255, 255))
        if image.mode == "RGBA":
            rgb.paste(image, mask=image.getchannel("A"))
        else:
            rgb.paste(image.convert("RGB"))
        rgb.save(buf, format="JPEG", quality=90, optimize=True)
    else:
        # Lossless, interactive previews. Exhaustive compression stalls page turns.
        image.save(buf, format="PNG", compress_level=5)
    return buf.getvalue()


def _parse_text_or_office_pages(
    raw_bytes: bytes,
    *,
    media_type: str,
    resource_id: str,
    sensitivity: SensitivityLevel,
) -> list[list[str]]:
    """Safely extract wrapped logical text pages for TXT/DOCX/XLSX preview degradation."""
    digest = hashlib.sha256(raw_bytes).hexdigest()
    src_ref = SourceRef(
        object_id=resource_id,
        version_id="v1",
        sha256=digest,
        media_type=media_type,
        sensitivity_level=sensitivity,
        doc_id=resource_id,
        size_bytes=len(raw_bytes),
    )
    req = ParseRequest(
        doc_id=resource_id,
        source_ref=src_ref,
        route=ParseRoute.LOCAL,
        parser_version="preview@1",
    )
    cleaner = CredentialCleaner()
    try:
        body: ParsedDocumentBody
        if media_type == "text/plain":
            body = parse_txt_bytes(raw_bytes, req, cleaner=cleaner)
        elif media_type == _DOCX_MEDIA_TYPE:
            body = parse_docx_bytes(raw_bytes, req, cleaner=cleaner)
        elif media_type == _XLSX_MEDIA_TYPE:
            body = parse_xlsx_bytes(raw_bytes, req, cleaner=cleaner)
        else:
            raise _doc_error(
                ErrorCode.UPLOAD_FORMAT,
                resource_id,
                f"Unsupported media_type for text preview: {media_type!r}",
            )
    except CredentialIsolationError as exc:
        raise _doc_error(
            ErrorCode.POLICY_EGRESS_DENIED,
            resource_id,
            f"Credential isolation blocked preview rendering: {exc}",
        ) from exc

    rendered_pages: list[list[str]] = []
    for ir_page in body.pages:
        raw_lines = (ir_page.markdown or "").splitlines() or [""]
        wrapped: list[str] = []
        for line in raw_lines:
            if not line:
                wrapped.append("")
                continue
            chunks = textwrap.wrap(
                line,
                width=_DEGRADED_WRAP_WIDTH,
                replace_whitespace=False,
                drop_whitespace=False,
            )
            wrapped.extend(chunks or [""])
        for start in range(0, max(1, len(wrapped)), _DEGRADED_LINES_PER_PAGE):
            rendered_pages.append(wrapped[start : start + _DEGRADED_LINES_PER_PAGE])
            if len(rendered_pages) >= _MAX_DEGRADED_PAGES:
                return rendered_pages
    return rendered_pages or [[""]]


def _render_degraded_text_page(
    lines: list[str],
    *,
    media_type: str,
    page: int,
    page_count: int,
    dpi: int,
) -> Image.Image:
    width = max(480, int(round(8.5 * dpi)))
    height = max(640, int(round(11.0 * dpi)))
    canvas = Image.new("RGBA", (width, height), (252, 253, 255, 255))
    draw = ImageDraw.Draw(canvas)

    header_h = max(36, int(round(0.45 * dpi)))
    draw.rectangle([(0, 0), (width, header_h)], fill=(235, 240, 247, 255))
    header_font = _load_font(max(12, int(round(13 * dpi / 150.0))))
    body_font = _load_font(max(11, int(round(14 * dpi / 150.0))))

    draw.text(
        (max(16, int(round(24 * dpi / 150.0))), max(8, header_h // 4)),
        f"SAFE DEGRADED PREVIEW | {media_type} | Page {page}/{page_count}",
        font=header_font,
        fill=(38, 48, 66, 255),
    )

    margin_x = max(18, int(round(48 * dpi / 150.0)))
    y = header_h + max(16, int(round(24 * dpi / 150.0)))
    line_step = max(14, int(round(28 * dpi / 150.0)))
    for line in lines:
        if y + line_step > height - header_h:
            break
        draw.text((margin_x, y), line, font=body_font, fill=(24, 28, 36, 255))
        y += line_step
    return canvas


def inspect_preview_metadata(
    raw_bytes: bytes,
    *,
    media_type: str,
    resource_id: str,
    sensitivity: SensitivityLevel,
    default_dpi: int = DEFAULT_PREVIEW_DPI,
) -> PreviewInspectionResult:
    """Inspect preview support, render mode, page count, and default pixel sizes."""
    norm_mt = media_type.strip().lower()
    if norm_mt == "application/pdf":
        with _PDFIUM_LOCK:
            pdf: Any = None
            try:
                pdf = pdfium.PdfDocument(raw_bytes)
                count = len(pdf)
                if count < 1:
                    raise _doc_error(
                        ErrorCode.PDF_VERIFY_FAILED,
                        resource_id,
                        "PDF document contains zero pages",
                    )
                pages_meta: list[PreviewPageMeta] = []
                scale = default_dpi / 72.0
                for idx in range(count):
                    pdf_page = pdf[idx]
                    try:
                        w_pt, h_pt = pdf_page.get_size()
                    finally:
                        pdf_page.close()
                    pages_meta.append(
                        PreviewPageMeta(
                            page=idx + 1,
                            width=max(1, int(round(float(w_pt) * scale))),
                            height=max(1, int(round(float(h_pt) * scale))),
                        )
                    )
                return PreviewInspectionResult(
                    preview_supported=True,
                    render_mode="PDF_RASTER",
                    page_count=count,
                    pages=pages_meta,
                )
            except ApdContractError:
                raise
            except Exception as exc:
                raise _doc_error(
                    ErrorCode.PDF_VERIFY_FAILED,
                    resource_id,
                    f"Failed to inspect PDF for preview: {type(exc).__name__}",
                ) from exc
            finally:
                if pdf is not None:
                    pdf.close()

    if norm_mt in _IMAGE_MEDIA_TYPES:
        try:
            with Image.open(io.BytesIO(raw_bytes)) as img:
                transposed = ImageOps.exif_transpose(img)
                w, h = transposed.size
                if w * h > _MAX_IMAGE_PIXELS or w < 1 or h < 1:
                    raise _doc_error(
                        ErrorCode.UPLOAD_LIMIT,
                        resource_id,
                        "Image dimensions exceed safe preview bounds",
                    )
            return PreviewInspectionResult(
                preview_supported=True,
                render_mode="IMAGE_RASTER",
                page_count=1,
                pages=[PreviewPageMeta(page=1, width=w, height=h)],
            )
        except ApdContractError:
            raise
        except (UnidentifiedImageError, OSError, ValueError) as exc:
            raise _doc_error(
                ErrorCode.PARSE_INVALID_IR,
                resource_id,
                f"Invalid or corrupted image for preview: {type(exc).__name__}",
            ) from exc

    if norm_mt in _TEXT_OR_OFFICE_MEDIA_TYPES:
        text_pages = _parse_text_or_office_pages(
            raw_bytes,
            media_type=norm_mt,
            resource_id=resource_id,
            sensitivity=sensitivity,
        )
        w = int(round(8.5 * default_dpi))
        h = int(round(11.0 * default_dpi))
        return PreviewInspectionResult(
            preview_supported=True,
            render_mode="TEXT_DEGRADED",
            page_count=len(text_pages),
            pages=[PreviewPageMeta(page=i + 1, width=w, height=h) for i in range(len(text_pages))],
        )

    return PreviewInspectionResult(
        preview_supported=False,
        render_mode="UNSUPPORTED",
        page_count=None,
        pages=[],
        unsupported_reason=f"UNSUPPORTED_MEDIA_TYPE:{norm_mt}",
    )


def render_preview_page(
    raw_bytes: bytes,
    *,
    media_type: str,
    resource_id: str,
    sensitivity: SensitivityLevel,
    user_label: str,
    page: int,
    dpi: int = DEFAULT_PREVIEW_DPI,
    fmt: str = "png",
    timestamp: datetime | None = None,
) -> RenderedPreviewPage:
    """Render a single page to a watermarked PNG/JPEG raster image."""
    eff_dpi, eff_fmt = validate_preview_params(page=page, dpi=dpi, fmt=fmt)
    norm_mt = media_type.strip().lower()
    out_media_type = "image/jpeg" if eff_fmt == "jpeg" else "image/png"

    base_image: Image.Image
    page_count: int
    render_mode: PreviewRenderMode

    if norm_mt == "application/pdf":
        render_mode = "PDF_RASTER"
        with _PDFIUM_LOCK:
            pdf: Any = None
            pdf_page: Any = None
            bitmap: Any = None
            try:
                pdf = pdfium.PdfDocument(raw_bytes)
                page_count = len(pdf)
                if page_count < 1:
                    raise _doc_error(
                        ErrorCode.PDF_VERIFY_FAILED,
                        resource_id,
                        "PDF document contains zero pages",
                    )
                if page > page_count:
                    raise _doc_error(
                        ErrorCode.RESOURCE_NOT_FOUND,
                        resource_id,
                        f"Preview page {page} out of range (1..{page_count})",
                        page=page,
                    )
                pdf_page = pdf[page - 1]
                bitmap = pdf_page.render(scale=eff_dpi / 72.0)
                base_image = bitmap.to_pil().copy()
            except ApdContractError:
                raise
            except Exception as exc:
                raise _doc_error(
                    ErrorCode.PDF_VERIFY_FAILED,
                    resource_id,
                    f"Failed to render PDF preview page {page}: {type(exc).__name__}",
                    page=page,
                ) from exc
            finally:
                if bitmap is not None:
                    bitmap.close()
                if pdf_page is not None:
                    pdf_page.close()
                if pdf is not None:
                    pdf.close()

    elif norm_mt in _IMAGE_MEDIA_TYPES:
        render_mode = "IMAGE_RASTER"
        page_count = 1
        if page > 1:
            raise _doc_error(
                ErrorCode.RESOURCE_NOT_FOUND,
                resource_id,
                f"Preview page {page} out of range (1..1)",
                page=page,
            )
        try:
            with Image.open(io.BytesIO(raw_bytes)) as img:
                transposed = ImageOps.exif_transpose(img)
                if transposed.width * transposed.height > _MAX_IMAGE_PIXELS:
                    raise _doc_error(
                        ErrorCode.UPLOAD_LIMIT,
                        resource_id,
                        "Image dimensions exceed safe preview bounds",
                        page=page,
                    )
                base_image = transposed.copy()
        except ApdContractError:
            raise
        except (UnidentifiedImageError, OSError, ValueError) as exc:
            raise _doc_error(
                ErrorCode.PARSE_INVALID_IR,
                resource_id,
                f"Invalid or corrupted image for preview: {type(exc).__name__}",
                page=page,
            ) from exc

    elif norm_mt in _TEXT_OR_OFFICE_MEDIA_TYPES:
        render_mode = "TEXT_DEGRADED"
        text_pages = _parse_text_or_office_pages(
            raw_bytes,
            media_type=norm_mt,
            resource_id=resource_id,
            sensitivity=sensitivity,
        )
        page_count = len(text_pages)
        if page > page_count:
            raise _doc_error(
                ErrorCode.RESOURCE_NOT_FOUND,
                resource_id,
                f"Preview page {page} out of range (1..{page_count})",
                page=page,
            )
        base_image = _render_degraded_text_page(
            text_pages[page - 1],
            media_type=norm_mt,
            page=page,
            page_count=page_count,
            dpi=eff_dpi,
        )

    else:
        raise _doc_error(
            ErrorCode.UPLOAD_FORMAT,
            resource_id,
            f"Server-side preview is not supported for media_type {norm_mt!r}",
        )

    watermarked, wm_text = burn_preview_watermark(
        base_image,
        user_label=user_label,
        resource_id=resource_id,
        timestamp=timestamp,
    )
    image_bytes = _encode_pil_image(watermarked, eff_fmt)
    return RenderedPreviewPage(
        image_bytes=image_bytes,
        media_type=out_media_type,
        width=watermarked.width,
        height=watermarked.height,
        page=page,
        page_count=page_count,
        render_mode=render_mode,
        watermark_text=wm_text,
    )


__all__ = [
    "DEFAULT_PREVIEW_DPI",
    "MAX_PREVIEW_DPI",
    "MIN_PREVIEW_DPI",
    "SUPPORTED_PREVIEW_FORMATS",
    "PreviewInspectionResult",
    "PreviewPageMeta",
    "PreviewRenderMode",
    "RenderedPreviewPage",
    "burn_preview_watermark",
    "inspect_preview_metadata",
    "render_preview_page",
    "validate_preview_params",
]
