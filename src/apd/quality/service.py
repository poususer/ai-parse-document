"""Unified LocalQualityGateService implementing the Wave 3 QualityGateService port."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from apd.contracts import (
    AuditAction,
    CutoverApproval,
    DeploymentVersionRef,
    EvalReport,
    EvidenceRef,
    JudgeEvaluationRequest,
    JudgeEvaluationResult,
    LlmEvalMode,
    ModelBudget,
    ModelGateway,
    ModelPurpose,
    QualityGatePolicy,
    QualityGatePriorCheck,
    QualityGateVerdict,
    RollbackRecord,
    RollbackRequest,
    SensitivityLevel,
    SourceRef,
)
from apd.quality.cutover import CutoverAndRollbackManager, QualityAuditEntry
from apd.quality.gate import QualityGateEvaluator
from apd.quality.judge import (
    BlindJudgeEvaluator,
    OnlineJudgeSampleDecision,
    OnlineJudgeSamplingPolicy,
)
from apd.quality.persistence import PostgresQualityRepository


class LocalQualityGateService:
    """Implements QualityGateService: blind Judge, Quality Gate, cutover approval & rollback."""

    def __init__(
        self,
        *,
        model_gateway: ModelGateway | None = None,
        judge_model_alias: str = "judge-default",
        judge_prompt_version: str = "judge@1",
        judge_budget: ModelBudget | None = None,
        initial_versions: list[DeploymentVersionRef] | None = None,
        require_verdict_for_cutover: bool = True,
        session_factory: sessionmaker[Session] | None = None,
    ) -> None:
        self._audit_log: list[QualityAuditEntry] = []
        self._repo: PostgresQualityRepository | None = (
            PostgresQualityRepository(session_factory) if session_factory is not None else None
        )
        self._judge = BlindJudgeEvaluator(
            model_gateway=model_gateway,
            model_alias=judge_model_alias,
            prompt_version=judge_prompt_version,
            budget=judge_budget,
            audit_callback=self._record_component_audit,
        )
        self._gate = QualityGateEvaluator(audit_callback=self._record_component_audit)
        self._cutover = CutoverAndRollbackManager(
            initial_versions=initial_versions,
            require_verdict_for_cutover=require_verdict_for_cutover,
            repository=self._repo,
        )

    def restore_from_db(self) -> None:
        """Reload persisted verdicts, cutovers, and historical approved versions from PG."""
        self._cutover.restore_from_db()

    def register_gate_policy(
        self,
        policy: QualityGatePolicy,
        *,
        actor_uuid: uuid.UUID | None = None,
    ) -> None:
        """Persist an approved QualityGatePolicy into PG (requires session_factory)."""
        if self._repo is None:
            raise RuntimeError(
                "PostgresQualityRepository is not configured on LocalQualityGateService"
            )
        self._repo.register_gate_policy(policy, actor_uuid=actor_uuid)

    def resolve_gate_policy(self, policy_version: str) -> QualityGatePolicy:
        """Resolve an approved QualityGatePolicy from PG (or fallback to server REPORT_ONLY)."""
        if self._repo is None:
            from apd.contracts import CoverageStrategy, GateMode

            return QualityGatePolicy(
                policy_version=policy_version,
                mode=GateMode.REPORT_ONLY,
                coverage_strategy=CoverageStrategy.RULE_AND_GOLDEN,
                require_blind_judge_for_semantic=False,
                require_baseline=False,
            )
        return self._repo.resolve_gate_policy(policy_version)

    def _record_component_audit(
        self,
        action: AuditAction,
        resource_id: str,
        context: dict[str, Any],
    ) -> None:
        decision = "DENY" if action == AuditAction.POLICY_EGRESS_DENIED else "ALLOW"
        self._audit_log.append(
            QualityAuditEntry(
                audit_id=f"qaudit-{uuid.uuid4().hex[:12]}",
                action=action,
                resource_type="QUALITY_GATE",
                resource_id=resource_id,
                decision=decision,
                reason_code=str(context.get("reason")) if context.get("reason") else None,
                context=context,
            )
        )

    @property
    def judge_evaluator(self) -> BlindJudgeEvaluator:
        """Return underlying BlindJudgeEvaluator."""
        return self._judge

    @property
    def cutover_manager(self) -> CutoverAndRollbackManager:
        """Return underlying CutoverAndRollbackManager."""
        return self._cutover

    @property
    def audit_entries(self) -> list[QualityAuditEntry]:
        """Return combined desensitized audit entries from judge, gate, and cutover."""
        return [*self._audit_log, *self._cutover.audit_entries]

    def register_initial_version(
        self,
        version: DeploymentVersionRef,
        *,
        set_active: bool = True,
    ) -> None:
        """Seed a pre-approved historical version bundle."""
        self._cutover.register_initial_version(version, set_active=set_active)

    def get_active_version(self, purpose: ModelPurpose) -> DeploymentVersionRef | None:
        """Return the currently active version bundle for a ModelPurpose."""
        return self._cutover.get_active_version(purpose)

    def list_approved_versions(self, purpose: ModelPurpose) -> list[DeploymentVersionRef]:
        """Return all historically approved version bundles for a ModelPurpose."""
        return self._cutover.list_approved_versions(purpose)

    def list_cutovers(self, purpose: ModelPurpose | None = None) -> list[CutoverApproval]:
        """Return recorded cutover approvals, optionally filtered by ModelPurpose."""
        return self._cutover.list_cutovers(purpose)

    def list_rollbacks(
        self,
        purpose: ModelPurpose | None = None,
    ) -> list[tuple[RollbackRequest, RollbackRecord]]:
        """Return recorded rollback request/record pairs, optionally filtered by ModelPurpose."""
        return self._cutover.list_rollbacks(purpose)

    def get_verdict(self, run_id: str) -> QualityGateVerdict | None:
        """Return the recorded QualityGateVerdict for run_id."""
        return self._cutover.get_verdict(run_id)

    def evaluate_judge(self, request: JudgeEvaluationRequest) -> JudgeEvaluationResult:
        """Execute blind, non-recursive external LLM-as-a-Judge on NON_SENSITIVE input."""
        return self._judge.evaluate_judge(request)

    def sample_online_judge(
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
        """Perform bounded anti-recursive online sampling for blind Judge evaluation."""
        return self._judge.sample_online_call(
            target_call_id=target_call_id,
            run_id=run_id,
            target_purpose=target_purpose,
            sensitivity_level=sensitivity_level,
            source_refs=source_refs,
            prompt_text=prompt_text,
            approved_evidence=approved_evidence,
            candidate_output=candidate_output,
            policy=policy,
            rubric_version=rubric_version,
            is_judge_origin=is_judge_origin,
        )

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
        """Evaluate FAIL > INSUFFICIENT > PASS gate verdict and bind it for cutover."""
        verdict = self._gate.evaluate_gate(
            report,
            policy,
            prior_check,
            baseline=baseline,
            eval_mode=eval_mode,
            schema_pass_rate=schema_pass_rate,
            now=now,
        )
        self._cutover.record_verdict(verdict)
        return verdict

    def approve_cutover(self, approval: CutoverApproval) -> CutoverApproval:
        """Bind an ENFORCE PASS offline regression report and rollback target for promotion."""
        return self._cutover.approve_cutover(approval)

    def execute_rollback(self, request: RollbackRequest) -> RollbackRecord:
        """Roll back to a previously approved rollbackable version bundle."""
        return self._cutover.execute_rollback(request)


__all__ = [
    "LocalQualityGateService",
]
