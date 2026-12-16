"""TemplateRegistry implementation: AcroForm tree inspection and FillPlan projection."""

from __future__ import annotations

import hashlib
import io
import re
from datetime import date, datetime
from typing import Any

import pymupdf
import pypdf
from pypdf.generic import DictionaryObject, IndirectObject, StreamObject

from apd.contracts import (
    AlertLevel,
    ApdContractError,
    BaseProfile,
    ConfirmationStatus,
    ConflictRecord,
    DefaultRuleSpec,
    DocumentCategory,
    ErrorCode,
    EvidenceRef,
    FieldProvenance,
    FillFieldPlan,
    FillPlan,
    ProfileField,
    ProvenanceInput,
    RuleSnapshot,
    TaskContext,
    TaskContextEntry,
    TemplateFieldMapping,
    TemplateFieldSpec,
    TemplateMode,
    TemplateSchema,
    TemplateSource,
    TemplateStatus,
    ValueSourceTier,
    WidgetSpec,
)
from apd.contracts.ports import ObjectStore
from apd.profiles.extractor import deduplicate_evidence_refs
from apd.templates.semantics import SemanticMatchResult, match_tu_semantics
from apd.templates.transforms import apply_transform, format_ein, normalize_bool_token

_FITZ: Any = pymupdf

_US_STATE_CODES: frozenset[str] = frozenset(
    {
        "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA",
        "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD",
        "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ",
        "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC",
        "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY",
        "DC", "PR", "VI", "GU", "AS", "MP",
    }
)

_US_COUNTRY_NAMES: frozenset[str] = frozenset(
    {"US", "USA", "U.S.", "U.S.A.", "UNITED STATES", "UNITED STATES OF AMERICA"}
)

_FIELD_PATH_ALIASES: dict[str, tuple[str, ...]] = {
    "company.trade_name": ("company.dba_name",),
    "company.dba_name": ("company.trade_name",),
    "address.physical.street": (
        "address.physical.line1",
        "address.physical.street_address",
    ),
    "address.physical.zip": ("address.physical.postal_code",),
    "address.physical.unit": ("address.physical.suite", "address.physical.line2"),
    "contact.email": ("contact.primary.email", "contact.primary_email"),
    "contact.phone": ("contact.primary.phone", "contact.primary_phone"),
    "contact.primary_name": ("contact.primary.name", "contact.name"),
    "contact.primary_title": ("contact.primary.title", "contact.title"),
}

_ALERT_RANK: dict[AlertLevel, int] = {
    AlertLevel.GREEN: 0,
    AlertLevel.YELLOW: 1,
    AlertLevel.RED: 2,
}


def _worst_alert(*levels: AlertLevel) -> AlertLevel:
    return max(levels, key=lambda lv: _ALERT_RANK[lv], default=AlertLevel.GREEN)


def _extract_pdf_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, IndirectObject):
        value = value.get_object()
    text = str(value)
    return text if text != "" else None


def _extract_export_values(obj: DictionaryObject, *, ft: str | None) -> list[str]:
    values: list[str] = []
    if ft == "/Btn":
        ap = obj.get("/AP")
        if isinstance(ap, IndirectObject):
            ap = ap.get_object()
        if isinstance(ap, DictionaryObject):
            normal = ap.get("/N")
            if isinstance(normal, IndirectObject):
                normal = normal.get_object()
            if (
                isinstance(normal, DictionaryObject)
                and not isinstance(normal, StreamObject)
                and str(normal.get("/Subtype", "")) != "/Form"
            ):
                for key in normal:
                    k = str(key).lstrip("/")
                    if k and k != "Off" and k not in values:
                        values.append(k)
    if ft == "/Ch":
        opt = obj.get("/Opt")
        if isinstance(opt, IndirectObject):
            opt = opt.get_object()
        if isinstance(opt, list):
            for item in opt:
                s = str(item[0]) if isinstance(item, list) and item else str(item)
                if s and s not in values:
                    values.append(s)
    return values


def _normalize_rotation(raw: Any) -> int:
    try:
        deg = int(raw) % 360
    except (TypeError, ValueError):
        return 0
    return deg if deg in (0, 90, 180, 270) else 0


class LocalTemplateRegistry:
    """Wave 1 TemplateRegistry implementation reading real PDF AcroForms via ObjectStore."""

    def __init__(self, object_store: ObjectStore) -> None:
        self._object_store = object_store

    def inspect(self, source: TemplateSource) -> TemplateSchema:
        """Inspect a blank PDF template's AcroForm tree and widgets or register overlay mode."""
        pdf_bytes = self._object_store.open_version(source.source_ref)
        source_hash = hashlib.sha256(pdf_bytes).hexdigest()

        try:
            fitz_doc: Any = _FITZ.open(stream=pdf_bytes, filetype="pdf")
        except Exception as exc:  # pragma: no cover - defensive PDF open guard
            raise ApdContractError(
                ErrorCode.TEMPLATE_UNSUPPORTED,
                f"Unable to open PDF template {source.template_id}: {exc}",
            ) from exc

        try:
            if fitz_doc.is_encrypted:
                raise ApdContractError(
                    ErrorCode.TEMPLATE_UNSUPPORTED,
                    f"Encrypted template {source.template_id} is unsupported",
                )
            page_count = int(fitz_doc.page_count)
            if page_count < 1:
                raise ApdContractError(
                    ErrorCode.TEMPLATE_UNSUPPORTED,
                    f"Template {source.template_id} has zero pages",
                )

            fitz_widgets_by_xref: dict[
                int, tuple[int, tuple[float, float, float, float], int, list[str], str]
            ] = {}
            for page_idx in range(page_count):
                page_obj = fitz_doc[page_idx]
                page_rot = _normalize_rotation(page_obj.rotation)
                for widget in page_obj.widgets():
                    exports: list[str] = []
                    on_val = widget.on_state()
                    if on_val:
                        exports.append(str(on_val))
                    if widget.choice_values:
                        for ch in widget.choice_values:
                            s = str(ch)
                            if s not in exports:
                                exports.append(s)
                    r = widget.rect
                    fitz_widgets_by_xref[int(widget.xref)] = (
                        page_idx + 1,
                        (float(r.x0), float(r.y0), float(r.x1), float(r.y1)),
                        page_rot,
                        exports,
                        str(widget.text_font or ""),
                    )
        finally:
            fitz_doc.close()

        try:
            reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
        except Exception as exc:
            raise ApdContractError(
                ErrorCode.TEMPLATE_UNSUPPORTED,
                f"pypdf failed to parse template {source.template_id}: {exc}",
            ) from exc

        page_id_to_num: dict[int, int] = {}
        annot_id_to_page: dict[int, int] = {}
        for idx, page in enumerate(reader.pages, start=1):
            if page.indirect_reference is not None:
                page_id_to_num[page.indirect_reference.idnum] = idx
            annots = page.get("/Annots")
            if isinstance(annots, IndirectObject):
                annots = annots.get_object()
            if isinstance(annots, list):
                for annot_ref in annots:
                    if isinstance(annot_ref, IndirectObject):
                        annot_id_to_page[annot_ref.idnum] = idx

        root = reader.trailer.get("/Root")
        if isinstance(root, IndirectObject):
            root = root.get_object()
        acroform = root.get("/AcroForm") if isinstance(root, DictionaryObject) else None
        if isinstance(acroform, IndirectObject):
            acroform = acroform.get_object()

        top_fields = acroform.get("/Fields") if isinstance(acroform, DictionaryObject) else None
        if isinstance(top_fields, IndirectObject):
            top_fields = top_fields.get_object()

        if not isinstance(top_fields, list) or len(top_fields) == 0:
            if not fitz_widgets_by_xref:
                return TemplateSchema(
                    template_id=source.template_id,
                    template_key=source.template_key,
                    version_no=source.version_no,
                    mode=TemplateMode.COORDINATE_OVERLAY,
                    status=TemplateStatus.DRAFT,
                    page_count=page_count,
                    source_hash=source_hash,
                    fields=[],
                )
            top_fields = []

        fields: list[TemplateFieldSpec] = []
        default_da = (
            _extract_pdf_str(acroform.get("/DA"))
            if isinstance(acroform, DictionaryObject)
            else None
        )
        initial_inherited: dict[str, Any] = {
            "ft": None,
            "tu": None,
            "ff": 0,
            "maxlen": None,
            "da": default_da,
            "v": None,
        }

        if top_fields:
            for field_ref in top_fields:
                self._walk_field_tree(
                    field_ref,
                    parent_name="",
                    inherited=initial_inherited,
                    page_id_to_num=page_id_to_num,
                    annot_id_to_page=annot_id_to_page,
                    fitz_widgets_by_xref=fitz_widgets_by_xref,
                    out_fields=fields,
                )

        if not fields:
            return TemplateSchema(
                template_id=source.template_id,
                template_key=source.template_key,
                version_no=source.version_no,
                mode=TemplateMode.COORDINATE_OVERLAY,
                status=TemplateStatus.DRAFT,
                page_count=page_count,
                source_hash=source_hash,
                fields=[],
            )

        return TemplateSchema(
            template_id=source.template_id,
            template_key=source.template_key,
            version_no=source.version_no,
            mode=TemplateMode.ACROFORM,
            status=TemplateStatus.DRAFT,
            page_count=page_count,
            source_hash=source_hash,
            fields=fields,
        )

    def _walk_field_tree(
        self,
        node_ref: Any,
        *,
        parent_name: str,
        inherited: dict[str, Any],
        page_id_to_num: dict[int, int],
        annot_id_to_page: dict[int, int],
        fitz_widgets_by_xref: dict[
            int, tuple[int, tuple[float, float, float, float], int, list[str], str]
        ],
        out_fields: list[TemplateFieldSpec],
    ) -> None:
        xref = node_ref.idnum if isinstance(node_ref, IndirectObject) else None
        node = node_ref.get_object() if isinstance(node_ref, IndirectObject) else node_ref
        if not isinstance(node, DictionaryObject):
            return

        local_t = _extract_pdf_str(node.get("/T"))
        full_name = (
            f"{parent_name}.{local_t}"
            if parent_name and local_t
            else (local_t or parent_name)
        )

        cur = dict(inherited)
        if "/FT" in node:
            cur["ft"] = str(node["/FT"])
        if "/TU" in node:
            cur["tu"] = _extract_pdf_str(node.get("/TU"))
        if "/Ff" in node:
            cur["ff"] = int(str(node["/Ff"]))
        if "/MaxLen" in node:
            try:
                ml = int(str(node["/MaxLen"]))
                cur["maxlen"] = ml if ml > 0 else None
            except (TypeError, ValueError):
                pass
        if "/DA" in node:
            cur["da"] = _extract_pdf_str(node.get("/DA"))
        if "/V" in node:
            cur["v"] = _extract_pdf_str(node.get("/V"))

        kids = node.get("/Kids")
        if isinstance(kids, IndirectObject):
            kids = kids.get_object()

        # Check if kids are subfields (have /T) or pure widgets (no /T)
        if isinstance(kids, list) and kids:
            child_widgets: list[tuple[int | None, DictionaryObject]] = []
            has_named_subfields = False
            for kid_ref in kids:
                kid_obj = kid_ref.get_object() if isinstance(kid_ref, IndirectObject) else kid_ref
                if isinstance(kid_obj, DictionaryObject) and kid_obj.get("/T") is not None:
                    has_named_subfields = True
                elif isinstance(kid_obj, DictionaryObject):
                    kid_xref = kid_ref.idnum if isinstance(kid_ref, IndirectObject) else None
                    child_widgets.append((kid_xref, kid_obj))

            if has_named_subfields:
                for kid_ref in kids:
                    self._walk_field_tree(
                        kid_ref,
                        parent_name=full_name,
                        inherited=cur,
                        page_id_to_num=page_id_to_num,
                        annot_id_to_page=annot_id_to_page,
                        fitz_widgets_by_xref=fitz_widgets_by_xref,
                        out_fields=out_fields,
                    )
                return

            if child_widgets and full_name:
                self._emit_terminal_field(
                    field_id=full_name,
                    attrs=cur,
                    widget_nodes=child_widgets,
                    page_id_to_num=page_id_to_num,
                    annot_id_to_page=annot_id_to_page,
                    fitz_widgets_by_xref=fitz_widgets_by_xref,
                    out_fields=out_fields,
                )
                return

        # Merged field + widget dictionary
        if full_name and ("/Rect" in node or xref in fitz_widgets_by_xref):
            self._emit_terminal_field(
                field_id=full_name,
                attrs=cur,
                widget_nodes=[(xref, node)],
                page_id_to_num=page_id_to_num,
                annot_id_to_page=annot_id_to_page,
                fitz_widgets_by_xref=fitz_widgets_by_xref,
                out_fields=out_fields,
            )

    def _emit_terminal_field(
        self,
        *,
        field_id: str,
        attrs: dict[str, Any],
        widget_nodes: list[tuple[int | None, DictionaryObject]],
        page_id_to_num: dict[int, int],
        annot_id_to_page: dict[int, int],
        fitz_widgets_by_xref: dict[
            int, tuple[int, tuple[float, float, float, float], int, list[str], str]
        ],
        out_fields: list[TemplateFieldSpec],
    ) -> None:
        raw_v = attrs.get("v")
        if raw_v is not None and raw_v.strip() and raw_v.strip() != "/Off":
            raise ApdContractError(
                ErrorCode.TEMPLATE_UNSUPPORTED,
                f"Non-blank template rejected: field {field_id!r} already contains a value",
            )

        widgets: list[WidgetSpec] = []
        all_exports: list[str] = []
        font_name = ""
        for xref, node in widget_nodes:
            node_v = _extract_pdf_str(node.get("/V"))
            if node_v is not None and node_v.strip() and node_v.strip() != "/Off":
                raise ApdContractError(
                    ErrorCode.TEMPLATE_UNSUPPORTED,
                    f"Non-blank template rejected: widget of {field_id!r} already contains a value",
                )

            exports = _extract_export_values(node, ft=attrs.get("ft"))
            if xref is not None and xref in fitz_widgets_by_xref:
                page_num, rect, page_rot, fitz_exports, fitz_font = fitz_widgets_by_xref[xref]
                for ev in fitz_exports:
                    if ev not in exports:
                        exports.append(ev)
                if fitz_font and not font_name:
                    font_name = fitz_font
                mk = node.get("/MK")
                if isinstance(mk, IndirectObject):
                    mk = mk.get_object()
                rot_val = mk.get("/R") if isinstance(mk, DictionaryObject) else None
                rotation = _normalize_rotation(rot_val if rot_val is not None else page_rot)
            else:
                page_num = self._resolve_page_num(xref, node, page_id_to_num, annot_id_to_page)
                raw_rect = node.get("/Rect")
                if isinstance(raw_rect, IndirectObject):
                    raw_rect = raw_rect.get_object()
                coords = (
                    [float(c) for c in raw_rect]
                    if isinstance(raw_rect, list)
                    else [0.0, 0.0, 1.0, 1.0]
                )
                rect = (
                    min(coords[0], coords[2]),
                    min(coords[1], coords[3]),
                    max(coords[0], coords[2]),
                    max(coords[1], coords[3]),
                )
                rotation = 0

            for ev in exports:
                if ev not in all_exports:
                    all_exports.append(ev)

            widgets.append(
                WidgetSpec(
                    page=page_num,
                    rect=rect,
                    rotation=rotation,  # type: ignore[arg-type]
                    export_values=exports,
                )
            )

        if not widgets:
            return

        ff = int(attrs.get("ff", 0))
        required = bool(ff & 2)
        multiline = bool(ff & 4096)
        tu = attrs.get("tu")
        ft = attrs.get("ft")

        sem = match_tu_semantics(tu, ft=ft, export_values=all_exports)
        constraints = dict(sem.constraints)
        constraints["field_flags"] = ff
        constraints["multiline"] = multiline
        if attrs.get("da"):
            constraints["da"] = attrs["da"]
        if font_name:
            constraints["font"] = font_name
        if all_exports:
            constraints["export_values"] = all_exports

        out_fields.append(
            TemplateFieldSpec(
                field_id=field_id,
                ft=ft,
                tu=tu,
                page=widgets[0].page,
                rect=widgets[0].rect,
                widgets=widgets,
                required=required or sem.required,
                max_length=attrs.get("maxlen"),
                constraints=constraints,
                default_rule=sem.default_rule,
                mapping_status=sem.mapping_status,
                mappings=sem.mappings,
            )
        )

    def _resolve_page_num(
        self,
        xref: int | None,
        node: DictionaryObject,
        page_id_to_num: dict[int, int],
        annot_id_to_page: dict[int, int],
    ) -> int:
        p_ref = node.get("/P")
        if isinstance(p_ref, IndirectObject) and p_ref.idnum in page_id_to_num:
            return page_id_to_num[p_ref.idnum]
        if xref is not None and xref in annot_id_to_page:
            return annot_id_to_page[xref]
        return 1

    def resolve(
        self,
        schema: TemplateSchema,
        base_profile: BaseProfile,
        task_context: TaskContext,
        rules: RuleSnapshot,
        as_of_date: date,
        defaults_applied: bool = False,
    ) -> FillPlan:
        """Resolve a memory-only FillPlan projection from static BASE + TaskContext."""
        if schema.mode == TemplateMode.COORDINATE_OVERLAY:
            raise ApdContractError(
                ErrorCode.TEMPLATE_UNSUPPORTED,
                f"Template {schema.template_id} is COORDINATE_OVERLAY and cannot be filled",
            )

        base_by_path: dict[str, ProfileField] = {f.field_path: f for f in base_profile.fields}
        field_plans: list[FillFieldPlan] = []

        for field in schema.fields:
            plan = self._resolve_field(
                field=field,
                schema=schema,
                base_profile=base_profile,
                base_by_path=base_by_path,
                task_context=task_context,
                rules=rules,
                as_of_date=as_of_date,
                defaults_applied=defaults_applied,
            )
            field_plans.append(plan)

        return FillPlan(
            template_id=schema.template_id,
            template_key=schema.template_key,
            template_version_no=schema.version_no,
            base_profile_version_id=base_profile.profile_version_id,
            company_id=base_profile.company_id,
            as_of_date=as_of_date,
            defaults_applied=defaults_applied,
            rule_version=rules.rule_version,
            fields=field_plans,
        )

    def _resolve_field(
        self,
        *,
        field: TemplateFieldSpec,
        schema: TemplateSchema,
        base_profile: BaseProfile,
        base_by_path: dict[str, ProfileField],
        task_context: TaskContext,
        rules: RuleSnapshot,
        as_of_date: date,
        defaults_applied: bool,
    ) -> FillFieldPlan:
        mappings = field.mappings
        derived_rule_id = field.constraints.get("derived_rule_id")
        is_dynamic = bool(field.constraints.get("dynamic", False))
        default_rule = field.default_rule

        if not mappings and field.tu:
            sem: SemanticMatchResult = match_tu_semantics(
                field.tu,
                ft=field.ft,
                export_values=field.constraints.get("export_values"),
            )
            if sem.mappings:
                mappings = sem.mappings
            if derived_rule_id is None:
                derived_rule_id = sem.derived_rule_id
            if not is_dynamic:
                is_dynamic = sem.is_dynamic
            if default_rule is None:
                default_rule = sem.default_rule

        if not mappings:
            if defaults_applied and default_rule is not None:
                return self._try_default_rule(
                    field=field,
                    schema=schema,
                    base_by_path=base_by_path,
                    task_context=task_context,
                    rules=rules,
                    as_of_date=as_of_date,
                    default_rule=default_rule,
                )
            return self._abstain(field, reason="UNMAPPED_FIELD")

        # Ad-hoc mapping (strictly TaskContext.ad_hoc, never BaseProfile)
        ad_hoc_mapping = next((m for m in mappings if m.ad_hoc is not None), None)
        if ad_hoc_mapping is not None and ad_hoc_mapping.ad_hoc is not None:
            return self._resolve_ad_hoc(field, ad_hoc_mapping, task_context)

        # Deterministic rule-derived semantic targets
        if derived_rule_id == "rule.years_in_business":
            return self._derive_years_in_business(field, base_by_path, rules, as_of_date)
        if derived_rule_id == "rule.cbp_importer_number":
            return self._derive_cbp_importer_number(field, base_by_path, rules, as_of_date)
        if derived_rule_id == "rule.nonresident_importer":
            return self._derive_nonresident_importer(field, base_by_path, rules, as_of_date)
        if derived_rule_id and derived_rule_id.startswith("rule.checklist_"):
            return self._derive_checklist(
                field=field,
                rule_id=derived_rule_id,
                base_profile=base_profile,
                task_context=task_context,
                rules=rules,
                as_of_date=as_of_date,
            )

        # Dynamic application.* mappings (strictly TaskContext.application)
        if is_dynamic or any(
            m.field_path is not None and m.field_path.startswith("application.") for m in mappings
        ):
            return self._resolve_dynamic_application(field, mappings, task_context)

        # Standard BaseProfile mappings (single or multi-input composite)
        plan = self._resolve_from_base_profile(field, mappings, base_by_path, task_context)
        if plan is not None:
            return plan

        # Fallback to TEMPLATE_DEFAULT ONLY when defaults_applied=True and enabled without conflict
        if defaults_applied and default_rule is not None:
            return self._try_default_rule(
                field=field,
                schema=schema,
                base_by_path=base_by_path,
                task_context=task_context,
                rules=rules,
                as_of_date=as_of_date,
                default_rule=default_rule,
            )

        reason = (
            "DEFAULTS_NOT_APPLIED"
            if default_rule is not None and not defaults_applied
            else "NO_SOURCE_VALUE"
        )
        return self._abstain(field, reason=reason)

    def _abstain(
        self,
        field: TemplateFieldSpec,
        *,
        reason: str,
        alert_level: AlertLevel | None = None,
        inputs: list[ProvenanceInput] | None = None,
        conflicts: list[ConflictRecord] | None = None,
        provenance: FieldProvenance | None = None,
    ) -> FillFieldPlan:
        lv = alert_level or (AlertLevel.RED if field.required else AlertLevel.YELLOW)
        return FillFieldPlan(
            template_field_id=field.template_field_id,
            field_id=field.field_id,
            required=field.required,
            inputs=inputs or [],
            value_source_tier=ValueSourceTier.ABSTAIN_NULL,
            output_value=None,
            reason=reason,
            confidence_score=0.0,
            alert_level=lv,
            conflicts=conflicts or [],
            provenance=provenance or FieldProvenance(),
            evidence=[],
        )

    def _resolve_ad_hoc(
        self,
        field: TemplateFieldSpec,
        mapping: TemplateFieldMapping,
        task_context: TaskContext,
    ) -> FillFieldPlan:
        assert mapping.ad_hoc is not None
        path = mapping.ad_hoc.field_path
        entry = task_context.ad_hoc.get(path)
        if entry is None:
            return self._abstain(field, reason=f"MISSING_ADHOC:{path}")
        return self._from_task_entry(field, mapping, entry)

    def _resolve_dynamic_application(
        self,
        field: TemplateFieldSpec,
        mappings: list[TemplateFieldMapping],
        task_context: TaskContext,
    ) -> FillFieldPlan:
        primary = mappings[0]
        assert primary.field_path is not None
        entry = task_context.application.get(primary.field_path)
        if entry is None:
            return self._abstain(field, reason=f"NO_CURRENT_EVIDENCE:{primary.field_path}")
        return self._from_task_entry(field, primary, entry)

    def _from_task_entry(
        self,
        field: TemplateFieldSpec,
        mapping: TemplateFieldMapping,
        entry: TaskContextEntry,
    ) -> FillFieldPlan:
        inp = ProvenanceInput(position=1, profile_field_id=None, field_path=entry.field_path)
        if entry.value_source_tier == ValueSourceTier.ABSTAIN_NULL or entry.value is None:
            return self._abstain(
                field,
                reason=entry.reason or f"ABSTAIN:{entry.field_path}",
                inputs=[inp],
                conflicts=list(entry.conflicts),
            )

        export_vals = field.widgets[0].export_values if field.widgets else []
        rendered = apply_transform(
            mapping.transform_id,
            [(entry.field_path, entry.value)],
            parameters=mapping.parameters,
            export_values=export_vals,
        )
        if rendered is None:
            return self._abstain(
                field,
                reason=f"TRANSFORM_EMPTY:{entry.field_path}",
                inputs=[inp],
                conflicts=list(entry.conflicts),
            )

        return FillFieldPlan(
            template_field_id=field.template_field_id,
            field_id=field.field_id,
            required=field.required,
            inputs=[inp],
            value_source_tier=entry.value_source_tier,
            output_value=rendered,
            reason=entry.reason,
            confidence_score=entry.confidence_score,
            alert_level=entry.alert_level,
            conflicts=list(entry.conflicts),
            provenance=FieldProvenance(inputs=[inp], template_id=None),
            evidence=list(entry.evidence),
        )

    def _lookup_base_field(
        self,
        path: str,
        base_by_path: dict[str, ProfileField],
    ) -> ProfileField | None:
        if path in base_by_path:
            return base_by_path[path]
        for alias in _FIELD_PATH_ALIASES.get(path, ()):
            if alias in base_by_path:
                return base_by_path[alias]

        # Role-based person fallback: people.authorized_signer.<attr> -> people.<pid>.<attr>
        if path.startswith("people."):
            parts = path.split(".", 2)
            if len(parts) == 3:
                role_key, attr = parts[1], parts[2]
                target_roles = {
                    "authorized_signer": {
                        "AUTHORIZED_SIGNER",
                        "SIGNER",
                        "OFFICER",
                        "MANAGER",
                        "MEMBER",
                    },
                    "owner_1": {"OWNER_1", "OWNER", "SHAREHOLDER"},
                    "owner_2": {"OWNER_2"},
                }.get(role_key, {role_key.upper()})
                for pf in base_by_path.values():
                    if pf.field_path.startswith("people.") and pf.field_path.endswith(".role"):
                        role_val = str(pf.normalized_value or "").strip().upper()
                        if role_val in target_roles:
                            pid = pf.field_path.split(".", 2)[1]
                            candidate_path = f"people.{pid}.{attr}"
                            if candidate_path in base_by_path:
                                return base_by_path[candidate_path]
        return None

    def _resolve_from_base_profile(
        self,
        field: TemplateFieldSpec,
        mappings: list[TemplateFieldMapping],
        base_by_path: dict[str, ProfileField],
        task_context: TaskContext,
    ) -> FillFieldPlan | None:
        export_vals = field.widgets[0].export_values if field.widgets else []
        primary = mappings[0]
        optional_paths = set(primary.parameters.get("optional_paths", []))

        resolved_pairs: list[tuple[str, Any]] = []
        inputs: list[ProvenanceInput] = []
        evidence: list[EvidenceRef] = []
        conflicts: list[ConflictRecord] = []
        scores: list[float] = []
        alerts: list[AlertLevel] = []
        tiers: list[ValueSourceTier] = []
        reasons: list[str] = []

        for mapping in mappings:
            path = mapping.field_path
            if path is None:
                continue
            pf = self._lookup_base_field(path, base_by_path)
            if (
                pf is None
                or pf.value_source_tier == ValueSourceTier.ABSTAIN_NULL
                or pf.normalized_value is None
            ):
                if path in optional_paths:
                    resolved_pairs.append((path, None))
                    continue
                if len(mappings) > 1 and any(
                    self._lookup_base_field(m.field_path or "", base_by_path) is not None
                    for m in mappings
                ):
                    return self._abstain(field, reason=f"MISSING_COMPOSITE_INPUT:{path}")
                return None

            resolved_pairs.append((path, pf.normalized_value))
            inputs.append(
                ProvenanceInput(
                    position=len(inputs) + 1,
                    profile_field_id=pf.profile_field_id,
                    field_path=pf.field_path,
                )
            )
            evidence.extend(pf.evidence)
            conflicts.extend(pf.conflicts)
            scores.append(pf.confidence_score)
            alerts.append(pf.alert_level)
            tiers.append(pf.value_source_tier)
            if pf.reason:
                reasons.append(pf.reason)
            elif pf.confirmation_status in (
                ConfirmationStatus.LOW_CONFIDENCE,
                ConfirmationStatus.CONFLICT,
            ):
                reasons.append(str(pf.confirmation_status))

        if not inputs:
            return None

        rendered = apply_transform(
            primary.transform_id,
            resolved_pairs,
            parameters=primary.parameters,
            export_values=export_vals,
        )
        if rendered is None:
            return self._abstain(
                field,
                reason="TRANSFORM_PRODUCED_EMPTY",
                inputs=inputs,
                conflicts=conflicts,
            )

        # Low-confidence and conflict fields are straight-filled (照常直出), never suppressed
        overall_tier = (
            ValueSourceTier.RULE_DERIVED
            if ValueSourceTier.RULE_DERIVED in tiers
            else ValueSourceTier.DOCUMENT_EXTRACTED
        )
        overall_alert = _worst_alert(*alerts) if alerts else AlertLevel.GREEN
        if (
            task_context.resolution.alert_level == AlertLevel.YELLOW
            and overall_alert == AlertLevel.GREEN
        ):
            # Keep field-level green unless field itself is low/conflict
            pass
        # Ensure LOW_CONFIDENCE / CONFLICT never falsely looks GREEN
        for m in mappings:
            if m.field_path:
                pf_chk = self._lookup_base_field(m.field_path, base_by_path)
                if pf_chk and pf_chk.confirmation_status in (
                    ConfirmationStatus.LOW_CONFIDENCE,
                    ConfirmationStatus.CONFLICT,
                ):
                    overall_alert = _worst_alert(overall_alert, AlertLevel.YELLOW)

        return FillFieldPlan(
            template_field_id=field.template_field_id,
            field_id=field.field_id,
            required=field.required,
            inputs=inputs,
            value_source_tier=overall_tier,
            output_value=rendered,
            reason="; ".join(dict.fromkeys(reasons)) if reasons else None,
            confidence_score=min(scores) if scores else 0.0,
            alert_level=overall_alert,
            conflicts=conflicts,
            provenance=FieldProvenance(inputs=inputs),
            evidence=deduplicate_evidence_refs(evidence),
        )

    def _derive_years_in_business(
        self,
        field: TemplateFieldSpec,
        base_by_path: dict[str, ProfileField],
        rules: RuleSnapshot,
        as_of_date: date,
    ) -> FillFieldPlan:
        formation_field = self._lookup_base_field("company.formation_date", base_by_path)
        if (
            formation_field is None
            or formation_field.value_source_tier == ValueSourceTier.ABSTAIN_NULL
            or formation_field.normalized_value is None
        ):
            return self._abstain(field, reason="MISSING_PREREQUISITE:company.formation_date")

        inp = ProvenanceInput(
            position=1,
            profile_field_id=formation_field.profile_field_id,
            field_path=formation_field.field_path,
        )
        if formation_field.confirmation_status not in (
            ConfirmationStatus.AUTO_CONFIRMED,
            ConfirmationStatus.HUMAN_CONFIRMED,
        ):
            return self._abstain(
                field,
                reason=f"UNCONFIRMED_PREREQUISITE:{formation_field.confirmation_status}",
                inputs=[inp],
                conflicts=list(formation_field.conflicts),
            )

        parsed_date = self._parse_date(formation_field.normalized_value)
        if parsed_date is None:
            return self._abstain(
                field,
                reason="INVALID_FORMATION_DATE",
                alert_level=AlertLevel.RED,
                inputs=[inp],
            )
        if parsed_date > as_of_date:
            return self._abstain(
                field,
                reason="FUTURE_FORMATION_DATE_REJECTED",
                alert_level=AlertLevel.RED,
                inputs=[inp],
            )

        years = as_of_date.year - parsed_date.year
        if (as_of_date.month, as_of_date.day) < (parsed_date.month, parsed_date.day):
            years -= 1

        return FillFieldPlan(
            template_field_id=field.template_field_id,
            field_id=field.field_id,
            required=field.required,
            inputs=[inp],
            value_source_tier=ValueSourceTier.RULE_DERIVED,
            output_value=str(years),
            reason=None,
            confidence_score=formation_field.confidence_score,
            alert_level=formation_field.alert_level,
            conflicts=list(formation_field.conflicts),
            provenance=FieldProvenance(
                algorithm="anniversary_years",
                inputs=[inp],
                rule_id="rule.years_in_business",
                rule_version=rules.rule_version,
                as_of_date=as_of_date,
            ),
            evidence=list(formation_field.evidence),
        )

    def _derive_cbp_importer_number(
        self,
        field: TemplateFieldSpec,
        base_by_path: dict[str, ProfileField],
        rules: RuleSnapshot,
        as_of_date: date,
    ) -> FillFieldPlan:
        explicit = self._lookup_base_field("importer.cbp_number", base_by_path)
        ein_field = self._lookup_base_field("company.ein", base_by_path)
        suffix = str(rules.definitions.get("cbp_importer_suffix", "00"))

        derived_val: str | None = None
        if ein_field is not None and ein_field.normalized_value is not None:
            formatted_ein = format_ein(ein_field.normalized_value)
            if re.fullmatch(r"\d{2}-\d{7}", formatted_ein):
                derived_val = f"{formatted_ein}{suffix}"

        if explicit is not None and explicit.normalized_value is not None:
            explicit_val = str(explicit.normalized_value).strip()
            inp = ProvenanceInput(
                position=1,
                profile_field_id=explicit.profile_field_id,
                field_path=explicit.field_path,
            )
            if derived_val is not None and explicit_val != derived_val:
                return FillFieldPlan(
                    template_field_id=field.template_field_id,
                    field_id=field.field_id,
                    required=field.required,
                    inputs=[inp],
                    value_source_tier=explicit.value_source_tier,
                    output_value=explicit_val,
                    reason="CBP_IMPORTER_SUFFIX_CONFLICT",
                    confidence_score=explicit.confidence_score,
                    alert_level=_worst_alert(explicit.alert_level, AlertLevel.YELLOW),
                    conflicts=list(explicit.conflicts),
                    provenance=FieldProvenance(inputs=[inp]),
                    evidence=list(explicit.evidence),
                )
            return FillFieldPlan(
                template_field_id=field.template_field_id,
                field_id=field.field_id,
                required=field.required,
                inputs=[inp],
                value_source_tier=explicit.value_source_tier,
                output_value=explicit_val,
                reason=explicit.reason,
                confidence_score=explicit.confidence_score,
                alert_level=explicit.alert_level,
                conflicts=list(explicit.conflicts),
                provenance=FieldProvenance(inputs=[inp]),
                evidence=list(explicit.evidence),
            )

        if ein_field is None or derived_val is None:
            return self._abstain(field, reason="MISSING_OR_INVALID_EIN")

        inp = ProvenanceInput(
            position=1,
            profile_field_id=ein_field.profile_field_id,
            field_path=ein_field.field_path,
        )
        if ein_field.confirmation_status not in (
            ConfirmationStatus.AUTO_CONFIRMED,
            ConfirmationStatus.HUMAN_CONFIRMED,
        ):
            return self._abstain(
                field,
                reason=f"UNCONFIRMED_PREREQUISITE:{ein_field.confirmation_status}",
                inputs=[inp],
            )

        return FillFieldPlan(
            template_field_id=field.template_field_id,
            field_id=field.field_id,
            required=field.required,
            inputs=[inp],
            value_source_tier=ValueSourceTier.RULE_DERIVED,
            output_value=derived_val,
            confidence_score=ein_field.confidence_score,
            alert_level=ein_field.alert_level,
            conflicts=list(ein_field.conflicts),
            provenance=FieldProvenance(
                algorithm="ein_plus_suffix",
                inputs=[inp],
                rule_id="rule.cbp_importer_number",
                rule_version=rules.rule_version,
                as_of_date=as_of_date,
            ),
            evidence=list(ein_field.evidence),
        )

    def _derive_nonresident_importer(
        self,
        field: TemplateFieldSpec,
        base_by_path: dict[str, ProfileField],
        rules: RuleSnapshot,
        as_of_date: date,
    ) -> FillFieldPlan:
        country_field = self._lookup_base_field("company.registration_country", base_by_path)
        state_field = self._lookup_base_field("company.registration_state", base_by_path)

        inputs: list[ProvenanceInput] = []
        scores: list[float] = []
        alerts: list[AlertLevel] = []
        evidence: list[EvidenceRef] = []

        country_us: bool | None = None
        if country_field and country_field.normalized_value is not None:
            inputs.append(
                ProvenanceInput(
                    position=len(inputs) + 1,
                    profile_field_id=country_field.profile_field_id,
                    field_path=country_field.field_path,
                )
            )
            scores.append(country_field.confidence_score)
            alerts.append(country_field.alert_level)
            evidence.extend(country_field.evidence)
            c_norm = str(country_field.normalized_value).strip().upper()
            if c_norm in _US_COUNTRY_NAMES:
                country_us = True
            elif c_norm:
                country_us = False

        state_us: bool | None = None
        if state_field and state_field.normalized_value is not None:
            inputs.append(
                ProvenanceInput(
                    position=len(inputs) + 1,
                    profile_field_id=state_field.profile_field_id,
                    field_path=state_field.field_path,
                )
            )
            scores.append(state_field.confidence_score)
            alerts.append(state_field.alert_level)
            evidence.extend(state_field.evidence)
            s_norm = str(state_field.normalized_value).strip().upper()
            if s_norm in _US_STATE_CODES:
                state_us = True
            elif s_norm:
                state_us = False

        if country_us is not None and state_us is not None and country_us != state_us:
            return self._abstain(
                field,
                reason="CONFLICTING_JURISDICTION_FOR_NONRESIDENT",
                inputs=inputs,
            )

        is_us = country_us if country_us is not None else state_us
        if is_us is None:
            return self._abstain(field, reason="INSUFFICIENT_JURISDICTION_DATA")

        val = "N" if is_us else "Y"
        return FillFieldPlan(
            template_field_id=field.template_field_id,
            field_id=field.field_id,
            required=field.required,
            inputs=inputs,
            value_source_tier=ValueSourceTier.RULE_DERIVED,
            output_value=val,
            confidence_score=min(scores) if scores else 0.0,
            alert_level=_worst_alert(*alerts) if alerts else AlertLevel.GREEN,
            provenance=FieldProvenance(
                algorithm="jurisdiction_table",
                inputs=inputs,
                rule_id="rule.nonresident_importer",
                rule_version=rules.rule_version,
                as_of_date=as_of_date,
            ),
            evidence=evidence,
        )

    def _derive_checklist(
        self,
        *,
        field: TemplateFieldSpec,
        rule_id: str,
        base_profile: BaseProfile,
        task_context: TaskContext,
        rules: RuleSnapshot,
        as_of_date: date,
    ) -> FillFieldPlan:
        cats = set(task_context.checklist_doc_categories)
        required_cats: dict[str, set[DocumentCategory]] = {
            "rule.checklist_articles": {
                DocumentCategory.ARTICLES_OF_ORG,
                DocumentCategory.SOS_FILING_APPROVAL,
            },
            "rule.checklist_ein_proof": {DocumentCategory.IRS_CP575_EIN},
            "rule.checklist_address_proof": {DocumentCategory.ADDRESS_VERIFICATION},
        }
        matched = cats & required_cats.get(rule_id, set())
        if not matched:
            return self._abstain(field, reason="CHECKLIST_EVIDENCE_NOT_PRESENT")

        return FillFieldPlan(
            template_field_id=field.template_field_id,
            field_id=field.field_id,
            required=field.required,
            inputs=[],
            value_source_tier=ValueSourceTier.RULE_DERIVED,
            output_value="Y",
            confidence_score=1.0,
            alert_level=AlertLevel.GREEN,
            provenance=FieldProvenance(
                algorithm="checklist_category_match",
                inputs=[],
                rule_id=rule_id,
                rule_version=rules.rule_version,
                as_of_date=as_of_date,
                document_refs=list(base_profile.document_refs),
            ),
            evidence=[],
        )

    def _try_default_rule(
        self,
        *,
        field: TemplateFieldSpec,
        schema: TemplateSchema,
        base_by_path: dict[str, ProfileField],
        task_context: TaskContext,
        rules: RuleSnapshot,
        as_of_date: date,
        default_rule: DefaultRuleSpec,
    ) -> FillFieldPlan:
        enabled_list = set(rules.definitions.get("enabled_default_rules", []))
        is_rule_enabled = (
            default_rule.enabled
            or rules.default_rules_enabled
            or (default_rule.rule_id in enabled_list)
        )
        if not is_rule_enabled:
            return self._abstain(field, reason="DEFAULT_RULE_DISABLED")

        for path in default_rule.conditions.get("forbid_if_paths_truthy", []):
            pf = self._lookup_base_field(path, base_by_path)
            if pf is not None and pf.normalized_value is not None:
                b = normalize_bool_token(pf.normalized_value)
                if b is True or (b is None and str(pf.normalized_value).strip()):
                    return self._abstain(field, reason=f"DEFAULT_BLOCKED_BY_EVIDENCE:{path}")
            tc = task_context.application.get(path) or task_context.ad_hoc.get(path)
            if tc is not None and tc.value is not None:
                b = normalize_bool_token(tc.value)
                if b is True or (b is None and str(tc.value).strip()):
                    return self._abstain(field, reason=f"DEFAULT_BLOCKED_BY_CONTEXT:{path}")

        return FillFieldPlan(
            template_field_id=field.template_field_id,
            field_id=field.field_id,
            required=field.required,
            inputs=[],
            value_source_tier=ValueSourceTier.TEMPLATE_DEFAULT,
            output_value=default_rule.value,
            reason=f"TEMPLATE_DEFAULT:{default_rule.rule_id}",
            confidence_score=0.0,
            alert_level=AlertLevel.YELLOW,
            provenance=FieldProvenance(
                algorithm="template_default_baseline",
                inputs=[],
                rule_id=default_rule.rule_id,
                rule_version=default_rule.rule_version,
                as_of_date=as_of_date,
                template_id=schema.template_id,
            ),
            evidence=[],
        )

    @staticmethod
    def _parse_date(value: Any) -> date | None:
        if isinstance(value, date) and not isinstance(value, datetime):
            return value
        if isinstance(value, datetime):
            return value.date()
        text = str(value).strip()
        for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"):
            try:
                return datetime.strptime(text, fmt).date()
            except ValueError:
                continue
        return None
