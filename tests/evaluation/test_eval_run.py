"""Unit tests for frozen eval datasets, two counter families, and REPORT_ONLY runs."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from decimal import Decimal

import pytest

from apd.contracts import (
    ApdContractError,
    ErrorCode,
    EvalBudget,
    EvalDatasetKind,
    EvalRequest,
    EvalSplit,
    FixedPipelineConfig,
    GateMode,
    GateStatus,
    LlmEvalMode,
    LlmMatrixItem,
    ModelPurpose,
    ParserEvalMode,
    SensitivityLevel,
    SourceRef,
    TaskKind,
    TaskStatus,
    ValueSourceTier,
)
from apd.evaluation import (
    EvalSampleSpec,
    LlmSampleOutcome,
    LocalEvaluationService,
    ParserSampleOutcome,
    compute_llm_total_score,
    freeze_eval_dataset,
)


def _sample(
    sample_id: str,
    *,
    sensitivity: SensitivityLevel = SensitivityLevel.NON_SENSITIVE,
    split: EvalSplit = EvalSplit.HOLDOUT,
    source_ref_factory: Callable[..., SourceRef],
    gold_fields: dict[str, object] | None = None,
    company_id: str | None = None,
    release_audit_id: str | None = "audit-rel-1",
    redacted_copy: bool = False,
) -> EvalSampleSpec:
    return EvalSampleSpec(
        sample_id=sample_id,
        sample_ref=f"ref-{sample_id}",
        sensitivity_level=sensitivity,
        split=split,
        input_ref=source_ref_factory(
            object_id=f"obj-{sample_id}",
            sensitivity_level=sensitivity,
        ),
        gold_fields=(
            gold_fields
            if gold_fields is not None
            else {"company.legal_name": "SYNTHETIC CO LLC", "company.ein": "00-0000001"}
        ),
        release_audit_id=release_audit_id,
        source_company_id=company_id,
        tags={"redacted_copy": redacted_copy},
        sample_hash="1" * 64,
    )


def test_freeze_eval_dataset_validation_and_immutability(
    synthetic_source_ref_factory: Callable[..., SourceRef],
) -> None:
    s1 = _sample("s1", source_ref_factory=synthetic_source_ref_factory, company_id="comp-1")
    s2 = _sample("s2", source_ref_factory=synthetic_source_ref_factory, company_id="comp-2")
    frozen = freeze_eval_dataset(
        dataset_id="ds-1",
        dataset_key="gold-bench",
        version_no=1,
        kind=EvalDatasetKind.GOLDEN,
        samples=[s1, s2],
        expected_sample_count=2,
    )
    assert frozen.to_ref().sample_count == 2
    assert frozen.sensitivity_level == SensitivityLevel.NON_SENSITIVE

    # Count mismatch rejected
    with pytest.raises(ApdContractError) as exc_cnt:
        freeze_eval_dataset(
            dataset_id="ds-bad",
            dataset_key="gold-bench",
            version_no=1,
            kind=EvalDatasetKind.GOLDEN,
            samples=[s1],
            expected_sample_count=2,
        )
    assert exc_cnt.value.code == ErrorCode.EVAL_DATASET_INVALID

    # Same company crossing TRAIN and HOLDOUT splits rejected
    s_train = _sample(
        "s-tr",
        split=EvalSplit.TRAIN,
        source_ref_factory=synthetic_source_ref_factory,
        company_id="comp-1",
    )
    with pytest.raises(ApdContractError) as exc_split:
        freeze_eval_dataset(
            dataset_id="ds-leak",
            dataset_key="gold-bench",
            version_no=1,
            kind=EvalDatasetKind.GOLDEN,
            samples=[s1, s_train],
        )
    assert exc_split.value.code == ErrorCode.EVAL_DATASET_INVALID

    # Redacted copy marked NON_SENSITIVE without release_audit_id rejected
    s_unreviewed = _sample(
        "s-unrev",
        source_ref_factory=synthetic_source_ref_factory,
        release_audit_id=None,
        redacted_copy=True,
    )
    with pytest.raises(ApdContractError) as exc_rev:
        freeze_eval_dataset(
            dataset_id="ds-unrev",
            dataset_key="gold-bench",
            version_no=1,
            kind=EvalDatasetKind.GOLDEN,
            samples=[s_unreviewed],
        )
    assert exc_rev.value.code == ErrorCode.EVAL_DATASET_INVALID


def test_parser_eval_report_only_counts_failed_samples_in_denominator(
    synthetic_source_ref_factory: Callable[..., SourceRef],
) -> None:
    s1 = _sample(
        "s1",
        source_ref_factory=synthetic_source_ref_factory,
        gold_fields={"company.legal_name": "SYNTHETIC A", "company.ein": "00-0000001"},
    )
    s2 = _sample(
        "s2",
        source_ref_factory=synthetic_source_ref_factory,
        gold_fields={"company.legal_name": "SYNTHETIC B", "company.ein": "00-0000002"},
    )
    frozen = freeze_eval_dataset(
        dataset_id="ds-parser-1",
        dataset_key="parser-bench",
        version_no=1,
        kind=EvalDatasetKind.GOLDEN,
        samples=[s1, s2],
    )

    def _runner(
        sample: EvalSampleSpec, parser_version: str, req: EvalRequest
    ) -> ParserSampleOutcome:
        if parser_version == "local-cpu@1" and sample.sample_id == "s2":
            # s2 fails completely -> must remain in denominator!
            return ParserSampleOutcome(
                sample_id=sample.sample_id,
                parser_version=parser_version,
                succeeded=False,
                error_code=ErrorCode.PARSE_PAGE_FAILED,
                page_timings_ms=[120.0],
                cost=Decimal("0.000000"),
            )
        return ParserSampleOutcome(
            sample_id=sample.sample_id,
            parser_version=parser_version,
            succeeded=True,
            page_timings_ms=[80.0],
            peak_rss_bytes=64_000_000,
            cost=Decimal("0.010000") if "external" in parser_version else Decimal("0.000000"),
            predicted_fields=dict(sample.gold_fields),
            predicted_tiers={k: ValueSourceTier.DOCUMENT_EXTRACTED for k in sample.gold_fields},
            rendered_ok_fields=set(sample.gold_fields.keys()),
        )

    svc = LocalEvaluationService(
        datasets={frozen.dataset_id: frozen},
        parser_runner=_runner,
    )
    req = EvalRequest(
        eval_kind=TaskKind.PARSER_EVAL,
        dataset=frozen.to_ref(),
        parser_eval_mode=ParserEvalMode.BENCHMARK,
        parser_versions=["local-cpu@1", "external-api@1"],
        fixed_pipeline=FixedPipelineConfig(
            prompt_version="extract@1",
            model_name="synth-model",
            model_revision="rev-1",
            template_id="tpl-1",
            rule_version="rules@1",
            as_of_date=date(2026, 12, 12),
        ),
        gate_mode=GateMode.ENFORCE,  # Wave 1 must stay REPORT_ONLY without blocking
    )
    report = svc.run(req)

    assert report.gate_mode == GateMode.REPORT_ONLY
    assert "WAVE1_FORCED_REPORT_ONLY" in report.reasons
    assert report.status == TaskStatus.PARTIAL_SUCCESS
    # 2 samples * 2 parsers = 4 attempted, 3 paired, 1 failed
    assert report.coverage.attempted == 4
    assert report.coverage.paired == 3
    assert report.coverage.failed == 1

    local_item, ext_item = report.parser_items[0], report.parser_items[1]
    assert local_item.fill_accuracy is not None
    # s1 (2/2) + s2 failed (0/2) => 2/4 = 0.5 (failed sample counted in denominator!)
    assert local_item.fill_accuracy.numerator == 2.0
    assert local_item.fill_accuracy.denominator == 4.0
    assert local_item.fill_accuracy.value == 0.5
    # F1: TP=2, FP=0, FN=2 => 2*2 / (4+0+2) = 4/6
    assert local_item.field_f1 is not None
    assert local_item.field_f1.numerator == 4.0
    assert local_item.field_f1.denominator == 6.0
    # High-order Wave 3 metrics are disabled in Wave 1
    assert local_item.teds is not None and not local_item.teds.applicable
    assert local_item.layout_f1 is not None and not local_item.layout_f1.applicable

    assert ext_item.fill_accuracy is not None and ext_item.fill_accuracy.value == 1.0
    assert report.paired_delta["fill_accuracy"] == 0.5

    # External parser on SENSITIVE dataset must be blocked
    sens_s1 = _sample(
        "s-sens",
        sensitivity=SensitivityLevel.SENSITIVE,
        source_ref_factory=synthetic_source_ref_factory,
    )
    sens_frozen = freeze_eval_dataset(
        dataset_id="ds-sens",
        dataset_key="sens-shadow",
        version_no=1,
        kind=EvalDatasetKind.SHADOW,
        samples=[sens_s1],
    )
    svc_sens = LocalEvaluationService(datasets={sens_frozen.dataset_id: sens_frozen})
    with pytest.raises(ApdContractError) as exc_ext:
        svc_sens.run(
            EvalRequest(
                eval_kind=TaskKind.PARSER_EVAL,
                dataset=sens_frozen.to_ref(),
                parser_eval_mode=ParserEvalMode.SHADOW,
                parser_versions=["external-api@1"],
                fixed_pipeline=req.fixed_pipeline,
            )
        )
    assert exc_ext.value.code == ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE


def test_llm_eval_regression_report_only_and_sensitive_judge_block(
    synthetic_source_ref_factory: Callable[..., SourceRef],
) -> None:
    s1 = _sample(
        "s1",
        sensitivity=SensitivityLevel.SENSITIVE,
        source_ref_factory=synthetic_source_ref_factory,
        gold_fields={
            "company.legal_name": "SYNTHETIC CO LLC",
            "application.amount": None,
        },
    )
    s2 = _sample(
        "s2",
        sensitivity=SensitivityLevel.SENSITIVE,
        source_ref_factory=synthetic_source_ref_factory,
        gold_fields={
            "company.legal_name": "OTHER CO LLC",
            "application.amount": None,
        },
    )
    frozen = freeze_eval_dataset(
        dataset_id="ds-llm-1",
        dataset_key="llm-reg",
        version_no=1,
        kind=EvalDatasetKind.GOLDEN,
        samples=[s1, s2],
    )

    # Sensitive dataset + allow_external_judge=True must be strictly denied
    svc_bad_judge = LocalEvaluationService(
        datasets={frozen.dataset_id: frozen},
        allow_external_judge=True,
    )
    llm_req = EvalRequest(
        eval_kind=TaskKind.LLM_EVAL,
        dataset=frozen.to_ref(),
        llm_eval_mode=LlmEvalMode.REGRESSION,
        matrix=[
            LlmMatrixItem(
                parser_version="local-cpu@1",
                prompt_version="extract@1",
                model_name="synth-model",
                purpose=ModelPurpose.EXTRACT,
            )
        ],
        budget=EvalBudget(max_calls=10),
    )
    with pytest.raises(ApdContractError) as exc_judge:
        svc_bad_judge.run(llm_req)
    assert exc_judge.value.code == ErrorCode.POLICY_EGRESS_DENIED

    def _llm_runner(
        sample: EvalSampleSpec | None, combo_key: str, req: EvalRequest
    ) -> LlmSampleOutcome:
        assert sample is not None
        if sample.sample_id == "s2":
            # Failed sample: contributes 0.0 to R and G and keeps gold fields in denominator
            return LlmSampleOutcome(
                sample_id=sample.sample_id,
                combination_key=combo_key,
                succeeded=False,
                error_code=ErrorCode.MODEL_SCHEMA_INVALID,
                cost=Decimal("0.002000"),
            )
        return LlmSampleOutcome(
            sample_id=sample.sample_id,
            combination_key=combo_key,
            succeeded=True,
            input_tokens=500,
            output_tokens=100,
            duration_ms=150.0,
            cost=Decimal("0.005000"),
            predictions={
                "company.legal_name": "SYNTHETIC CO LLC",
                "application.amount": None,
            },
            evidence_supported={"company.legal_name": True},
            grounding_hits={"company.legal_name": True},
        )

    svc = LocalEvaluationService(
        datasets={frozen.dataset_id: frozen},
        llm_runner=_llm_runner,
    )
    report = svc.run(llm_req)

    assert report.gate_mode == GateMode.REPORT_ONLY
    assert report.gate_status == GateStatus.NOT_APPLICABLE
    assert report.status == TaskStatus.PARTIAL_SUCCESS
    assert report.coverage.attempted == 2
    assert report.coverage.paired == 1
    assert report.coverage.failed == 1

    item = report.llm_items[0]
    assert item.judge_score is None
    # s1=1.0, s2(failed)=0.0 => rule_score=0.5, golden_score=0.5
    assert item.rule_score == 0.5
    assert item.golden_score == 0.5
    assert item.total_score == compute_llm_total_score(0.5, 0.5, None)
    assert item.exact_match is not None
    # s1 had 2/2 exact matches, s2 failed kept 2 in denominator => 2/4 = 0.5
    assert item.exact_match.numerator == 2.0
    assert item.exact_match.denominator == 4.0
    assert item.exact_match.value == 0.5
    assert item.abstention_precision is not None
    assert item.abstention_precision.numerator == 1.0
    assert item.abstention_precision.denominator == 2.0
    assert report.total_score == item.total_score
    assert report.total_cost == Decimal("0.007000")

    # Verify 3-layer formula reference from AI design §7.1: (0.96, 0.97, 0.80) -> 94.65
    assert compute_llm_total_score(0.96, 0.97, 0.80) == 94.65
