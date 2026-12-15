"""Company-clustered paired bootstrap confidence intervals for Wave 3 shadow/layout."""

from __future__ import annotations

import math
import random
from collections.abc import Sequence

from apd.contracts import (
    ApdContractError,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    MetricValue,
    PairedConfidenceInterval,
    ShadowParserSampleResult,
)

_ACCURACY_METRICS: frozenset[str] = frozenset(
    {
        "structure_teds",
        "content_teds",
        "teds",
        "cell_accuracy",
        "element_f1",
        "layout_f1",
        "reading_order",
        "reading_order_pair_accuracy",
        "header_footer_f1",
        "continuation_f1",
    }
)

_OPERATIONAL_METRICS: frozenset[str] = frozenset(
    {
        "duration_ms",
        "cost",
        "page_count",
        "success_rate",
    }
)

_EMPTY_DENOMINATOR_REASONS: frozenset[str] = frozenset(
    {
        "NO_GROUND_TRUTH",
        "UNLABELED_SHADOW_SAMPLE",
        "NO_GOLD_TABLES",
        "NO_GOLD_CELLS",
        "NO_LAYOUT_ELEMENTS",
        "NO_READING_ORDER_PAIRS",
        "NO_HEADER_FOOTER_ELEMENTS",
        "NO_CONTINUATION_LINKS",
        "HARD_CASE_ONLY_SKIPPED",
    }
)


def _extract_metric_object(
    result: ShadowParserSampleResult,
    metric_name: str,
) -> MetricValue | None:
    if metric_name == "structure_teds":
        return result.teds_detail.structure_teds if result.teds_detail is not None else None
    if metric_name in ("content_teds", "teds"):
        return result.teds_detail.content_teds if result.teds_detail is not None else None
    if metric_name == "cell_accuracy":
        return result.teds_detail.cell_accuracy if result.teds_detail is not None else None
    if metric_name in ("element_f1", "layout_f1"):
        return result.layout_detail.element_f1 if result.layout_detail is not None else None
    if metric_name in ("reading_order", "reading_order_pair_accuracy"):
        return (
            result.layout_detail.reading_order_pair_accuracy
            if result.layout_detail is not None
            else None
        )
    if metric_name == "header_footer_f1":
        return (
            result.layout_detail.header_footer_f1
            if result.layout_detail is not None
            else None
        )
    if metric_name == "continuation_f1":
        return (
            result.layout_detail.continuation_f1
            if result.layout_detail is not None
            else None
        )
    return None


def _extract_sample_metric(
    result: ShadowParserSampleResult,
    metric_name: str,
) -> tuple[float | None, bool, str | None]:
    """Return `(value, applicable, non_applicable_reason)` keeping failures in denominator."""
    if metric_name == "duration_ms":
        return float(result.duration_ms), True, None
    if metric_name == "cost":
        return float(result.cost), True, None
    if metric_name == "page_count":
        return float(result.page_count), True, None
    if metric_name == "success_rate":
        return (1.0 if result.succeeded else 0.0), True, None

    if metric_name not in _ACCURACY_METRICS:
        return None, False, f"UNSUPPORTED_METRIC:{metric_name}"

    if not result.has_ground_truth:
        return None, False, "NO_LABELED_SAMPLES"

    mv = _extract_metric_object(result, metric_name)
    if not result.succeeded:
        if mv is not None:
            if mv.applicable and mv.value is not None:
                return float(mv.value), True, None
            if mv.reason in _EMPTY_DENOMINATOR_REASONS:
                return None, False, mv.reason
        return 0.0, True, None

    if not result.accuracy_applicable:
        return None, False, "ACCURACY_NOT_APPLICABLE"
    if mv is None:
        return None, False, "METRIC_DETAIL_MISSING"
    if not mv.applicable or mv.value is None:
        return None, False, mv.reason or "NO_DENOMINATOR"
    return float(mv.value), True, None


def _percentile_linear(sorted_values: Sequence[float], q: float) -> float:
    n = len(sorted_values)
    if n == 1:
        return sorted_values[0]
    pos = q * (n - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return sorted_values[lo]
    weight = pos - lo
    return sorted_values[lo] * (1.0 - weight) + sorted_values[hi] * weight


def _non_applicable_ci(
    *,
    metric_name: str,
    baseline_parser_version: str,
    candidate_parser_version: str,
    confidence_level: float,
    company_cluster_count: int,
    bootstrap_iterations: int,
    reason: str,
) -> PairedConfidenceInterval:
    return PairedConfidenceInterval(
        metric_name=metric_name,
        baseline_parser_version=baseline_parser_version,
        candidate_parser_version=candidate_parser_version,
        delta_estimate=None,
        ci_lower=None,
        ci_upper=None,
        confidence_level=confidence_level,
        resampling_unit="COMPANY",
        company_cluster_count=company_cluster_count,
        bootstrap_iterations=bootstrap_iterations,
        applicable=False,
        reason=reason,
    )


def compute_company_clustered_paired_ci(
    baseline_results: Sequence[ShadowParserSampleResult],
    candidate_results: Sequence[ShadowParserSampleResult],
    *,
    metric_name: str,
    bootstrap_iterations: int = 1000,
    confidence_level: float = 0.95,
    seed: int = 20261212,
) -> PairedConfidenceInterval:
    """Compute company-clustered paired bootstrap CI (`candidate - baseline`).

    Rules enforced:
    - Failed labeled samples stay in the denominator (contributing 0.0 for accuracy metrics).
    - Unlabeled shadow samples (`has_ground_truth=False`) return `applicable=False` for accuracy
      metrics, while operational metrics (`duration_ms`, `cost`, `success_rate`) remain computable.
    - Resampling unit is strictly `COMPANY` clusters (samples without `company_id` form
      singleton sample clusters).
    """
    if bootstrap_iterations < 100:
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            "bootstrap_iterations must be >= 100",
            errors=[
                ErrorItem(
                    scope=ErrorScope.REQUEST,
                    ref_id=metric_name,
                    code=ErrorCode.REQ_INVALID,
                    retryable=False,
                )
            ],
        )
    if not math.isfinite(confidence_level) or not (0.0 < confidence_level < 1.0):
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            "confidence_level must be finite and strictly in (0, 1)",
            errors=[
                ErrorItem(
                    scope=ErrorScope.REQUEST,
                    ref_id=metric_name,
                    code=ErrorCode.REQ_INVALID,
                    retryable=False,
                )
            ],
        )

    base_ver = baseline_results[0].parser_version if baseline_results else "unknown"
    cand_ver = candidate_results[0].parser_version if candidate_results else "unknown"

    if metric_name not in _ACCURACY_METRICS and metric_name not in _OPERATIONAL_METRICS:
        return _non_applicable_ci(
            metric_name=metric_name,
            baseline_parser_version=base_ver,
            candidate_parser_version=cand_ver,
            confidence_level=confidence_level,
            company_cluster_count=0,
            bootstrap_iterations=bootstrap_iterations,
            reason=f"UNSUPPORTED_METRIC:{metric_name}",
        )

    base_by_id = {res.sample_id: res for res in baseline_results}
    cand_by_id = {res.sample_id: res for res in candidate_results}
    paired_ids = [res.sample_id for res in baseline_results if res.sample_id in cand_by_id]

    if not paired_ids:
        return _non_applicable_ci(
            metric_name=metric_name,
            baseline_parser_version=base_ver,
            candidate_parser_version=cand_ver,
            confidence_level=confidence_level,
            company_cluster_count=0,
            bootstrap_iterations=bootstrap_iterations,
            reason="NO_PAIRED_SAMPLES",
        )

    clusters: dict[str, list[float]] = {}
    all_deltas: list[float] = []
    skip_reasons: list[str] = []

    for sample_id in paired_ids:
        b_res = base_by_id[sample_id]
        c_res = cand_by_id[sample_id]

        b_val, b_ok, b_reason = _extract_sample_metric(b_res, metric_name)
        c_val, c_ok, c_reason = _extract_sample_metric(c_res, metric_name)

        if metric_name in _ACCURACY_METRICS:
            if not b_res.has_ground_truth or not c_res.has_ground_truth:
                skip_reasons.append("NO_LABELED_SAMPLES")
                continue
            # If one side failed and the other explicitly noted empty gold denominator, skip pair.
            if (not b_ok and b_reason in _EMPTY_DENOMINATOR_REASONS) or (
                not c_ok and c_reason in _EMPTY_DENOMINATOR_REASONS
            ):
                skip_reasons.append(b_reason or c_reason or "NO_DENOMINATOR")
                continue
            if not b_ok or not c_ok or b_val is None or c_val is None:
                skip_reasons.append(b_reason or c_reason or "NO_DENOMINATOR")
                continue
        else:
            if not b_ok or not c_ok or b_val is None or c_val is None:
                skip_reasons.append(b_reason or c_reason or "NO_DENOMINATOR")
                continue

        delta = c_val - b_val
        cluster_key = c_res.company_id or b_res.company_id or f"__sample__:{sample_id}"
        clusters.setdefault(cluster_key, []).append(delta)
        all_deltas.append(delta)

    if not all_deltas:
        reason = skip_reasons[0] if skip_reasons else "NO_APPLICABLE_SAMPLES"
        if "NO_LABELED_SAMPLES" in skip_reasons:
            reason = "NO_LABELED_SAMPLES"
        return _non_applicable_ci(
            metric_name=metric_name,
            baseline_parser_version=base_ver,
            candidate_parser_version=cand_ver,
            confidence_level=confidence_level,
            company_cluster_count=0,
            bootstrap_iterations=bootstrap_iterations,
            reason=reason,
        )

    cluster_keys = sorted(clusters.keys())
    cluster_count = len(cluster_keys)
    cluster_stats = [
        (sum(clusters[key]), len(clusters[key])) for key in cluster_keys
    ]
    point_delta = sum(all_deltas) / float(len(all_deltas))

    if cluster_count == 1:
        rounded = round(point_delta, 6)
        return PairedConfidenceInterval(
            metric_name=metric_name,
            baseline_parser_version=base_ver,
            candidate_parser_version=cand_ver,
            delta_estimate=rounded,
            ci_lower=rounded,
            ci_upper=rounded,
            confidence_level=confidence_level,
            resampling_unit="COMPANY",
            company_cluster_count=1,
            bootstrap_iterations=bootstrap_iterations,
            applicable=True,
            reason=None,
        )

    rng = random.Random(seed)
    boot_deltas: list[float] = []
    for _ in range(bootstrap_iterations):
        total_sum = 0.0
        total_n = 0
        for _idx in range(cluster_count):
            c_sum, c_n = cluster_stats[rng.randrange(cluster_count)]
            total_sum += c_sum
            total_n += c_n
        boot_deltas.append(total_sum / float(total_n))

    boot_deltas.sort()
    alpha = (1.0 - confidence_level) / 2.0
    raw_lower = _percentile_linear(boot_deltas, alpha)
    raw_upper = _percentile_linear(boot_deltas, 1.0 - alpha)

    delta_rounded = round(point_delta, 6)
    lower_rounded = min(delta_rounded, round(raw_lower, 6))
    upper_rounded = max(delta_rounded, round(raw_upper, 6))

    return PairedConfidenceInterval(
        metric_name=metric_name,
        baseline_parser_version=base_ver,
        candidate_parser_version=cand_ver,
        delta_estimate=delta_rounded,
        ci_lower=lower_rounded,
        ci_upper=upper_rounded,
        confidence_level=confidence_level,
        resampling_unit="COMPANY",
        company_cluster_count=cluster_count,
        bootstrap_iterations=bootstrap_iterations,
        applicable=True,
        reason=None,
    )


__all__ = [
    "compute_company_clustered_paired_ci",
]
