"""Deterministic rule derivation engine (AI design §4.3 & CR-03)."""

from __future__ import annotations

import calendar
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date

from apd.contracts import (
    AlertLevel,
    AuthorityLevel,
    ConfirmationStatus,
    ConflictCandidate,
    ConflictDecision,
    ConflictRecord,
    DocumentCategory,
    DocumentRef,
    FieldProvenance,
    IRRef,
    ParseIR,
    ProfileField,
    ProvenanceInput,
    RuleSnapshot,
    ValueSourceTier,
)
from apd.profiles.normalizer import US_STATE_CODES, normalize_ein

SECTION10_CATEGORY_MAP: dict[str, tuple[DocumentCategory, ...]] = {
    "checklist.articles_available": (
        DocumentCategory.ARTICLES_OF_ORG,
        DocumentCategory.SOS_FILING_APPROVAL,
    ),
    "checklist.irs_ein_proof_available": (DocumentCategory.IRS_CP575_EIN,),
    "checklist.address_proof_available": (DocumentCategory.ADDRESS_VERIFICATION,),
    "checklist.personal_id_available": (
        DocumentCategory.PERSONAL_ID_PASSPORT,
        DocumentCategory.PERSONAL_ID_DL_BACK,
    ),
    "checklist.client_pii_note_available": (DocumentCategory.CLIENT_TEXT_NOTE_PII,),
    "checklist.client_contact_available": (DocumentCategory.CLIENT_TEXT_CONTACT,),
}

_CONFIRMED_STATUSES: frozenset[ConfirmationStatus] = frozenset(
    {ConfirmationStatus.AUTO_CONFIRMED, ConfirmationStatus.HUMAN_CONFIRMED}
)


@dataclass(frozen=True)
class Section10AvailabilityResult:
    """Projection-ready Section 10 checklist availability derivation result."""

    field_path: str
    value: str | None
    value_source_tier: ValueSourceTier
    confidence_score: float
    alert_level: AlertLevel
    rule_id: str
    rule_version: str
    as_of_date: date
    matched_doc_pages: tuple[tuple[str, tuple[int, ...]], ...] = ()
    document_refs: tuple[DocumentRef, ...] = ()
    reason: str | None = None


@dataclass
class RuleEngineOutput:
    """Derived static fields and conflicts produced for BaseProfile."""

    derived_fields: list[ProfileField] = field(default_factory=list)
    conflicts: list[ConflictRecord] = field(default_factory=list)
    replaced_paths: set[str] = field(default_factory=set)


def _is_confirmed_prerequisite(field_obj: ProfileField | None) -> bool:
    if field_obj is None or field_obj.normalized_value is None:
        return False
    if field_obj.alert_level == AlertLevel.RED:
        return False
    return field_obj.confirmation_status in _CONFIRMED_STATUSES


def _compute_years_in_business(
    formation_date: date,
    as_of_date: date,
    *,
    leap_day_policy: str = "MAR_01",
) -> int:
    years = as_of_date.year - formation_date.year
    if (
        formation_date.month == 2
        and formation_date.day == 29
        and not calendar.isleap(as_of_date.year)
    ):
        anniv = (2, 28) if leap_day_policy.upper() == "FEB_28" else (3, 1)
    else:
        anniv = (formation_date.month, formation_date.day)
    if (as_of_date.month, as_of_date.day) < anniv:
        years -= 1
    return years


def derive_years_in_business(
    formation_field: ProfileField | None,
    *,
    as_of_date: date,
    rules: RuleSnapshot,
) -> ProfileField:
    """Derive company.years_in_business relative to frozen as_of_date."""
    field_path = "company.years_in_business"
    rule_id = "rule.company.years_in_business"
    inputs = (
        [
            ProvenanceInput(
                position=1,
                profile_field_id=formation_field.profile_field_id,
                field_path="company.formation_date",
            )
        ]
        if formation_field is not None
        else []
    )
    if formation_field is None or formation_field.normalized_value is None:
        return ProfileField(
            profile_field_id="pf-company-years_in_business",
            field_path=field_path,
            normalized_value=None,
            value_source_tier=ValueSourceTier.ABSTAIN_NULL,
            confidence_score=0.0,
            alert_level=AlertLevel.YELLOW,
            confirmation_status=ConfirmationStatus.MISSING,
            provenance=FieldProvenance(
                algorithm="anniversary_diff",
                inputs=inputs,
                rule_id=rule_id,
                rule_version=rules.rule_version,
                as_of_date=as_of_date,
            ),
            reason="MISSING_FORMATION_DATE",
        )

    if not _is_confirmed_prerequisite(formation_field):
        return ProfileField(
            profile_field_id="pf-company-years_in_business",
            field_path=field_path,
            normalized_value=None,
            value_source_tier=ValueSourceTier.ABSTAIN_NULL,
            confidence_score=0.0,
            alert_level=AlertLevel.YELLOW,
            confirmation_status=ConfirmationStatus.MISSING,
            provenance=FieldProvenance(
                algorithm="anniversary_diff",
                inputs=inputs,
                rule_id=rule_id,
                rule_version=rules.rule_version,
                as_of_date=as_of_date,
            ),
            reason=f"PREREQUISITE_UNCONFIRMED:{formation_field.confirmation_status.value}",
        )

    try:
        formation_dt = date.fromisoformat(str(formation_field.normalized_value))
    except ValueError:
        return ProfileField(
            profile_field_id="pf-company-years_in_business",
            field_path=field_path,
            normalized_value=None,
            value_source_tier=ValueSourceTier.ABSTAIN_NULL,
            confidence_score=0.0,
            alert_level=AlertLevel.RED,
            confirmation_status=ConfirmationStatus.MISSING,
            provenance=FieldProvenance(
                algorithm="anniversary_diff",
                inputs=inputs,
                rule_id=rule_id,
                rule_version=rules.rule_version,
                as_of_date=as_of_date,
            ),
            reason="INVALID_FORMATION_DATE",
        )

    if formation_dt > as_of_date:
        return ProfileField(
            profile_field_id="pf-company-years_in_business",
            field_path=field_path,
            normalized_value=None,
            value_source_tier=ValueSourceTier.ABSTAIN_NULL,
            confidence_score=0.0,
            alert_level=AlertLevel.RED,
            confirmation_status=ConfirmationStatus.MISSING,
            provenance=FieldProvenance(
                algorithm="anniversary_diff",
                inputs=inputs,
                rule_id=rule_id,
                rule_version=rules.rule_version,
                as_of_date=as_of_date,
            ),
            reason="FUTURE_FORMATION_DATE",
        )

    leap_policy = str(rules.definitions.get("leap_day_anniversary_policy", "MAR_01"))
    years = _compute_years_in_business(formation_dt, as_of_date, leap_day_policy=leap_policy)
    return ProfileField(
        profile_field_id="pf-company-years_in_business",
        field_path=field_path,
        normalized_value=years,
        value_source_tier=ValueSourceTier.RULE_DERIVED,
        confidence_score=formation_field.confidence_score,
        alert_level=formation_field.alert_level,
        confirmation_status=ConfirmationStatus.AUTO_CONFIRMED,
        provenance=FieldProvenance(
            algorithm="anniversary_diff",
            inputs=inputs,
            rule_id=rule_id,
            rule_version=rules.rule_version,
            as_of_date=as_of_date,
            document_refs=formation_field.provenance.document_refs,
            normalization_trace=[f"leap_day_policy:{leap_policy}"],
        ),
    )


def derive_cbp_importer_number(
    ein_field: ProfileField | None,
    *,
    extracted_cbp_field: ProfileField | None = None,
    as_of_date: date,
    rules: RuleSnapshot,
) -> tuple[ProfileField, ConflictRecord | None]:
    """Derive importer.cbp_number from EIN + suffix (default '00'), surfacing suffix conflicts."""
    field_path = "importer.cbp_number"
    rule_id = "rule.importer.cbp_number"
    suffix = str(rules.definitions.get("cbp_importer_suffix", "00"))
    inputs = (
        [
            ProvenanceInput(
                position=1,
                profile_field_id=ein_field.profile_field_id,
                field_path="company.ein",
            )
        ]
        if ein_field is not None
        else []
    )

    if not _is_confirmed_prerequisite(ein_field) or ein_field is None:
        if extracted_cbp_field is not None:
            return extracted_cbp_field, None
        return (
            ProfileField(
                profile_field_id="pf-importer-cbp_number",
                field_path=field_path,
                normalized_value=None,
                value_source_tier=ValueSourceTier.ABSTAIN_NULL,
                confidence_score=0.0,
                alert_level=AlertLevel.YELLOW,
                confirmation_status=ConfirmationStatus.MISSING,
                provenance=FieldProvenance(
                    algorithm="ein_plus_cbp_suffix",
                    inputs=inputs,
                    rule_id=rule_id,
                    rule_version=rules.rule_version,
                    as_of_date=as_of_date,
                ),
                reason="MISSING_OR_UNCONFIRMED_EIN",
            ),
            None,
        )

    ein_norm = normalize_ein(str(ein_field.normalized_value))
    if not ein_norm.valid or not ein_norm.normalized_value:
        return (
            ProfileField(
                profile_field_id="pf-importer-cbp_number",
                field_path=field_path,
                normalized_value=None,
                value_source_tier=ValueSourceTier.ABSTAIN_NULL,
                confidence_score=0.0,
                alert_level=AlertLevel.RED,
                confirmation_status=ConfirmationStatus.MISSING,
                provenance=FieldProvenance(
                    algorithm="ein_plus_cbp_suffix",
                    inputs=inputs,
                    rule_id=rule_id,
                    rule_version=rules.rule_version,
                    as_of_date=as_of_date,
                ),
                reason="INVALID_EIN_FOR_CBP_DERIVATION",
            ),
            None,
        )

    derived_val = f"{ein_norm.normalized_value}{suffix}"

    # Check if an explicit importer.cbp_number was extracted from a document
    if extracted_cbp_field is not None and extracted_cbp_field.normalized_value is not None:
        ext_val = str(extracted_cbp_field.normalized_value)
        if ext_val == derived_val:
            # Corroborated: return derived or extracted without conflict
            return (
                ProfileField(
                    profile_field_id="pf-importer-cbp_number",
                    field_path=field_path,
                    raw_value=extracted_cbp_field.raw_value,
                    normalized_value=derived_val,
                    value_source_tier=ValueSourceTier.RULE_DERIVED,
                    confidence_score=ein_field.confidence_score,
                    alert_level=AlertLevel.GREEN,
                    confirmation_status=ConfirmationStatus.AUTO_CONFIRMED,
                    evidence=extracted_cbp_field.evidence,
                    provenance=FieldProvenance(
                        algorithm="ein_plus_cbp_suffix",
                        inputs=inputs,
                        rule_id=rule_id,
                        rule_version=rules.rule_version,
                        as_of_date=as_of_date,
                        document_refs=ein_field.provenance.document_refs,
                        normalization_trace=[f"corroborates_extracted:{ext_val}"],
                    ),
                ),
                None,
            )

        # Explicit extracted CBP suffix differs from EIN+00 -> enter conflict!
        candidates: list[ConflictCandidate] = []
        for idx, ev in enumerate(extracted_cbp_field.evidence, start=1):
            candidates.append(
                ConflictCandidate(
                    candidate_id=f"cand-ext-{idx}",
                    normalized_value=ext_val,
                    raw_value=str(extracted_cbp_field.raw_value or ext_val),
                    authority_level=AuthorityLevel.LEVEL_2,
                    doc_id=ev.doc_id,
                    page=ev.page,
                    element_id=ev.element_id,
                    evidence_snippet=ev.evidence_snippet,
                )
            )
        for idx, ev in enumerate(ein_field.evidence, start=1):
            candidates.append(
                ConflictCandidate(
                    candidate_id=f"cand-rule-{idx}",
                    normalized_value=derived_val,
                    raw_value=str(ein_field.raw_value or ein_norm.normalized_value),
                    authority_level=AuthorityLevel.LEVEL_1,
                    doc_id=ev.doc_id,
                    page=ev.page,
                    element_id=ev.element_id,
                    evidence_snippet=ev.evidence_snippet,
                )
            )
        conflict = ConflictRecord(
            field_path=field_path,
            decision=ConflictDecision.FALLBACK,
            reason="CBP_IMPORTER_SUFFIX_CONFLICT_EXTRACTED_VS_EIN_RULE",
            selected_value=ext_val,
            candidates=candidates,
        )
        conflicted_field = ProfileField(
            profile_field_id="pf-importer-cbp_number",
            field_path=field_path,
            raw_value=extracted_cbp_field.raw_value,
            normalized_value=ext_val,
            value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
            confidence_score=min(extracted_cbp_field.confidence_score, ein_field.confidence_score),
            alert_level=AlertLevel.YELLOW,
            confirmation_status=ConfirmationStatus.CONFLICT,
            evidence=extracted_cbp_field.evidence,
            provenance=FieldProvenance(
                algorithm="ein_plus_cbp_suffix",
                inputs=inputs,
                rule_id=rule_id,
                rule_version=rules.rule_version,
                as_of_date=as_of_date,
                document_refs=extracted_cbp_field.provenance.document_refs,
                normalization_trace=[f"derived_alternative:{derived_val}"],
            ),
            conflicts=[conflict],
            reason=conflict.reason,
        )
        return conflicted_field, conflict

    return (
        ProfileField(
            profile_field_id="pf-importer-cbp_number",
            field_path=field_path,
            normalized_value=derived_val,
            value_source_tier=ValueSourceTier.RULE_DERIVED,
            confidence_score=ein_field.confidence_score,
            alert_level=ein_field.alert_level,
            confirmation_status=ConfirmationStatus.AUTO_CONFIRMED,
            provenance=FieldProvenance(
                algorithm="ein_plus_cbp_suffix",
                inputs=inputs,
                rule_id=rule_id,
                rule_version=rules.rule_version,
                as_of_date=as_of_date,
                document_refs=ein_field.provenance.document_refs,
                normalization_trace=[f"cbp_suffix:{suffix}"],
            ),
        ),
        None,
    )


def derive_nonresident_importer(
    country_field: ProfileField | None,
    state_field: ProfileField | None,
    *,
    operating_country_field: ProfileField | None = None,
    as_of_date: date,
    rules: RuleSnapshot,
) -> ProfileField:
    """Derive importer.nonresident ('Y'/'N') from registration country and state decision table."""
    field_path = "importer.nonresident"
    rule_id = "rule.importer.nonresident"
    inputs: list[ProvenanceInput] = []
    doc_refs: list[DocumentRef] = []
    if country_field is not None:
        inputs.append(
            ProvenanceInput(
                position=len(inputs) + 1,
                profile_field_id=country_field.profile_field_id,
                field_path="company.registration_country",
            )
        )
        doc_refs.extend(country_field.provenance.document_refs)
    if state_field is not None:
        inputs.append(
            ProvenanceInput(
                position=len(inputs) + 1,
                profile_field_id=state_field.profile_field_id,
                field_path="company.registration_state",
            )
        )
        doc_refs.extend(state_field.provenance.document_refs)

    country_ok = _is_confirmed_prerequisite(country_field)
    state_ok = _is_confirmed_prerequisite(state_field)

    if not country_ok:
        return ProfileField(
            profile_field_id="pf-importer-nonresident",
            field_path=field_path,
            normalized_value=None,
            value_source_tier=ValueSourceTier.ABSTAIN_NULL,
            confidence_score=0.0,
            alert_level=AlertLevel.YELLOW,
            confirmation_status=ConfirmationStatus.MISSING,
            provenance=FieldProvenance(
                algorithm="jurisdiction_decision_table",
                inputs=inputs,
                rule_id=rule_id,
                rule_version=rules.rule_version,
                as_of_date=as_of_date,
            ),
            reason="INSUFFICIENT_JURISDICTION_INFO",
        )

    assert country_field is not None
    country_code = str(country_field.normalized_value).upper()
    state_code = str(state_field.normalized_value).upper() if state_ok and state_field else None

    if operating_country_field is not None and _is_confirmed_prerequisite(operating_country_field):
        op_country = str(operating_country_field.normalized_value).upper()
        if op_country != country_code:
            return ProfileField(
                profile_field_id="pf-importer-nonresident",
                field_path=field_path,
                normalized_value=None,
                value_source_tier=ValueSourceTier.ABSTAIN_NULL,
                confidence_score=0.0,
                alert_level=AlertLevel.YELLOW,
                confirmation_status=ConfirmationStatus.MISSING,
                provenance=FieldProvenance(
                    algorithm="jurisdiction_decision_table",
                    inputs=inputs,
                    rule_id=rule_id,
                    rule_version=rules.rule_version,
                    as_of_date=as_of_date,
                ),
                reason="CONTRADICTORY_REGISTRATION_AND_OPERATING_COUNTRY",
            )

    if country_code == "US":
        if not state_ok or state_code is None:
            return ProfileField(
                profile_field_id="pf-importer-nonresident",
                field_path=field_path,
                normalized_value=None,
                value_source_tier=ValueSourceTier.ABSTAIN_NULL,
                confidence_score=0.0,
                alert_level=AlertLevel.YELLOW,
                confirmation_status=ConfirmationStatus.MISSING,
                provenance=FieldProvenance(
                    algorithm="jurisdiction_decision_table",
                    inputs=inputs,
                    rule_id=rule_id,
                    rule_version=rules.rule_version,
                    as_of_date=as_of_date,
                ),
                reason="INSUFFICIENT_US_STATE_INFO",
            )
        if state_code not in US_STATE_CODES:
            return ProfileField(
                profile_field_id="pf-importer-nonresident",
                field_path=field_path,
                normalized_value=None,
                value_source_tier=ValueSourceTier.ABSTAIN_NULL,
                confidence_score=0.0,
                alert_level=AlertLevel.YELLOW,
                confirmation_status=ConfirmationStatus.MISSING,
                provenance=FieldProvenance(
                    algorithm="jurisdiction_decision_table",
                    inputs=inputs,
                    rule_id=rule_id,
                    rule_version=rules.rule_version,
                    as_of_date=as_of_date,
                ),
                reason="CONTRADICTORY_US_COUNTRY_NON_US_STATE",
            )
        assert state_field is not None
        conf = min(country_field.confidence_score, state_field.confidence_score)
        return ProfileField(
            profile_field_id="pf-importer-nonresident",
            field_path=field_path,
            normalized_value="N",
            value_source_tier=ValueSourceTier.RULE_DERIVED,
            confidence_score=conf,
            alert_level=AlertLevel.GREEN,
            confirmation_status=ConfirmationStatus.AUTO_CONFIRMED,
            provenance=FieldProvenance(
                algorithm="jurisdiction_decision_table",
                inputs=inputs,
                rule_id=rule_id,
                rule_version=rules.rule_version,
                as_of_date=as_of_date,
                document_refs=doc_refs,
            ),
        )

    # Non-US registration country
    if state_code is not None and state_code in US_STATE_CODES:
        return ProfileField(
            profile_field_id="pf-importer-nonresident",
            field_path=field_path,
            normalized_value=None,
            value_source_tier=ValueSourceTier.ABSTAIN_NULL,
            confidence_score=0.0,
            alert_level=AlertLevel.YELLOW,
            confirmation_status=ConfirmationStatus.MISSING,
            provenance=FieldProvenance(
                algorithm="jurisdiction_decision_table",
                inputs=inputs,
                rule_id=rule_id,
                rule_version=rules.rule_version,
                as_of_date=as_of_date,
            ),
            reason="CONTRADICTORY_FOREIGN_COUNTRY_US_STATE",
        )

    return ProfileField(
        profile_field_id="pf-importer-nonresident",
        field_path=field_path,
        normalized_value="Y",
        value_source_tier=ValueSourceTier.RULE_DERIVED,
        confidence_score=country_field.confidence_score,
        alert_level=country_field.alert_level,
        confirmation_status=ConfirmationStatus.AUTO_CONFIRMED,
        provenance=FieldProvenance(
            algorithm="jurisdiction_decision_table",
            inputs=inputs,
            rule_id=rule_id,
            rule_version=rules.rule_version,
            as_of_date=as_of_date,
            document_refs=doc_refs,
        ),
    )


def derive_section10_availability(
    ir_pairs: Sequence[tuple[IRRef, ParseIR]],
    *,
    rules: RuleSnapshot,
    as_of_date: date,
    conflicted_doc_ids: set[str] | None = None,
    min_confidence: float = 0.5,
) -> dict[str, Section10AvailabilityResult]:
    """Derive Section 10 checklist.* availability ('Y' only; never infer 'N' when missing)."""
    blocked_docs = conflicted_doc_ids or set()
    results: dict[str, Section10AvailabilityResult] = {}

    for checklist_path, target_cats in SECTION10_CATEGORY_MAP.items():
        matched_doc_pages: list[tuple[str, tuple[int, ...]]] = []
        doc_refs: list[DocumentRef] = []
        confidences: list[float] = []
        had_conflict_exclusion = False

        for ir_ref, ir in ir_pairs:
            failed_set = {fp.page for fp in ir.failed_pages} | set(ir_ref.failed_pages)
            doc_pages: list[int] = []
            doc_confs: list[float] = []
            for cls_item in ir.classifications:
                if cls_item.category not in target_cats:
                    continue
                if cls_item.confidence is not None and cls_item.confidence < min_confidence:
                    continue
                usable_pages = [p for p in cls_item.pages if p not in failed_set]
                if not usable_pages:
                    continue
                if ir.doc_id in blocked_docs:
                    had_conflict_exclusion = True
                    continue
                doc_pages.extend(usable_pages)
                doc_confs.append(
                    float(cls_item.confidence) if cls_item.confidence is not None else 1.0
                )

            if doc_pages:
                unique_pages = tuple(sorted(set(doc_pages)))
                matched_doc_pages.append((ir.doc_id, unique_pages))
                doc_refs.append(
                    DocumentRef(
                        doc_id=ir_ref.doc_id,
                        parse_task_id=ir_ref.parse_task_id,
                        artifact_id=ir_ref.artifact_id,
                        failed_pages=tuple(sorted(failed_set)),
                    )
                )
                confidences.append(max(doc_confs))

        rule_id = f"rule.{checklist_path}"
        if matched_doc_pages:
            results[checklist_path] = Section10AvailabilityResult(
                field_path=checklist_path,
                value="Y",
                value_source_tier=ValueSourceTier.RULE_DERIVED,
                confidence_score=round(max(confidences), 5),
                alert_level=AlertLevel.GREEN,
                rule_id=rule_id,
                rule_version=rules.rule_version,
                as_of_date=as_of_date,
                matched_doc_pages=tuple(matched_doc_pages),
                document_refs=tuple(doc_refs),
            )
        else:
            results[checklist_path] = Section10AvailabilityResult(
                field_path=checklist_path,
                value=None,
                value_source_tier=ValueSourceTier.ABSTAIN_NULL,
                confidence_score=0.0,
                alert_level=AlertLevel.YELLOW,
                rule_id=rule_id,
                rule_version=rules.rule_version,
                as_of_date=as_of_date,
                reason=(
                    "ENTITY_CONFLICT_ISOLATED"
                    if had_conflict_exclusion
                    else "UNIDENTIFIED_OR_NOT_UPLOADED"
                ),
            )

    return results


def apply_static_rules(
    *,
    extracted_fields: list[ProfileField],
    as_of_date: date,
    rules: RuleSnapshot,
) -> RuleEngineOutput:
    """Apply static BaseProfile derivation rules (years_in_business, cbp_number, nonresident)."""
    by_path = {f.field_path: f for f in extracted_fields}
    out = RuleEngineOutput()

    years_field = derive_years_in_business(
        by_path.get("company.formation_date"),
        as_of_date=as_of_date,
        rules=rules,
    )
    out.derived_fields.append(years_field)
    out.replaced_paths.add(years_field.field_path)

    cbp_field, cbp_conflict = derive_cbp_importer_number(
        by_path.get("company.ein"),
        extracted_cbp_field=by_path.get("importer.cbp_number"),
        as_of_date=as_of_date,
        rules=rules,
    )
    out.derived_fields.append(cbp_field)
    out.replaced_paths.add(cbp_field.field_path)
    if cbp_conflict is not None:
        out.conflicts.append(cbp_conflict)

    nonres_field = derive_nonresident_importer(
        by_path.get("company.registration_country"),
        by_path.get("company.registration_state"),
        operating_country_field=by_path.get("company.operating_country"),
        as_of_date=as_of_date,
        rules=rules,
    )
    out.derived_fields.append(nonres_field)
    out.replaced_paths.add(nonres_field.field_path)

    return out
