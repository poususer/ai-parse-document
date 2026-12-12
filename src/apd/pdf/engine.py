"""PdfEngine implementation: AcroForm filling, ASCII/CJK font handling, /AP & pixel self-check."""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass
from typing import Any

import pymupdf

from apd.contracts import (
    AlertLevel,
    ApdContractError,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    FillFieldPlan,
    FillPlan,
    RenderCheck,
    RenderCheckItem,
    RenderFieldResult,
    RenderResult,
    RenderStatus,
    TaskStatus,
    TemplateMode,
    TemplateSource,
)
from apd.contracts.ports import ObjectStore

_FITZ: Any = pymupdf
_WIDGET_TYPE_CHECKBOX: int = int(getattr(_FITZ, "PDF_WIDGET_TYPE_CHECKBOX", 2))
_WIDGET_TYPE_RADIO: int = int(getattr(_FITZ, "PDF_WIDGET_TYPE_RADIOBUTTON", 5))
_PDF_FLAG_MULTILINE = 4096
_PIXEL_DIFF_THRESHOLD = 10


@dataclass
class _FieldPrecheckFailure:
    detail_code: str
    message: str
    glyph_coverage_ok: bool = True
    clipped: bool = False
    ap_present: bool = False
    pixel_diff_detected: bool | None = None
    page: int = 1


def _has_non_ascii(text: str) -> bool:
    return any(ord(ch) > 127 for ch in text)


def _check_font_glyphs(font: Any, text: str) -> bool:
    for ch in text:
        if ch.isspace():
            continue
        if int(font.has_glyph(ord(ch))) == 0:
            return False
    return True


def _measure_multiline_fits(
    font: Any,
    text: str,
    *,
    fontsize: float,
    inner_width: float,
    inner_height: float,
) -> bool:
    if inner_width <= 0 or inner_height <= 0:
        return False
    line_height = fontsize * 1.25
    total_lines = 0
    for paragraph in text.splitlines() or [""]:
        if not paragraph:
            total_lines += 1
            continue
        current = ""
        for ch in paragraph:
            candidate = current + ch
            if (
                float(font.text_length(candidate, fontsize=fontsize)) <= inner_width
                or not current
            ):
                current = candidate
            else:
                total_lines += 1
                current = ch
        if current:
            total_lines += 1
    return (total_lines * line_height) <= (inner_height + 1.0)


def _fit_font_size(
    font: Any,
    text: str,
    *,
    rect: Any,
    base_size: float,
    min_size: float,
    multiline: bool,
) -> float | None:
    inner_width = max(0.0, float(rect.width) - 3.0)
    inner_height = max(0.0, float(rect.height) - 2.0)
    if inner_width <= 0 or inner_height <= 0:
        return None

    size = max(base_size, min_size)
    while size >= min_size - 1e-6:
        candidate = max(size, min_size)
        if multiline:
            if _measure_multiline_fits(
                font,
                text,
                fontsize=candidate,
                inner_width=inner_width,
                inner_height=inner_height,
            ):
                return candidate
        else:
            text_w = float(font.text_length(text, fontsize=candidate))
            if text_w <= inner_width and candidate <= inner_height + 2.0:
                return candidate
        if math.isclose(candidate, min_size):
            break
        size -= 0.5
    return None


def _count_pixel_diffs(samples_a: bytes, samples_b: bytes) -> int:
    if len(samples_a) != len(samples_b):
        return 1
    diffs = 0
    # Compare RGB triplets cleanly
    for idx in range(0, len(samples_a) - 2, 3):
        if (
            abs(samples_a[idx] - samples_b[idx]) > _PIXEL_DIFF_THRESHOLD
            or abs(samples_a[idx + 1] - samples_b[idx + 1]) > _PIXEL_DIFF_THRESHOLD
            or abs(samples_a[idx + 2] - samples_b[idx + 2]) > _PIXEL_DIFF_THRESHOLD
        ):
            diffs += 1
    return diffs


def _resolve_widget_export_value(widget: Any, value: str) -> str | None:
    on_state = str(widget.on_state()) if widget.on_state() else None
    candidates: list[str] = []
    if on_state:
        candidates.append(on_state)
    if widget.choice_values:
        candidates.extend(str(c) for c in widget.choice_values)

    raw = value.strip()
    if raw.lower() in ("off", "no", "n", "false", "0"):
        return "Off"
    if raw.lower() in ("yes", "y", "true", "1", "on", "checked") and on_state:
        return on_state
    for cand in candidates:
        if cand.lower() == raw.lower():
            return cand
    return None


def _has_ap_stream(doc: Any, widget_xref: int) -> bool:
    ap_type, ap_val = doc.xref_get_key(widget_xref, "AP")
    if ap_type == "null" or not ap_val:
        return False
    n_type, n_val = doc.xref_get_key(widget_xref, "AP/N")
    if n_type == "null" or not n_val:
        return False
    if n_type == "xref":
        n_xref = int(str(n_val).split()[0])
        stream = doc.xref_stream(n_xref)
        return bool(stream and len(stream.strip()) > 0)
    return str(n_type) == "dict"


def _has_cjk_font_resource(doc: Any, widget_xref: int) -> bool:
    """Verify that a widget's /AP /N stream embeds/references a non-Latin/Type0 CJK font."""
    n_type, n_val = doc.xref_get_key(widget_xref, "AP/N")
    if n_type != "xref" or not n_val:
        return False
    n_xref = int(str(n_val).split()[0])
    f_type, f_val = doc.xref_get_key(n_xref, "Resources/Font")
    if f_type == "null" or not f_val:
        return False
    font_obj_str = str(f_val)
    if f_type == "xref":
        f_xref = int(font_obj_str.split()[0])
        font_obj_str = str(doc.xref_object(f_xref))
    for match in re.finditer(r"(\d+)\s+0\s+R", font_obj_str):
        child_xref = int(match.group(1))
        child_obj = str(doc.xref_object(child_xref))
        if (
            "/Type0" in child_obj
            or "/CIDFont" in child_obj
            or "/DescendantFonts" in child_obj
            or "/UniGB" in child_obj
            or "/UniCNS" in child_obj
            or "/UniJIS" in child_obj
            or "/UniKS" in child_obj
        ):
            return True
    return False


def derive_fill_task_status(fill_plan: FillPlan, render_result: RenderResult) -> TaskStatus:
    """Derive Wave 1 FILL task status from FillPlan and RenderResult."""
    if render_result.render_check.failed_count > 0 or render_result.pdf_bytes is None:
        return TaskStatus.FAILED
    has_missing_required = any(
        err.code == ErrorCode.FIELD_REQUIRED_MISSING for err in render_result.errors
    ) or any(f.required and f.output_value is None for f in fill_plan.fields)
    if has_missing_required:
        return TaskStatus.PARTIAL_SUCCESS
    has_alerts = any(
        fr.alert_level in (AlertLevel.YELLOW, AlertLevel.RED)
        for fr in render_result.field_results
    )
    if has_alerts:
        return TaskStatus.PARTIAL_SUCCESS
    return TaskStatus.SUCCEEDED


class LocalPdfEngine:
    """Wave 1 PdfEngine filling AcroForms and running independent reopen/pixel verification."""

    def __init__(
        self,
        object_store: ObjectStore,
        *,
        allow_cjk: bool = False,
        cjk_allowed_fields: set[str] | frozenset[str] | None = None,
        min_font_size: float = 6.0,
        default_font_size: float = 9.0,
        render_dpi: int = 120,
    ) -> None:
        self._object_store = object_store
        self._allow_cjk = allow_cjk
        self._cjk_allowed_fields = frozenset(cjk_allowed_fields or ())
        self._min_font_size = min_font_size
        self._default_font_size = default_font_size
        self._render_dpi = render_dpi
        self._helv_font: Any = _FITZ.Font("helv")
        self._cjk_font: Any = _FITZ.Font("china-s")

    def render(self, source: TemplateSource, fill_plan: FillPlan) -> RenderResult:
        """Render target PDF and verify /V, /AP, glyphs, clipping, and pixel diffs."""
        if source.mode == TemplateMode.COORDINATE_OVERLAY:
            raise ApdContractError(
                ErrorCode.TEMPLATE_UNSUPPORTED,
                f"Template {source.template_id} is COORDINATE_OVERLAY and cannot be rendered",
            )
        if fill_plan.template_id != source.template_id:
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                f"FillPlan template_id {fill_plan.template_id!r} != source {source.template_id!r}",
            )

        blank_bytes = self._object_store.open_version(source.source_ref)
        fill_doc: Any = _FITZ.open(stream=blank_bytes, filetype="pdf")
        try:
            if fill_doc.is_encrypted:
                raise ApdContractError(
                    ErrorCode.TEMPLATE_UNSUPPORTED,
                    f"Encrypted template {source.template_id} is unsupported",
                )
            # Keep page objects alive so PyMuPDF widget bindings never go stale
            fill_pages: list[Any] = [fill_doc[idx] for idx in range(fill_doc.page_count)]
            widgets_by_name: dict[str, list[tuple[int, Any, Any]]] = {}
            for idx, page in enumerate(fill_pages, start=1):
                for widget in page.widgets():
                    name = str(widget.field_name or "")
                    widgets_by_name.setdefault(name, []).append((idx, page, widget))

            precheck_failures: dict[str, _FieldPrecheckFailure] = {}
            expected_exports: dict[str, str] = {}

            for field_plan in fill_plan.fields:
                matched = widgets_by_name.get(field_plan.field_id)
                if not matched:
                    precheck_failures[field_plan.field_id] = _FieldPrecheckFailure(
                        detail_code="WIDGET_NOT_FOUND",
                        message=f"Field {field_plan.field_id!r} not found in template PDF",
                    )
                    continue

                if field_plan.output_value is None:
                    continue

                value = field_plan.output_value
                first_page, _, first_widget = matched[0]
                is_btn = int(first_widget.field_type) in (
                    _WIDGET_TYPE_CHECKBOX,
                    _WIDGET_TYPE_RADIO,
                )
                if is_btn:
                    export_target = _resolve_widget_export_value(first_widget, value)
                    if export_target is None:
                        precheck_failures[field_plan.field_id] = _FieldPrecheckFailure(
                            detail_code="INVALID_EXPORT_VALUE",
                            message=f"Value {value!r} is not a valid widget export value",
                            page=first_page,
                        )
                        continue
                    expected_exports[field_plan.field_id] = export_target
                    for _, _, widget in matched:
                        widget.field_value = export_target
                        widget.update()
                    continue

                non_ascii = _has_non_ascii(value)
                field_allows_cjk = self._allow_cjk or (
                    field_plan.field_id in self._cjk_allowed_fields
                )
                if non_ascii and not field_allows_cjk:
                    precheck_failures[field_plan.field_id] = _FieldPrecheckFailure(
                        detail_code="NON_ASCII_IN_ENGLISH_FIELD",
                        message=(
                            f"Non-ASCII value in ASCII-only field {field_plan.field_id!r} "
                            "without verified English alias"
                        ),
                        glyph_coverage_ok=False,
                        page=first_page,
                    )
                    continue

                active_font = self._cjk_font if non_ascii else self._helv_font
                if not _check_font_glyphs(active_font, value):
                    precheck_failures[field_plan.field_id] = _FieldPrecheckFailure(
                        detail_code="MISSING_FONT_GLYPHS",
                        message=f"Font lacks glyphs required for field {field_plan.field_id!r}",
                        glyph_coverage_ok=False,
                        page=first_page,
                    )
                    continue

                # Pre-check max_length and bounding box fit on all widget occurrences
                fit_failure: _FieldPrecheckFailure | None = None
                fitted_sizes: list[float] = []
                for p_num, _, widget in matched:
                    if widget.text_maxlen > 0 and len(value) > widget.text_maxlen:
                        fit_failure = _FieldPrecheckFailure(
                            detail_code="RENDER_CLIPPED",
                            message=(
                                f"Value length {len(value)} exceeds /MaxLen {widget.text_maxlen}"
                            ),
                            clipped=True,
                            page=p_num,
                        )
                        break
                    multiline = bool(widget.field_flags & _PDF_FLAG_MULTILINE)
                    base_fs = (
                        float(widget.text_fontsize)
                        if widget.text_fontsize and widget.text_fontsize > 0
                        else self._default_font_size
                    )
                    fitted = _fit_font_size(
                        active_font,
                        value,
                        rect=widget.rect,
                        base_size=base_fs,
                        min_size=self._min_font_size,
                        multiline=multiline,
                    )
                    if fitted is None:
                        fit_failure = _FieldPrecheckFailure(
                            detail_code="RENDER_CLIPPED",
                            message=f"Text overflows widget bounds on page {p_num}",
                            clipped=True,
                            page=p_num,
                        )
                        break
                    fitted_sizes.append(fitted)

                if fit_failure is not None:
                    precheck_failures[field_plan.field_id] = fit_failure
                    continue

                for (_, _, widget), fs in zip(matched, fitted_sizes, strict=True):
                    if non_ascii:
                        widget.text_font = "china-s"
                    widget.text_fontsize = fs
                    widget.field_value = value
                    widget.update()

            candidate_bytes = fill_doc.tobytes(garbage=3, deflate=True)
        finally:
            fill_doc.close()

        return self.verify_rendered_bytes(
            template_id=source.template_id,
            blank_bytes=blank_bytes,
            rendered_bytes=candidate_bytes,
            fill_plan=fill_plan,
            precheck_failures=precheck_failures,
            expected_exports=expected_exports,
        )

    def verify_rendered_bytes(
        self,
        *,
        template_id: str,
        blank_bytes: bytes,
        rendered_bytes: bytes,
        fill_plan: FillPlan,
        precheck_failures: dict[str, _FieldPrecheckFailure] | None = None,
        expected_exports: dict[str, str] | None = None,
    ) -> RenderResult:
        """Independently reopen rendered PDF and verify /V, /AP, glyphs, clipping, and pixels."""
        failures = precheck_failures or {}
        exports = expected_exports or {}

        blank_doc: Any = _FITZ.open(stream=blank_bytes, filetype="pdf")
        reopen_doc: Any = _FITZ.open(stream=rendered_bytes, filetype="pdf")
        try:
            if reopen_doc.page_count != blank_doc.page_count:
                raise ApdContractError(
                    ErrorCode.PDF_VERIFY_FAILED,
                    f"Page count mismatch: expected {blank_doc.page_count}, "
                    f"got {reopen_doc.page_count}",
                )

            blank_pages: list[Any] = [blank_doc[i] for i in range(blank_doc.page_count)]
            reopen_pages: list[Any] = [reopen_doc[i] for i in range(reopen_doc.page_count)]

            reopen_widgets: dict[str, list[tuple[int, Any, Any]]] = {}
            for p_idx, page in enumerate(reopen_pages, start=1):
                for widget in page.widgets():
                    name = str(widget.field_name or "")
                    reopen_widgets.setdefault(name, []).append((p_idx, page, widget))

            field_results: list[RenderFieldResult] = []
            check_items: list[RenderCheckItem] = []
            errors: list[ErrorItem] = []
            verified_count = 0
            blank_count = 0
            failed_count = 0

            for field_plan in fill_plan.fields:
                if field_plan.field_id in failures:
                    fail = failures[field_plan.field_id]
                    failed_count += 1
                    field_results.append(
                        self._build_field_result(
                            field_plan,
                            render_status=RenderStatus.FAILED,
                            ap_present=fail.ap_present,
                            glyph_coverage_ok=fail.glyph_coverage_ok,
                            clipped=fail.clipped,
                            pixel_diff_detected=fail.pixel_diff_detected,
                            alert_level=AlertLevel.RED,
                            reason=fail.detail_code,
                        )
                    )
                    check_items.append(
                        RenderCheckItem(
                            field_id=field_plan.field_id,
                            render_status=RenderStatus.FAILED,
                            page=fail.page,
                            detail_code=fail.detail_code,
                            message=fail.message,
                        )
                    )
                    errors.append(
                        ErrorItem(
                            scope=ErrorScope.FIELD,
                            ref_id=field_plan.template_field_id or field_plan.field_id,
                            code=ErrorCode.PDF_VERIFY_FAILED,
                            retryable=False,
                            page=fail.page,
                        )
                    )
                    continue

                matched = reopen_widgets.get(field_plan.field_id)
                if not matched:
                    failed_count += 1
                    field_results.append(
                        self._build_field_result(
                            field_plan,
                            render_status=RenderStatus.FAILED,
                            ap_present=False,
                            glyph_coverage_ok=True,
                            clipped=False,
                            pixel_diff_detected=False,
                            alert_level=AlertLevel.RED,
                            reason="WIDGET_NOT_FOUND_ON_REOPEN",
                        )
                    )
                    check_items.append(
                        RenderCheckItem(
                            field_id=field_plan.field_id,
                            render_status=RenderStatus.FAILED,
                            page=1,
                            detail_code="WIDGET_NOT_FOUND_ON_REOPEN",
                            message="Widget missing in reopened PDF",
                        )
                    )
                    errors.append(
                        ErrorItem(
                            scope=ErrorScope.FIELD,
                            ref_id=field_plan.template_field_id or field_plan.field_id,
                            code=ErrorCode.PDF_VERIFY_FAILED,
                            retryable=False,
                            page=1,
                        )
                    )
                    continue

                first_page, _, first_w = matched[0]

                if field_plan.output_value is None:
                    actual_val = str(first_w.field_value or "")
                    if actual_val not in ("", "Off"):
                        failed_count += 1
                        field_results.append(
                            self._build_field_result(
                                field_plan,
                                render_status=RenderStatus.FAILED,
                                ap_present=_has_ap_stream(reopen_doc, first_w.xref),
                                glyph_coverage_ok=True,
                                clipped=False,
                                pixel_diff_detected=True,
                                alert_level=AlertLevel.RED,
                                reason="UNEXPECTED_NON_BLANK_VALUE",
                            )
                        )
                        check_items.append(
                            RenderCheckItem(
                                field_id=field_plan.field_id,
                                render_status=RenderStatus.FAILED,
                                page=first_page,
                                detail_code="UNEXPECTED_NON_BLANK_VALUE",
                                message="ABSTAIN_NULL field is non-blank in reopened PDF",
                            )
                        )
                        errors.append(
                            ErrorItem(
                                scope=ErrorScope.FIELD,
                                ref_id=field_plan.template_field_id or field_plan.field_id,
                                code=ErrorCode.PDF_VERIFY_FAILED,
                                retryable=False,
                                page=first_page,
                            )
                        )
                        continue

                    blank_count += 1
                    if field_plan.required:
                        errors.append(
                            ErrorItem(
                                scope=ErrorScope.FIELD,
                                ref_id=field_plan.template_field_id or field_plan.field_id,
                                code=ErrorCode.FIELD_REQUIRED_MISSING,
                                retryable=False,
                                page=first_page,
                            )
                        )
                    field_results.append(
                        self._build_field_result(
                            field_plan,
                            render_status=RenderStatus.BLANK,
                            ap_present=_has_ap_stream(reopen_doc, first_w.xref),
                            glyph_coverage_ok=True,
                            clipped=False,
                            pixel_diff_detected=False,
                        )
                    )
                    check_items.append(
                        RenderCheckItem(
                            field_id=field_plan.field_id,
                            render_status=RenderStatus.BLANK,
                            page=first_page,
                        )
                    )
                    continue

                # Verify filled field across all widgets
                expected_val = exports.get(field_plan.field_id, field_plan.output_value)
                verify_fail_code: str | None = None
                verify_fail_msg: str | None = None
                ap_ok = True
                pixel_changed = True
                glyph_ok = True
                clipped = False

                for p_num, r_page, r_widget in matched:
                    actual_v = str(r_widget.field_value or "")
                    if actual_v != expected_val:
                        verify_fail_code = "VALUE_MISMATCH_ON_REOPEN"
                        verify_fail_msg = (
                            f"Reopened /V {actual_v!r} does not match expected {expected_val!r}"
                        )
                        break

                    if not _has_ap_stream(reopen_doc, r_widget.xref):
                        ap_ok = False
                        verify_fail_code = "MISSING_APPEARANCE_STREAM"
                        verify_fail_msg = f"Widget {field_plan.field_id!r} has no /AP /N stream"
                        break

                    is_btn = int(r_widget.field_type) in (
                        _WIDGET_TYPE_CHECKBOX,
                        _WIDGET_TYPE_RADIO,
                    )
                    if is_btn:
                        _, as_val = reopen_doc.xref_get_key(r_widget.xref, "AS")
                        if str(as_val).lstrip("/") != expected_val:
                            verify_fail_code = "APPEARANCE_STATE_MISMATCH"
                            verify_fail_msg = f"Widget /AS {as_val!r} != /V {expected_val!r}"
                            break

                    b_page = blank_pages[p_num - 1]
                    b_pix = b_page.get_pixmap(
                        clip=r_widget.rect, dpi=self._render_dpi, alpha=False
                    )
                    r_pix = r_page.get_pixmap(
                        clip=r_widget.rect, dpi=self._render_dpi, alpha=False
                    )
                    diff_pixels = _count_pixel_diffs(b_pix.samples, r_pix.samples)
                    if expected_val.strip() and expected_val != "Off" and diff_pixels == 0:
                        pixel_changed = False
                        verify_fail_code = "RENDER_INVISIBLE"
                        verify_fail_msg = (
                            f"No rendered pixel difference detected for {field_plan.field_id!r}"
                        )
                        break

                    if not is_btn and expected_val.strip():
                        if _has_non_ascii(expected_val) and not _has_cjk_font_resource(
                            reopen_doc, r_widget.xref
                        ):
                            glyph_ok = False
                            verify_fail_code = "MISSING_CJK_FONT_RESOURCE"
                            verify_fail_msg = (
                                f"Widget {field_plan.field_id!r} lacks embedded Type0/CJK font"
                            )
                            break
                        r = r_widget.rect
                        clip_box = _FITZ.Rect(r.x0 - 2.0, r.y0 - 2.0, r.x1 + 2.0, r.y1 + 2.0)
                        extracted = str(r_page.get_text("text", clip=clip_box))
                        norm_expected = re.sub(r"\s+", "", expected_val)
                        norm_extracted = re.sub(r"\s+", "", extracted)
                        if norm_expected and norm_expected not in norm_extracted:
                            # Distinguish partial clipping vs missing glyph
                            glyph_ok = all(
                                int(self._cjk_font.has_glyph(ord(ch))) != 0
                                for ch in norm_expected
                            )
                            clipped = glyph_ok
                            verify_fail_code = (
                                "RENDER_CLIPPED" if clipped else "MISSING_FONT_GLYPHS"
                            )
                            verify_fail_msg = (
                                f"Rendered text extraction failed in widget {field_plan.field_id!r}"
                            )
                            break

                if verify_fail_code is not None:
                    failed_count += 1
                    field_results.append(
                        self._build_field_result(
                            field_plan,
                            render_status=RenderStatus.FAILED,
                            ap_present=ap_ok,
                            glyph_coverage_ok=glyph_ok,
                            clipped=clipped,
                            pixel_diff_detected=pixel_changed,
                            alert_level=AlertLevel.RED,
                            reason=verify_fail_code,
                        )
                    )
                    check_items.append(
                        RenderCheckItem(
                            field_id=field_plan.field_id,
                            render_status=RenderStatus.FAILED,
                            page=first_page,
                            detail_code=verify_fail_code,
                            message=verify_fail_msg,
                        )
                    )
                    errors.append(
                        ErrorItem(
                            scope=ErrorScope.FIELD,
                            ref_id=field_plan.template_field_id or field_plan.field_id,
                            code=ErrorCode.PDF_VERIFY_FAILED,
                            retryable=False,
                            page=first_page,
                        )
                    )
                else:
                    verified_count += 1
                    field_results.append(
                        self._build_field_result(
                            field_plan,
                            render_status=RenderStatus.VERIFIED,
                            ap_present=True,
                            glyph_coverage_ok=True,
                            clipped=False,
                            pixel_diff_detected=True,
                        )
                    )
                    check_items.append(
                        RenderCheckItem(
                            field_id=field_plan.field_id,
                            render_status=RenderStatus.VERIFIED,
                            page=first_page,
                        )
                    )

            render_check = RenderCheck(
                page_count=blank_doc.page_count,
                verified_count=verified_count,
                blank_count=blank_count,
                failed_count=failed_count,
                checks=check_items,
            )

            publish_bytes = rendered_bytes if failed_count == 0 else None
            publish_sha = (
                hashlib.sha256(rendered_bytes).hexdigest() if publish_bytes is not None else None
            )

            return RenderResult(
                template_id=template_id,
                field_results=field_results,
                render_check=render_check,
                pdf_bytes=publish_bytes,
                pdf_sha256=publish_sha,
                errors=errors,
            )
        finally:
            blank_doc.close()
            reopen_doc.close()

    @staticmethod
    def _build_field_result(
        field_plan: FillFieldPlan,
        *,
        render_status: RenderStatus,
        ap_present: bool,
        glyph_coverage_ok: bool,
        clipped: bool,
        pixel_diff_detected: bool | None,
        alert_level: AlertLevel | None = None,
        reason: str | None = None,
    ) -> RenderFieldResult:
        return RenderFieldResult(
            field_id=field_plan.field_id,
            template_field_id=field_plan.template_field_id,
            value_source_tier=field_plan.value_source_tier,
            output_value=field_plan.output_value,
            confidence_score=field_plan.confidence_score,
            alert_level=alert_level or field_plan.alert_level,
            conflicts=list(field_plan.conflicts),
            provenance=field_plan.provenance,
            inputs=list(field_plan.inputs),
            reason=reason if reason is not None else field_plan.reason,
            render_status=render_status,
            ap_present=ap_present,
            glyph_coverage_ok=glyph_coverage_ok,
            clipped=clipped,
            pixel_diff_detected=pixel_diff_detected,
        )
