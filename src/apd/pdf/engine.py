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
class _FieldFailure:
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


def _pixels_changed(before: bytes, after: bytes) -> bool:
    """A single above-threshold RGB channel proves that the widget is visible."""
    if len(before) != len(after):
        return True
    if before == after:
        return False
    return any(abs(a - b) > _PIXEL_DIFF_THRESHOLD for a, b in zip(before, after, strict=True))


type _Widgets = list[tuple[int, Any, Any]]


def _index_widgets(doc: Any) -> dict[str, _Widgets]:
    # Keep the parent page alive alongside each PyMuPDF widget.
    widgets: dict[str, _Widgets] = {}
    for number, page in enumerate(doc, start=1):
        for widget in page.widgets():
            widgets.setdefault(str(widget.field_name or ""), []).append((number, page, widget))
    return widgets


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
            widgets_by_name = _index_widgets(fill_doc)
            precheck_failures: dict[str, _FieldFailure] = {}
            expected_exports: dict[str, str] = {}

            for field_plan in fill_plan.fields:
                matched = widgets_by_name.get(field_plan.field_id)
                if not matched:
                    precheck_failures[field_plan.field_id] = _FieldFailure(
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
                        precheck_failures[field_plan.field_id] = _FieldFailure(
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
                    precheck_failures[field_plan.field_id] = _FieldFailure(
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
                    precheck_failures[field_plan.field_id] = _FieldFailure(
                        detail_code="MISSING_FONT_GLYPHS",
                        message=f"Font lacks glyphs required for field {field_plan.field_id!r}",
                        glyph_coverage_ok=False,
                        page=first_page,
                    )
                    continue

                # Pre-check max_length and bounding box fit on all widget occurrences
                fit_failure: _FieldFailure | None = None
                fitted_sizes: list[float] = []
                for p_num, _, widget in matched:
                    if widget.text_maxlen > 0 and len(value) > widget.text_maxlen:
                        fit_failure = _FieldFailure(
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
                        fit_failure = _FieldFailure(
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
        precheck_failures: dict[str, _FieldFailure] | None = None,
        expected_exports: dict[str, str] | None = None,
    ) -> RenderResult:
        """Independently reopen rendered PDF and verify /V, /AP, glyphs, clipping, and pixels."""
        failures = precheck_failures or {}
        exports = expected_exports or {}

        with (
            _FITZ.open(stream=blank_bytes, filetype="pdf") as blank_doc,
            _FITZ.open(stream=rendered_bytes, filetype="pdf") as reopen_doc,
        ):
            if reopen_doc.page_count != blank_doc.page_count:
                raise ApdContractError(
                    ErrorCode.PDF_VERIFY_FAILED,
                    f"Page count mismatch: expected {blank_doc.page_count}, "
                    f"got {reopen_doc.page_count}",
                )

            reopen_widgets = _index_widgets(reopen_doc)
            field_results: list[RenderFieldResult] = []
            check_items: list[RenderCheckItem] = []
            errors: list[ErrorItem] = []

            for field in fill_plan.fields:
                matched = reopen_widgets.get(field.field_id)
                failure = failures.get(field.field_id)
                if failure is None and not matched:
                    failure = _FieldFailure(
                        "WIDGET_NOT_FOUND_ON_REOPEN",
                        "Widget missing in reopened PDF",
                        pixel_diff_detected=False,
                    )

                if failure is None:
                    assert matched
                    page, _, first = matched[0]
                    if field.output_value is None:
                        ap_present = _has_ap_stream(reopen_doc, first.xref)
                        if str(first.field_value or "") not in ("", "Off"):
                            failure = _FieldFailure(
                                "UNEXPECTED_NON_BLANK_VALUE",
                                "ABSTAIN_NULL field is non-blank in reopened PDF",
                                ap_present=ap_present,
                                pixel_diff_detected=True,
                                page=page,
                            )
                    else:
                        ap_present = True
                        failure = self._verify_widgets(
                            blank_doc, reopen_doc, matched, field.field_id,
                            exports.get(field.field_id, field.output_value),
                        )

                if failure:
                    status = RenderStatus.FAILED
                    page = failure.page
                    ap_present = failure.ap_present
                else:
                    status = (
                        RenderStatus.BLANK if field.output_value is None else RenderStatus.VERIFIED
                    )
                field_results.append(
                    self._build_field_result(
                        field,
                        render_status=status,
                        ap_present=ap_present,
                        glyph_coverage_ok=failure.glyph_coverage_ok if failure else True,
                        clipped=failure.clipped if failure else False,
                        pixel_diff_detected=(
                            failure.pixel_diff_detected
                            if failure
                            else field.output_value is not None
                        ),
                        alert_level=AlertLevel.RED if failure else field.alert_level,
                        reason=failure.detail_code if failure else field.reason,
                    )
                )
                check_items.append(
                    RenderCheckItem(
                        field_id=field.field_id,
                        render_status=status,
                        page=page,
                        detail_code=failure.detail_code if failure else None,
                        message=failure.message if failure else None,
                    )
                )
                if failure or (status == RenderStatus.BLANK and field.required):
                    errors.append(
                        ErrorItem(
                            scope=ErrorScope.FIELD,
                            ref_id=field.template_field_id or field.field_id,
                            code=(
                                ErrorCode.PDF_VERIFY_FAILED if failure
                                else ErrorCode.FIELD_REQUIRED_MISSING
                            ),
                            retryable=False,
                            page=page,
                        )
                    )

            failed_count = sum(c.render_status == RenderStatus.FAILED for c in check_items)
            blank_count = sum(c.render_status == RenderStatus.BLANK for c in check_items)
            verified_count = len(check_items) - failed_count - blank_count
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

    def _verify_widgets(
        self, blank_doc: Any, reopen_doc: Any, widgets: _Widgets, field_id: str, expected: str
    ) -> _FieldFailure | None:
        # Report the field's first page, as in the public render check.
        first_page = widgets[0][0]

        def fail(
            code: str, message: str, *, ap: bool = True, pixels: bool = True,
            glyphs: bool = True, clipped: bool = False,
        ) -> _FieldFailure:
            return _FieldFailure(
                code, message, page=first_page, ap_present=ap, pixel_diff_detected=pixels,
                glyph_coverage_ok=glyphs, clipped=clipped,
            )

        for number, page, widget in widgets:
            actual = str(widget.field_value or "")
            if actual != expected:
                return fail(
                    "VALUE_MISMATCH_ON_REOPEN",
                    f"Reopened /V {actual!r} does not match expected {expected!r}",
                )
            if not _has_ap_stream(reopen_doc, widget.xref):
                return fail(
                    "MISSING_APPEARANCE_STREAM",
                    f"Widget {field_id!r} has no /AP /N stream",
                    ap=False,
                )
            is_btn = int(widget.field_type) in (_WIDGET_TYPE_CHECKBOX, _WIDGET_TYPE_RADIO)
            if is_btn:
                _, state = reopen_doc.xref_get_key(widget.xref, "AS")
                if str(state).lstrip("/") != expected:
                    return fail(
                        "APPEARANCE_STATE_MISMATCH",
                        f"Widget /AS {state!r} != /V {expected!r}",
                    )

            rect = widget.rect
            if expected.strip() and expected != "Off":
                before = blank_doc[number - 1].get_pixmap(
                    clip=rect, dpi=self._render_dpi, alpha=False
                )
                after = page.get_pixmap(clip=rect, dpi=self._render_dpi, alpha=False)
                if not _pixels_changed(before.samples, after.samples):
                    return fail(
                        "RENDER_INVISIBLE",
                        f"No rendered pixel difference detected for {field_id!r}",
                        pixels=False,
                    )
            if is_btn or not expected.strip():
                continue
            if _has_non_ascii(expected) and not _has_cjk_font_resource(reopen_doc, widget.xref):
                return fail(
                    "MISSING_CJK_FONT_RESOURCE",
                    f"Widget {field_id!r} lacks embedded Type0/CJK font",
                    glyphs=False,
                )
            box = _FITZ.Rect(rect.x0 - 2.0, rect.y0 - 2.0, rect.x1 + 2.0, rect.y1 + 2.0)
            extracted = str(page.get_text("text", clip=box))
            normalized = re.sub(r"\s+", "", expected)
            if normalized not in re.sub(r"\s+", "", extracted):
                glyphs = _check_font_glyphs(self._cjk_font, normalized)
                return fail(
                    "RENDER_CLIPPED" if glyphs else "MISSING_FONT_GLYPHS",
                    f"Rendered text extraction failed in widget {field_id!r}",
                    glyphs=glyphs,
                    clipped=glyphs,
                )
        return None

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
