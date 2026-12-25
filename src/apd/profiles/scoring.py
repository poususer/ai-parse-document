"""Authority priors, confidence scoring, and conflict arbitration/fallback (AI §4.1–4.2)."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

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
    MaskingMode,
    MatchMethod,
    ModelBudget,
    ModelGateway,
    ModelPurpose,
    ModelRequest,
    ProfileField,
    SensitivityLevel,
    SourceRef,
    ValueSourceTier,
)
from apd.profiles.calibration import ConfidenceCalibrator
from apd.profiles.extractor import (
    ExtractedCandidate,
    deduplicate_evidence_refs,
    evidence_snippet_priority_key,
)
from apd.profiles.normalizer import is_city_spelling_typo

_AUTHORITY_SCORES: dict[AuthorityLevel | None, float] = {
    AuthorityLevel.LEVEL_1: 1.00,
    AuthorityLevel.LEVEL_2: 0.85,
    AuthorityLevel.LEVEL_3: 0.70,
    AuthorityLevel.LEVEL_4: 0.60,
    None: 0.50,
}

_KEY_NUMBER_PATHS: frozenset[str] = frozenset(
    {
        "company.ein",
        "company.registration_number",
        "importer.cbp_number",
    }
)

_SENSITIVE_EXTRACT_WHITELIST: frozenset[str] = frozenset(
    {
        "company.legal_name",
        "company.ein",
        "company.registration_number",
        "company.formation_date",
        "company.registration_country",
        "company.registration_state",
    }
)


def _is_key_number_field(field_path: str) -> bool:
    return field_path in _KEY_NUMBER_PATHS or field_path.endswith(
        (".passport_number", ".ssn", ".id_number")
    )


def _field_authority_rank(field_path: str, cand: ExtractedCandidate) -> tuple[int, int]:
    """Return (group_rank, base_authority_rank); lower is higher priority."""
    base_rank = int(cand.authority_level) if cand.authority_level is not None else 99
    if field_path == "company.ein":
        if cand.doc_category == DocumentCategory.IRS_CP575_EIN:
            return (0, base_rank)
        if cand.doc_category in {
            DocumentCategory.ARTICLES_OF_ORG,
            DocumentCategory.SOS_FILING_APPROVAL,
        }:
            return (1, base_rank)
        return (4, base_rank)

    if field_path.startswith("people.") and field_path.endswith(
        (".birth_date", ".name", ".id_expiry_date", ".passport_number", ".nationality")
    ):
        if cand.doc_category == DocumentCategory.PERSONAL_ID_PASSPORT and cand.mrz_verified:
            return (0, base_rank)
        if cand.doc_category == DocumentCategory.PERSONAL_ID_PASSPORT:
            return (1, base_rank)
        if cand.doc_category in {
            DocumentCategory.IRS_CP575_EIN,
            DocumentCategory.ARTICLES_OF_ORG,
        }:
            return (2, base_rank)
        if cand.doc_category == DocumentCategory.CLIENT_TEXT_NOTE_PII:
            return (3, base_rank)
        return (5, base_rank)

    return (base_rank, base_rank)


def _unify_city_typos(by_path: dict[str, list[ExtractedCandidate]]) -> None:
    """Normalize Articles city typos ONLY when IRS_CP575_EIN and ADDRESS_VERIFICATION agree."""
    for slot in ("physical", "registered", "mailing"):
        city_path = f"address.{slot}.city"
        state_path = f"address.{slot}.state"
        cands = by_path.get(city_path)
        if not cands:
            continue

        # Check corroboration between IRS_CP575_EIN and ADDRESS_VERIFICATION (incl. physical slot)
        ein_cities = {
            c.normalized_value
            for p_cands in (by_path.get("address.physical.city", []), by_path.get(city_path, []))
            for c in p_cands
            if c.doc_category == DocumentCategory.IRS_CP575_EIN
        }
        usps_cities = {
            c.normalized_value
            for p_cands in (by_path.get("address.physical.city", []), by_path.get(city_path, []))
            for c in p_cands
            if c.doc_category == DocumentCategory.ADDRESS_VERIFICATION
        }
        agreed_cities = ein_cities & usps_cities
        if len(agreed_cities) != 1:
            continue

        canonical_city = next(iter(agreed_cities))

        # Ensure states don't contradict if present
        ein_states = {
            c.normalized_value
            for c in by_path.get("address.physical.state", []) + by_path.get(state_path, [])
            if c.doc_category == DocumentCategory.IRS_CP575_EIN
        }
        usps_states = {
            c.normalized_value
            for c in by_path.get("address.physical.state", []) + by_path.get(state_path, [])
            if c.doc_category == DocumentCategory.ADDRESS_VERIFICATION
        }
        if ein_states and usps_states and ein_states.isdisjoint(usps_states):
            continue

        updated: list[ExtractedCandidate] = []
        for cand in cands:
            if (
                cand.doc_category == DocumentCategory.ARTICLES_OF_ORG
                and is_city_spelling_typo(cand.normalized_value, canonical_city)
            ):
                updated.append(
                    replace(
                        cand,
                        normalized_value=canonical_city,
                        normalization_trace=(
                            *cand.normalization_trace,
                            f"city_typo_normalized:{cand.normalized_value}->{canonical_city}:ein_usps_corroborated",
                        ),
                    )
                )
            else:
                updated.append(cand)
        by_path[city_path] = updated


def _unify_zip4_refinements(by_path: dict[str, list[ExtractedCandidate]]) -> None:
    """Promote 5-digit ZIP to ZIP+4 when ADDRESS_VERIFICATION confirms the same 5-digit prefix."""
    for slot in ("physical", "registered", "mailing"):
        zip_path = f"address.{slot}.zip"
        cands = by_path.get(zip_path)
        if not cands:
            continue
        zip4_vals = {
            c.normalized_value
            for c in cands
            if c.doc_category == DocumentCategory.ADDRESS_VERIFICATION
            and len(c.normalized_value) == 10
        }
        if len(zip4_vals) != 1:
            continue
        zip4 = next(iter(zip4_vals))
        prefix5 = zip4[:5]
        if all(c.normalized_value[:5] == prefix5 for c in cands):
            by_path[zip_path] = [
                replace(
                    c,
                    normalized_value=zip4,
                    normalization_trace=(*c.normalization_trace, f"zip4_enriched:{zip4}"),
                )
                if len(c.normalized_value) == 5
                else c
                for c in cands
            ]


@dataclass(frozen=True)
class _ValueGroup:
    normalized_value: str
    candidates: tuple[ExtractedCandidate, ...]
    best_group_rank: tuple[int, int]
    best_authority_level: AuthorityLevel | None
    highest_amendment: int
    confidence_score: float
    hard_check_failed: bool
    hard_check_reason: str | None


def _compute_group_score(
    field_path: str,
    group_cands: list[ExtractedCandidate],
    has_conflict: bool,
) -> _ValueGroup:
    best_cand = min(
        group_cands,
        key=lambda c: (
            -c.amendment_order,
            _field_authority_rank(field_path, c),
            -c.recognition_quality,
            c.doc_id,
            c.page,
        ),
    )
    a_score = _AUTHORITY_SCORES[best_cand.authority_level]
    q_score = max(c.recognition_quality for c in group_cands)
    e_score = (
        1.0
        if any(
            c.evidence.match_method in {MatchMethod.EXACT, MatchMethod.NORMALIZED}
            for c in group_cands
        )
        else 0.8
    )
    v_score = (
        sum(1.0 for c in group_cands if c.soft_validation_passed) / len(group_cands)
        if group_cands
        else 1.0
    )
    # Deduplicate independent support by doc_sha256 (or doc_id)
    distinct_docs = {(c.doc_sha256 or c.doc_id) for c in group_cands}
    d_score = min(1.0, max(0, len(distinct_docs) - 1) / 2.0)
    i_flag = 1.0 if has_conflict else 0.0

    raw = (
        0.30 * a_score
        + 0.20 * q_score
        + 0.25 * e_score
        + 0.15 * v_score
        + 0.10 * d_score
        - 0.10 * i_flag
    )
    clamped = round(max(0.0, min(1.0, raw)), 5)
    failed_cands = [c for c in group_cands if c.hard_check_failed]
    return _ValueGroup(
        normalized_value=best_cand.normalized_value,
        candidates=tuple(group_cands),
        best_group_rank=_field_authority_rank(field_path, best_cand),
        best_authority_level=best_cand.authority_level,
        highest_amendment=max(c.amendment_order for c in group_cands),
        confidence_score=clamped,
        hard_check_failed=bool(failed_cands),
        hard_check_reason=failed_cands[0].hard_check_reason if failed_cands else None,
    )


def _build_conflict_candidates(groups: list[_ValueGroup]) -> list[ConflictCandidate]:
    index_by_key: dict[tuple[str, int, str | None, str], int] = {}
    conflict_cands: list[ConflictCandidate] = []
    for grp in groups:
        for cand in grp.candidates:
            key = (cand.doc_id, cand.page, cand.evidence.element_id, cand.normalized_value)
            existing_idx = index_by_key.get(key)
            if existing_idx is None:
                index_by_key[key] = len(conflict_cands)
                conflict_cands.append(
                    ConflictCandidate(
                        candidate_id=f"cand-{len(conflict_cands) + 1}",
                        normalized_value=cand.normalized_value,
                        raw_value=cand.raw_value,
                        authority_level=cand.authority_level,
                        doc_id=cand.doc_id,
                        page=cand.page,
                        element_id=cand.evidence.element_id,
                        evidence_snippet=cand.evidence.evidence_snippet,
                    )
                )
            else:
                prev = conflict_cands[existing_idx]
                if evidence_snippet_priority_key(
                    cand.evidence.evidence_snippet
                ) < evidence_snippet_priority_key(prev.evidence_snippet):
                    conflict_cands[existing_idx] = prev.model_copy(
                        update={
                            "raw_value": cand.raw_value,
                            "evidence_snippet": cand.evidence.evidence_snippet,
                        }
                    )
    return conflict_cands


def _try_model_arbitration(
    *,
    field_path: str,
    groups: list[_ValueGroup],
    conflict_candidates: list[ConflictCandidate],
    model_gateway: ModelGateway | None,
    sensitivity_level: SensitivityLevel,
    source_refs: list[SourceRef],
    task_id: str,
) -> tuple[str | None, ConflictDecision, str, str | None]:
    """Attempt ModelGateway conflict arbitration with strict egress policy and fallback."""
    can_call_model = (
        model_gateway is not None
        and bool(source_refs)
        and (
            sensitivity_level == SensitivityLevel.NON_SENSITIVE
            or field_path in _SENSITIVE_EXTRACT_WHITELIST
        )
    )
    if not can_call_model or model_gateway is None:
        return None, ConflictDecision.FALLBACK, "NO_EXTERNAL_MODEL_DETERMINISTIC_FALLBACK", None

    # Build masked placeholder payload per AI §3.1
    alias_to_cand_id: dict[str, str] = {}
    masked_candidates: list[dict[str, Any]] = []
    for idx, cc in enumerate(conflict_candidates, start=1):
        alias = f"OPT_{idx}"
        if cc.candidate_id:
            alias_to_cand_id[alias] = cc.candidate_id
            alias_to_cand_id[cc.candidate_id] = cc.candidate_id
        masked_candidates.append(
            {
                "candidate_id": cc.candidate_id,
                "placeholder": (
                    alias
                    if sensitivity_level == SensitivityLevel.SENSITIVE
                    else cc.normalized_value
                ),
                "authority_level": int(cc.authority_level) if cc.authority_level else None,
                "page": cc.page,
            }
        )

    req = ModelRequest(
        task_id=task_id,
        purpose=ModelPurpose.EXTRACT,
        source_refs=source_refs,
        sensitivity_level=sensitivity_level,
        prompt_version="conflict-arbiter@1",
        model_alias="arbiter-default",
        output_schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["selected_candidate_id", "reason"],
            "properties": {
                "selected_candidate_id": {"type": "string"},
                "reason": {"type": "string"},
            },
        },
        payload={"field_path": field_path, "candidates": masked_candidates},
        budget=ModelBudget(max_input_tokens=2048, max_output_tokens=256),
        masking_mode=(
            MaskingMode.PII_MASKED
            if sensitivity_level == SensitivityLevel.SENSITIVE
            else MaskingMode.NONE
        ),
        allow_external_egress=(sensitivity_level == SensitivityLevel.NON_SENSITIVE),
    )
    try:
        res = model_gateway.invoke(req)
    except Exception:
        return None, ConflictDecision.FALLBACK, "MODEL_GATEWAY_ERROR_FALLBACK", None

    if res.error_code is not None:
        return (
            None,
            ConflictDecision.FALLBACK,
            f"MODEL_ERROR_{res.error_code.value}_FALLBACK",
            res.model_revision,
        )

    valid_ids = {cc.candidate_id for cc in conflict_candidates if cc.candidate_id}
    for dec in res.conflict_decisions:
        if dec.field_path == field_path and dec.selected_candidate_id:
            mapped_id = alias_to_cand_id.get(dec.selected_candidate_id, dec.selected_candidate_id)
            if mapped_id in valid_ids:
                for cc in conflict_candidates:
                    if cc.candidate_id == mapped_id:
                        return (
                            cc.normalized_value,
                            ConflictDecision.MODEL,
                            dec.reason,
                            res.model_revision,
                        )
    if res.structured_output:
        raw_sel = res.structured_output.get("selected_candidate_id")
        raw_reason = str(res.structured_output.get("reason") or "MODEL_ARBITRATED")
        if isinstance(raw_sel, str) and raw_sel:
            mapped_id = alias_to_cand_id.get(raw_sel, raw_sel)
            if mapped_id in valid_ids:
                for cc in conflict_candidates:
                    if cc.candidate_id == mapped_id:
                        return (
                            cc.normalized_value,
                            ConflictDecision.MODEL,
                            raw_reason,
                            res.model_revision,
                        )
    return (
        None,
        ConflictDecision.FALLBACK,
        "MODEL_INVALID_OR_EMPTY_DECISION_FALLBACK",
        res.model_revision,
    )


def _group_sort_key(grp: _ValueGroup) -> tuple[Any, ...]:
    rep = min(
        grp.candidates,
        key=lambda c: (c.doc_id, c.page, c.evidence.element_id or "", c.normalized_value),
    )
    return (
        -grp.highest_amendment,
        grp.best_group_rank,
        -grp.confidence_score,
        rep.doc_id,
        rep.page,
        rep.evidence.element_id or "",
        grp.normalized_value,
    )


def fuse_and_arbitrate(
    *,
    candidates: list[ExtractedCandidate],
    document_refs: list[DocumentRef],
    model_gateway: ModelGateway | None,
    sensitivity_level: SensitivityLevel,
    source_refs: list[SourceRef],
    task_id: str,
    calibrator: ConfidenceCalibrator | None = None,
    parser_version: str = "local-cpu@1",
) -> tuple[list[ProfileField], list[ConflictRecord], str]:
    """Fuse grounded candidates, score confidence, and resolve/record all conflicts."""
    by_path: dict[str, list[ExtractedCandidate]] = {}
    for cand in candidates:
        by_path.setdefault(cand.field_path, []).append(cand)

    _unify_city_typos(by_path)
    _unify_zip4_refinements(by_path)

    fields: list[ProfileField] = []
    all_conflicts: list[ConflictRecord] = []
    model_revision_used = "deterministic"

    for field_path in sorted(by_path.keys()):
        path_cands = by_path[field_path]
        by_value: dict[str, list[ExtractedCandidate]] = {}
        for c in path_cands:
            by_value.setdefault(c.normalized_value, []).append(c)

        has_conflict = len(by_value) > 1
        groups = [
            _compute_group_score(field_path, grp_cands, has_conflict)
            for grp_cands in by_value.values()
        ]
        groups.sort(key=_group_sort_key)

        threshold = 0.90 if _is_key_number_field(field_path) else 0.80
        field_conflicts: list[ConflictRecord] = []
        selected_group = groups[0]
        mrz_date_resolved = False

        if has_conflict:
            conflict_cands = _build_conflict_candidates(groups)
            # Check if verified passport MRZ unambiguously resolves a same-doc birth_date ambiguity
            has_mrz_winner = any(c.mrz_verified for c in selected_group.candidates)
            has_ambiguous_date = any(c.from_ambiguous_date for g in groups for c in g.candidates)
            if field_path.endswith(".birth_date") and has_mrz_winner and has_ambiguous_date:
                mrz_date_resolved = True
                conflict_rec = ConflictRecord(
                    field_path=field_path,
                    decision=ConflictDecision.FALLBACK,
                    reason="MRZ_ARBITRATED_SAME_DOC_DATE_AMBIGUITY",
                    selected_value=selected_group.normalized_value,
                    candidates=conflict_cands,
                )
            else:
                model_val, decision, reason, rev = _try_model_arbitration(
                    field_path=field_path,
                    groups=groups,
                    conflict_candidates=conflict_cands,
                    model_gateway=model_gateway,
                    sensitivity_level=sensitivity_level,
                    source_refs=source_refs,
                    task_id=task_id,
                )
                if rev:
                    model_revision_used = rev
                if model_val is not None:
                    for grp in groups:
                        if grp.normalized_value == model_val:
                            selected_group = grp
                            break
                else:
                    auth_label = (
                        f"LEVEL_{int(selected_group.best_authority_level)}"
                        if selected_group.best_authority_level is not None
                        else "AUXILIARY"
                    )
                    reason = f"{reason}:SELECTED_{auth_label}"
                conflict_rec = ConflictRecord(
                    field_path=field_path,
                    decision=decision,
                    reason=reason,
                    selected_value=selected_group.normalized_value,
                    candidates=conflict_cands,
                )
            field_conflicts.append(conflict_rec)
            all_conflicts.append(conflict_rec)

        # Deduplicate evidence refs for the selected group
        if calibrator is not None:
            cal_res = calibrator.calibrate(
                selected_group.confidence_score,
                field_path=field_path,
                parser_version=parser_version,
            )
            effective_score = cal_res.calibrated_score
            trace_items: list[str] = [cal_res.calibration_scope]
        else:
            effective_score = selected_group.confidence_score
            trace_items = ["uncalibrated_raw_score"]
        evidences = deduplicate_evidence_refs(c.evidence for c in selected_group.candidates)
        for c in selected_group.candidates:
            for t in c.normalization_trace:
                if t not in trace_items:
                    trace_items.append(t)

        rep_cand = selected_group.candidates[0]
        if selected_group.hard_check_failed:
            alert_level = AlertLevel.RED
            conf_status = ConfirmationStatus.LOW_CONFIDENCE
            reason_str = selected_group.hard_check_reason or "HARD_VALIDATION_FAILED"
        elif has_conflict:
            alert_level = AlertLevel.YELLOW
            if mrz_date_resolved or (
                field_conflicts[0].decision == ConflictDecision.MODEL
                and effective_score >= threshold
            ):
                conf_status = ConfirmationStatus.AUTO_CONFIRMED
            else:
                conf_status = ConfirmationStatus.CONFLICT
            reason_str = field_conflicts[0].reason
        elif effective_score < threshold:
            alert_level = AlertLevel.YELLOW
            conf_status = ConfirmationStatus.LOW_CONFIDENCE
            reason_str = "BELOW_CONFIRMATION_THRESHOLD"
        else:
            alert_level = AlertLevel.GREEN
            conf_status = ConfirmationStatus.AUTO_CONFIRMED
            reason_str = None

        selected_doc_ids = {c.doc_id for c in selected_group.candidates}
        fields.append(
            ProfileField(
                profile_field_id=f"pf-{field_path.replace('.', '-')}",
                field_path=field_path,
                person_id=rep_cand.person_id,
                raw_value=rep_cand.raw_value,
                normalized_value=selected_group.normalized_value,
                value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                confidence_score=effective_score,
                alert_level=alert_level,
                confirmation_status=conf_status,
                evidence=evidences,
                provenance=FieldProvenance(
                    algorithm="authority_weighted_composite_v1",
                    document_refs=[d for d in document_refs if d.doc_id in selected_doc_ids],
                    normalization_trace=trace_items,
                ),
                conflicts=field_conflicts,
                reason=reason_str,
            )
        )

    return fields, all_conflicts, model_revision_used
