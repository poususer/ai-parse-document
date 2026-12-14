"""Tests for unlabeled shadow null-accuracy, failure denominators, and company paired CI."""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal

import pytest

from apd.contracts import (
    ApdContractError,
    ElementKind,
    ErrorCode,
    IRElement,
    IRPage,
    IRTable,
    IRTableCell,
    LayoutMetricDetail,
    MetricValue,
    PageKind,
    ParseIR,
    ParseRoute,
    SensitivityLevel,
    ShadowParserSampleResult,
    SourceRef,
    TedsMetricDetail,
)
from apd.shadow import LocalShadowEvalService, aggregate_shadow_results


def _simple_ir(doc_id: str, *, parser_version: str = "local-cpu@1", shift: float = 0.0) -> ParseIR:
    return ParseIR(
        doc_id=doc_id,
        sha256="c" * 64,
        media_type="application/pdf",
        page_count=1,
        parser_version=parser_version,
        route=ParseRoute.LOCAL,
        pages=[
            IRPage(
                page=1,
                page_kind=PageKind.PHYSICAL,
                width=600.0,
                height=800.0,
                source_ref="p1",
                markdown="EIN 12-3456789",
                elements=[
                    IRElement(
                        element_id="e1",
                        kind=ElementKind.TEXT,
                        order=1,
                        bbox=(0.1 + shift, 0.1, 0.5 + shift, 0.2),
                        text="EIN 12-3456789",
                    ),
                    IRElement(
                        element_id="e2",
                        kind=ElementKind.TABLE,
                        order=2,
                        bbox=(0.1, 0.3, 0.8, 0.5),
                        text="Table",
                    ),
                ],
                tables=[
                    IRTable(
                        element_id="e2",
                        table_id="t1",
                        html="<table><tr><td>EIN</td><td>12-3456789</td></tr></table>",
                        cells=[
                            IRTableCell(row=0, col=0, text="EIN"),
                            IRTableCell(row=0, col=1, text="12-3456789"),
                        ],
                    )
                ],
                duration_ms=100,
            )
        ],
        duration_ms=100,
        cost=Decimal("0.010000"),
    )


def test_unlabeled_shadow_samples_have_null_accuracy_and_non_applicable_ci(
    synthetic_source_ref_factory: Callable[..., SourceRef],
) -> None:
    service = LocalShadowEvalService()
    ref = synthetic_source_ref_factory(
        object_id="obj-unlabeled",
        doc_id="doc-unlabeled",
        company_id="comp-1",
        sensitivity_level=SensitivityLevel.NON_SENSITIVE,
    )
    base_ir = _simple_ir("doc-unlabeled", parser_version="local-cpu@1")
    cand_ir = _simple_ir("doc-unlabeled", parser_version="external@1")

    base_out = service.evaluate_sample(
        sample_id="s-unlabeled-1",
        parser_version="local-cpu@1",
        source_ref=ref,
        predicted=base_ir,
        reference=None,
    )
    cand_out = service.evaluate_sample(
        sample_id="s-unlabeled-1",
        parser_version="external@1",
        source_ref=ref,
        predicted=cand_ir,
        reference=None,
        duration_ms=80,
        cost=Decimal("0.020000"),
    )

    assert base_out.sample_result.has_ground_truth is False
    assert base_out.sample_result.accuracy_applicable is False
    assert base_out.sample_result.teds_detail is None
    assert base_out.sample_result.layout_detail is None
    assert base_out.cer.applicable is False and base_out.cer.value is None

    item, cov = aggregate_shadow_results(
        parser_version="external@1",
        outcomes=[cand_out],
        baseline_outcomes=[base_out],
    )
    assert cov.attempted == 1 and cov.paired == 1 and cov.failed == 0
    assert item.teds is not None and item.teds.applicable is False and item.teds.value is None
    assert item.layout_f1 is not None and item.layout_f1.value is None
    assert item.reading_order is not None and item.reading_order.value is None
    assert item.cer is not None and item.cer.value is None
    assert item.total_cost == Decimal("0.020000")
    assert item.page_p50_ms == 100.0

    # Accuracy paired CI is non-applicable on unlabeled samples
    ci_acc = service.compute_paired_ci(
        [base_out.sample_result],
        [cand_out.sample_result],
        metric_name="element_f1",
    )
    assert ci_acc.applicable is False
    assert ci_acc.delta_estimate is None
    assert ci_acc.reason == "NO_LABELED_SAMPLES"

    # Operational paired CI remains computable on unlabeled shadow samples
    ci_cost = service.compute_paired_ci(
        [base_out.sample_result],
        [cand_out.sample_result],
        metric_name="cost",
    )
    assert ci_cost.applicable is True
    assert ci_cost.delta_estimate == 0.01


def test_failed_samples_remain_in_denominators_and_cluster_paired_ci(
    synthetic_source_ref_factory: Callable[..., SourceRef],
) -> None:
    service = LocalShadowEvalService()
    gold_ir = _simple_ir("doc-gold")
    pred_ok = _simple_ir("doc-ok", parser_version="local-cpu@1")

    ref1 = synthetic_source_ref_factory(
        object_id="obj-1",
        doc_id="doc-1",
        company_id="comp-A",
        sensitivity_level=SensitivityLevel.NON_SENSITIVE,
    )
    ref2 = synthetic_source_ref_factory(
        object_id="obj-2",
        doc_id="doc-2",
        company_id="comp-B",
        sensitivity_level=SensitivityLevel.NON_SENSITIVE,
    )

    out_ok = service.evaluate_sample(
        sample_id="s1",
        parser_version="external@1",
        source_ref=ref1,
        predicted=pred_ok,
        reference=gold_ir,
        is_hard_case=True,
        gold_transcript="EIN 12-3456789",
    )
    out_fail = service.evaluate_sample(
        sample_id="s2",
        parser_version="external@1",
        source_ref=ref2,
        predicted=None,
        reference=gold_ir,
        is_hard_case=True,
        gold_transcript="EIN 12-3456789",
        error_code=ErrorCode.UPSTREAM_TIMEOUT,
    )
    assert out_fail.sample_result.counted_in_denominator is True
    assert out_fail.sample_result.succeeded is False
    assert out_fail.cer.value == 1.0

    item, cov = aggregate_shadow_results(
        parser_version="external@1",
        outcomes=[out_ok, out_fail],
    )
    assert cov.attempted == 2 and cov.paired == 1 and cov.failed == 1
    assert item.teds is not None and item.teds.value == 0.5
    assert item.layout_f1 is not None
    assert item.layout_f1.numerator == 4.0
    assert item.layout_f1.denominator == 6.0
    assert item.layout_f1.value == round(4.0 / 6.0, 6)
    assert item.reading_order is not None and item.reading_order.value == 0.5
    assert item.cer is not None and item.cer.value == 0.5

    # Company-clustered paired bootstrap CI across 4 companies (multiple samples per company)
    def _res(
        sample_id: str,
        company_id: str,
        parser_version: str,
        score: float,
        *,
        succeeded: bool = True,
    ) -> ShadowParserSampleResult:
        if not succeeded:
            return ShadowParserSampleResult(
                sample_id=sample_id,
                company_id=company_id,
                parser_version=parser_version,
                succeeded=False,
                has_ground_truth=True,
                error_code=ErrorCode.UPSTREAM_TIMEOUT,
                page_count=1,
                duration_ms=200,
                accuracy_applicable=True,
            )
        mv = MetricValue(numerator=score, denominator=1.0, value=score, applicable=True)
        return ShadowParserSampleResult(
            sample_id=sample_id,
            company_id=company_id,
            parser_version=parser_version,
            succeeded=True,
            has_ground_truth=True,
            page_count=1,
            duration_ms=100,
            teds_detail=TedsMetricDetail(
                structure_teds=mv,
                content_teds=mv,
                cell_accuracy=mv,
                gold_table_count=1,
                missing_table_count=0,
            ),
            layout_detail=LayoutMetricDetail(
                iou_threshold=0.5,
                element_f1=mv,
                reading_order_pair_accuracy=mv,
                header_footer_f1=MetricValue(
                    numerator=None, denominator=0.0, value=None, applicable=False, reason="NONE"
                ),
                continuation_f1=MetricValue(
                    numerator=None, denominator=0.0, value=None, applicable=False, reason="NONE"
                ),
            ),
            accuracy_applicable=True,
        )

    baseline = [
        _res("s1", "comp-1", "local-cpu@1", 0.80),
        _res("s2", "comp-1", "local-cpu@1", 0.82),
        _res("s3", "comp-2", "local-cpu@1", 0.78),
        _res("s4", "comp-3", "local-cpu@1", 0.85),
        _res("s5", "comp-4", "local-cpu@1", 0.75),
    ]
    # Candidate improves s1..s4 but fails s5 (counted as 0.0 in denominator!)
    candidate = [
        _res("s1", "comp-1", "external@1", 0.90),
        _res("s2", "comp-1", "external@1", 0.92),
        _res("s3", "comp-2", "external@1", 0.88),
        _res("s4", "comp-3", "external@1", 0.95),
        _res("s5", "comp-4", "external@1", 0.0, succeeded=False),
    ]

    ci = service.compute_paired_ci(
        baseline,
        candidate,
        metric_name="content_teds",
        bootstrap_iterations=500,
    )
    assert ci.applicable is True
    assert ci.resampling_unit == "COMPANY"
    assert ci.company_cluster_count == 4
    # Deltas: [+0.10, +0.10, +0.10, +0.10, -0.75] -> mean = -0.07
    assert ci.delta_estimate == -0.07
    assert ci.ci_lower is not None and ci.ci_upper is not None
    assert ci.ci_lower <= ci.delta_estimate <= ci.ci_upper

    # Deterministic on repeated calls
    ci_repeat = service.compute_paired_ci(
        baseline,
        candidate,
        metric_name="content_teds",
        bootstrap_iterations=500,
    )
    assert ci_repeat == ci

    # Single-cluster CI yields degenerate tight bounds equal to delta_estimate
    ci_single = service.compute_paired_ci(
        baseline[:2],
        candidate[:2],
        metric_name="content_teds",
        bootstrap_iterations=200,
    )
    assert ci_single.company_cluster_count == 1
    assert ci_single.ci_lower == ci_single.delta_estimate == ci_single.ci_upper

    with pytest.raises(ApdContractError) as bad_iter:
        service.compute_paired_ci(
            baseline,
            candidate,
            metric_name="content_teds",
            bootstrap_iterations=10,
        )
    assert bad_iter.value.code == ErrorCode.REQ_INVALID
