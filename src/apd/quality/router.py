"""FastAPI router for ENFORCE cutover state, approval, and rollback endpoints."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Header, Query, Request
from fastapi.responses import JSONResponse

from apd.auth.dependencies import (
    AuthContainer,
    AuthenticatedSubject,
    authorize_and_audit,
    get_auth_container,
    get_current_subject,
)
from apd.auth.envelope import extract_request_id, register_exception_handlers, success_response
from apd.contracts import (
    ApdContractError,
    AuditAction,
    CutoverApproval,
    DeploymentVersionRef,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    ModelPurpose,
    RollbackRequest,
)
from apd.policy import AccessContext, Permission, scan_credentials
from apd.quality.schemas import (
    ApproveCutoverHttpRequest,
    CutoverStateResponse,
    ExecuteRollbackHttpRequest,
    RollbackHistoryItem,
)
from apd.quality.service import LocalQualityGateService
from apd.storage import session_scope

quality_router = APIRouter(tags=["evaluation"])

_ALLOWED_CUTOVER_QUERY_PARAMS: frozenset[str] = frozenset({"purpose"})


def get_quality_gate_service(request: Request) -> LocalQualityGateService:
    """Retrieve `LocalQualityGateService` from `request.app.state`."""
    svc = getattr(request.app.state, "quality_gate_service", None)
    if not isinstance(svc, LocalQualityGateService):
        raise ApdContractError(
            ErrorCode.SYS_UNAVAILABLE,
            "Quality gate service is not configured",
        )
    return svc


def _req_invalid(ref_id: str, message: str) -> ApdContractError:
    return ApdContractError(
        ErrorCode.REQ_INVALID,
        message,
        errors=[
            ErrorItem(
                scope=ErrorScope.REQUEST,
                ref_id=ref_id,
                code=ErrorCode.REQ_INVALID,
                retryable=False,
            )
        ],
    )


def _validate_cutover_query_keys(query_items: Sequence[tuple[str, str]]) -> None:
    seen: set[str] = set()
    for key, _ in query_items:
        if key not in _ALLOWED_CUTOVER_QUERY_PARAMS:
            raise _req_invalid(key[:128] or "query", f"Unknown query parameter: {key!r}")
        if key in seen:
            raise _req_invalid(key[:128], f"Duplicate query parameter: {key!r}")
        seen.add(key)


def _parse_optional_purpose(raw: str | None) -> ModelPurpose | None:
    if raw is None:
        return None
    try:
        return ModelPurpose(raw)
    except ValueError as exc:
        raise _req_invalid("purpose", f"Invalid purpose: {raw!r}") from exc


def _resolve_rollback_target_version(
    quality_service: LocalQualityGateService,
    payload: ExecuteRollbackHttpRequest,
    *,
    actor_id: str,
) -> DeploymentVersionRef:
    if payload.target_version is not None:
        return payload.target_version

    assert payload.purpose is not None and payload.target_version_id is not None
    approved = quality_service.list_approved_versions(payload.purpose)
    matched = next(
        (ver for ver in approved if ver.version_id == payload.target_version_id),
        None,
    )
    if matched is not None:
        return matched

    mgr = quality_service.cutover_manager
    repo = getattr(mgr, "_repo", None)
    if repo is not None:
        repo.record_rollback_audit(
            target_version_id=payload.target_version_id,
            actor_id=actor_id,
            decision="DENY",
            reason_code="TARGET_VERSION_NOT_APPROVED",
            context={
                "purpose": payload.purpose.value,
                "target_version_id": payload.target_version_id,
            },
        )
    raise ApdContractError(
        ErrorCode.REQ_PRECONDITION,
        f"Target version {payload.target_version_id!r} is not a previously approved version",
        errors=[
            ErrorItem(
                scope=ErrorScope.REQUEST,
                ref_id=payload.target_version_id,
                code=ErrorCode.REQ_PRECONDITION,
                retryable=False,
            )
        ],
    )


@quality_router.get("/eval/cutovers")
def get_cutover_state(
    request: Request,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    auth_container: Annotated[AuthContainer, Depends(get_auth_container)],
    quality_service: Annotated[LocalQualityGateService, Depends(get_quality_gate_service)],
    purpose: Annotated[str | None, Query()] = None,
) -> JSONResponse:
    """`GET /api/v1/eval/cutovers` — query active versions and cutover/rollback history."""
    req_id = extract_request_id(request)
    with session_scope(auth_container.session_factory) as session:
        authorize_and_audit(
            session,
            container=auth_container,
            request_id=req_id,
            subject=subject,
            context=AccessContext(
                permission=Permission.EVAL_MANAGE,
                resource_id="eval-cutovers",
            ),
            audit_action="CUTOVER_STATE_READ",
            resource_type="DEPLOYMENT_CUTOVER",
        )

    _validate_cutover_query_keys(request.query_params.multi_items())
    parsed_purpose = _parse_optional_purpose(purpose)

    quality_service.restore_from_db()
    purposes = [parsed_purpose] if parsed_purpose is not None else list(ModelPurpose)

    active_versions = {p: quality_service.get_active_version(p) for p in purposes}
    approved_versions = {p: quality_service.list_approved_versions(p) for p in purposes}
    cutovers = quality_service.list_cutovers(parsed_purpose)
    rollbacks = [
        RollbackHistoryItem(
            rollback_id=rec.rollback_id,
            purpose=rec.restored_version.purpose,
            restored_version=rec.restored_version,
            previous_version=rec.previous_version,
            trigger_source=req.trigger_source,
            approved_by=req.approved_by,
            approval_audit_id=rec.approval_audit_id,
            executed_at=rec.executed_at,
            reason_code=rec.reason_code,
        )
        for req, rec in quality_service.list_rollbacks(parsed_purpose)
    ]

    resp = CutoverStateResponse(
        active_versions=active_versions,
        approved_versions=approved_versions,
        cutovers=cutovers,
        rollbacks=rollbacks,
    )
    return success_response(
        request_id=req_id,
        status_code=200,
        data=resp.model_dump(mode="json"),
    )


@quality_router.post("/eval/cutovers/approve")
def post_approve_cutover(
    request: Request,
    payload: ApproveCutoverHttpRequest,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    auth_container: Annotated[AuthContainer, Depends(get_auth_container)],
    quality_service: Annotated[LocalQualityGateService, Depends(get_quality_gate_service)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """`POST /api/v1/eval/cutovers/approve` — ADMIN ENFORCE cutover promotion."""
    req_id = extract_request_id(request)
    idem_key = auth_container.idempotency_service.require_key(idempotency_key)
    if scan_credentials(payload.reason).has_credentials:
        raise ApdContractError(
            ErrorCode.POLICY_EGRESS_DENIED,
            "Credential pattern forbidden in cutover approval reason",
        )

    req_digest = auth_container.idempotency_service.compute_request_digest(
        payload=payload.model_dump(mode="json")
    )
    with session_scope(auth_container.session_factory) as session:
        authorize_and_audit(
            session,
            container=auth_container,
            request_id=req_id,
            subject=subject,
            context=AccessContext(
                permission=Permission.EVAL_MANAGE,
                resource_id=payload.offline_report_task_id,
            ),
            audit_action=AuditAction.CUTOVER_APPROVED.value,
            resource_type="DEPLOYMENT_CUTOVER",
        )

        lookup = auth_container.idempotency_service.begin_or_replay(
            session,
            user_id=subject.user_uuid,
            method="POST",
            actual_path=request.url.path,
            idempotency_key=idem_key,
            request_digest=req_digest,
        )
        if lookup.outcome == "REPLAY":
            return success_response(
                request_id=req_id,
                status_code=lookup.response_status or 200,
                data=dict(lookup.response_ref or {}),
            )

        quality_service.restore_from_db()
        rollback_target = payload.rollback_target or quality_service.get_active_version(
            payload.candidate_version.purpose
        )
        if rollback_target is None:
            raise ApdContractError(
                ErrorCode.REQ_PRECONDITION,
                "No active rollbackable version exists for purpose; provide rollback_target",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.REQUEST,
                        ref_id=payload.candidate_version.version_id,
                        code=ErrorCode.REQ_PRECONDITION,
                        retryable=False,
                    )
                ],
            )

        approval = CutoverApproval(
            approval_id=payload.approval_id or f"appr-{uuid.uuid4().hex[:12]}",
            offline_report_task_id=payload.offline_report_task_id,
            approval_audit_id=f"qaudit-{req_id.hex[:12]}",
            approved_by=str(subject.user_uuid),
            approved_at=datetime.now(UTC),
            candidate_version=payload.candidate_version,
            rollback_target=rollback_target,
            reason=payload.reason,
        )
        approved = quality_service.approve_cutover(approval)
        resp_data = approved.model_dump(mode="json")
        auth_container.idempotency_service.complete(
            session,
            record_id=lookup.record_id,
            resource_id=None,
            response_status=200,
            response_ref=resp_data,
        )
        return success_response(
            request_id=req_id,
            status_code=200,
            data=resp_data,
        )


@quality_router.post("/eval/cutovers/rollback")
def post_execute_rollback(
    request: Request,
    payload: ExecuteRollbackHttpRequest,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    auth_container: Annotated[AuthContainer, Depends(get_auth_container)],
    quality_service: Annotated[LocalQualityGateService, Depends(get_quality_gate_service)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """`POST /api/v1/eval/cutovers/rollback` — ADMIN idempotent rollback to approved version."""
    req_id = extract_request_id(request)
    idem_key = auth_container.idempotency_service.require_key(idempotency_key)
    if scan_credentials(payload.reason).has_credentials:
        raise ApdContractError(
            ErrorCode.POLICY_EGRESS_DENIED,
            "Credential pattern forbidden in rollback reason",
        )

    req_digest = auth_container.idempotency_service.compute_request_digest(
        payload=payload.model_dump(mode="json")
    )
    with session_scope(auth_container.session_factory) as session:
        authorize_and_audit(
            session,
            container=auth_container,
            request_id=req_id,
            subject=subject,
            context=AccessContext(
                permission=Permission.EVAL_MANAGE,
                resource_id=payload.target_version_id
                or (payload.target_version.version_id if payload.target_version else None),
            ),
            audit_action=AuditAction.VERSION_ROLLED_BACK.value,
            resource_type="DEPLOYMENT_VERSION",
        )

        lookup = auth_container.idempotency_service.begin_or_replay(
            session,
            user_id=subject.user_uuid,
            method="POST",
            actual_path=request.url.path,
            idempotency_key=idem_key,
            request_digest=req_digest,
        )
        if lookup.outcome == "REPLAY":
            return success_response(
                request_id=req_id,
                status_code=lookup.response_status or 200,
                data=dict(lookup.response_ref or {}),
            )

        quality_service.restore_from_db()
        target_version = _resolve_rollback_target_version(
            quality_service,
            payload,
            actor_id=str(subject.user_uuid),
        )
        from_version = payload.from_version or quality_service.get_active_version(
            target_version.purpose
        )
        if from_version is None:
            raise ApdContractError(
                ErrorCode.REQ_PRECONDITION,
                f"No active deployment version exists for {target_version.purpose.value}",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.REQUEST,
                        ref_id=target_version.version_id,
                        code=ErrorCode.REQ_PRECONDITION,
                        retryable=False,
                    )
                ],
            )

        rb_req = RollbackRequest(
            target_version=target_version,
            from_version=from_version,
            reason_code=payload.reason,
            trigger_source=payload.trigger_source,
            approved_by=str(subject.user_uuid),
            approval_audit_id=f"rb-{req_id.hex[:12]}",
        )
        record = quality_service.execute_rollback(rb_req)
        resp_data = record.model_dump(mode="json")
        auth_container.idempotency_service.complete(
            session,
            record_id=lookup.record_id,
            resource_id=None,
            response_status=200,
            response_ref=resp_data,
        )
        return success_response(
            request_id=req_id,
            status_code=200,
            data=resp_data,
        )


def create_quality_app(
    *,
    auth_container: AuthContainer,
    quality_gate_service: LocalQualityGateService,
) -> FastAPI:
    """Build standalone FastAPI app mounting quality cutover and rollback routes."""
    app = FastAPI(title="APD Quality Cutover & Rollback API", version="1.1.0")
    app.state.auth_container = auth_container
    app.state.quality_gate_service = quality_gate_service
    register_exception_handlers(app)
    app.include_router(quality_router, prefix="/api/v1")
    return app


__all__ = [
    "create_quality_app",
    "get_quality_gate_service",
    "quality_router",
]
