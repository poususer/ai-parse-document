"""Independent cutover approval and historical approved-version rollback management."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from pydantic import Field
from sqlalchemy.orm import Session, sessionmaker

from apd.contracts import (
    ApdContractError,
    AuditAction,
    ContractModel,
    CutoverAction,
    CutoverApproval,
    DeploymentVersionRef,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    GateMode,
    GateStatus,
    LlmEvalMode,
    ModelPurpose,
    QualityGateVerdict,
    RollbackRecord,
    RollbackRequest,
)

if TYPE_CHECKING:
    from apd.quality.persistence import PostgresQualityRepository

CutoverAuditCallback = Callable[[AuditAction, str, dict[str, Any]], None]


class QualityAuditEntry(ContractModel):
    """In-memory desensitized audit record emitted by QualityGateService."""

    audit_id: str
    action: AuditAction
    resource_type: str
    resource_id: str
    actor_id: str | None = None
    decision: str
    reason_code: str | None = None
    context: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class CutoverAndRollbackManager:
    """Manages ENFORCE-gated cutover approvals and idempotent version rollbacks."""

    def __init__(
        self,
        *,
        initial_versions: list[DeploymentVersionRef] | None = None,
        require_verdict_for_cutover: bool = True,
        audit_callback: CutoverAuditCallback | None = None,
        session_factory: sessionmaker[Session] | None = None,
        repository: PostgresQualityRepository | None = None,
    ) -> None:
        self._require_verdict_for_cutover = require_verdict_for_cutover
        self._audit_callback = audit_callback
        if repository is not None:
            self._repo: PostgresQualityRepository | None = repository
        elif session_factory is not None:
            from apd.quality.persistence import PostgresQualityRepository

            self._repo = PostgresQualityRepository(session_factory)
        else:
            self._repo = None
        self._verdicts_by_run: dict[str, QualityGateVerdict] = {}
        self._cutovers_by_approval_id: dict[str, CutoverApproval] = {}
        self._active_versions: dict[ModelPurpose, DeploymentVersionRef] = {}
        self._approved_versions: dict[ModelPurpose, dict[str, DeploymentVersionRef]] = {}
        self._rollbacks_by_audit_id: dict[str, tuple[RollbackRequest, RollbackRecord]] = {}
        self._audit_entries: list[QualityAuditEntry] = []

        if self._repo is not None:
            self.restore_from_db()

        for ver in initial_versions or []:
            self.register_initial_version(ver)

    def restore_from_db(self) -> None:
        """Restore persisted verdicts, cutovers, active/approved versions, and rollbacks from PG."""
        if self._repo is None:
            return
        verdicts, cutovers, active, approved, rollbacks = self._repo.load_state()
        self._verdicts_by_run = verdicts
        self._cutovers_by_approval_id = cutovers
        self._active_versions = active
        self._approved_versions = approved
        self._rollbacks_by_audit_id = rollbacks

    def _record_audit(
        self,
        *,
        action: AuditAction,
        resource_type: str,
        resource_id: str,
        decision: str,
        actor_id: str | None = None,
        reason_code: str | None = None,
        context: dict[str, Any] | None = None,
        audit_id: str | None = None,
    ) -> None:
        entry = QualityAuditEntry(
            audit_id=audit_id or f"qaudit-{uuid.uuid4().hex[:12]}",
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            actor_id=actor_id,
            decision=decision,
            reason_code=reason_code,
            context=context or {},
        )
        self._audit_entries.append(entry)
        if self._audit_callback is not None:
            self._audit_callback(action, resource_id, entry.context)

    def register_initial_version(
        self,
        version: DeploymentVersionRef,
        *,
        set_active: bool = True,
    ) -> None:
        """Seed a pre-existing approved version bundle into historical rollback registry."""
        if self._repo is not None:
            self._repo.record_seeded_version(version, set_active=set_active)
        purpose_map = self._approved_versions.setdefault(version.purpose, {})
        purpose_map[version.version_id] = version
        if set_active:
            self._active_versions[version.purpose] = version

    def record_verdict(self, verdict: QualityGateVerdict) -> None:
        """Store an evaluated QualityGateVerdict keyed by run_id."""
        if self._repo is not None:
            self._repo.record_verdict(verdict)
        self._verdicts_by_run[verdict.run_id] = verdict

    def get_verdict(self, run_id: str) -> QualityGateVerdict | None:
        """Return the last recorded QualityGateVerdict for run_id, if any."""
        cached = self._verdicts_by_run.get(run_id)
        if cached is not None:
            return cached
        if self._repo is not None:
            loaded = self._repo.get_verdict(run_id)
            if loaded is not None:
                self._verdicts_by_run[run_id] = loaded
            return loaded
        return None

    def get_active_version(self, purpose: ModelPurpose) -> DeploymentVersionRef | None:
        """Return the currently active version bundle for a ModelPurpose."""
        return self._active_versions.get(purpose)

    def list_approved_versions(self, purpose: ModelPurpose) -> list[DeploymentVersionRef]:
        """Return all historically approved version bundles for a ModelPurpose."""
        return list(self._approved_versions.get(purpose, {}).values())

    def list_cutovers(self, purpose: ModelPurpose | None = None) -> list[CutoverApproval]:
        """Return recorded cutover approvals, optionally filtered by ModelPurpose."""
        items = list(self._cutovers_by_approval_id.values())
        if purpose is not None:
            items = [item for item in items if item.candidate_version.purpose == purpose]
        return items

    def list_rollbacks(
        self,
        purpose: ModelPurpose | None = None,
    ) -> list[tuple[RollbackRequest, RollbackRecord]]:
        """Return recorded rollback request/record pairs, optionally filtered by ModelPurpose."""
        items = list(self._rollbacks_by_audit_id.values())
        if purpose is not None:
            items = [
                (req, rec) for req, rec in items if rec.restored_version.purpose == purpose
            ]
        return items

    @property
    def audit_entries(self) -> list[QualityAuditEntry]:
        """Return recorded cutover/rollback audit entries."""
        return list(self._audit_entries)

    def approve_cutover(self, approval: CutoverApproval) -> CutoverApproval:
        """Bind an ENFORCE PASS offline regression report and promote candidate_version."""
        if self._repo is not None:
            self.restore_from_db()
        existing = self._cutovers_by_approval_id.get(approval.approval_id)
        if existing is not None:
            if existing == approval:
                return existing
            raise ApdContractError(
                ErrorCode.REQ_IDEMPOTENCY_CONFLICT,
                f"Cutover approval_id {approval.approval_id!r} conflicts with prior payload",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.REQUEST,
                        ref_id=approval.approval_id,
                        code=ErrorCode.REQ_IDEMPOTENCY_CONFLICT,
                        retryable=False,
                    )
                ],
            )

        if (
            approval.action != CutoverAction.PROMOTE
            or approval.source_eval_mode != LlmEvalMode.REGRESSION
            or approval.gate_mode != GateMode.ENFORCE
            or approval.gate_status != GateStatus.PASS
        ):
            raise ApdContractError(
                ErrorCode.REQ_PRECONDITION,
                "CutoverApproval requires PROMOTE, REGRESSION, ENFORCE, and PASS",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.REQUEST,
                        ref_id=approval.approval_id,
                        code=ErrorCode.REQ_PRECONDITION,
                        retryable=False,
                    )
                ],
            )

        if not approval.approved_by.strip() or not approval.approval_audit_id.strip():
            raise ApdContractError(
                ErrorCode.REQ_PRECONDITION,
                "CutoverApproval requires non-empty approved_by and approval_audit_id",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.REQUEST,
                        ref_id=approval.approval_id,
                        code=ErrorCode.REQ_PRECONDITION,
                        retryable=False,
                    )
                ],
            )

        if not approval.rollback_target.rollbackable:
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                "CutoverApproval rollback_target must be rollbackable",
            )
        if approval.rollback_target.version_id == approval.candidate_version.version_id:
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                "CutoverApproval rollback_target must differ from candidate_version",
            )
        if approval.rollback_target.purpose != approval.candidate_version.purpose:
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                "CutoverApproval candidate_version and rollback_target must share purpose",
            )

        verdict = self._verdicts_by_run.get(approval.offline_report_task_id)
        if verdict is None and self._repo is not None:
            verdict = self._repo.get_verdict(approval.offline_report_task_id)
            if verdict is not None:
                self._verdicts_by_run[approval.offline_report_task_id] = verdict
        if verdict is None:
            if self._require_verdict_for_cutover:
                deny_ctx = {"offline_report_task_id": approval.offline_report_task_id}
                if self._repo is not None:
                    self._repo.record_cutover_audit(
                        approval_id=approval.approval_id,
                        actor_id=approval.approved_by,
                        decision="DENY",
                        reason_code="MISSING_GATE_VERDICT",
                        context=deny_ctx,
                    )
                self._record_audit(
                    action=AuditAction.CUTOVER_APPROVED,
                    resource_type="DEPLOYMENT_CUTOVER",
                    resource_id=approval.approval_id,
                    actor_id=approval.approved_by,
                    decision="DENY",
                    reason_code="MISSING_GATE_VERDICT",
                    context=deny_ctx,
                    audit_id=approval.approval_audit_id,
                )
                raise ApdContractError(
                    ErrorCode.REQ_PRECONDITION,
                    f"Missing evaluated QualityGateVerdict for run "
                    f"{approval.offline_report_task_id!r}",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.TASK,
                            ref_id=approval.offline_report_task_id,
                            code=ErrorCode.REQ_PRECONDITION,
                            retryable=False,
                        )
                    ],
                )
        elif (
            verdict.gate_mode != GateMode.ENFORCE
            or verdict.gate_status != GateStatus.PASS
            or not verdict.can_cutover
        ):
            reason = f"GATE_BLOCKED_{verdict.gate_status.value}_{verdict.gate_mode.value}"
            blocked_ctx = {
                "offline_report_task_id": approval.offline_report_task_id,
                "gate_mode": verdict.gate_mode.value,
                "gate_status": verdict.gate_status.value,
            }
            if self._repo is not None:
                self._repo.record_cutover_audit(
                    approval_id=approval.approval_id,
                    actor_id=approval.approved_by,
                    decision="DENY",
                    reason_code=reason,
                    context=blocked_ctx,
                )
            self._record_audit(
                action=AuditAction.CUTOVER_APPROVED,
                resource_type="DEPLOYMENT_CUTOVER",
                resource_id=approval.approval_id,
                actor_id=approval.approved_by,
                decision="DENY",
                reason_code=reason,
                context=blocked_ctx,
                audit_id=approval.approval_audit_id,
            )
            raise ApdContractError(
                ErrorCode.REQ_PRECONDITION,
                f"Cutover blocked: gate_mode={verdict.gate_mode.value}, "
                f"gate_status={verdict.gate_status.value}",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.TASK,
                        ref_id=approval.offline_report_task_id,
                        code=ErrorCode.REQ_PRECONDITION,
                        retryable=False,
                    )
                ],
            )

        purpose = approval.candidate_version.purpose
        allow_ctx: dict[str, Any] = {
            "offline_report_task_id": approval.offline_report_task_id,
            "candidate_version_id": approval.candidate_version.version_id,
            "rollback_target_version_id": approval.rollback_target.version_id,
            "purpose": purpose.value,
        }
        if approval.reason:
            allow_ctx["reason"] = approval.reason
        if self._repo is not None:
            self._repo.record_cutover_audit(
                approval_id=approval.approval_id,
                actor_id=approval.approved_by,
                decision="ALLOW",
                reason_code="ENFORCE_GATE_PASS",
                context=allow_ctx,
                approval=approval,
            )
        approved_map = self._approved_versions.setdefault(purpose, {})
        approved_map.setdefault(approval.rollback_target.version_id, approval.rollback_target)
        approved_map[approval.candidate_version.version_id] = approval.candidate_version
        self._active_versions[purpose] = approval.candidate_version
        self._cutovers_by_approval_id[approval.approval_id] = approval
        self._record_audit(
            action=AuditAction.CUTOVER_APPROVED,
            resource_type="DEPLOYMENT_CUTOVER",
            resource_id=approval.approval_id,
            actor_id=approval.approved_by,
            decision="ALLOW",
            reason_code="ENFORCE_GATE_PASS",
            context=allow_ctx,
            audit_id=approval.approval_audit_id,
        )
        return approval

    def execute_rollback(
        self,
        request: RollbackRequest,
        *,
        now: datetime | None = None,
    ) -> RollbackRecord:
        """Idempotently roll back to a previously approved rollbackable version bundle."""
        if self._repo is not None:
            self.restore_from_db()
        existing = self._rollbacks_by_audit_id.get(request.approval_audit_id)
        if existing is not None:
            prev_req, prev_rec = existing
            if prev_req == request:
                return prev_rec
            raise ApdContractError(
                ErrorCode.REQ_IDEMPOTENCY_CONFLICT,
                f"Rollback approval_audit_id {request.approval_audit_id!r} "
                "conflicts with prior request",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.REQUEST,
                        ref_id=request.approval_audit_id,
                        code=ErrorCode.REQ_IDEMPOTENCY_CONFLICT,
                        retryable=False,
                    )
                ],
            )

        if not request.approved_by.strip() or not request.approval_audit_id.strip():
            raise ApdContractError(
                ErrorCode.REQ_PRECONDITION,
                "RollbackRequest requires non-empty approved_by and approval_audit_id",
            )
        if not request.target_version.rollbackable:
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                "Rollback target_version must be rollbackable",
            )
        if request.target_version.version_id == request.from_version.version_id:
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                "Rollback target_version must differ from from_version",
            )
        if request.target_version.purpose != request.from_version.purpose:
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                "Rollback target_version and from_version must share purpose",
            )

        purpose = request.target_version.purpose
        approved_map = self._approved_versions.get(purpose, {})
        approved_target = approved_map.get(request.target_version.version_id)
        if approved_target is None:
            deny_rb_ctx = {
                "from_version_id": request.from_version.version_id,
                "target_version_id": request.target_version.version_id,
            }
            if self._repo is not None:
                self._repo.record_rollback_audit(
                    target_version_id=request.target_version.version_id,
                    actor_id=request.approved_by,
                    decision="DENY",
                    reason_code="TARGET_VERSION_NOT_APPROVED",
                    context=deny_rb_ctx,
                )
            self._record_audit(
                action=AuditAction.VERSION_ROLLED_BACK,
                resource_type="DEPLOYMENT_VERSION",
                resource_id=request.target_version.version_id,
                actor_id=request.approved_by,
                decision="DENY",
                reason_code="TARGET_VERSION_NOT_APPROVED",
                context=deny_rb_ctx,
                audit_id=request.approval_audit_id,
            )
            raise ApdContractError(
                ErrorCode.REQ_PRECONDITION,
                f"Target version {request.target_version.version_id!r} "
                "is not a previously approved version",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.REQUEST,
                        ref_id=request.target_version.version_id,
                        code=ErrorCode.REQ_PRECONDITION,
                        retryable=False,
                    )
                ],
            )

        if approved_target != request.target_version:
            raise ApdContractError(
                ErrorCode.REQ_VERSION_CONFLICT,
                "Rollback target_version metadata does not match approved historical bundle",
            )
        if not approved_target.rollbackable:
            raise ApdContractError(
                ErrorCode.REQ_PRECONDITION,
                "Approved historical target_version is not rollbackable",
            )

        current_active = self._active_versions.get(purpose)
        if (
            current_active is not None
            and current_active.version_id != request.from_version.version_id
        ):
            raise ApdContractError(
                ErrorCode.REQ_VERSION_CONFLICT,
                f"Current active version {current_active.version_id!r} does not match "
                f"from_version {request.from_version.version_id!r}",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.REQUEST,
                        ref_id=request.from_version.version_id,
                        code=ErrorCode.REQ_VERSION_CONFLICT,
                        retryable=False,
                    )
                ],
            )

        executed_at = now or datetime.now(UTC)
        record = RollbackRecord(
            rollback_id=f"rb-{uuid.uuid4().hex[:12]}",
            action=CutoverAction.ROLLBACK,
            restored_version=approved_target,
            previous_version=request.from_version,
            approval_audit_id=request.approval_audit_id,
            executed_at=executed_at,
            reason_code=request.reason_code,
        )
        rb_ctx = {
            "rollback_id": record.rollback_id,
            "previous_version_id": request.from_version.version_id,
            "restored_version_id": approved_target.version_id,
            "trigger_source": request.trigger_source.value,
        }
        if self._repo is not None:
            self._repo.record_rollback_audit(
                target_version_id=approved_target.version_id,
                actor_id=request.approved_by,
                decision="ALLOW",
                reason_code=request.reason_code,
                context=rb_ctx,
                request=request,
                record=record,
            )
        self._active_versions[purpose] = approved_target
        self._rollbacks_by_audit_id[request.approval_audit_id] = (request, record)
        self._record_audit(
            action=AuditAction.VERSION_ROLLED_BACK,
            resource_type="DEPLOYMENT_VERSION",
            resource_id=approved_target.version_id,
            actor_id=request.approved_by,
            decision="ALLOW",
            reason_code=request.reason_code,
            context=rb_ctx,
            audit_id=request.approval_audit_id,
        )
        return record


__all__ = [
    "CutoverAndRollbackManager",
    "CutoverAuditCallback",
    "QualityAuditEntry",
]
