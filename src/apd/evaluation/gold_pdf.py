"""Human-standard PDF (gold_pdf) AcroForm reader and end-to-end benchmark pairing helpers."""

from __future__ import annotations

from typing import Any

import pymupdf

from apd.contracts import (
    ApdContractError,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    FillPlan,
    RenderResult,
    RenderStatus,
    TemplateSchema,
    ValueSourceTier,
)
from apd.evaluation.schemas import EvalGoldManifest

_FITZ: Any = pymupdf
_WIDGET_TYPE_CHECKBOX: int = int(getattr(_FITZ, "PDF_WIDGET_TYPE_CHECKBOX", 2))
_WIDGET_TYPE_RADIO: int = int(getattr(_FITZ, "PDF_WIDGET_TYPE_RADIOBUTTON", 5))


def _normalize_pdf_field_value(raw_val: Any, *, is_button: bool) -> str | None:
    if raw_val is None:
        return None
    text = str(raw_val).strip()
    if not text:
        return None
    if is_button and text.lstrip("/") == "Off":
        return None
    if is_button and text.startswith("/"):
        text = text.lstrip("/")
    return text or None


def extract_gold_pdf_field_values(pdf_bytes: bytes) -> dict[str, str]:
    """Read filled AcroForm widget values from a human-standard PDF keyed by field_id."""
    if not pdf_bytes or not pdf_bytes.lstrip().startswith(b"%PDF"):
        raise ApdContractError(
            ErrorCode.EVAL_DATASET_INVALID,
            "gold_pdf must be a valid PDF file",
            errors=[
                ErrorItem(
                    scope=ErrorScope.SAMPLE,
                    ref_id="gold_pdf",
                    code=ErrorCode.EVAL_DATASET_INVALID,
                    retryable=False,
                )
            ],
        )

    try:
        doc: Any = _FITZ.open(stream=pdf_bytes, filetype="pdf")
    except Exception as exc:
        raise ApdContractError(
            ErrorCode.EVAL_DATASET_INVALID,
            f"Unable to open gold_pdf: {exc}",
            errors=[
                ErrorItem(
                    scope=ErrorScope.SAMPLE,
                    ref_id="gold_pdf",
                    code=ErrorCode.EVAL_DATASET_INVALID,
                    retryable=False,
                )
            ],
        ) from exc

    values: dict[str, str] = {}
    try:
        if doc.is_encrypted:
            raise ApdContractError(
                ErrorCode.EVAL_DATASET_INVALID,
                "Encrypted gold_pdf is not supported",
            )
        for page_idx in range(int(doc.page_count)):
            page = doc.load_page(page_idx)
            for widget in page.widgets() or ():
                field_name = str(widget.field_name or "").strip()
                if not field_name:
                    continue
                is_button = widget.field_type in (_WIDGET_TYPE_CHECKBOX, _WIDGET_TYPE_RADIO)
                norm = _normalize_pdf_field_value(widget.field_value, is_button=is_button)
                if norm is not None:
                    values[field_name] = norm
    finally:
        doc.close()

    return values


def pair_gold_pdf_with_template(
    pdf_fields: dict[str, str],
    template_schema: TemplateSchema | None,
    existing_gold: EvalGoldManifest | None = None,
) -> EvalGoldManifest:
    """Merge extracted human-standard PDF field values with template mappings and gold JSON."""
    base = existing_gold or EvalGoldManifest()
    merged_fields = dict(base.fields)
    merged_nulls = list(base.expected_nulls)
    merged_tiers = dict(base.tiers)
    merged_pdf_fields = dict(pdf_fields)
    merged_pdf_fields.update(base.pdf_fields)

    if template_schema is not None:
        for tfield in template_schema.fields:
            fid = tfield.field_id
            pdf_val = merged_pdf_fields.get(fid)
            if len(tfield.mappings) == 1 and tfield.mappings[0].field_path is not None:
                path = tfield.mappings[0].field_path
                if path in merged_fields or path in merged_nulls:
                    continue
                if pdf_val is not None:
                    merged_fields[path] = pdf_val
                    merged_tiers.setdefault(path, ValueSourceTier.DOCUMENT_EXTRACTED)
                elif tfield.required:
                    merged_nulls.append(path)
                    merged_tiers.setdefault(path, ValueSourceTier.ABSTAIN_NULL)

    return EvalGoldManifest(
        fields=merged_fields,
        expected_nulls=list(dict.fromkeys(merged_nulls)),
        tiers=merged_tiers,
        pdf_fields=merged_pdf_fields,
        required_evidence=dict(base.required_evidence),
        allowed_evidence=dict(base.allowed_evidence),
        transcript=base.transcript,
        numeric_tokens=dict(base.numeric_tokens),
        gold_pdf_object_id=base.gold_pdf_object_id,
        gold_pdf_sha256=base.gold_pdf_sha256,
    )


def _norm_compare(value: str | None) -> str:
    if value is None:
        return ""
    return " ".join(value.strip().split()).casefold()


def compare_render_with_gold_pdf(
    *,
    gold_manifest: EvalGoldManifest,
    fill_plan: FillPlan,
    render_result: RenderResult,
    template_schema: TemplateSchema | None = None,
) -> tuple[dict[str, Any], dict[str, ValueSourceTier], set[str], dict[str, Any]]:
    """Extract canonical predictions, tiers, render flags, and gold_pdf comparison diagnostics."""
    rendered_by_id = {rf.field_id: rf for rf in render_result.field_results}
    reopened_pdf_values: dict[str, str] = {}
    if render_result.pdf_bytes:
        reopened_pdf_values = extract_gold_pdf_field_values(render_result.pdf_bytes)

    predicted_fields: dict[str, Any] = {}
    predicted_tiers: dict[str, ValueSourceTier] = {}
    rendered_ok_fields: set[str] = set()

    fields_by_id = {fp.field_id: fp for fp in fill_plan.fields}
    schema_by_id = {tf.field_id: tf for tf in template_schema.fields} if template_schema else {}

    for fp in fill_plan.fields:
        rf = rendered_by_id.get(fp.field_id)
        render_ok = (
            rf is not None
            and rf.render_status != RenderStatus.FAILED
            and rf.glyph_coverage_ok
            and not rf.clipped
            and (rf.output_value is None or rf.ap_present)
        )
        # Collect path-level predictions from mapped inputs
        paths = [inp.field_path for inp in fp.inputs]
        if not paths and fp.field_id in schema_by_id:
            tf = schema_by_id[fp.field_id]
            paths = [
                m.field_path
                for m in tf.mappings
                if m.field_path is not None
            ]
        # Prefer verified reopened PDF value for single-input mappings when rendered non-blank
        actual_out = (
            reopened_pdf_values.get(fp.field_id, fp.output_value)
            if fp.output_value is not None
            else None
        )
        if len(paths) == 1:
            path = paths[0]
            predicted_fields[path] = actual_out
            predicted_tiers[path] = fp.value_source_tier
            if render_ok:
                rendered_ok_fields.add(path)

    # Compare field_id-level against gold_pdf if gold_pdf values exist
    pdf_pair_total = 0
    pdf_pair_hits = 0
    non_null_total = 0
    non_null_hits = 0
    tier_stats: dict[str, dict[str, int]] = {
        tier.value: {"total": 0, "correct": 0} for tier in ValueSourceTier
    }

    gold_merged = gold_manifest.merged_fields()
    for path, gold_val in gold_merged.items():
        tier_key = gold_manifest.tiers.get(
            path,
            ValueSourceTier.ABSTAIN_NULL
            if gold_val is None
            else ValueSourceTier.DOCUMENT_EXTRACTED,
        ).value
        tier_stats[tier_key]["total"] += 1
        pred_val = predicted_fields.get(path)
        pred_tier = predicted_tiers.get(path)
        tier_ok = path not in gold_manifest.tiers or pred_tier == gold_manifest.tiers[path]
        matched = (
            path in predicted_fields
            and _norm_compare(str(pred_val) if pred_val is not None else None)
            == _norm_compare(str(gold_val) if gold_val is not None else None)
            and tier_ok
            and (not rendered_ok_fields or path in rendered_ok_fields)
        )
        if matched:
            tier_stats[tier_key]["correct"] += 1
        if gold_val is not None:
            non_null_total += 1
            if matched:
                non_null_hits += 1

    for fid, gold_pdf_val in gold_manifest.pdf_fields.items():
        pdf_pair_total += 1
        rf = rendered_by_id.get(fid)
        fp_match = fields_by_id.get(fid)
        rendered_val = reopened_pdf_values.get(fid)
        if rendered_val is None and rf is not None:
            rendered_val = rf.output_value
        render_ok = rf is not None and rf.render_status == RenderStatus.VERIFIED
        if (
            fp_match is not None
            and render_ok
            and _norm_compare(rendered_val) == _norm_compare(gold_pdf_val)
        ):
            pdf_pair_hits += 1

    diagnostics: dict[str, Any] = {
        "pdf_pair_hits": pdf_pair_hits,
        "pdf_pair_total": pdf_pair_total,
        "non_null_hits": non_null_hits,
        "non_null_total": non_null_total,
        "tier_breakdown": tier_stats,
    }
    return predicted_fields, predicted_tiers, rendered_ok_fields, diagnostics


__all__ = [
    "compare_render_with_gold_pdf",
    "extract_gold_pdf_field_values",
    "pair_gold_pdf_with_template",
]
