"""Two counter families (EvalCoverage + MetricValue) and dual-eval aggregation formulas."""

from __future__ import annotations

import math
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from pydantic import Field

from apd.contracts import (
    ContractModel,
    CurrencyCode,
    ErrorCode,
    EvalCoverage,
    EvidenceRef,
    GateStatus,
    LlmEvalItem,
    MaskingMode,
    MetricValue,
    ModelPurpose,
    ModelRequest,
    ModelResult,
    MoneyDecimal,
    OpaqueId,
    ParseIR,
    ParserEvalItem,
    Score01,
    SensitivityLevel,
    ValueSourceTier,
)
from apd.evaluation.checks import (
    parse_iso_date,
    verify_aba_routing_check_digit,
    verify_cbp_importer_number,
    verify_ein_format,
    verify_email_format,
    verify_ssn_format,
    verify_zip_format,
)
from apd.evaluation.dataset import EvalSampleSpec
from apd.policy import scan_credentials
from apd.profiles.normalizer import (
    normalize_city,
    normalize_country,
    normalize_date_str,
    normalize_ein,
    normalize_email,
    normalize_entity_type,
    normalize_legal_name_for_match,
    normalize_person_name,
    normalize_phone,
    normalize_state,
    normalize_street,
    normalize_whitespace,
    normalize_zip,
)


class ParserSampleOutcome(ContractModel):
    """Per-sample execution outcome for a single parser_version."""

    sample_id: OpaqueId
    parser_version: str = Field(min_length=1)
    succeeded: bool
    error_code: ErrorCode | None = None
    page_timings_ms: list[float] = Field(default_factory=list)
    peak_rss_bytes: int | None = Field(default=None, ge=0)
    cost: MoneyDecimal = Decimal("0.000000")
    currency: CurrencyCode = "USD"
    predicted_fields: dict[str, Any] = Field(default_factory=dict)
    predicted_tiers: dict[str, ValueSourceTier] = Field(default_factory=dict)
    rendered_ok_fields: set[str] = Field(default_factory=set)
    predicted_text: str | None = None
    predicted_numeric_tokens: dict[str, str] = Field(default_factory=dict)
    gold_numeric_tokens: dict[str, str] = Field(default_factory=dict)


class LlmSampleOutcome(ContractModel):
    """Per-sample execution outcome for a single LLM matrix combination."""

    sample_id: OpaqueId
    combination_key: str = Field(min_length=1)
    succeeded: bool
    error_code: ErrorCode | None = None
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    duration_ms: float = Field(default=0.0, ge=0.0)
    cost: MoneyDecimal = Decimal("0.000000")
    currency: CurrencyCode = "USD"
    input_integrity: Score01 = 1.0
    schema_validity: Score01 = 1.0
    type_format: Score01 = 1.0
    cross_field_logic: Score01 = 1.0
    evidence_grounding: Score01 = 1.0
    predictions: dict[str, Any] = Field(default_factory=dict)
    grounding_hits: dict[str, bool] = Field(default_factory=dict)
    evidence_supported: dict[str, bool] = Field(default_factory=dict)


def make_rational_metric(
    numerator: float,
    denominator: float,
    *,
    empty_reason: str = "NO_DENOMINATOR",
) -> MetricValue:
    """Construct a MetricValue with explicit numerator/denominator and applicability."""
    if denominator <= 0.0:
        return MetricValue(
            numerator=None,
            denominator=0.0,
            value=None,
            applicable=False,
            reason=empty_reason,
        )
    return MetricValue(
        numerator=float(numerator),
        denominator=float(denominator),
        value=round(numerator / denominator, 6),
        applicable=True,
        reason=None,
    )


def not_enabled_metric(reason: str = "WAVE1_NOT_ENABLED") -> MetricValue:
    """Return a non-applicable MetricValue for Wave 3 high-order metrics in Wave 1."""
    return MetricValue(
        numerator=None,
        denominator=None,
        value=None,
        applicable=False,
        reason=reason,
    )


def _normalize_scalar(value: Any) -> str:
    if value is None:
        return ""
    return normalize_whitespace(str(value)).casefold()


def normalize_field_for_eval(field_path: str, value: Any) -> str:
    """Normalize a field value using production normalizer rules for fair comparison."""
    if value is None:
        return ""
    raw = str(value)
    path = field_path.lower()
    if path == "company.ein":
        res = normalize_ein(raw)
        return (res.normalized_value or _normalize_scalar(raw)).casefold()
    if path.endswith((".state", "registration_state")):
        res = normalize_state(raw)
        return (res.normalized_value or _normalize_scalar(raw)).casefold()
    if path.endswith((".country", "registration_country")):
        res = normalize_country(raw)
        return (res.normalized_value or _normalize_scalar(raw)).casefold()
    if path.endswith((".zip", ".postal_code")):
        res = normalize_zip(raw)
        return (res.normalized_value or _normalize_scalar(raw)).casefold()
    if path == "company.entity_type":
        res = normalize_entity_type(raw)
        return (res.normalized_value or _normalize_scalar(raw)).casefold()
    if path.endswith(".email"):
        res = normalize_email(raw)
        return (res.normalized_value or _normalize_scalar(raw)).casefold()
    if path.endswith(".phone"):
        res = normalize_phone(raw)
        return (res.normalized_value or _normalize_scalar(raw)).casefold()
    if path.endswith(("date", ".dob", ".date_of_birth", "expiry", "expiration")):
        res = normalize_date_str(raw)
        return (res.normalized_value or _normalize_scalar(raw)).casefold()
    if path == "company.legal_name":
        return normalize_legal_name_for_match(raw)
    if path.endswith(".city"):
        res = normalize_city(raw)
        return (res.normalized_value or _normalize_scalar(raw)).casefold()
    if path.endswith((".street", ".line1", ".street_address")):
        res = normalize_street(raw)
        return (res.normalized_value or _normalize_scalar(raw)).casefold()
    if path.startswith("people.") and path.endswith(".name"):
        res = normalize_person_name(raw)
        return (res.normalized_value or _normalize_scalar(raw)).casefold()
    return _normalize_scalar(raw)


def _levenshtein(seq_a: Sequence[str] | str, seq_b: Sequence[str] | str) -> int:
    len_a, len_b = len(seq_a), len(seq_b)
    if len_a == 0:
        return len_b
    if len_b == 0:
        return len_a
    prev = list(range(len_b + 1))
    for i, ca in enumerate(seq_a, start=1):
        curr = [i]
        for j, cb in enumerate(seq_b, start=1):
            cost = 0 if ca == cb else 1
            curr.append(min(curr[-1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = curr
    return prev[-1]


def _percentile(values: Sequence[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(pct * len(ordered)) - 1))
    return round(ordered[idx], 3)


def compute_rule_score(outcome: LlmSampleOutcome) -> float:
    """Compute Layer 1 deterministic rule score R in [0, 1] (0.0 when sample failed)."""
    if not outcome.succeeded:
        return 0.0
    score = (
        0.15 * outcome.input_integrity
        + 0.20 * outcome.schema_validity
        + 0.20 * outcome.type_format
        + 0.15 * outcome.cross_field_logic
        + 0.30 * outcome.evidence_grounding
    )
    return round(max(0.0, min(1.0, score)), 5)


def compute_llm_total_score(
    rule_score: float | None,
    golden_score: float | None,
    judge_score: float | None = None,
) -> float | None:
    """Compute weighted 0-100 score: 100 * sum(w_i * s_i) / sum(w_i) across available layers."""
    weights: list[tuple[float, float]] = []
    if rule_score is not None:
        weights.append((0.65, rule_score))
    if golden_score is not None:
        weights.append((0.25, golden_score))
    if judge_score is not None:
        weights.append((0.10, judge_score))
    if not weights:
        return None
    total_weight = sum(w for w, _ in weights)
    weighted = sum(w * s for w, s in weights) / total_weight
    return round(100.0 * weighted, 3)


def aggregate_parser_metrics(
    *,
    parser_version: str,
    samples: Sequence[EvalSampleSpec],
    outcomes_by_sample: dict[str, ParserSampleOutcome],
) -> tuple[ParserEvalItem, EvalCoverage]:
    """Aggregate ParserEvalItem and coverage counters; failed samples stay in denominators."""
    attempted = 0
    paired = 0
    failed = 0

    tp = 0
    fp = 0
    fn = 0
    fill_correct = 0
    fill_total = 0
    numeric_hits = 0
    numeric_total = 0
    cer_edits = 0
    cer_chars = 0
    wer_edits = 0
    wer_words = 0

    all_page_ms: list[float] = []
    peak_rss: int | None = None
    total_cost = Decimal("0.000000")
    total_pages = 0
    currency: CurrencyCode = "USD"

    for sample in samples:
        attempted += 1
        outcome = outcomes_by_sample.get(sample.sample_id)
        gold_fields = sample.gold_fields

        if outcome is None or not outcome.succeeded:
            failed += 1
            # Failed sample counts all gold fields as FN / missed in denominator.
            gold_count = len(gold_fields) if gold_fields else 1
            if gold_fields:
                fn += len(gold_fields)
                fill_total += len(gold_fields)
            else:
                fill_total += gold_count
            if outcome is not None:
                total_cost += outcome.cost
                currency = outcome.currency
                total_pages += max(1, len(outcome.page_timings_ms))
                if outcome.gold_numeric_tokens:
                    numeric_total += len(outcome.gold_numeric_tokens)
            if sample.gold_transcript:
                cer_edits += len(sample.gold_transcript)
                cer_chars += len(sample.gold_transcript)
                words = sample.gold_transcript.split()
                wer_edits += len(words)
                wer_words += len(words)
            continue

        paired += 1
        total_cost += outcome.cost
        currency = outcome.currency
        all_page_ms.extend(outcome.page_timings_ms)
        total_pages += max(1, len(outcome.page_timings_ms))
        if outcome.peak_rss_bytes is not None:
            peak_rss = (
                outcome.peak_rss_bytes
                if peak_rss is None
                else max(peak_rss, outcome.peak_rss_bytes)
            )

        # Field F1 & Fill Accuracy
        for field_key, gold_val in gold_fields.items():
            fill_total += 1
            has_pred = field_key in outcome.predicted_fields
            pred_val = outcome.predicted_fields.get(field_key)
            gold_tier = sample.gold_tiers.get(field_key)
            pred_tier = outcome.predicted_tiers.get(field_key)

            val_match = has_pred and _normalize_scalar(pred_val) == _normalize_scalar(gold_val)
            tier_match = gold_tier is None or pred_tier == gold_tier
            render_ok = not outcome.rendered_ok_fields or field_key in outcome.rendered_ok_fields

            if val_match:
                tp += 1
            else:
                if has_pred and pred_val is not None:
                    fp += 1
                fn += 1

            if val_match and tier_match and render_ok:
                fill_correct += 1

        for extra_key, extra_val in outcome.predicted_fields.items():
            if extra_key not in gold_fields and extra_val is not None:
                fp += 1

        # Numeric tokens exact match
        for tok_key, gold_tok in outcome.gold_numeric_tokens.items():
            numeric_total += 1
            if outcome.predicted_numeric_tokens.get(tok_key) == gold_tok:
                numeric_hits += 1

        # Optional transcript CER / WER
        if sample.gold_transcript is not None:
            ref_text = sample.gold_transcript
            hyp_text = outcome.predicted_text or ""
            cer_edits += _levenshtein(ref_text, hyp_text)
            cer_chars += len(ref_text)
            ref_words = ref_text.split()
            hyp_words = hyp_text.split()
            wer_edits += _levenshtein(ref_words, hyp_words)
            wer_words += len(ref_words)

    f1_den = 2 * tp + fp + fn
    cost_per_page = (
        (total_cost / Decimal(total_pages)).quantize(Decimal("0.000001"))
        if total_pages > 0
        else Decimal("0.000000")
    )

    item = ParserEvalItem(
        parser_version=parser_version,
        cer=make_rational_metric(cer_edits, cer_chars, empty_reason="NO_TRANSCRIPT_GOLD"),
        wer=make_rational_metric(wer_edits, wer_words, empty_reason="NO_TRANSCRIPT_GOLD"),
        numeric_exact=make_rational_metric(
            numeric_hits, numeric_total, empty_reason="NO_NUMERIC_GOLD"
        ),
        teds=not_enabled_metric(),
        cell_accuracy=not_enabled_metric(),
        layout_f1=not_enabled_metric(),
        reading_order=not_enabled_metric(),
        header_footer_f1=not_enabled_metric(),
        continuation_f1=not_enabled_metric(),
        field_f1=make_rational_metric(2 * tp, f1_den, empty_reason="NO_FIELD_GOLD"),
        fill_accuracy=make_rational_metric(fill_correct, fill_total, empty_reason="NO_FIELD_GOLD"),
        page_p50_ms=_percentile(all_page_ms, 0.50),
        page_p95_ms=_percentile(all_page_ms, 0.95),
        peak_rss_bytes=peak_rss,
        cost_per_page=cost_per_page,
        total_cost=total_cost,
        currency=currency,
    )
    coverage = EvalCoverage(attempted=attempted, paired=paired, failed=failed)
    return item, coverage


def aggregate_llm_metrics(
    *,
    combination_key: str,
    parser_version: str,
    prompt_version: str,
    model_name: str,
    purpose: ModelPurpose,
    samples: Sequence[EvalSampleSpec],
    outcomes_by_sample: dict[str, LlmSampleOutcome],
    has_gold: bool,
) -> tuple[LlmEvalItem, EvalCoverage]:
    """Aggregate LlmEvalItem (R, G, total_score) with failed samples scored 0 in denominator."""
    attempted = 0
    paired = 0
    failed = 0

    rule_scores: list[float] = []
    golden_scores: list[float] = []

    exact_num = 0
    exact_den = 0
    norm_num = 0
    norm_den = 0
    abst_num = 0
    abst_den = 0
    hall_num = 0
    hall_den = 0
    ground_num = 0
    ground_den = 0

    input_tokens = 0
    output_tokens = 0
    durations: list[float] = []
    total_cost = Decimal("0.000000")
    currency: CurrencyCode = "USD"
    reasons: list[str] = []

    for sample in samples:
        attempted += 1
        outcome = outcomes_by_sample.get(sample.sample_id)

        if outcome is None or not outcome.succeeded:
            failed += 1
            rule_scores.append(0.0)
            if has_gold and sample.gold_fields:
                golden_scores.append(0.0)
                for gold_val in sample.gold_fields.values():
                    exact_den += 1
                    norm_den += 1
                    if gold_val is None:
                        abst_den += 1
                    else:
                        ground_den += 1
            if outcome is not None:
                input_tokens += outcome.input_tokens
                output_tokens += outcome.output_tokens
                durations.append(outcome.duration_ms)
                total_cost += outcome.cost
                currency = outcome.currency
            continue

        paired += 1
        input_tokens += outcome.input_tokens
        output_tokens += outcome.output_tokens
        durations.append(outcome.duration_ms)
        total_cost += outcome.cost
        currency = outcome.currency

        r_score = compute_rule_score(outcome)
        rule_scores.append(r_score)

        if has_gold and sample.gold_fields:
            s_exact_n = 0
            s_exact_d = 0
            s_norm_n = 0
            s_norm_d = 0
            s_abst_n = 0
            s_abst_d = 0
            s_hall_n = 0
            s_hall_d = 0
            s_gnd_n = 0
            s_gnd_d = 0

            for key, gold_val in sample.gold_fields.items():
                exact_den += 1
                norm_den += 1
                s_exact_d += 1
                s_norm_d += 1

                has_key = key in outcome.predictions
                pred_val = outcome.predictions.get(key)

                if gold_val is None:
                    abst_den += 1
                    s_abst_d += 1
                    if has_key and pred_val is None:
                        abst_num += 1
                        s_abst_n += 1
                        exact_num += 1
                        norm_num += 1
                        s_exact_n += 1
                        s_norm_n += 1
                else:
                    if has_key and pred_val == gold_val:
                        exact_num += 1
                        s_exact_n += 1
                    if has_key and (
                        normalize_field_for_eval(key, pred_val)
                        == normalize_field_for_eval(key, gold_val)
                    ):
                        norm_num += 1
                        s_norm_n += 1

                if has_key and pred_val is not None:
                    hall_den += 1
                    s_hall_d += 1
                    if not outcome.evidence_supported.get(key, True):
                        hall_num += 1
                        s_hall_n += 1

                    ground_den += 1
                    s_gnd_d += 1
                    if outcome.grounding_hits.get(key, True):
                        ground_num += 1
                        s_gnd_n += 1

            s_exact = (s_exact_n / s_exact_d) if s_exact_d > 0 else 1.0
            s_norm = (s_norm_n / s_norm_d) if s_norm_d > 0 else 1.0
            s_abst = (s_abst_n / s_abst_d) if s_abst_d > 0 else 1.0
            s_hall = (s_hall_n / s_hall_d) if s_hall_d > 0 else 0.0
            s_gnd = (s_gnd_n / s_gnd_d) if s_gnd_d > 0 else 1.0
            g_score = (
                0.15 * s_exact
                + 0.30 * s_norm
                + 0.20 * s_abst
                + 0.20 * (1.0 - s_hall)
                + 0.15 * s_gnd
            )
            golden_scores.append(round(max(0.0, min(1.0, g_score)), 5))

    avg_rule = round(sum(rule_scores) / len(rule_scores), 5) if rule_scores else None
    avg_gold = round(sum(golden_scores) / len(golden_scores), 5) if golden_scores else None
    total_score = compute_llm_total_score(avg_rule, avg_gold, None)

    if failed > 0:
        reasons.append("SAMPLE_FAILURES_INCLUDED_AS_ZERO")

    item = LlmEvalItem(
        combination_key=combination_key,
        parser_version=parser_version,
        prompt_version=prompt_version,
        model_name=model_name,
        purpose=purpose,
        rule_score=avg_rule,
        golden_score=avg_gold,
        judge_score=None,
        total_score=total_score,
        exact_match=make_rational_metric(exact_num, exact_den, empty_reason="NO_GOLD_FIELDS"),
        normalized_match=make_rational_metric(norm_num, norm_den, empty_reason="NO_GOLD_FIELDS"),
        abstention_precision=make_rational_metric(
            abst_num, abst_den, empty_reason="NO_NULL_GOLD_ITEMS"
        ),
        hallucination_rate=make_rational_metric(
            hall_num, hall_den, empty_reason="NO_NON_NULL_PREDICTIONS"
        ),
        grounding_accuracy=make_rational_metric(
            ground_num, ground_den, empty_reason="NO_CITATION_TARGETS"
        ),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        p95_ms=_percentile(durations, 0.95),
        cost=total_cost,
        currency=currency,
        gate_status=GateStatus.NOT_APPLICABLE,
        reasons=reasons,
    )
    coverage = EvalCoverage(attempted=attempted, paired=paired, failed=failed)
    return item, coverage


def _ir_contains_snippet(ir_doc: ParseIR, page_num: int, snippet: str | None) -> bool:
    for page in ir_doc.pages:
        if page.page != page_num:
            continue
        if snippet is None or not snippet.strip():
            return True
        norm_snippet = _normalize_scalar(snippet)
        if norm_snippet in _normalize_scalar(page.markdown):
            return True
        for elem in page.elements:
            if norm_snippet in _normalize_scalar(elem.text):
                return True
        for table in page.tables:
            for cell in table.cells:
                if norm_snippet in _normalize_scalar(cell.text):
                    return True
        return False
    return False


def evaluate_llm_prediction_against_sample(
    *,
    sample: EvalSampleSpec,
    predictions: dict[str, Any],
    evidence_by_path: dict[str, list[EvidenceRef]],
    ir_by_doc_id: dict[str, ParseIR] | None = None,
) -> tuple[dict[str, bool], dict[str, bool]]:
    """Compute evidence_supported (for hallucination) and grounding_hits (for citation accuracy)."""
    evidence_supported: dict[str, bool] = {}
    grounding_hits: dict[str, bool] = {}
    ir_map = ir_by_doc_id or {}

    for path, pred_val in predictions.items():
        if pred_val is None:
            continue
        ev_list = evidence_by_path.get(path, [])
        if not ev_list:
            evidence_supported[path] = False
            grounding_hits[path] = False
            continue

        supported = True
        if ir_map:
            supported = any(
                (ev.doc_id in ir_map)
                and _ir_contains_snippet(ir_map[ev.doc_id], ev.page, ev.evidence_snippet)
                for ev in ev_list
            )
        evidence_supported[path] = supported

        req_locs = sample.gold_required_evidence.get(path, [])
        allowed_locs = sample.allowed_evidence.get(path, [])
        if req_locs:
            cited_pairs = {(ev.doc_id, ev.page) for ev in ev_list}
            req_hit = all((doc_id, page) in cited_pairs for doc_id, page in req_locs)
            grounding_hits[path] = supported and req_hit
        elif allowed_locs:
            hit = False
            for ev in ev_list:
                for allowed in allowed_locs:
                    a_doc = str(allowed.get("doc_id", ""))
                    a_page = int(allowed.get("page", 0))
                    a_snip = allowed.get("snippet")
                    if ev.doc_id == a_doc and ev.page == a_page and (
                        a_snip is None
                        or (
                            ev.evidence_snippet is not None
                            and _normalize_scalar(str(a_snip))
                            in _normalize_scalar(ev.evidence_snippet)
                        )
                    ):
                        hit = True
                        break
                if hit:
                    break
            grounding_hits[path] = supported and hit
        else:
            grounding_hits[path] = supported

    return evidence_supported, grounding_hits


def compute_online_rule_breakdown(
    request: ModelRequest,
    result: ModelResult,
    *,
    ir_by_doc_id: dict[str, ParseIR] | None = None,
) -> dict[str, float]:
    """Compute Layer 1 deterministic sub-scores (input, schema, type, logic, evidence)."""
    if result.error_code is not None:
        return {
            "input_integrity": 0.0,
            "schema_validity": 0.0,
            "type_format": 0.0,
            "cross_field_logic": 0.0,
            "evidence_grounding": 0.0,
        }

    # 1. Input integrity
    input_ok = True
    if (
        request.sensitivity_level == SensitivityLevel.SENSITIVE
        and request.allow_external_egress
        and request.masking_mode != MaskingMode.PII_MASKED
    ):
        input_ok = False
    if not request.source_refs or not request.output_schema:
        input_ok = False
    input_integrity = 1.0 if input_ok else 0.0

    # 2. Schema validity
    schema_checks: list[bool] = []
    if result.purpose == ModelPurpose.EXTRACT:
        for cand in result.candidates:
            has_cred = cand.value is not None and scan_credentials(str(cand.value)).has_credentials
            if cand.value_source_tier == ValueSourceTier.DOCUMENT_EXTRACTED:
                schema_checks.append(
                    cand.value is not None and bool(cand.evidence) and not has_cred
                )
            else:
                schema_checks.append(cand.value is None and bool(cand.reason))
    else:
        schema_checks.append(bool(result.structured_output))
    schema_validity = (
        sum(1.0 for ok in schema_checks if ok) / len(schema_checks) if schema_checks else 1.0
    )

    # 3. Type & format validity
    type_checks: list[bool] = []
    for cand in result.candidates:
        if cand.value is None:
            continue
        val_str = str(cand.value).strip()
        p = cand.field_path
        if p == "company.ein":
            type_checks.append(verify_ein_format(val_str))
        elif p == "importer.cbp_number":
            type_checks.append(verify_cbp_importer_number(val_str))
        elif p.endswith(".ssn"):
            type_checks.append(verify_ssn_format(val_str))
        elif p.endswith((".zip", ".postal_code")):
            type_checks.append(verify_zip_format(val_str))
        elif p.endswith(".email"):
            type_checks.append(verify_email_format(val_str))
        elif p.endswith(("aba_routing", "routing_number")):
            type_checks.append(verify_aba_routing_check_digit(val_str))
        elif p in ("company.formation_date",) or p.endswith((".dob", ".date_of_birth")):
            type_checks.append(parse_iso_date(val_str) is not None)
        else:
            type_checks.append(bool(val_str))
    type_format = sum(1.0 for ok in type_checks if ok) / len(type_checks) if type_checks else 1.0

    # 4. Cross-field logic
    logic_checks: list[bool] = []
    values_by_path: dict[str, Any] = {
        c.field_path: c.value for c in result.candidates if c.value is not None
    }
    if "company.formation_date" in values_by_path and "company.years_in_business" in values_by_path:
        fdate = parse_iso_date(str(values_by_path["company.formation_date"]))
        logic_checks.append(fdate is not None)
    if "company.ein" in values_by_path and "importer.cbp_number" in values_by_path:
        ein_clean = str(values_by_path["company.ein"]).replace("-", "").strip()
        cbp_clean = str(values_by_path["importer.cbp_number"]).replace("-", "").strip()
        logic_checks.append(cbp_clean.startswith(ein_clean))
    cross_field_logic = (
        sum(1.0 for ok in logic_checks if ok) / len(logic_checks) if logic_checks else 1.0
    )

    # 5. Evidence grounding
    ir_map = ir_by_doc_id or {}
    ev_checks: list[bool] = []
    for cand in result.candidates:
        if cand.value_source_tier != ValueSourceTier.DOCUMENT_EXTRACTED:
            continue
        if not cand.evidence:
            ev_checks.append(False)
            continue
        if ir_map:
            ev_checks.append(
                any(
                    ev.doc_id in ir_map
                    and _ir_contains_snippet(ir_map[ev.doc_id], ev.page, ev.evidence_snippet)
                    for ev in cand.evidence
                )
            )
        else:
            ev_checks.append(all(ev.page >= 1 and bool(ev.doc_id) for ev in cand.evidence))
    evidence_grounding = sum(1.0 for ok in ev_checks if ok) / len(ev_checks) if ev_checks else 1.0

    return {
        "input_integrity": round(input_integrity, 5),
        "schema_validity": round(schema_validity, 5),
        "type_format": round(type_format, 5),
        "cross_field_logic": round(cross_field_logic, 5),
        "evidence_grounding": round(evidence_grounding, 5),
    }


__all__ = [
    "LlmSampleOutcome",
    "ParserSampleOutcome",
    "aggregate_llm_metrics",
    "aggregate_parser_metrics",
    "compute_llm_total_score",
    "compute_online_rule_breakdown",
    "compute_rule_score",
    "evaluate_llm_prediction_against_sample",
    "make_rational_metric",
    "normalize_field_for_eval",
    "not_enabled_metric",
]
