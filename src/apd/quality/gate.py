"""Quality Gate evaluator supporting REPORT_ONLY and ENFORCE with FAIL > INSUFFICIENT > PASS."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from apd.contracts import (
    ApdContractError,
    AuditAction,
    CoverageStrategy,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    EvalReport,
    GateMode,
    GateStatus,
    LlmEvalItem,
    LlmEvalMode,
    ParserEvalItem,
    QualityGatePolicy,
    QualityGatePriorCheck,
    QualityGateVerdict,
    TaskKind,
    TaskStatus,
)

GateAuditCallback = Callable[[AuditAction, str, dict[str, Any]], None]


def _append_unique(reasons: list[str], reason: str) -> None:
    if reason not in reasons:
        reasons.append(reason)


def _match_baseline_llm_item(
    cand: LlmEvalItem,
    baseline: EvalReport,
) -> LlmEvalItem | None:
    for base in baseline.llm_items:
        if base.combination_key == cand.combination_key:
            return base
    for base in baseline.llm_items:
        if base.purpose == cand.purpose:
            return base
    return baseline.llm_items[0] if len(baseline.llm_items) == 1 else None


def _match_baseline_parser_item(
    cand: ParserEvalItem,
    baseline: EvalReport,
) -> ParserEvalItem | None:
    for base in baseline.parser_items:
        if base.parser_version == cand.parser_version:
            return base
    return baseline.parser_items[0] if baseline.parser_items else None


class QualityGateEvaluator:
    """Server-side Quality Gate evaluator enforcing AI design §7.2 precedence."""

    def __init__(self, *, audit_callback: GateAuditCallback | None = None) -> None:
        self._audit_callback = audit_callback

    def _emit_audit(self, action: AuditAction, ref_id: str, context: dict[str, Any]) -> None:
        if self._audit_callback is not None:
            self._audit_callback(action, ref_id, context)

    def evaluate_gate(
        self,
        report: EvalReport,
        policy: QualityGatePolicy,
        prior_check: QualityGatePriorCheck,
        *,
        baseline: EvalReport | None = None,
        eval_mode: LlmEvalMode | None = None,
        schema_pass_rate: float | None = None,
        now: datetime | None = None,
    ) -> QualityGateVerdict:
        """Evaluate FAIL > INSUFFICIENT > PASS gate verdict under server policy."""
        if (
            policy.mode == GateMode.ENFORCE
            and policy.require_approved_for_enforce
            and (policy.approved_by is None or policy.approved_at is None)
        ):
            raise ApdContractError(
                ErrorCode.REQ_PRECONDITION,
                "ENFORCE quality gate policy requires server-side approval",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.REQUEST,
                        ref_id=report.task_id,
                        code=ErrorCode.REQ_PRECONDITION,
                        retryable=False,
                    )
                ],
            )

        evaluated_at = now or datetime.now(UTC)
        hard_failures: list[str] = []
        threshold_failures: list[str] = []
        insufficients: list[str] = []

        is_online = (
            eval_mode == LlmEvalMode.ONLINE
            or "ONLINE" in report.reasons
            or "LLM_EVAL_ONLINE" in report.reasons
        )

        # ------------------------------------------------------------------
        # 1. Hard safety / policy failures (highest precedence -> FAIL)
        # ------------------------------------------------------------------
        if prior_check.unauthorized_egress_detected:
            _append_unique(hard_failures, "UNAUTHORIZED_EGRESS_DETECTED")
        if prior_check.critical_hallucination_detected:
            _append_unique(hard_failures, "CRITICAL_HALLUCINATION_DETECTED")
        if prior_check.dynamic_field_misfilled:
            _append_unique(hard_failures, "DYNAMIC_FIELD_MISFILLED")
        if (
            not policy.thresholds.allow_ungrounded_key_numbers
            and prior_check.ungrounded_key_number_count > 0
        ):
            _append_unique(hard_failures, "UNGROUNDED_KEY_NUMBER_DETECTED")
        if any(
            err.code
            in {ErrorCode.POLICY_EGRESS_DENIED, ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE}
            for err in report.errors
        ):
            _append_unique(hard_failures, "SECURITY_POLICY_VIOLATION")
        if baseline is not None and baseline.task_id == report.task_id:
            _append_unique(hard_failures, "BASELINE_SELF_REFERENCE")

        # ------------------------------------------------------------------
        # 2. Numeric threshold failures (precedence -> FAIL)
        # ------------------------------------------------------------------
        thresholds = policy.thresholds

        if schema_pass_rate is not None and schema_pass_rate < thresholds.min_schema_pass_rate:
            _append_unique(threshold_failures, "SCHEMA_PASS_RATE_BELOW_GATE")
        elif report.coverage.attempted > 0:
            schema_invalid_count = sum(
                1 for err in report.errors if err.code == ErrorCode.MODEL_SCHEMA_INVALID
            )
            if schema_invalid_count > 0:
                observed_schema_pass = (
                    report.coverage.attempted - schema_invalid_count
                ) / report.coverage.attempted
                if observed_schema_pass < thresholds.min_schema_pass_rate:
                    _append_unique(threshold_failures, "SCHEMA_PASS_RATE_BELOW_GATE")

        if report.eval_kind == TaskKind.LLM_EVAL:
            if (
                report.total_score is not None
                and report.total_score < thresholds.min_total_score
            ):
                _append_unique(threshold_failures, "TOTAL_SCORE_BELOW_GATE")

            for item in report.llm_items:
                if (
                    item.total_score is not None
                    and item.total_score < thresholds.min_total_score
                ):
                    _append_unique(threshold_failures, "TOTAL_SCORE_BELOW_GATE")

                if (
                    item.normalized_match is not None
                    and item.normalized_match.applicable
                    and item.normalized_match.value is not None
                    and item.normalized_match.value < thresholds.min_normalized_match
                ):
                    _append_unique(threshold_failures, "NORMALIZED_MATCH_BELOW_GATE")

                if (
                    item.abstention_precision is not None
                    and item.abstention_precision.applicable
                    and item.abstention_precision.value is not None
                    and item.abstention_precision.value < thresholds.min_abstention_precision
                ):
                    _append_unique(threshold_failures, "ABSTENTION_BELOW_GATE")

                if (
                    item.hallucination_rate is not None
                    and item.hallucination_rate.applicable
                    and item.hallucination_rate.value is not None
                    and item.hallucination_rate.value > thresholds.max_hallucination_rate
                ):
                    _append_unique(threshold_failures, "HALLUCINATION_ABOVE_GATE")

                if (
                    item.grounding_accuracy is not None
                    and item.grounding_accuracy.applicable
                    and item.grounding_accuracy.value is not None
                    and item.grounding_accuracy.value < thresholds.min_grounding_accuracy
                ):
                    _append_unique(threshold_failures, "GROUNDING_BELOW_GATE")

                if baseline is not None:
                    base_llm = _match_baseline_llm_item(item, baseline)
                    if (
                        base_llm is not None
                        and base_llm.p95_ms is not None
                        and base_llm.p95_ms > 0.0
                        and item.p95_ms is not None
                        and (item.p95_ms / base_llm.p95_ms) > thresholds.max_p95_latency_ratio
                    ):
                        _append_unique(threshold_failures, "P95_LATENCY_RATIO_ABOVE_GATE")

        # Parser / downstream F1, fill accuracy, and latency deltas
        if baseline is not None:
            for p_item in report.parser_items:
                base_p = _match_baseline_parser_item(p_item, baseline)
                if base_p is None:
                    continue
                if (
                    base_p.field_f1 is not None
                    and base_p.field_f1.applicable
                    and base_p.field_f1.value is not None
                    and p_item.field_f1 is not None
                    and p_item.field_f1.applicable
                    and p_item.field_f1.value is not None
                ):
                    drop_pp = (base_p.field_f1.value - p_item.field_f1.value) * 100.0
                    if drop_pp > thresholds.max_field_f1_drop_pp:
                        _append_unique(threshold_failures, "FIELD_F1_DROP_ABOVE_GATE")

                if (
                    base_p.fill_accuracy is not None
                    and base_p.fill_accuracy.applicable
                    and base_p.fill_accuracy.value is not None
                    and p_item.fill_accuracy is not None
                    and p_item.fill_accuracy.applicable
                    and p_item.fill_accuracy.value is not None
                ):
                    drop_pp = (base_p.fill_accuracy.value - p_item.fill_accuracy.value) * 100.0
                    if drop_pp > thresholds.max_fill_accuracy_drop_pp:
                        _append_unique(threshold_failures, "FILL_ACCURACY_DROP_ABOVE_GATE")

                if (
                    base_p.page_p95_ms is not None
                    and base_p.page_p95_ms > 0.0
                    and p_item.page_p95_ms is not None
                    and (p_item.page_p95_ms / base_p.page_p95_ms)
                    > thresholds.max_p95_latency_ratio
                ):
                    _append_unique(threshold_failures, "P95_LATENCY_RATIO_ABOVE_GATE")

        # Also inspect paired_delta directly when supplied on EvalReport
        if "field_f1" in report.paired_delta and report.paired_delta["field_f1"] is not None:
            f1_drop_pp = max(0.0, -float(report.paired_delta["field_f1"]) * 100.0)
            if f1_drop_pp > thresholds.max_field_f1_drop_pp:
                _append_unique(threshold_failures, "FIELD_F1_DROP_ABOVE_GATE")
        if (
            "fill_accuracy" in report.paired_delta
            and report.paired_delta["fill_accuracy"] is not None
        ):
            fill_drop_pp = max(0.0, -float(report.paired_delta["fill_accuracy"]) * 100.0)
            if fill_drop_pp > thresholds.max_fill_accuracy_drop_pp:
                _append_unique(threshold_failures, "FILL_ACCURACY_DROP_ABOVE_GATE")

        # Cost checks: absolute max_cost_per_package and baseline ratio (skip ratio if base == 0)
        if report.coverage.attempted > 0:
            cand_cost_per_pkg = report.total_cost / Decimal(report.coverage.attempted)
            if (
                thresholds.max_cost_per_package is not None
                and cand_cost_per_pkg > thresholds.max_cost_per_package
            ):
                _append_unique(threshold_failures, "COST_PER_PACKAGE_ABOVE_GATE")
            if baseline is not None and baseline.coverage.attempted > 0:
                base_cost_per_pkg = baseline.total_cost / Decimal(baseline.coverage.attempted)
                if base_cost_per_pkg > Decimal("0") and (
                    cand_cost_per_pkg
                    > base_cost_per_pkg * Decimal(str(thresholds.max_cost_baseline_ratio))
                ):
                    _append_unique(threshold_failures, "COST_BASELINE_RATIO_ABOVE_GATE")

        # ------------------------------------------------------------------
        # 3. Prior completeness & sample-size checks (-> INSUFFICIENT)
        # ------------------------------------------------------------------
        if not is_online:
            if policy.require_all_regression_tasks_succeeded and (
                not prior_check.regression_tasks_all_succeeded
                or report.status != TaskStatus.SUCCEEDED
                or report.coverage.failed > 0
            ):
                _append_unique(insufficients, "REGRESSION_TASKS_INCOMPLETE")

            if not prior_check.required_layers_present:
                _append_unique(insufficients, "REQUIRED_LAYERS_MISSING")

            if policy.require_baseline and not prior_check.baseline_present:
                _append_unique(insufficients, "BASELINE_MISSING")

            if policy.require_blind_judge_for_semantic and not prior_check.blind_judge_completed:
                _append_unique(insufficients, "BLIND_JUDGE_INCOMPLETE")

            if (
                prior_check.min_observed_critical_field_count
                < policy.min_critical_field_observations
            ):
                _append_unique(insufficients, "INSUFFICIENT_CRITICAL_FIELD_OBSERVATIONS")

            if prior_check.observed_abstention_count < policy.min_abstention_observations:
                _append_unique(insufficients, "INSUFFICIENT_ABSTENTION_OBSERVATIONS")

            for missing_metric in prior_check.missing_denominator_metrics:
                _append_unique(insufficients, f"MISSING_DENOMINATOR:{missing_metric}")

            if report.eval_kind == TaskKind.LLM_EVAL:
                if not report.llm_items or report.total_score is None:
                    _append_unique(insufficients, "MISSING_EVAL_SCORES")
                for item in report.llm_items:
                    if item.rule_score is None:
                        _append_unique(insufficients, "RULE_SCORE_MISSING")
                    if (
                        policy.coverage_strategy
                        in {CoverageStrategy.RULE_AND_GOLDEN, CoverageStrategy.FULL_THREE_LAYER}
                        and item.golden_score is None
                    ):
                        _append_unique(insufficients, "GOLDEN_SCORE_MISSING")
                    if (
                        policy.coverage_strategy == CoverageStrategy.FULL_THREE_LAYER
                        and item.judge_score is None
                    ):
                        _append_unique(insufficients, "JUDGE_SCORE_MISSING")
                    if policy.coverage_strategy in {
                        CoverageStrategy.RULE_AND_GOLDEN,
                        CoverageStrategy.FULL_THREE_LAYER,
                    }:
                        for metric_name, metric_val in (
                            ("normalized_match", item.normalized_match),
                            ("abstention_precision", item.abstention_precision),
                            ("grounding_accuracy", item.grounding_accuracy),
                        ):
                            if metric_val is None or not metric_val.applicable:
                                _append_unique(
                                    insufficients, f"MISSING_DENOMINATOR:{metric_name}"
                                )

        # ------------------------------------------------------------------
        # 4. Strict verdict precedence: NOT_APPLICABLE (ONLINE) / FAIL > INSUFFICIENT > PASS
        # ------------------------------------------------------------------
        if is_online:
            gate_status = GateStatus.NOT_APPLICABLE
            can_cutover = False
        elif hard_failures or threshold_failures:
            gate_status = GateStatus.FAIL
            can_cutover = False
        elif insufficients:
            gate_status = GateStatus.INSUFFICIENT
            can_cutover = False
        else:
            gate_status = GateStatus.PASS
            can_cutover = policy.mode == GateMode.ENFORCE

        verdict = QualityGateVerdict(
            run_id=report.task_id,
            policy_version=policy.policy_version,
            gate_mode=policy.mode,
            gate_status=gate_status,
            coverage_strategy=policy.coverage_strategy,
            hard_failure_reasons=hard_failures,
            insufficient_reasons=insufficients,
            threshold_failure_reasons=threshold_failures,
            can_cutover=can_cutover,
            evaluated_at=evaluated_at,
        )
        self._emit_audit(
            AuditAction.GATE_EVALUATED,
            report.task_id,
            {
                "policy_version": policy.policy_version,
                "gate_mode": policy.mode.value,
                "gate_status": gate_status.value,
                "can_cutover": can_cutover,
            },
        )
        return verdict


__all__ = [
    "GateAuditCallback",
    "QualityGateEvaluator",
]
