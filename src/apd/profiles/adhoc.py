"""Template-specific ad-hoc field extraction from frozen ParseIR (AI design §5)."""

from __future__ import annotations

import re
from datetime import date
from typing import Any

from apd.contracts import (
    VISUAL_EVIDENCE_CATEGORIES,
    AdHocFieldSpec,
    AlertLevel,
    EvidenceRef,
    IRRef,
    MatchMethod,
    ModelBudget,
    ModelGateway,
    ModelPurpose,
    ModelRequest,
    ParseIR,
    SensitivityLevel,
    SourceRef,
    TaskContextEntry,
    TemplateSchema,
    ValueSourceTier,
)
from apd.profiles.normalizer import (
    normalize_date_str,
    normalize_whitespace,
    strip_credential_tail,
)
from apd.profiles.service import IRLoader

_KEY_VALUE_LINE_RE = re.compile(
    r"^\s*([A-Za-z0-9\u4e00-\u9fff /.#&()'-]{2,80}?)\s*[:：]\s*(.+?)\s*$"
)


def _normalize_ad_hoc_value(raw_value: Any, value_type: str) -> tuple[Any | None, bool, str | None]:
    if raw_value is None:
        return None, False, "ABSTAIN_NULL"
    cleaned = strip_credential_tail(str(raw_value))
    if not cleaned:
        return None, False, "EMPTY_AFTER_REDACTION"

    vt = value_type.strip().lower()
    if vt in {"integer", "int"}:
        digits = re.sub(r"[,\s]", "", cleaned)
        if re.fullmatch(r"-?\d+", digits):
            return int(digits), True, None
        return cleaned, False, "INVALID_INTEGER_FORMAT"
    if vt in {"number", "float", "decimal", "money"}:
        digits = re.sub(r"[$,\s]", "", cleaned)
        if re.fullmatch(r"-?\d+(?:\.\d+)?", digits):
            return digits if vt in {"decimal", "money"} else float(digits), True, None
        return cleaned, False, "INVALID_NUMERIC_FORMAT"
    if vt in {"boolean", "bool"}:
        low = cleaned.lower()
        if low in {"y", "yes", "true", "1", "是"}:
            return "Y", True, None
        if low in {"n", "no", "false", "0", "否"}:
            return "N", True, None
        return cleaned, False, "INVALID_BOOLEAN_FORMAT"
    if vt == "date":
        res = normalize_date_str(cleaned)
        if res.valid and res.normalized_value is not None:
            return res.normalized_value, True, None
        return cleaned, False, "INVALID_DATE_FORMAT"
    return cleaned, True, None


def _verify_evidence_against_ir(
    ev: EvidenceRef,
    ir_by_doc: dict[str, tuple[IRRef, ParseIR]],
) -> bool:
    pair = ir_by_doc.get(ev.doc_id)
    if pair is None:
        return False
    ir_ref, ir = pair
    if ev.page in set(ir_ref.failed_pages) or ev.page in {fp.page for fp in ir.failed_pages}:
        return False
    visual_pages = {
        p
        for cls in ir.classifications
        if cls.category in VISUAL_EVIDENCE_CATEGORIES
        for p in cls.pages
    }
    if ev.page in visual_pages:
        return False
    page_obj = next((p for p in ir.pages if p.page == ev.page), None)
    if page_obj is None:
        return False
    if ev.evidence_snippet:
        needle = normalize_whitespace(ev.evidence_snippet).casefold()
        haystack_parts = [page_obj.markdown] + [el.text for el in page_obj.elements]
        haystack = normalize_whitespace("\n".join(haystack_parts)).casefold()
        return needle in haystack
    return ev.bbox is not None


def _deterministic_extract_ad_hoc(
    spec: AdHocFieldSpec,
    ir_pairs: list[tuple[IRRef, ParseIR]],
) -> TaskContextEntry:
    """Deterministic fallback extracting labeled ad-hoc fields directly from IR lines."""
    tail_tokens = [
        tok
        for tok in re.split(r"[._\-\s]+", spec.field_path.split(".")[-1].lower())
        if len(tok) >= 2
    ]
    desc_tokens = [
        tok
        for tok in re.split(r"[\s,.;:/()]+", spec.description.lower())
        if len(tok) >= 3
    ]
    keywords = set(tail_tokens + desc_tokens)

    for ir_ref, ir in ir_pairs:
        visual_pages = {
            p
            for cls in ir.classifications
            if cls.category in VISUAL_EVIDENCE_CATEGORIES
            for p in cls.pages
        }
        failed_pages = {fp.page for fp in ir.failed_pages} | set(ir_ref.failed_pages)
        for page in ir.pages:
            if page.page in visual_pages or page.page in failed_pages:
                continue
            candidates: list[tuple[str, str | None, tuple[float, float, float, float] | None]] = []
            if page.elements:
                for el in sorted(page.elements, key=lambda e: e.order):
                    for line in el.text.splitlines():
                        candidates.append((line, el.element_id, el.bbox))
            elif page.markdown:
                for line in page.markdown.splitlines():
                    candidates.append((line, None, None))

            for raw_line, elem_id, bbox in candidates:
                cleaned_line = strip_credential_tail(raw_line)
                if not cleaned_line:
                    continue
                m = _KEY_VALUE_LINE_RE.match(cleaned_line)
                if not m:
                    continue
                label_norm = m.group(1).strip().lower()
                raw_val = m.group(2).strip()
                if any(kw in label_norm for kw in keywords):
                    norm_val, valid, err_reason = _normalize_ad_hoc_value(raw_val, spec.value_type)
                    if norm_val is None:
                        continue
                    ev = EvidenceRef(
                        artifact_id=ir_ref.artifact_id,
                        doc_id=ir.doc_id,
                        page=page.page,
                        element_id=elem_id,
                        evidence_snippet=cleaned_line[:240],
                        bbox=bbox,
                        match_method=MatchMethod.EXACT if elem_id else MatchMethod.NORMALIZED,
                    )
                    return TaskContextEntry(
                        field_path=spec.field_path,
                        value=norm_val,
                        value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                        evidence=[ev],
                        confidence_score=0.85 if valid else 0.45,
                        alert_level=AlertLevel.GREEN if valid else AlertLevel.RED,
                        reason=err_reason,
                    )

    return TaskContextEntry(
        field_path=spec.field_path,
        value=None,
        value_source_tier=ValueSourceTier.ABSTAIN_NULL,
        evidence=[],
        confidence_score=0.0,
        alert_level=AlertLevel.YELLOW,
        reason="NO_CURRENT_EVIDENCE",
    )


def collect_ad_hoc_specs(schema: TemplateSchema) -> list[AdHocFieldSpec]:
    """Collect unique ad-hoc extraction specs declared on a template schema."""
    by_path: dict[str, AdHocFieldSpec] = {}
    for field in schema.fields:
        for mapping in field.mappings:
            if mapping.ad_hoc is not None and mapping.ad_hoc.field_path not in by_path:
                by_path[mapping.ad_hoc.field_path] = mapping.ad_hoc
    return [by_path[k] for k in sorted(by_path.keys())]


class AdHocFieldExtractor:
    """Extracts template-specific ad-hoc fields from frozen IR without expanding BaseProfile."""

    def __init__(
        self,
        *,
        ir_loader: IRLoader,
        model_gateway: ModelGateway | None = None,
    ) -> None:
        self._ir_loader = ir_loader
        self._model_gateway = model_gateway

    def extract(
        self,
        *,
        task_id: str,
        schema: TemplateSchema,
        ir_refs: list[IRRef],
        as_of_date: date,
        sensitivity_level: SensitivityLevel | None = None,
        allow_external_egress: bool = False,
    ) -> dict[str, TaskContextEntry]:
        """Extract all ad-hoc template fields into TaskContextEntry map (never BaseProfile)."""
        specs = collect_ad_hoc_specs(schema)
        if not specs:
            return {}

        ir_pairs: list[tuple[IRRef, ParseIR]] = []
        ir_by_doc: dict[str, tuple[IRRef, ParseIR]] = {}
        source_refs: list[SourceRef] = []
        eff_sensitivity = sensitivity_level or SensitivityLevel.NON_SENSITIVE

        for ref in ir_refs:
            ir = self._ir_loader.load_ir(ref)
            ir_pairs.append((ref, ir))
            ir_by_doc[ref.doc_id] = (ref, ir)
            if ref.sensitivity_level == SensitivityLevel.SENSITIVE:
                eff_sensitivity = SensitivityLevel.SENSITIVE
            source_refs.append(
                SourceRef(
                    object_id=ref.ir_object_id,
                    version_id="v1",
                    sha256=ir.sha256,
                    media_type=ir.media_type,
                    sensitivity_level=ref.sensitivity_level,
                    doc_id=ref.doc_id,
                )
            )

        results: dict[str, TaskContextEntry] = {}

        # Ad-hoc fields are NOT in WHITELIST_EXTRACT_FIELDS:
        # AI §3.1 forbids sending non-whitelisted SENSITIVE fields to external models.
        can_use_model = self._model_gateway is not None and (
            eff_sensitivity == SensitivityLevel.NON_SENSITIVE or not allow_external_egress
        )

        if can_use_model and self._model_gateway is not None:
            evidence_snippets: list[dict[str, Any]] = []
            for ref, ir in ir_pairs:
                visual_pages = {
                    p
                    for cls in ir.classifications
                    if cls.category in VISUAL_EVIDENCE_CATEGORIES
                    for p in cls.pages
                }
                failed = {fp.page for fp in ir.failed_pages} | set(ref.failed_pages)
                for page in ir.pages:
                    if page.page in visual_pages or page.page in failed:
                        continue
                    for el in page.elements:
                        cleaned = strip_credential_tail(el.text)
                        if cleaned:
                            evidence_snippets.append(
                                {
                                    "doc_id": ir.doc_id,
                                    "page": page.page,
                                    "element_id": el.element_id,
                                    "text": cleaned,
                                }
                            )

            req = ModelRequest(
                task_id=task_id,
                purpose=ModelPurpose.EXTRACT,
                source_refs=source_refs,
                sensitivity_level=eff_sensitivity,
                prompt_version="ad-hoc-extract@1",
                model_alias="extract-default",
                output_schema={
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["fields"],
                    "properties": {
                        "fields": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "additionalProperties": False,
                                "required": [
                                    "field_path",
                                    "value",
                                    "value_source_tier",
                                    "evidence",
                                    "reason",
                                ],
                                "properties": {
                                    "field_path": {"type": "string", "minLength": 1},
                                    "value": {"type": ["string", "number", "boolean", "null"]},
                                    "value_source_tier": {
                                        "enum": ["DOCUMENT_EXTRACTED", "ABSTAIN_NULL"]
                                    },
                                    "evidence": {"type": "array"},
                                    "reason": {"type": ["string", "null"]},
                                },
                            },
                        }
                    },
                },
                payload={
                    "as_of_date": as_of_date.isoformat(),
                    "expected_field_paths": [s.field_path for s in specs],
                    "ad_hoc_specs": [s.model_dump() for s in specs],
                    "evidence_snippets": evidence_snippets,
                },
                budget=ModelBudget(max_input_tokens=8192, max_output_tokens=1024),
                allow_external_egress=(
                    allow_external_egress and eff_sensitivity == SensitivityLevel.NON_SENSITIVE
                ),
            )
            try:
                model_res = self._model_gateway.invoke(req)
                if model_res.error_code is None:
                    spec_by_path = {s.field_path: s for s in specs}
                    for cand in model_res.candidates:
                        spec = spec_by_path.get(cand.field_path)
                        if spec is None:
                            continue
                        if cand.value_source_tier == ValueSourceTier.ABSTAIN_NULL:
                            results[spec.field_path] = TaskContextEntry(
                                field_path=spec.field_path,
                                value=None,
                                value_source_tier=ValueSourceTier.ABSTAIN_NULL,
                                evidence=[],
                                confidence_score=0.0,
                                alert_level=AlertLevel.YELLOW,
                                reason=cand.reason or "NO_CURRENT_EVIDENCE",
                            )
                            continue
                        verified_ev = [
                            ev
                            for ev in cand.evidence
                            if _verify_evidence_against_ir(ev, ir_by_doc)
                        ]
                        if not verified_ev:
                            continue
                        norm_val, valid, err_reason = _normalize_ad_hoc_value(
                            cand.value, spec.value_type
                        )
                        if norm_val is None:
                            continue
                        results[spec.field_path] = TaskContextEntry(
                            field_path=spec.field_path,
                            value=norm_val,
                            value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                            evidence=verified_ev,
                            confidence_score=0.88 if valid else 0.45,
                            alert_level=AlertLevel.GREEN if valid else AlertLevel.RED,
                            reason=err_reason,
                        )
            except Exception:
                # Fallback gracefully to deterministic local IR extraction
                pass

        for spec in specs:
            if spec.field_path not in results:
                results[spec.field_path] = _deterministic_extract_ad_hoc(spec, ir_pairs)

        return results


__all__ = [
    "AdHocFieldExtractor",
    "collect_ad_hoc_specs",
]
