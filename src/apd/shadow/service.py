"""LocalShadowEvalService implementing ShadowEvalService and shadow batch aggregation."""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal

from pydantic import Field

from apd.contracts import (
    ContractModel,
    CurrencyCode,
    ErrorCode,
    EvalCoverage,
    LayoutMetricDetail,
    MetricValue,
    OpaqueId,
    PairedConfidenceInterval,
    ParseIR,
    ParserEvalItem,
    ShadowParserSampleResult,
    ShadowSampleDecision,
    ShadowSamplingWindow,
    SourceRef,
    TedsMetricDetail,
)
from apd.shadow.bootstrap import compute_company_clustered_paired_ci
from apd.shadow.layout import score_layout_metrics
from apd.shadow.sampling import assert_non_sensitive_shadow_sources, sample_shadow_batch
from apd.shadow.teds import (
    compute_hard_case_cer_wer,
    extract_table_cell_map,
    make_metric_value,
    not_applicable_metric,
    score_tables_teds,
)


class ShadowSampleOutcome(ContractModel):
    """Per-sample shadow evaluation bundle combining layout/TEDS and hard-case CER/WER."""

    sample_result: ShadowParserSampleResult
    is_hard_case: bool = False
    cer: MetricValue
    wer: MetricValue
    page_timings_ms: list[float] = Field(default_factory=list)


def _percentile(values: Sequence[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(pct * len(ordered)) - 1))
    return round(ordered[idx], 3)


def _zero_teds_detail_for_failed(
    reference: ParseIR,
    *,
    is_hard_case: bool,
) -> TedsMetricDetail:
    gold_tables = [table for page in reference.pages for table in page.tables]
    gold_table_count = len(gold_tables)
    if gold_table_count == 0:
        no_tables = not_applicable_metric("NO_GOLD_TABLES")
        return TedsMetricDetail(
            structure_teds=no_tables,
            content_teds=no_tables,
            cell_accuracy=no_tables,
            gold_table_count=0,
            missing_table_count=0,
            hard_case_only=True,
        )
    gold_cell_count = sum(len(extract_table_cell_map(tbl)) for tbl in gold_tables)
    cell_metric = make_metric_value(0.0, float(gold_cell_count), empty_reason="NO_GOLD_CELLS")
    if not is_hard_case:
        skipped = not_applicable_metric("HARD_CASE_ONLY_SKIPPED")
        return TedsMetricDetail(
            structure_teds=skipped,
            content_teds=skipped,
            cell_accuracy=cell_metric,
            gold_table_count=gold_table_count,
            missing_table_count=gold_table_count,
            hard_case_only=True,
        )
    zero_teds = make_metric_value(0.0, float(gold_table_count))
    return TedsMetricDetail(
        structure_teds=zero_teds,
        content_teds=zero_teds,
        cell_accuracy=cell_metric,
        gold_table_count=gold_table_count,
        missing_table_count=gold_table_count,
        hard_case_only=True,
    )


def _zero_layout_detail_for_failed(
    reference: ParseIR,
    *,
    iou_threshold: float,
) -> LayoutMetricDetail:
    gold_elements = sum(len(page.elements) for page in reference.pages)
    hf_gold = sum(
        1 for page in reference.pages for elem in page.elements if elem.kind in ("HEADER", "FOOTER")
    )
    gold_pairs = 0
    for page in reference.pages:
        ordered = sorted(page.elements, key=lambda elem: (elem.order, elem.element_id))
        for idx_i in range(len(ordered)):
            for idx_j in range(idx_i + 1, len(ordered)):
                if ordered[idx_i].order < ordered[idx_j].order:
                    gold_pairs += 1
    gold_links = sum(
        1 for page in reference.pages for tbl in page.tables if tbl.continued_from is not None
    )
    return LayoutMetricDetail(
        iou_threshold=iou_threshold,
        element_f1=make_metric_value(0.0, float(gold_elements), empty_reason="NO_LAYOUT_ELEMENTS"),
        reading_order_pair_accuracy=make_metric_value(
            0.0, float(gold_pairs), empty_reason="NO_READING_ORDER_PAIRS"
        ),
        header_footer_f1=make_metric_value(
            0.0, float(hf_gold), empty_reason="NO_HEADER_FOOTER_ELEMENTS"
        ),
        continuation_f1=make_metric_value(
            0.0, float(gold_links), empty_reason="NO_CONTINUATION_LINKS"
        ),
        matched_elements=0,
        predicted_elements=0,
        gold_elements=gold_elements,
        missed_reading_order_pairs=gold_pairs,
    )


def _extract_ir_text(ir_doc: ParseIR) -> str:
    return "\n".join(page.markdown for page in ir_doc.pages if page.markdown)


class LocalShadowEvalService:
    """Wave 3 W31 implementation of `ShadowEvalService`."""

    def __init__(self, *, default_iou_threshold: float = 0.5) -> None:
        if not math.isfinite(default_iou_threshold) or not (0.5 <= default_iou_threshold <= 1.0):
            raise ValueError("default_iou_threshold must be a finite float in [0.5, 1.0]")
        self._default_iou_threshold = default_iou_threshold

    def sample(
        self,
        window: ShadowSamplingWindow,
        batch_id: str,
        source_refs: list[SourceRef],
        *,
        now: datetime | None = None,
        sampled_pages_today: int = 0,
        estimated_pages: int | None = None,
        estimated_cost: Decimal | None = None,
    ) -> list[ShadowSampleDecision]:
        """Deterministically sample NON_SENSITIVE batches within window & budget limits."""
        return sample_shadow_batch(
            window,
            batch_id,
            source_refs,
            now=now,
            sampled_pages_today=sampled_pages_today,
            estimated_pages=estimated_pages,
            estimated_cost=estimated_cost,
        )

    def score_layout_and_tables(
        self,
        predicted: ParseIR,
        reference: ParseIR | None = None,
        *,
        is_hard_case: bool = True,
        iou_threshold: float | None = None,
    ) -> tuple[TedsMetricDetail, LayoutMetricDetail]:
        """Compute structure/content TEDS, cell accuracy, IoU>=0.5 F1, reading order & links."""
        threshold = self._default_iou_threshold if iou_threshold is None else iou_threshold
        teds_detail = score_tables_teds(
            predicted,
            reference,
            is_hard_case=is_hard_case,
            iou_threshold=threshold,
        )
        layout_detail = score_layout_metrics(
            predicted,
            reference,
            iou_threshold=threshold,
        )
        return teds_detail, layout_detail

    def compute_paired_ci(
        self,
        baseline_results: list[ShadowParserSampleResult],
        candidate_results: list[ShadowParserSampleResult],
        *,
        metric_name: str,
        bootstrap_iterations: int = 1000,
        confidence_level: float = 0.95,
        seed: int = 20261212,
    ) -> PairedConfidenceInterval:
        """Compute company-clustered paired bootstrap CI keeping failures in denominators."""
        return compute_company_clustered_paired_ci(
            baseline_results,
            candidate_results,
            metric_name=metric_name,
            bootstrap_iterations=bootstrap_iterations,
            confidence_level=confidence_level,
            seed=seed,
        )

    def evaluate_sample(
        self,
        *,
        sample_id: OpaqueId,
        parser_version: str,
        source_ref: SourceRef,
        company_id: OpaqueId | None = None,
        predicted: ParseIR | None = None,
        reference: ParseIR | None = None,
        is_hard_case: bool = False,
        gold_transcript: str | None = None,
        predicted_text: str | None = None,
        succeeded: bool | None = None,
        error_code: ErrorCode | None = None,
        page_count: int | None = None,
        duration_ms: int | None = None,
        peak_rss_bytes: int | None = None,
        cost: Decimal | None = None,
        currency: CurrencyCode = "USD",
    ) -> ShadowSampleOutcome:
        """Evaluate one NON_SENSITIVE shadow sample with strict failure/unlabeled rules."""
        assert_non_sensitive_shadow_sources([source_ref], ref_id=sample_id)

        has_truth = reference is not None
        effective_succeeded = (predicted is not None) if succeeded is None else succeeded
        if predicted is None:
            effective_succeeded = False

        resolved_pages = (
            page_count
            if page_count is not None
            else (
                predicted.page_count
                if predicted is not None
                else (reference.page_count if reference is not None else 0)
            )
        )
        resolved_duration = (
            duration_ms
            if duration_ms is not None
            else (predicted.duration_ms if predicted is not None else 0)
        )
        resolved_rss = (
            peak_rss_bytes
            if peak_rss_bytes is not None
            else (predicted.peak_rss_bytes if predicted is not None else None)
        )
        resolved_cost = (
            cost
            if cost is not None
            else (predicted.cost if predicted is not None else Decimal("0.000000"))
        )
        resolved_currency: CurrencyCode = (
            predicted.currency if predicted is not None else currency
        )
        page_timings = (
            [float(p.duration_ms) for p in predicted.pages]
            if predicted is not None and predicted.pages
            else (
                [resolved_duration / float(resolved_pages)] * resolved_pages
                if resolved_pages > 0
                else []
            )
        )

        # Unlabeled shadow sample: accuracy MUST be unset / non-applicable.
        if not has_truth:
            unlabeled = not_applicable_metric("UNLABELED_SHADOW_SAMPLE")
            sample_result = ShadowParserSampleResult(
                sample_id=sample_id,
                company_id=company_id or source_ref.company_id,
                parser_version=parser_version,
                succeeded=effective_succeeded,
                has_ground_truth=False,
                error_code=error_code,
                page_count=resolved_pages,
                duration_ms=resolved_duration,
                peak_rss_bytes=resolved_rss,
                cost=resolved_cost,
                currency=resolved_currency,
                teds_detail=None,
                layout_detail=None,
                accuracy_applicable=False,
            )
            return ShadowSampleOutcome(
                sample_result=sample_result,
                is_hard_case=is_hard_case,
                cer=unlabeled,
                wer=unlabeled,
                page_timings_ms=page_timings,
            )

        assert reference is not None
        hyp_text = (
            predicted_text
            if predicted_text is not None
            else (_extract_ir_text(predicted) if predicted is not None else None)
        )
        cer_metric, wer_metric = compute_hard_case_cer_wer(
            gold_transcript,
            hyp_text,
            is_hard_case=is_hard_case,
            succeeded=effective_succeeded,
        )

        if not effective_succeeded or predicted is None:
            teds_detail = _zero_teds_detail_for_failed(reference, is_hard_case=is_hard_case)
            layout_detail = _zero_layout_detail_for_failed(
                reference, iou_threshold=self._default_iou_threshold
            )
        else:
            teds_detail, layout_detail = self.score_layout_and_tables(
                predicted,
                reference,
                is_hard_case=is_hard_case,
            )

        sample_result = ShadowParserSampleResult(
            sample_id=sample_id,
            company_id=company_id or source_ref.company_id,
            parser_version=parser_version,
            succeeded=effective_succeeded,
            has_ground_truth=True,
            error_code=error_code,
            page_count=resolved_pages,
            duration_ms=resolved_duration,
            peak_rss_bytes=resolved_rss,
            cost=resolved_cost,
            currency=resolved_currency,
            teds_detail=teds_detail,
            layout_detail=layout_detail,
            accuracy_applicable=True,
        )
        return ShadowSampleOutcome(
            sample_result=sample_result,
            is_hard_case=is_hard_case,
            cer=cer_metric,
            wer=wer_metric,
            page_timings_ms=page_timings,
        )


def _aggregate_metric_pair(
    metrics: Sequence[MetricValue],
    *,
    empty_reason: str,
) -> MetricValue:
    num_sum = 0.0
    den_sum = 0.0
    fallback_reasons: list[str] = []
    for mv in metrics:
        if mv.applicable and mv.numerator is not None and mv.denominator is not None:
            num_sum += mv.numerator
            den_sum += mv.denominator
        elif mv.reason:
            fallback_reasons.append(mv.reason)
    if den_sum <= 0.0:
        return not_applicable_metric(fallback_reasons[0] if fallback_reasons else empty_reason)
    return make_metric_value(num_sum, den_sum, empty_reason=empty_reason)


def aggregate_shadow_results(
    *,
    parser_version: str,
    outcomes: Sequence[ShadowSampleOutcome],
    baseline_outcomes: Sequence[ShadowSampleOutcome] | None = None,
    bootstrap_iterations: int = 1000,
) -> tuple[ParserEvalItem, EvalCoverage]:
    """Aggregate shadow sample outcomes into `ParserEvalItem` and `EvalCoverage`."""
    attempted = len(outcomes)
    paired = sum(1 for item in outcomes if item.sample_result.succeeded)
    failed = attempted - paired

    all_page_ms: list[float] = []
    peak_rss: int | None = None
    total_cost = Decimal("0.000000")
    total_pages = 0
    currency: CurrencyCode = "USD"

    labeled_outcomes: list[ShadowSampleOutcome] = []
    for item in outcomes:
        res = item.sample_result
        total_cost += res.cost
        currency = res.currency
        total_pages += res.page_count
        all_page_ms.extend(item.page_timings_ms)
        if res.peak_rss_bytes is not None:
            peak_rss = (
                res.peak_rss_bytes if peak_rss is None else max(peak_rss, res.peak_rss_bytes)
            )
        if res.has_ground_truth:
            labeled_outcomes.append(item)

    cost_per_page = (
        (total_cost / Decimal(total_pages)).quantize(Decimal("0.000001"))
        if total_pages > 0
        else Decimal("0.000000")
    )

    if not labeled_outcomes:
        unlabeled = not_applicable_metric("UNLABELED_SHADOW_SAMPLE")
        paired_ci: list[PairedConfidenceInterval] = []
        if baseline_outcomes is not None:
            base_results = [o.sample_result for o in baseline_outcomes]
            cand_results = [o.sample_result for o in outcomes]
            for metric_name in ("duration_ms", "cost", "success_rate"):
                paired_ci.append(
                    compute_company_clustered_paired_ci(
                        base_results,
                        cand_results,
                        metric_name=metric_name,
                        bootstrap_iterations=bootstrap_iterations,
                    )
                )
        return (
            ParserEvalItem(
                parser_version=parser_version,
                cer=unlabeled,
                wer=unlabeled,
                numeric_exact=unlabeled,
                teds=unlabeled,
                cell_accuracy=unlabeled,
                layout_f1=unlabeled,
                reading_order=unlabeled,
                header_footer_f1=unlabeled,
                continuation_f1=unlabeled,
                field_f1=unlabeled,
                fill_accuracy=unlabeled,
                page_p50_ms=_percentile(all_page_ms, 0.50),
                page_p95_ms=_percentile(all_page_ms, 0.95),
                peak_rss_bytes=peak_rss,
                cost_per_page=cost_per_page,
                total_cost=total_cost,
                currency=currency,
                teds_detail=None,
                layout_detail=None,
                paired_ci=paired_ci,
            ),
            EvalCoverage(attempted=attempted, paired=paired, failed=failed),
        )

    cer_metric = _aggregate_metric_pair(
        [o.cer for o in labeled_outcomes], empty_reason="HARD_CASE_ONLY_SKIPPED"
    )
    wer_metric = _aggregate_metric_pair(
        [o.wer for o in labeled_outcomes], empty_reason="HARD_CASE_ONLY_SKIPPED"
    )

    teds_details = [
        o.sample_result.teds_detail
        for o in labeled_outcomes
        if o.sample_result.teds_detail is not None
    ]
    layout_details = [
        o.sample_result.layout_detail
        for o in labeled_outcomes
        if o.sample_result.layout_detail is not None
    ]

    agg_struct_teds = _aggregate_metric_pair(
        [d.structure_teds for d in teds_details], empty_reason="HARD_CASE_ONLY_SKIPPED"
    )
    agg_content_teds = _aggregate_metric_pair(
        [d.content_teds for d in teds_details], empty_reason="HARD_CASE_ONLY_SKIPPED"
    )
    agg_cell_acc = _aggregate_metric_pair(
        [d.cell_accuracy for d in teds_details], empty_reason="NO_GOLD_TABLES"
    )
    agg_teds_detail = TedsMetricDetail(
        structure_teds=agg_struct_teds,
        content_teds=agg_content_teds,
        cell_accuracy=agg_cell_acc,
        gold_table_count=sum(d.gold_table_count for d in teds_details),
        missing_table_count=sum(d.missing_table_count for d in teds_details),
        hard_case_only=True,
    )

    agg_element_f1 = _aggregate_metric_pair(
        [d.element_f1 for d in layout_details], empty_reason="NO_LAYOUT_ELEMENTS"
    )
    agg_reading_order = _aggregate_metric_pair(
        [d.reading_order_pair_accuracy for d in layout_details],
        empty_reason="NO_READING_ORDER_PAIRS",
    )
    agg_hf_f1 = _aggregate_metric_pair(
        [d.header_footer_f1 for d in layout_details],
        empty_reason="NO_HEADER_FOOTER_ELEMENTS",
    )
    agg_cont_f1 = _aggregate_metric_pair(
        [d.continuation_f1 for d in layout_details],
        empty_reason="NO_CONTINUATION_LINKS",
    )
    agg_layout_detail = LayoutMetricDetail(
        iou_threshold=layout_details[0].iou_threshold if layout_details else 0.5,
        element_f1=agg_element_f1,
        reading_order_pair_accuracy=agg_reading_order,
        header_footer_f1=agg_hf_f1,
        continuation_f1=agg_cont_f1,
        matched_elements=sum(d.matched_elements for d in layout_details),
        predicted_elements=sum(d.predicted_elements for d in layout_details),
        gold_elements=sum(d.gold_elements for d in layout_details),
        missed_reading_order_pairs=sum(d.missed_reading_order_pairs for d in layout_details),
    )

    paired_ci = []
    if baseline_outcomes is not None:
        base_results = [o.sample_result for o in baseline_outcomes]
        cand_results = [o.sample_result for o in outcomes]
        for metric_name in (
            "content_teds",
            "element_f1",
            "reading_order_pair_accuracy",
            "duration_ms",
        ):
            ci = compute_company_clustered_paired_ci(
                base_results,
                cand_results,
                metric_name=metric_name,
                bootstrap_iterations=bootstrap_iterations,
            )
            if ci.applicable:
                paired_ci.append(ci)

    not_in_shadow = not_applicable_metric("NOT_APPLICABLE_IN_LAYOUT_SHADOW")
    return (
        ParserEvalItem(
            parser_version=parser_version,
            cer=cer_metric,
            wer=wer_metric,
            numeric_exact=not_in_shadow,
            teds=agg_content_teds,
            cell_accuracy=agg_cell_acc,
            layout_f1=agg_element_f1,
            reading_order=agg_reading_order,
            header_footer_f1=agg_hf_f1,
            continuation_f1=agg_cont_f1,
            field_f1=not_in_shadow,
            fill_accuracy=not_in_shadow,
            page_p50_ms=_percentile(all_page_ms, 0.50),
            page_p95_ms=_percentile(all_page_ms, 0.95),
            peak_rss_bytes=peak_rss,
            cost_per_page=cost_per_page,
            total_cost=total_cost,
            currency=currency,
            teds_detail=agg_teds_detail,
            layout_detail=agg_layout_detail,
            paired_ci=paired_ci,
        ),
        EvalCoverage(attempted=attempted, paired=paired, failed=failed),
    )


__all__ = [
    "LocalShadowEvalService",
    "ShadowSampleOutcome",
    "aggregate_shadow_results",
]
