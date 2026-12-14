"""Unit tests for Wave 3 W32 blind NON_SENSITIVE Judge and anti-recursive online sampling."""

from __future__ import annotations

import json
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest

from apd.contracts import (
    ApdContractError,
    AuditAction,
    CoverageStrategy,
    ErrorCode,
    EvidenceRef,
    JudgeDeductionDimension,
    JudgeEvaluationRequest,
    LlmEvalItem,
    MetricValue,
    ModelPurpose,
    QualityGateService,
    SensitivityLevel,
    SourceRef,
)
from apd.gateway import CallableModelTransport, GovernedModelGateway
from apd.quality import (
    BlindJudgeEvaluator,
    LocalQualityGateService,
    OnlineJudgeSamplingPolicy,
    apply_judge_results_to_llm_item,
)


def _make_gateway(
    captured_requests: list[dict[str, Any]],
    *,
    response_payload: dict[str, Any] | None = None,
) -> GovernedModelGateway:
    payload = response_payload or {
        "faithfulness": 4,
        "coverage": 3,
        "conflict_handling": 4,
        "clarity": 4,
        "deductions": [
            {
                "dimension": "coverage",
                "reason": "OMITTED_SECONDARY_ADDRESS",
                "evidence_refs": ["e1"],
            }
        ],
    }

    def _transport_fn(req_view: dict[str, Any]) -> str:
        captured_requests.append(req_view)
        return json.dumps(payload)

    return GovernedModelGateway(
        CallableModelTransport(_transport_fn, default_model_name="judge-stub"),
        is_external_provider=True,
    )


def test_quality_gate_service_implements_protocol() -> None:
    svc = LocalQualityGateService()
    assert isinstance(svc, QualityGateService)


def test_blind_judge_succeeds_for_non_sensitive_and_strips_identity(
    synthetic_judge_request_factory: Callable[..., JudgeEvaluationRequest],
) -> None:
    captured: list[dict[str, Any]] = []
    gateway = _make_gateway(captured)
    svc = LocalQualityGateService(model_gateway=gateway)

    req = synthetic_judge_request_factory(
        candidate_alias="slot-alpha",
    ).model_copy(
        update={
            "candidate_output": {
                "company.legal_name": "SYNTHETIC EXAMPLE LOGISTICS LLC",
                "model_name": "secret-candidate-model",
                "model_revision": "rev-99",
                "order": 1,
                "rank": 0,
            }
        }
    )

    result = svc.evaluate_judge(req)
    assert len(captured) == 1
    sent_prompt = captured[0]["prompt"]
    sent_json = json.dumps(sent_prompt)
    assert "secret-candidate-model" not in sent_json
    assert "rev-99" not in sent_json
    assert "slot-alpha" in sent_json

    assert result.target_call_id == req.target_call_id
    assert result.scores.faithfulness == 4
    assert result.scores.coverage == 3
    assert result.judge_score == 0.9375
    assert result.is_recursive is False
    assert len(result.deductions) == 1
    assert result.deductions[0].dimension == JudgeDeductionDimension.COVERAGE
    assert any(e.action == AuditAction.JUDGE_EVALUATED for e in svc.audit_entries)


def test_sensitive_input_causes_zero_judge_calls(
    synthetic_judge_request_factory: Callable[..., JudgeEvaluationRequest],
    synthetic_source_ref_factory: Callable[..., SourceRef],
) -> None:
    captured: list[dict[str, Any]] = []
    gateway = _make_gateway(captured)
    svc = LocalQualityGateService(model_gateway=gateway)

    base_req = synthetic_judge_request_factory()
    sens_ref = synthetic_source_ref_factory(sensitivity_level=SensitivityLevel.SENSITIVE)

    # Bypass Pydantic via model_construct to verify runtime defense-in-depth blocks SENSITIVE
    bypassed_req = JudgeEvaluationRequest.model_construct(
        **{
            **base_req.model_dump(),
            "sensitivity_level": SensitivityLevel.SENSITIVE,
            "source_refs": [sens_ref],
            "approved_evidence": base_req.approved_evidence,
        }
    )
    with pytest.raises(ApdContractError) as exc_sens:
        svc.evaluate_judge(bypassed_req)
    assert exc_sens.value.code == ErrorCode.POLICY_EGRESS_DENIED
    assert len(captured) == 0

    # Mixed sensitivity source_refs even with top-level NON_SENSITIVE must also be blocked
    mixed_req = JudgeEvaluationRequest.model_construct(
        **{
            **base_req.model_dump(),
            "sensitivity_level": SensitivityLevel.NON_SENSITIVE,
            "source_refs": [base_req.source_refs[0], sens_ref],
            "approved_evidence": base_req.approved_evidence,
        }
    )
    with pytest.raises(ApdContractError) as exc_mix:
        svc.evaluate_judge(mixed_req)
    assert exc_mix.value.code == ErrorCode.POLICY_EGRESS_DENIED
    assert len(captured) == 0


def test_judge_blocks_credentials_and_forbidden_keys_with_zero_calls(
    synthetic_judge_request_factory: Callable[..., JudgeEvaluationRequest],
) -> None:
    captured: list[dict[str, Any]] = []
    svc = LocalQualityGateService(model_gateway=_make_gateway(captured))

    cred_req = synthetic_judge_request_factory().model_copy(
        update={
            "candidate_output": {
                "note": "user@example.invalid----synthetic-secret-segment",
            }
        }
    )
    with pytest.raises(ApdContractError) as exc_cred:
        svc.evaluate_judge(cred_req)
    assert exc_cred.value.code == ErrorCode.POLICY_EGRESS_DENIED
    assert len(captured) == 0

    gold_req = synthetic_judge_request_factory().model_copy(
        update={"candidate_output": {"gold_answers": {"company.legal_name": "LEAK"}}}
    )
    with pytest.raises(ApdContractError) as exc_gold:
        svc.evaluate_judge(gold_req)
    assert exc_gold.value.code == ErrorCode.POLICY_EGRESS_DENIED
    assert len(captured) == 0


def test_judge_rejects_recursive_target_and_missing_deduction(
    synthetic_judge_request_factory: Callable[..., JudgeEvaluationRequest],
) -> None:
    captured: list[dict[str, Any]] = []
    gateway = _make_gateway(captured)
    svc = LocalQualityGateService(model_gateway=gateway)

    first_req = synthetic_judge_request_factory(target_call_id="extract-call-1")
    first_res = svc.evaluate_judge(first_req)
    assert len(captured) == 1

    # Attempting to evaluate the judge's own output call_id must fail anti-recursion with zero calls
    recursive_req = synthetic_judge_request_factory(target_call_id=first_res.judge_call_id)
    with pytest.raises(ApdContractError) as exc_rec:
        svc.evaluate_judge(recursive_req)
    assert exc_rec.value.code == ErrorCode.POLICY_EGRESS_DENIED
    assert len(captured) == 1

    # Bypassing target_purpose=JUDGE must also fail anti-recursion
    bypassed_purpose_req = JudgeEvaluationRequest.model_construct(
        **{
            **first_req.model_dump(),
            "target_call_id": "other-judge-call",
            "target_purpose": ModelPurpose.JUDGE,
            "source_refs": first_req.source_refs,
            "approved_evidence": first_req.approved_evidence,
        }
    )
    with pytest.raises(ApdContractError) as exc_purpose:
        svc.evaluate_judge(bypassed_purpose_req)
    assert exc_purpose.value.code == ErrorCode.POLICY_EGRESS_DENIED
    assert len(captured) == 1

    # Model returning score < 4 without deduction must raise MODEL_SCHEMA_INVALID
    bad_gateway = _make_gateway(
        [],
        response_payload={
            "faithfulness": 4,
            "coverage": 2,
            "conflict_handling": 4,
            "clarity": 4,
            "deductions": [],
        },
    )
    bad_evaluator = BlindJudgeEvaluator(model_gateway=bad_gateway)
    with pytest.raises(ApdContractError) as exc_schema:
        bad_evaluator.evaluate_judge(first_req)
    assert exc_schema.value.code == ErrorCode.MODEL_SCHEMA_INVALID


def test_online_judge_sampler_anti_recursion_sensitivity_dedup_and_caps(
    synthetic_source_ref_factory: Callable[..., SourceRef],
) -> None:
    captured: list[dict[str, Any]] = []
    svc = LocalQualityGateService(model_gateway=_make_gateway(captured))
    non_sens_ref = synthetic_source_ref_factory(
        object_id="obj-ns-1",
        doc_id="doc-ns-1",
        sensitivity_level=SensitivityLevel.NON_SENSITIVE,
    )
    sens_ref = synthetic_source_ref_factory(
        object_id="obj-s-1",
        doc_id="doc-s-1",
        sensitivity_level=SensitivityLevel.SENSITIVE,
    )
    ev = [EvidenceRef(doc_id="doc-ns-1", page=1, evidence_snippet="SYNTHETIC CO")]
    policy = OnlineJudgeSamplingPolicy(
        sample_rate_pct=100.0,
        daily_sample_limit=2,
        daily_cost_limit=Decimal("5.000000"),
    )

    # 1. SENSITIVE call -> never invokes Judge
    sens_dec = svc.sample_online_judge(
        target_call_id="live-sens-1",
        run_id="run-live-1",
        target_purpose=ModelPurpose.EXTRACT,
        sensitivity_level=SensitivityLevel.SENSITIVE,
        source_refs=[sens_ref],
        prompt_text="Extract fields",
        approved_evidence=ev,
        candidate_output={"company.legal_name": "SYNTHETIC CO"},
        policy=policy,
    )
    assert sens_dec.selected is False
    assert sens_dec.reason == "SENSITIVE_DATA_ZERO_JUDGE"
    assert len(captured) == 0

    # 2. JUDGE-origin call -> anti-recursion excludes with zero Judge calls
    judge_origin_dec = svc.sample_online_judge(
        target_call_id="live-judge-1",
        run_id="run-live-1",
        target_purpose=ModelPurpose.JUDGE,
        sensitivity_level=SensitivityLevel.NON_SENSITIVE,
        source_refs=[non_sens_ref],
        prompt_text="Judge something",
        approved_evidence=ev,
        candidate_output={"faithfulness": 4},
        policy=policy,
    )
    assert judge_origin_dec.selected is False
    assert judge_origin_dec.reason == "ANTI_RECURSION_JUDGE_CALL_EXCLUDED"
    assert len(captured) == 0

    # 3. NON_SENSITIVE EXTRACT call -> sampled and judged
    ok_dec = svc.sample_online_judge(
        target_call_id="live-ext-1",
        run_id="run-live-1",
        target_purpose=ModelPurpose.EXTRACT,
        sensitivity_level=SensitivityLevel.NON_SENSITIVE,
        source_refs=[non_sens_ref],
        prompt_text="Extract fields",
        approved_evidence=ev,
        candidate_output={"company.legal_name": "SYNTHETIC CO"},
        policy=policy,
    )
    assert ok_dec.selected is True
    assert ok_dec.judge_result is not None
    assert len(captured) == 1

    # 4. Feeding emitted judge_call_id back into online sampler -> anti-recursion excludes
    rejudge_dec = svc.sample_online_judge(
        target_call_id=ok_dec.judge_result.judge_call_id,
        run_id="run-live-1",
        target_purpose=ModelPurpose.EXTRACT,
        sensitivity_level=SensitivityLevel.NON_SENSITIVE,
        source_refs=[non_sens_ref],
        prompt_text="Extract fields",
        approved_evidence=ev,
        candidate_output={"company.legal_name": "SYNTHETIC CO"},
        policy=policy,
    )
    assert rejudge_dec.selected is False
    assert rejudge_dec.reason == "ANTI_RECURSION_JUDGE_CALL_EXCLUDED"
    assert len(captured) == 1

    # 5. Same target_call_id cannot be judged twice
    dup_dec = svc.sample_online_judge(
        target_call_id="live-ext-1",
        run_id="run-live-1",
        target_purpose=ModelPurpose.EXTRACT,
        sensitivity_level=SensitivityLevel.NON_SENSITIVE,
        source_refs=[non_sens_ref],
        prompt_text="Extract fields",
        approved_evidence=ev,
        candidate_output={"company.legal_name": "SYNTHETIC CO"},
        policy=policy,
    )
    assert dup_dec.selected is False
    assert dup_dec.reason == "TARGET_CALL_ALREADY_JUDGED"
    assert len(captured) == 1

    # 6. Second distinct call hits daily_sample_limit=2, third call capped
    ok_dec_2 = svc.sample_online_judge(
        target_call_id="live-ext-2",
        run_id="run-live-1",
        target_purpose=ModelPurpose.MAP,
        sensitivity_level=SensitivityLevel.NON_SENSITIVE,
        source_refs=[non_sens_ref],
        prompt_text="Map fields",
        approved_evidence=ev,
        candidate_output={"field_id": "f1"},
        policy=policy,
    )
    assert ok_dec_2.selected is True
    assert len(captured) == 2

    capped_dec = svc.sample_online_judge(
        target_call_id="live-ext-3",
        run_id="run-live-1",
        target_purpose=ModelPurpose.CLASSIFY,
        sensitivity_level=SensitivityLevel.NON_SENSITIVE,
        source_refs=[non_sens_ref],
        prompt_text="Classify doc",
        approved_evidence=ev,
        candidate_output={"category": "IRS_CP575_EIN"},
        policy=policy,
    )
    assert capped_dec.selected is False
    assert capped_dec.reason == "SAMPLING_WINDOW_CLOSED_OR_CAPPED"
    assert len(captured) == 2


def test_apply_judge_results_computes_three_layer_score(
    synthetic_judge_request_factory: Callable[..., JudgeEvaluationRequest],
) -> None:
    # 0.65 * 0.96 + 0.25 * 0.97 + 0.10 * 0.80 = 0.9465 -> 94.65 (AI design §7.1 example)
    gateway = _make_gateway(
        [],
        response_payload={
            "faithfulness": 4,
            "coverage": 3,
            "conflict_handling": 2,
            "clarity": 3,
            "deductions": [
                {"dimension": "coverage", "reason": "MINOR_OMISSION", "evidence_refs": ["e1"]},
                {
                    "dimension": "conflict_handling",
                    "reason": "AMBIGUOUS_TIE",
                    "evidence_refs": ["e1"],
                },
                {"dimension": "clarity", "reason": "VERBOSE", "evidence_refs": ["e1"]},
            ],
        },
    )
    # 0.40*4 + 0.25*3 + 0.20*2 + 0.15*3 = 1.60 + 0.75 + 0.40 + 0.45 = 3.20 / 4 = 0.80
    svc = LocalQualityGateService(model_gateway=gateway)
    j_res = svc.evaluate_judge(synthetic_judge_request_factory())
    assert j_res.judge_score == 0.8

    base_item = LlmEvalItem(
        combination_key="local-cpu@1|extract@1|m1|EXTRACT",
        parser_version="local-cpu@1",
        prompt_version="extract@1",
        model_name="m1",
        purpose=ModelPurpose.EXTRACT,
        rule_score=0.96,
        golden_score=0.97,
        normalized_match=MetricValue(numerator=96.0, denominator=100.0, value=0.96),
    )
    updated = apply_judge_results_to_llm_item(
        base_item, [j_res], coverage_strategy=CoverageStrategy.FULL_THREE_LAYER
    )
    assert updated.judge_score == 0.8
    assert updated.total_score == 94.65
    assert len(updated.judge_details) == 1
