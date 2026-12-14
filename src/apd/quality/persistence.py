"""PostgreSQL persistence for Wave 3 QualityGatePolicy, verdicts, cutovers, and rollbacks."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session, sessionmaker

from apd.contracts import (
    ApdContractError,
    AuditAction,
    CoverageStrategy,
    CutoverApproval,
    DeploymentVersionRef,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    GateMode,
    ModelPurpose,
    QualityGatePolicy,
    QualityGateVerdict,
    RollbackRecord,
    RollbackRequest,
)
from apd.storage import AuditLogRepository, session_scope, sha256_bytes
from apd.storage.models import AuditLogModel, RuleSetModel, UserModel

GATE_POLICY_PREFIX = "gate_policy:"
DEFAULT_REPORT_ONLY_POLICY_VERSIONS: tuple[str, ...] = (
    "wave2-report-only@1",
    "wave3-report-only@1",
    "baseline-report-only@1",
)
_ACTION_VERSION_SEEDED = "DEPLOYMENT_VERSION_SEEDED"
_ACTION_POLICY_REGISTERED = "GATE_POLICY_REGISTERED"


def _canonical_json_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def _policy_rule_version(policy_version: str) -> str:
    return f"{GATE_POLICY_PREFIX}{policy_version}"


def _resolve_existing_user_uuid(
    session: Session,
    *candidates: uuid.UUID | str | None,
) -> uuid.UUID | None:
    for cand in candidates:
        if cand is None:
            continue
        parsed: uuid.UUID | None
        if isinstance(cand, uuid.UUID):
            parsed = cand
        else:
            try:
                parsed = uuid.UUID(str(cand))
            except ValueError:
                parsed = None
        if parsed is None:
            continue
        exists = session.execute(
            sa.select(UserModel.id).where(UserModel.id == parsed)
        ).scalar_one_or_none()
        if exists is not None:
            return exists
    return None


def _resource_uuid_for_key(key: str) -> uuid.UUID:
    return uuid.uuid5(uuid.NAMESPACE_URL, key)


def _run_uuid_or_deterministic(run_id: str) -> uuid.UUID:
    try:
        return uuid.UUID(run_id)
    except ValueError:
        return _resource_uuid_for_key(f"llm-eval-run:{run_id}")


def register_gate_policy_in_session(
    session: Session,
    policy: QualityGatePolicy,
    *,
    actor_uuid: uuid.UUID | None = None,
    audit_repo: AuditLogRepository | None = None,
) -> RuleSetModel:
    """Persist an approved QualityGatePolicy into `rule_sets` and append an audit entry."""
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
                    ref_id=policy.policy_version,
                    code=ErrorCode.REQ_PRECONDITION,
                    retryable=False,
                )
            ],
        )

    rule_key = _policy_rule_version(policy.policy_version)
    definitions = policy.model_dump(mode="json")
    digest = sha256_bytes(_canonical_json_bytes(definitions))
    existing = session.execute(
        sa.select(RuleSetModel).where(RuleSetModel.rule_version == rule_key)
    ).scalar_one_or_none()

    if existing is not None:
        if existing.digest == digest:
            return existing
        raise ApdContractError(
            ErrorCode.REQ_VERSION_CONFLICT,
            f"QualityGatePolicy {policy.policy_version!r} is already registered "
            "with different content",
            errors=[
                ErrorItem(
                    scope=ErrorScope.REQUEST,
                    ref_id=policy.policy_version,
                    code=ErrorCode.REQ_VERSION_CONFLICT,
                    retryable=False,
                )
            ],
        )

    approver_uuid = _resolve_existing_user_uuid(session, actor_uuid, policy.approved_by)
    row = RuleSetModel(
        rule_version=rule_key,
        definitions=definitions,
        digest=digest,
        published_at=policy.approved_at or datetime.now(UTC),
        approved_by=approver_uuid,
    )
    session.add(row)
    session.flush()

    repo = audit_repo or AuditLogRepository()
    repo.append(
        session,
        request_id=uuid.uuid4(),
        actor_id=approver_uuid,
        action=_ACTION_POLICY_REGISTERED,
        resource_type="QUALITY_GATE_POLICY",
        resource_id=row.id,
        decision="ALLOW",
        reason_code=policy.mode.value,
        context={
            "policy_version": policy.policy_version,
            "mode": policy.mode.value,
            "coverage_strategy": policy.coverage_strategy.value,
            "approved_by": policy.approved_by,
        },
    )
    return row


def ensure_default_gate_policies_in_session(
    session: Session,
    *,
    audit_repo: AuditLogRepository | None = None,
) -> None:
    """Idempotently seed baseline REPORT_ONLY gate policies into `rule_sets`."""
    for version in DEFAULT_REPORT_ONLY_POLICY_VERSIONS:
        rule_key = _policy_rule_version(version)
        exists = session.execute(
            sa.select(RuleSetModel.id).where(RuleSetModel.rule_version == rule_key)
        ).scalar_one_or_none()
        if exists is not None:
            continue
        policy = QualityGatePolicy(
            policy_version=version,
            mode=GateMode.REPORT_ONLY,
            coverage_strategy=CoverageStrategy.RULE_AND_GOLDEN,
            require_blind_judge_for_semantic=False,
            require_baseline=False,
        )
        register_gate_policy_in_session(session, policy, audit_repo=audit_repo)


def resolve_gate_policy_in_session(
    session: Session,
    requested_version: str,
    *,
    expected_mode: GateMode | None = None,
) -> QualityGatePolicy:
    """Resolve server-approved QualityGatePolicy from PG; never trust client-supplied modes."""
    rule_key = _policy_rule_version(requested_version)
    row = session.execute(
        sa.select(RuleSetModel).where(RuleSetModel.rule_version == rule_key)
    ).scalar_one_or_none()

    if row is not None:
        if row.published_at is None:
            raise ApdContractError(
                ErrorCode.REQ_PRECONDITION,
                f"Quality gate policy {requested_version!r} is not published/approved",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.REQUEST,
                        ref_id=requested_version,
                        code=ErrorCode.REQ_PRECONDITION,
                        retryable=False,
                    )
                ],
            )
        expected_digest = sha256_bytes(_canonical_json_bytes(dict(row.definitions or {})))
        if row.digest != expected_digest:
            raise ApdContractError(
                ErrorCode.REQ_PRECONDITION,
                f"Quality gate policy {requested_version!r} failed integrity check",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.REQUEST,
                        ref_id=requested_version,
                        code=ErrorCode.REQ_PRECONDITION,
                        retryable=False,
                    )
                ],
            )
        policy = QualityGatePolicy.model_validate(row.definitions)
        if (
            policy.mode == GateMode.ENFORCE
            and policy.require_approved_for_enforce
            and (not policy.approved_by or policy.approved_at is None)
        ):
            raise ApdContractError(
                ErrorCode.REQ_PRECONDITION,
                f"ENFORCE policy {requested_version!r} lacks server approval metadata",
            )
        if expected_mode == GateMode.ENFORCE and policy.mode != GateMode.ENFORCE:
            raise ApdContractError(
                ErrorCode.REQ_PRECONDITION,
                f"Policy {requested_version!r} is not approved for ENFORCE mode",
            )
        return policy

    if expected_mode == GateMode.ENFORCE:
        raise ApdContractError(
            ErrorCode.REQ_PRECONDITION,
            f"Unapproved quality gate policy {requested_version!r} cannot run in ENFORCE mode",
            errors=[
                ErrorItem(
                    scope=ErrorScope.REQUEST,
                    ref_id=requested_version,
                    code=ErrorCode.REQ_PRECONDITION,
                    retryable=False,
                )
            ],
        )

    # Unregistered policy versions can never escalate to ENFORCE; resolve to server REPORT_ONLY.
    return QualityGatePolicy(
        policy_version=requested_version,
        mode=GateMode.REPORT_ONLY,
        coverage_strategy=CoverageStrategy.RULE_AND_GOLDEN,
        require_blind_judge_for_semantic=False,
        require_baseline=False,
    )


class PostgresQualityRepository:
    """PostgreSQL persistence adapter for QualityGatePolicy, verdicts, cutovers & rollbacks."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        audit_repo: AuditLogRepository | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._audit_repo = audit_repo or AuditLogRepository()

    def register_gate_policy(
        self,
        policy: QualityGatePolicy,
        *,
        actor_uuid: uuid.UUID | None = None,
    ) -> RuleSetModel:
        """Persist an approved QualityGatePolicy into `rule_sets`."""
        with session_scope(self._session_factory) as session:
            return register_gate_policy_in_session(
                session,
                policy,
                actor_uuid=actor_uuid,
                audit_repo=self._audit_repo,
            )

    def ensure_default_gate_policies(self) -> None:
        """Idempotently seed baseline REPORT_ONLY gate policies."""
        with session_scope(self._session_factory) as session:
            ensure_default_gate_policies_in_session(session, audit_repo=self._audit_repo)

    def resolve_gate_policy(
        self,
        requested_version: str,
        *,
        expected_mode: GateMode | None = None,
    ) -> QualityGatePolicy:
        """Resolve an approved QualityGatePolicy from PostgreSQL."""
        with session_scope(self._session_factory) as session:
            return resolve_gate_policy_in_session(
                session,
                requested_version,
                expected_mode=expected_mode,
            )

    def record_verdict(self, verdict: QualityGateVerdict) -> None:
        """Idempotently persist a QualityGateVerdict into `audit_logs`."""
        res_id = _run_uuid_or_deterministic(verdict.run_id)
        verdict_payload = verdict.model_dump(mode="json")
        with session_scope(self._session_factory) as session:
            existing = session.execute(
                sa.select(AuditLogModel)
                .where(
                    AuditLogModel.action == AuditAction.GATE_EVALUATED.value,
                    AuditLogModel.resource_type == "LLM_EVAL_RUN",
                    AuditLogModel.resource_id == res_id,
                )
                .order_by(AuditLogModel.seq.desc())
                .limit(1)
            ).scalar_one_or_none()
            if existing is not None and (existing.context or {}).get("verdict") == verdict_payload:
                return
            self._audit_repo.append(
                session,
                request_id=uuid.uuid4(),
                action=AuditAction.GATE_EVALUATED.value,
                resource_type="LLM_EVAL_RUN",
                resource_id=res_id,
                decision="ALLOW" if verdict.can_cutover else "DENY",
                reason_code=verdict.gate_status.value,
                context={
                    "run_id": verdict.run_id,
                    "policy_version": verdict.policy_version,
                    "gate_mode": verdict.gate_mode.value,
                    "gate_status": verdict.gate_status.value,
                    "can_cutover": verdict.can_cutover,
                    "verdict": verdict_payload,
                },
            )

    def get_verdict(self, run_id: str) -> QualityGateVerdict | None:
        """Load the latest persisted QualityGateVerdict for `run_id`, if any."""
        res_id = _run_uuid_or_deterministic(run_id)
        with session_scope(self._session_factory) as session:
            rows = (
                session.execute(
                    sa.select(AuditLogModel)
                    .where(
                        AuditLogModel.action == AuditAction.GATE_EVALUATED.value,
                        AuditLogModel.resource_type == "LLM_EVAL_RUN",
                        sa.or_(
                            AuditLogModel.resource_id == res_id,
                            AuditLogModel.context["run_id"].astext == run_id,
                        ),
                    )
                    .order_by(AuditLogModel.seq.desc())
                )
                .scalars()
                .all()
            )
            for row in rows:
                raw_verdict = (row.context or {}).get("verdict")
                if isinstance(raw_verdict, dict):
                    return QualityGateVerdict.model_validate(raw_verdict)
        return None

    def record_seeded_version(
        self,
        version: DeploymentVersionRef,
        *,
        set_active: bool = True,
    ) -> None:
        """Idempotently persist a pre-approved historical DeploymentVersionRef seed."""
        res_id = _resource_uuid_for_key(
            f"deployment_version:{version.purpose.value}:{version.version_id}"
        )
        ver_payload = version.model_dump(mode="json")
        with session_scope(self._session_factory) as session:
            existing = session.execute(
                sa.select(AuditLogModel)
                .where(
                    AuditLogModel.action == _ACTION_VERSION_SEEDED,
                    AuditLogModel.resource_type == "DEPLOYMENT_VERSION",
                    AuditLogModel.resource_id == res_id,
                    AuditLogModel.decision == "ALLOW",
                )
                .order_by(AuditLogModel.seq.desc())
                .limit(1)
            ).scalar_one_or_none()
            if existing is not None:
                prev_ctx = existing.context or {}
                if (
                    prev_ctx.get("version") == ver_payload
                    and bool(prev_ctx.get("set_active", True)) == set_active
                ):
                    return
            self._audit_repo.append(
                session,
                request_id=uuid.uuid4(),
                action=_ACTION_VERSION_SEEDED,
                resource_type="DEPLOYMENT_VERSION",
                resource_id=res_id,
                decision="ALLOW",
                reason_code=version.purpose.value,
                context={
                    "version": ver_payload,
                    "set_active": set_active,
                },
            )

    def record_cutover_audit(
        self,
        *,
        approval_id: str,
        actor_id: str,
        decision: str,
        reason_code: str,
        context: dict[str, Any],
        approval: CutoverApproval | None = None,
    ) -> None:
        """Persist cutover approval or denial into `audit_logs`."""
        res_id = _resource_uuid_for_key(f"deployment_cutover:{approval_id}")
        full_context = dict(context)
        full_context["approval_id"] = approval_id
        full_context["approved_by"] = actor_id
        if approval is not None:
            full_context["approval"] = approval.model_dump(mode="json")

        with session_scope(self._session_factory) as session:
            actor_uuid = _resolve_existing_user_uuid(session, actor_id)
            self._audit_repo.append(
                session,
                request_id=uuid.uuid4(),
                actor_id=actor_uuid,
                action=AuditAction.CUTOVER_APPROVED.value,
                resource_type="DEPLOYMENT_CUTOVER",
                resource_id=res_id,
                decision=decision,
                reason_code=reason_code,
                context=full_context,
            )

    def record_rollback_audit(
        self,
        *,
        target_version_id: str,
        actor_id: str,
        decision: str,
        reason_code: str,
        context: dict[str, Any],
        request: RollbackRequest | None = None,
        record: RollbackRecord | None = None,
    ) -> None:
        """Persist rollback execution or denial into `audit_logs`."""
        res_id = _resource_uuid_for_key(f"deployment_version:{target_version_id}")
        full_context = dict(context)
        full_context["target_version_id"] = target_version_id
        full_context["approved_by"] = actor_id
        if request is not None:
            full_context["request"] = request.model_dump(mode="json")
        if record is not None:
            full_context["record"] = record.model_dump(mode="json")

        with session_scope(self._session_factory) as session:
            actor_uuid = _resolve_existing_user_uuid(session, actor_id)
            self._audit_repo.append(
                session,
                request_id=uuid.uuid4(),
                actor_id=actor_uuid,
                action=AuditAction.VERSION_ROLLED_BACK.value,
                resource_type="DEPLOYMENT_VERSION",
                resource_id=res_id,
                decision=decision,
                reason_code=reason_code,
                context=full_context,
            )

    def load_state(
        self,
    ) -> tuple[
        dict[str, QualityGateVerdict],
        dict[str, CutoverApproval],
        dict[ModelPurpose, DeploymentVersionRef],
        dict[ModelPurpose, dict[str, DeploymentVersionRef]],
        dict[str, tuple[RollbackRequest, RollbackRecord]],
    ]:
        """Replay `audit_logs` in monotonic `seq` order to restore cutover & rollback state."""
        verdicts_by_run: dict[str, QualityGateVerdict] = {}
        cutovers_by_approval_id: dict[str, CutoverApproval] = {}
        active_versions: dict[ModelPurpose, DeploymentVersionRef] = {}
        approved_versions: dict[ModelPurpose, dict[str, DeploymentVersionRef]] = {}
        rollbacks_by_audit_id: dict[str, tuple[RollbackRequest, RollbackRecord]] = {}

        target_actions = (
            AuditAction.GATE_EVALUATED.value,
            _ACTION_VERSION_SEEDED,
            AuditAction.CUTOVER_APPROVED.value,
            AuditAction.VERSION_ROLLED_BACK.value,
        )
        with session_scope(self._session_factory) as session:
            rows = (
                session.execute(
                    sa.select(AuditLogModel)
                    .where(AuditLogModel.action.in_(target_actions))
                    .order_by(AuditLogModel.seq.asc())
                )
                .scalars()
                .all()
            )
            for row in rows:
                ctx = row.context or {}
                if row.action == AuditAction.GATE_EVALUATED.value:
                    raw_verdict = ctx.get("verdict")
                    if isinstance(raw_verdict, dict):
                        verdict = QualityGateVerdict.model_validate(raw_verdict)
                        verdicts_by_run[verdict.run_id] = verdict
                elif row.action == _ACTION_VERSION_SEEDED and row.decision == "ALLOW":
                    raw_ver = ctx.get("version")
                    if isinstance(raw_ver, dict):
                        ver = DeploymentVersionRef.model_validate(raw_ver)
                        purpose_map = approved_versions.setdefault(ver.purpose, {})
                        purpose_map[ver.version_id] = ver
                        if bool(ctx.get("set_active", True)):
                            active_versions[ver.purpose] = ver
                elif row.action == AuditAction.CUTOVER_APPROVED.value and row.decision == "ALLOW":
                    raw_appr = ctx.get("approval")
                    if isinstance(raw_appr, dict):
                        approval = CutoverApproval.model_validate(raw_appr)
                        purpose = approval.candidate_version.purpose
                        purpose_map = approved_versions.setdefault(purpose, {})
                        purpose_map.setdefault(
                            approval.rollback_target.version_id, approval.rollback_target
                        )
                        purpose_map[approval.candidate_version.version_id] = (
                            approval.candidate_version
                        )
                        active_versions[purpose] = approval.candidate_version
                        cutovers_by_approval_id[approval.approval_id] = approval
                elif (
                    row.action == AuditAction.VERSION_ROLLED_BACK.value
                    and row.decision == "ALLOW"
                ):
                    raw_req = ctx.get("request")
                    raw_rec = ctx.get("record")
                    if isinstance(raw_req, dict) and isinstance(raw_rec, dict):
                        req = RollbackRequest.model_validate(raw_req)
                        rec = RollbackRecord.model_validate(raw_rec)
                        purpose = rec.restored_version.purpose
                        approved_versions.setdefault(purpose, {})[
                            rec.restored_version.version_id
                        ] = rec.restored_version
                        active_versions[purpose] = rec.restored_version
                        rollbacks_by_audit_id[req.approval_audit_id] = (req, rec)

        return (
            verdicts_by_run,
            cutovers_by_approval_id,
            active_versions,
            approved_versions,
            rollbacks_by_audit_id,
        )


__all__ = [
    "DEFAULT_REPORT_ONLY_POLICY_VERSIONS",
    "GATE_POLICY_PREFIX",
    "PostgresQualityRepository",
    "ensure_default_gate_policies_in_session",
    "register_gate_policy_in_session",
    "resolve_gate_policy_in_session",
]
