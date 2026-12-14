"""Blind, non-recursive, NON_SENSITIVE-only external LLM-as-a-Judge and online sampling."""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import Field, ValidationError

from apd.contracts import (
    ApdContractError,
    AuditAction,
    ContractModel,
    CoverageStrategy,
    CurrencyCode,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    EvidenceRef,
    JudgeDeductionItem,
    JudgeEvaluationRequest,
    JudgeEvaluationResult,
    JudgeRubricScores,
    LlmEvalItem,
    MaskingMode,
    ModelBudget,
    ModelGateway,
    ModelPurpose,
    ModelRequest,
    MoneyDecimal,
    OpaqueId,
    SensitivityLevel,
    SourceRef,
)
from apd.evaluation.metrics import compute_llm_total_score
from apd.policy import (
    enforce_eval_judge_egress,
    resolve_effective_sensitivity,
    scan_credentials,
)

JUDGE_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "faithfulness",
        "coverage",
        "conflict_handling",
        "clarity",
        "deductions",
    ],
    "properties": {
        "faithfulness": {"type": "integer", "minimum": 0, "maximum": 4},
        "coverage": {"type": "integer", "minimum": 0, "maximum": 4},
        "conflict_handling": {"type": "integer", "minimum": 0, "maximum": 4},
        "clarity": {"type": "integer", "minimum": 0, "maximum": 4},
        "deductions": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["dimension", "reason", "evidence_refs"],
                "properties": {
                    "dimension": {
                        "enum": [
                            "faithfulness",
                            "coverage",
                            "conflict_handling",
                            "clarity",
                        ]
                    },
                    "reason": {"type": "string", "minLength": 1},
                    "evidence_refs": {
                        "type": "array",
                        "minItems": 1,
                        "items": {"type": "string", "minLength": 1},
                    },
                },
            },
        },
    },
}

_ALLOWED_JUDGE_TARGETS: frozenset[ModelPurpose] = frozenset(
    {
        ModelPurpose.CLASSIFY,
        ModelPurpose.EXTRACT,
        ModelPurpose.MAP,
    }
)

_FORBIDDEN_JUDGE_KEYS: frozenset[str] = frozenset(
    {
        "gold",
        "gold_answers",
        "raw_ir",
        "ir",
        "presigned_url",
        "signed_url",
        "url",
    }
)

_IDENTITY_OR_ORDER_KEYS: frozenset[str] = frozenset(
    {
        "model_name",
        "model_revision",
        "combination_key",
        "order",
        "order_index",
        "rank",
        "position_index",
    }
)


def _iter_strings_and_check_forbidden(obj: Any, *, path: str = "$") -> list[str]:
    strings: list[str] = []
    if isinstance(obj, str):
        strings.append(obj)
    elif isinstance(obj, dict):
        for raw_k, val in obj.items():
            key = str(raw_k)
            if key in _FORBIDDEN_JUDGE_KEYS:
                raise ApdContractError(
                    ErrorCode.POLICY_EGRESS_DENIED,
                    f"Forbidden key {key!r} at {path} cannot enter Judge context",
                )
            strings.extend(_iter_strings_and_check_forbidden(val, path=f"{path}.{key}"))
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            strings.extend(_iter_strings_and_check_forbidden(item, path=f"{path}[{idx}]"))
    return strings


def _strip_identity_and_order(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            str(k): _strip_identity_and_order(v)
            for k, v in obj.items()
            if str(k) not in _IDENTITY_OR_ORDER_KEYS
        }
    if isinstance(obj, list):
        return [_strip_identity_and_order(v) for v in obj]
    return obj


def _compute_call_hash_bucket(salt: str, target_call_id: str) -> int:
    digest = hashlib.sha256(f"{salt}:{target_call_id}".encode()).digest()
    return int.from_bytes(digest[:4], "big") % 10_000


class OnlineJudgeSamplingPolicy(ContractModel):
    """Bounded, NON_SENSITIVE-only online sampling policy for Layer 3 blind Judge."""

    window_id: OpaqueId = "online-judge-default"
    enabled: bool = True
    kill_switch_triggered: bool = False
    sensitivity_level: Literal[SensitivityLevel.NON_SENSITIVE] = SensitivityLevel.NON_SENSITIVE
    sample_rate_pct: float = Field(default=10.0, gt=0.0, le=100.0)
    call_hash_salt: str = Field(default="online-judge-salt", min_length=1)
    daily_sample_limit: int = Field(default=100, ge=1)
    daily_cost_limit: MoneyDecimal = Decimal("10.000000")
    currency: CurrencyCode = "USD"
    sampled_count_today: int = Field(default=0, ge=0)
    spent_today: MoneyDecimal = Decimal("0.000000")

    def is_open_for_sampling(self) -> bool:
        """Return whether the online sampling policy currently permits another Judge call."""
        if not self.enabled or self.kill_switch_triggered:
            return False
        if self.sampled_count_today >= self.daily_sample_limit:
            return False
        return self.spent_today < self.daily_cost_limit


class OnlineJudgeSampleDecision(ContractModel):
    """Auditable decision record for an online anti-recursive Judge sampling check."""

    target_call_id: OpaqueId
    target_purpose: ModelPurpose
    selected: bool
    bucket: int | None = Field(default=None, ge=0, lt=10_000)
    reason: str = Field(min_length=1)
    judge_result: JudgeEvaluationResult | None = None


JudgeAuditCallback = Callable[[AuditAction, str, dict[str, Any]], None]


class BlindJudgeEvaluator:
    """Executes blind, non-recursive, NON_SENSITIVE-only LLM-as-a-Judge evaluations."""

    def __init__(
        self,
        model_gateway: ModelGateway | None = None,
        *,
        model_alias: str = "judge-default",
        prompt_version: str = "judge@1",
        budget: ModelBudget | None = None,
        audit_callback: JudgeAuditCallback | None = None,
    ) -> None:
        self._model_gateway = model_gateway
        self._model_alias = model_alias
        self._prompt_version = prompt_version
        self._budget = budget or ModelBudget(
            max_input_tokens=4096,
            max_output_tokens=1024,
            timeout_seconds=60,
        )
        self._audit_callback = audit_callback
        self._emitted_judge_call_ids: set[str] = set()
        self._judged_target_call_ids: set[str] = set()
        self._online_sampled_count = 0
        self._online_spent = Decimal("0.000000")

    @property
    def emitted_judge_call_ids(self) -> frozenset[str]:
        """Return all judge_call_id values emitted by this evaluator."""
        return frozenset(self._emitted_judge_call_ids)

    @property
    def judged_target_call_ids(self) -> frozenset[str]:
        """Return all target_call_id values already evaluated by this evaluator."""
        return frozenset(self._judged_target_call_ids)

    def _emit_audit(self, action: AuditAction, ref_id: str, context: dict[str, Any]) -> None:
        if self._audit_callback is not None:
            self._audit_callback(action, ref_id, context)

    def evaluate_judge(self, request: JudgeEvaluationRequest) -> JudgeEvaluationResult:
        """Run blind, non-recursive LLM-as-a-Judge strictly on NON_SENSITIVE inputs."""
        effective_sensitivity = resolve_effective_sensitivity(
            request.sensitivity_level,
            *(ref.sensitivity_level for ref in request.source_refs),
        )
        if effective_sensitivity != SensitivityLevel.NON_SENSITIVE:
            self._emit_audit(
                AuditAction.POLICY_EGRESS_DENIED,
                request.run_id,
                {"judge_request_id": request.judge_request_id, "reason": "SENSITIVE_FORBIDDEN"},
            )
            enforce_eval_judge_egress(
                effective_sensitivity,
                allow_external_judge=True,
                ref_id=request.run_id,
            )

        if (
            request.is_recursive
            or request.target_purpose not in _ALLOWED_JUDGE_TARGETS
            or request.target_call_id in self._emitted_judge_call_ids
        ):
            self._emit_audit(
                AuditAction.POLICY_EGRESS_DENIED,
                request.target_call_id,
                {"judge_request_id": request.judge_request_id, "reason": "ANTI_RECURSION"},
            )
            raise ApdContractError(
                ErrorCode.POLICY_EGRESS_DENIED,
                "Recursive LLM-as-a-Judge invocation is strictly forbidden",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.TASK,
                        ref_id=request.target_call_id,
                        code=ErrorCode.POLICY_EGRESS_DENIED,
                        retryable=False,
                    )
                ],
            )

        if not request.blind_mode:
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                "LLM-as-a-Judge requires blind_mode=True",
            )

        texts_to_scan = [request.prompt_text]
        for ev in request.approved_evidence:
            if ev.evidence_snippet is not None:
                texts_to_scan.append(ev.evidence_snippet)
        texts_to_scan.extend(_iter_strings_and_check_forbidden(request.candidate_output))
        for text_val in texts_to_scan:
            if scan_credentials(text_val).has_credentials:
                self._emit_audit(
                    AuditAction.POLICY_EGRESS_DENIED,
                    request.run_id,
                    {
                        "judge_request_id": request.judge_request_id,
                        "reason": "CREDENTIAL_DETECTED",
                    },
                )
                raise ApdContractError(
                    ErrorCode.POLICY_EGRESS_DENIED,
                    "Credential pattern detected in Judge request payload",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.TASK,
                            ref_id=request.run_id,
                            code=ErrorCode.POLICY_EGRESS_DENIED,
                            retryable=False,
                        )
                    ],
                )

        if self._model_gateway is None:
            raise ApdContractError(
                ErrorCode.SYS_UNAVAILABLE,
                "ModelGateway is not configured for LLM-as-a-Judge evaluation",
            )

        blind_evidence = [
            {
                "doc_id": ev.doc_id,
                "page": ev.page,
                "element_id": ev.element_id,
                "evidence_snippet": ev.evidence_snippet,
                "bbox": list(ev.bbox) if ev.bbox is not None else None,
            }
            for ev in request.approved_evidence
        ]
        blind_candidate_output = _strip_identity_and_order(request.candidate_output)

        model_request = ModelRequest(
            call_id=f"jcall-{uuid.uuid4().hex[:12]}",
            task_id=request.run_id,
            purpose=ModelPurpose.JUDGE,
            source_refs=request.source_refs,
            sensitivity_level=SensitivityLevel.NON_SENSITIVE,
            prompt_version=self._prompt_version,
            model_alias=self._model_alias,
            output_schema=JUDGE_OUTPUT_SCHEMA,
            payload={
                "target_purpose": request.target_purpose.value,
                "candidate_alias": request.candidate_alias,
                "rubric_version": request.rubric_version,
                "prompt_text": request.prompt_text,
                "approved_evidence": blind_evidence,
                "candidate_output": blind_candidate_output,
                "blind_mode": True,
                "is_recursive": False,
            },
            budget=self._budget,
            masking_mode=MaskingMode.NONE,
            allow_external_egress=request.allow_external_egress,
            temperature=0.0,
        )

        model_result = self._model_gateway.invoke(model_request)
        if model_result.error_code is not None:
            raise ApdContractError(
                model_result.error_code,
                f"Judge model invocation failed with {model_result.error_code.value}",
            )

        raw_out = dict(model_result.structured_output)
        try:
            scores = JudgeRubricScores(
                faithfulness=raw_out["faithfulness"],
                coverage=raw_out["coverage"],
                conflict_handling=raw_out["conflict_handling"],
                clarity=raw_out["clarity"],
            )
            deductions = [
                JudgeDeductionItem.model_validate(item) for item in raw_out.get("deductions", [])
            ]
            judge_result = JudgeEvaluationResult(
                judge_call_id=model_result.call_id,
                target_call_id=request.target_call_id,
                rubric_version=request.rubric_version,
                scores=scores,
                judge_score=scores.weighted_score(),
                deductions=deductions,
                is_recursive=False,
            )
        except (KeyError, TypeError, ValidationError) as exc:
            raise ApdContractError(
                ErrorCode.MODEL_SCHEMA_INVALID,
                f"Judge response violated rubric contract: {exc}",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.TASK,
                        ref_id=request.run_id,
                        code=ErrorCode.MODEL_SCHEMA_INVALID,
                        retryable=False,
                    )
                ],
            ) from exc

        self._emitted_judge_call_ids.add(judge_result.judge_call_id)
        self._judged_target_call_ids.add(request.target_call_id)
        self._online_spent += model_result.usage.cost
        self._emit_audit(
            AuditAction.JUDGE_EVALUATED,
            judge_result.judge_call_id,
            {
                "run_id": request.run_id,
                "target_call_id": request.target_call_id,
                "rubric_version": request.rubric_version,
                "judge_score": judge_result.judge_score,
                "evaluated_at": datetime.now(UTC).isoformat(),
            },
        )
        return judge_result

    def sample_online_call(
        self,
        *,
        target_call_id: str,
        run_id: str,
        target_purpose: ModelPurpose,
        sensitivity_level: SensitivityLevel,
        source_refs: Sequence[SourceRef],
        prompt_text: str,
        approved_evidence: Sequence[EvidenceRef],
        candidate_output: dict[str, Any],
        policy: OnlineJudgeSamplingPolicy,
        rubric_version: str = "rubric.v1",
        is_judge_origin: bool = False,
    ) -> OnlineJudgeSampleDecision:
        """Deterministically sample a live call for non-recursive NON_SENSITIVE blind Judge."""
        # 1. Anti-recursion guard (must never trigger Judge on a Judge call)
        if (
            is_judge_origin
            or target_purpose == ModelPurpose.JUDGE
            or target_call_id in self._emitted_judge_call_ids
        ):
            return OnlineJudgeSampleDecision(
                target_call_id=target_call_id,
                target_purpose=target_purpose,
                selected=False,
                reason="ANTI_RECURSION_JUDGE_CALL_EXCLUDED",
            )

        if target_purpose not in _ALLOWED_JUDGE_TARGETS:
            return OnlineJudgeSampleDecision(
                target_call_id=target_call_id,
                target_purpose=target_purpose,
                selected=False,
                reason="UNSUPPORTED_TARGET_PURPOSE",
            )

        # 2. Hard sensitivity guard (zero external Judge call for SENSITIVE inputs)
        effective_sensitivity = resolve_effective_sensitivity(
            sensitivity_level,
            *(ref.sensitivity_level for ref in source_refs),
        )
        if effective_sensitivity != SensitivityLevel.NON_SENSITIVE or not source_refs:
            return OnlineJudgeSampleDecision(
                target_call_id=target_call_id,
                target_purpose=target_purpose,
                selected=False,
                reason="SENSITIVE_DATA_ZERO_JUDGE",
            )

        # 3. Single-pass deduplication per target_call_id
        if target_call_id in self._judged_target_call_ids:
            return OnlineJudgeSampleDecision(
                target_call_id=target_call_id,
                target_purpose=target_purpose,
                selected=False,
                reason="TARGET_CALL_ALREADY_JUDGED",
            )

        # 4. Sampling window & caps
        effective_count = max(policy.sampled_count_today, self._online_sampled_count)
        effective_spent = max(policy.spent_today, self._online_spent)
        if (
            not policy.is_open_for_sampling()
            or effective_count >= policy.daily_sample_limit
            or effective_spent >= policy.daily_cost_limit
        ):
            return OnlineJudgeSampleDecision(
                target_call_id=target_call_id,
                target_purpose=target_purpose,
                selected=False,
                reason="SAMPLING_WINDOW_CLOSED_OR_CAPPED",
            )

        # 5. Deterministic hash bucket selection
        bucket = _compute_call_hash_bucket(policy.call_hash_salt, target_call_id)
        threshold = int(round(policy.sample_rate_pct * 100.0))
        if bucket >= threshold:
            return OnlineJudgeSampleDecision(
                target_call_id=target_call_id,
                target_purpose=target_purpose,
                selected=False,
                bucket=bucket,
                reason="HASH_BUCKET_NOT_SELECTED",
            )

        anon_alias = (
            f"anon-{hashlib.sha256(target_call_id.encode('utf-8')).hexdigest()[:12]}"
        )
        judge_req = JudgeEvaluationRequest(
            judge_request_id=f"jreq-{uuid.uuid4().hex[:12]}",
            run_id=run_id,
            target_call_id=target_call_id,
            target_purpose=target_purpose,
            sensitivity_level=SensitivityLevel.NON_SENSITIVE,
            source_refs=list(source_refs),
            blind_mode=True,
            candidate_alias=anon_alias,
            prompt_text=prompt_text,
            approved_evidence=list(approved_evidence),
            candidate_output=dict(candidate_output),
            rubric_version=rubric_version,
            allow_external_egress=True,
            is_recursive=False,
        )
        judge_result = self.evaluate_judge(judge_req)
        self._online_sampled_count += 1
        return OnlineJudgeSampleDecision(
            target_call_id=target_call_id,
            target_purpose=target_purpose,
            selected=True,
            bucket=bucket,
            reason="SELECTED_FOR_BLIND_JUDGE",
            judge_result=judge_result,
        )


def apply_judge_results_to_llm_item(
    item: LlmEvalItem,
    judge_results: Sequence[JudgeEvaluationResult],
    *,
    coverage_strategy: CoverageStrategy = CoverageStrategy.FULL_THREE_LAYER,
) -> LlmEvalItem:
    """Attach Layer 3 Judge results to an LlmEvalItem and recompute total_score."""
    if coverage_strategy == CoverageStrategy.RULE_ONLY:
        golden_score = None
        judge_score = None
        details: list[JudgeEvaluationResult] = []
    elif coverage_strategy == CoverageStrategy.RULE_AND_GOLDEN:
        golden_score = item.golden_score
        judge_score = None
        details = []
    else:
        golden_score = item.golden_score
        details = list(judge_results)
        judge_score = (
            round(sum(r.judge_score for r in details) / len(details), 5) if details else None
        )

    total_score = compute_llm_total_score(item.rule_score, golden_score, judge_score)
    return item.model_copy(
        update={
            "golden_score": golden_score,
            "judge_score": judge_score,
            "total_score": total_score,
            "coverage_strategy": coverage_strategy,
            "judge_details": details,
        }
    )


__all__ = [
    "JUDGE_OUTPUT_SCHEMA",
    "BlindJudgeEvaluator",
    "JudgeAuditCallback",
    "OnlineJudgeSampleDecision",
    "OnlineJudgeSamplingPolicy",
    "apply_judge_results_to_llm_item",
]
