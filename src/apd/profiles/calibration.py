"""Monotonic binning confidence calibrator and calibration diagnostics (AI design §4.2)."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from pydantic import Field

from apd.contracts import ContractModel


class CalibrationObservation(ContractModel):
    """Labeled historical observation partitioned by company for confidence calibration."""

    company_id: str
    field_family: str
    parser_version: str
    raw_score: float = Field(ge=0.0, le=1.0)
    is_correct: bool


class CalibratedScore(ContractModel):
    """Result of applying hierarchical isotonic/binned calibration to a raw score."""

    raw_score: float
    calibrated_score: float
    calibrated: bool
    calibration_scope: str


class BucketStat(ContractModel):
    """Empirical accuracy vs predicted confidence in a single probability bin."""

    bucket_index: int
    count: int
    mean_predicted: float
    empirical_accuracy: float


class CalibrationMetrics(ContractModel):
    """Calibration quality metrics (ECE, Brier score, straight-through coverage, bucket stats)."""

    sample_count: int
    ece: float | None
    brier_score: float | None
    straight_through_coverage: float | None
    buckets: list[BucketStat] = Field(default_factory=list)


@dataclass(frozen=True)
class _BinModel:
    edges: tuple[float, ...]
    values: tuple[float, ...]

    def predict(self, raw: float) -> float:
        for idx, upper in enumerate(self.edges):
            if raw <= upper:
                return self.values[idx]
        return self.values[-1]


def field_family_for_path(field_path: str) -> str:
    """Map a canonical BusinessFieldPath to its calibration field family."""
    if field_path in {"company.ein", "company.registration_number", "importer.cbp_number"}:
        return "key_number"
    if field_path.startswith("address."):
        return "address"
    if field_path.startswith("people."):
        return "person"
    if field_path.startswith("contact."):
        return "contact"
    return "company_core"


def _fit_monotonic_bins(
    observations: Sequence[CalibrationObservation],
    *,
    num_bins: int = 5,
) -> _BinModel:
    """Fit equal-width probability bins and enforce monotonicity via PAVA."""
    bin_totals = [0] * num_bins
    bin_correct = [0] * num_bins

    for obs in observations:
        idx = min(num_bins - 1, max(0, int(math.floor(obs.raw_score * num_bins))))
        bin_totals[idx] += 1
        if obs.is_correct:
            bin_correct[idx] += 1

    # Fill empty bins with bin midpoint prior before PAVA
    blocks: list[tuple[float, int]] = []
    for idx in range(num_bins):
        if bin_totals[idx] > 0:
            blocks.append((bin_correct[idx] / bin_totals[idx], bin_totals[idx]))
        else:
            midpoint = (idx + 0.5) / num_bins
            blocks.append((midpoint, 1))

    # Pool Adjacent Violators Algorithm (PAVA) for non-decreasing calibrated probability
    merged: list[list[float]] = [[val, float(weight), 1.0] for val, weight in blocks]
    i = 0
    while i < len(merged) - 1:
        if merged[i][0] > merged[i + 1][0]:
            w_sum = merged[i][1] + merged[i + 1][1]
            avg = (merged[i][0] * merged[i][1] + merged[i + 1][0] * merged[i + 1][1]) / w_sum
            merged[i] = [avg, w_sum, merged[i][2] + merged[i + 1][2]]
            merged.pop(i + 1)
            if i > 0:
                i -= 1
        else:
            i += 1

    expanded: list[float] = []
    for avg, _w, span in merged:
        expanded.extend([round(max(0.0, min(1.0, avg)), 5)] * int(span))

    edges = tuple((idx + 1) / num_bins for idx in range(num_bins))
    return _BinModel(edges=edges, values=tuple(expanded[:num_bins]))


class ConfidenceCalibrator:
    """Hierarchical monotonic-binning calibrator with global and uncalibrated fallback."""

    def __init__(
        self,
        *,
        min_group_samples: int = 10,
        min_global_samples: int = 10,
        num_bins: int = 5,
    ) -> None:
        self._min_group_samples = min_group_samples
        self._min_global_samples = min_global_samples
        self._num_bins = num_bins
        self._group_models: dict[tuple[str, str], _BinModel] = {}
        self._global_model: _BinModel | None = None

    def fit(self, observations: Sequence[CalibrationObservation]) -> None:
        """Fit per-(field_family, parser_version) and global monotonic bin models."""
        self._group_models.clear()
        self._global_model = None
        if len(observations) >= self._min_global_samples:
            self._global_model = _fit_monotonic_bins(observations, num_bins=self._num_bins)

        grouped: dict[tuple[str, str], list[CalibrationObservation]] = {}
        for obs in observations:
            grouped.setdefault((obs.field_family, obs.parser_version), []).append(obs)
        for key, group_obs in grouped.items():
            if len(group_obs) >= self._min_group_samples:
                self._group_models[key] = _fit_monotonic_bins(group_obs, num_bins=self._num_bins)

    def calibrate(
        self,
        raw_score: float,
        *,
        field_path: str,
        parser_version: str,
    ) -> CalibratedScore:
        """Calibrate raw score; fallback to global model, then uncalibrated raw score."""
        clamped_raw = round(max(0.0, min(1.0, raw_score)), 5)
        family = field_family_for_path(field_path)
        group_model = self._group_models.get((family, parser_version))
        if group_model is not None:
            return CalibratedScore(
                raw_score=clamped_raw,
                calibrated_score=group_model.predict(clamped_raw),
                calibrated=True,
                calibration_scope=f"calibrated_group:{family}:{parser_version}",
            )
        if self._global_model is not None:
            return CalibratedScore(
                raw_score=clamped_raw,
                calibrated_score=self._global_model.predict(clamped_raw),
                calibrated=True,
                calibration_scope="calibrated_global_fallback",
            )
        return CalibratedScore(
            raw_score=clamped_raw,
            calibrated_score=clamped_raw,
            calibrated=False,
            calibration_scope="uncalibrated_raw_score",
        )

    def evaluate(
        self,
        observations: Sequence[CalibrationObservation],
        *,
        threshold: float = 0.80,
        num_bins: int = 5,
    ) -> CalibrationMetrics:
        """Compute ECE, Brier score, straight-through coverage, and bin accuracy."""
        if not observations:
            return CalibrationMetrics(
                sample_count=0,
                ece=None,
                brier_score=None,
                straight_through_coverage=None,
                buckets=[],
            )
        n = len(observations)
        preds: list[float] = []
        y_true: list[float] = []
        bucket_items: dict[int, list[tuple[float, float]]] = {i: [] for i in range(num_bins)}

        for obs in observations:
            # Map field_family directly if already a family name
            path_hint = (
                "company.ein"
                if obs.field_family == "key_number"
                else f"{obs.field_family}.field"
            )
            p = self.calibrate(
                obs.raw_score,
                field_path=path_hint,
                parser_version=obs.parser_version,
            ).calibrated_score
            y = 1.0 if obs.is_correct else 0.0
            preds.append(p)
            y_true.append(y)
            b_idx = min(num_bins - 1, max(0, int(math.floor(p * num_bins))))
            bucket_items[b_idx].append((p, y))

        brier = sum((p - y) ** 2 for p, y in zip(preds, y_true, strict=True)) / n
        ece = 0.0
        bucket_stats: list[BucketStat] = []
        for idx in range(num_bins):
            items = bucket_items[idx]
            if not items:
                continue
            mean_p = sum(p for p, _ in items) / len(items)
            acc = sum(y for _, y in items) / len(items)
            ece += (len(items) / n) * abs(acc - mean_p)
            bucket_stats.append(
                BucketStat(
                    bucket_index=idx,
                    count=len(items),
                    mean_predicted=round(mean_p, 5),
                    empirical_accuracy=round(acc, 5),
                )
            )
        coverage = sum(1 for p in preds if p >= threshold) / n
        return CalibrationMetrics(
            sample_count=n,
            ece=round(ece, 5),
            brier_score=round(brier, 5),
            straight_through_coverage=round(coverage, 5),
            buckets=bucket_stats,
        )


__all__ = [
    "BucketStat",
    "CalibratedScore",
    "CalibrationMetrics",
    "CalibrationObservation",
    "ConfidenceCalibrator",
    "field_family_for_path",
]
