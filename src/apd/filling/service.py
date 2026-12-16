"""Transactional filling, download, profile query, and human correction service."""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session, sessionmaker

from apd.auth.dependencies import AuthenticatedSubject
from apd.auth.envelope import (
    decode_signed_cursor,
    encode_signed_cursor,
    format_etag,
    parse_if_match,
    parse_iso_datetime,
)
from apd.auth.idempotency import IdempotencyService
from apd.contracts import (
    VISUAL_EVIDENCE_CATEGORIES,
    AlertLevel,
    ApdContractError,
    AuditAction,
    CompanyResolution,
    ConfirmationStatus,
    ConflictRecord,
    DocumentUploadStatus,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    EvidenceRef,
    IRRef,
    MatchMethod,
    ObjectStore,
    PageKind,
    ParseIR,
    ProvenanceInput,
    QualityCheckItem,
    RenderCheck,
    RenderStatus,
    ResolutionMethod,
    SensitivityLevel,
    SourceRef,
    SseEventType,
    StageChangedEventData,
    TaskContext,
    TaskContextEntry,
    TaskEvent,
    TaskKind,
    TaskStage,
    TaskStatus,
    TemplateStatus,
    ValueSourceTier,
    resolve_sort_spec,
)
from apd.filling.runner import (
    PostgresObjectIRLoader,
    decrypt_task_context_payload,
    encrypt_task_context_payload,
    load_base_profile_from_db,
    load_batch_latest_ir_refs,
    load_rule_snapshot,
)
from apd.filling.schemas import (
    ApplicationInputItem,
    ApplyDefaultsRequest,
    ApplyDefaultsResponse,
    CompanyProfileResponse,
    CreateFillTaskRequest,
    CreateFillTaskResponse,
    CreateProfileCorrectionRequest,
    CreateProfileCorrectionResponse,
    DocumentPageResponse,
    DocumentPreviewMetaResponse,
    FillReportFieldItem,
    FillTaskDetailResponse,
    FillTaskFieldItem,
    FillTaskPreviewMetaResponse,
    FillTaskReportResponse,
    IssueDownloadRequest,
    IssueDownloadResponse,
    PreviewPageDimension,
    ProfileFieldItem,
    ProfileVersionListItem,
    UpdateFillApplicationRequest,
    UpdateFillApplicationResponse,
)
from apd.ingest.runner import is_download_binding_valid
from apd.pdf.preview import (
    DEFAULT_PREVIEW_DPI,
    MAX_PREVIEW_DPI,
    SUPPORTED_PREVIEW_FORMATS,
    inspect_preview_metadata,
    render_preview_page,
    validate_preview_params,
)
from apd.policy import AccessContext, Permission, authorize, scan_credentials
from apd.profiles import (
    ProfileCorrectionRequest,
    ProfileCorrectionService,
    normalize_whitespace,
)
from apd.storage import (
    AuditLogRepository,
    OutboxDispatcher,
    PostgresAdvisoryLockManager,
    PostgresTaskStore,
    StorageSettings,
    bytes32_to_hex,
    hex_to_bytes32,
    session_scope,
)
from apd.storage.models import (
    AuditLogModel,
    CompanyModel,
    CompanyPersonModel,
    CompanyProfileFieldModel,
    CompanyProfileVersionModel,
    DocumentModel,
    FieldEvidenceModel,
    FillFieldResultModel,
    FillTaskModel,
    FormTemplateModel,
    HumanCorrectionModel,
    ObjectModel,
    ParseArtifactModel,
    ParseJobModel,
    TaskEventModel,
    TaskModel,
    TemplateFieldModel,
    UploadBatchModel,
)
from apd.templates import (
    LocalTemplateRegistry,
    ensure_field_definition,
    load_template_schema_from_db,
)


def _parse_uuid(value: str, *, field_name: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            f"Invalid UUID for {field_name}",
            errors=[
                ErrorItem(
                    scope=ErrorScope.REQUEST,
                    ref_id=value or field_name,
                    code=ErrorCode.REQ_INVALID,
                    retryable=False,
                )
            ],
        ) from exc


def _sign_download_ticket(
    secret: str,
    *,
    ticket_id: str,
    user_id: str,
    sid: str,
    object_id: str,
    version_id: str,
    purpose: str,
    exp_ts: int,
) -> str:
    msg = json.dumps(
        {
            "ticket_id": ticket_id,
            "user_id": user_id,
            "sid": sid,
            "object_id": object_id,
            "version_id": version_id,
            "purpose": purpose,
            "exp": exp_ts,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class FillingServiceResult[T]:
    """Service result carrying response payload and optional envelope/header metadata."""

    data: T
    status_code: int = 200
    code: str = "OK"
    message: str = "成功"
    etag: str | None = None
    location: str | None = None
    errors: list[ErrorItem] | None = None


@dataclass(frozen=True)
class DownloadStreamResult:
    """Verified PDF stream payload + headers for `GET /downloads/{ticket_id}`."""

    pdf_bytes: bytes
    filename: str
    has_red_alerts: bool
    presigned_internal_url: str | None = None


@dataclass(frozen=True)
class PreviewPageStreamResult:
    """Watermarked single-page raster preview payload and metadata."""

    image_bytes: bytes
    media_type: str
    page: int
    page_count: int
    width: int
    height: int
    render_mode: str
    has_red_alerts: bool | None = None


class FillingService:
    """Implements API §4.2 (fill/download) and §4.3 (profile/pages/corrections)."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        object_store: ObjectStore,
        settings: StorageSettings | None = None,
        task_store: PostgresTaskStore | None = None,
        outbox_dispatcher: OutboxDispatcher | None = None,
        audit_repo: AuditLogRepository | None = None,
        lock_manager: PostgresAdvisoryLockManager | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._object_store = object_store
        self._settings = settings or StorageSettings()
        self._task_store = task_store or PostgresTaskStore(session_factory)
        self._outbox_dispatcher = outbox_dispatcher
        self._audit_repo = audit_repo or AuditLogRepository()
        self._lock_manager = lock_manager or PostgresAdvisoryLockManager()
        self._idempotency = IdempotencyService(hmac_key=self._settings.hmac_key)
        self._ir_loader = PostgresObjectIRLoader(
            session_factory=session_factory,
            object_store=object_store,
        )

    def _require_access(
        self,
        session: Session,
        *,
        subject: AuthenticatedSubject,
        request_id: uuid.UUID,
        permission: Permission,
        audit_action: str,
        resource_type: str,
        resource_uuid: uuid.UUID | None = None,
        company_uuid: uuid.UUID | None = None,
        batch_uuid: uuid.UUID | None = None,
        uploaded_by_uuid: uuid.UUID | None = None,
        sensitivity: SensitivityLevel | None = None,
        mask_as_not_found: bool = True,
    ) -> None:
        ctx = AccessContext(
            permission=permission,
            company_id=str(company_uuid) if company_uuid else None,
            batch_id=str(batch_uuid) if batch_uuid else None,
            uploaded_by=str(uploaded_by_uuid) if uploaded_by_uuid else None,
            sensitivity_level=sensitivity,
            resource_id=str(resource_uuid) if resource_uuid else None,
            mask_unauthorized_as_not_found=mask_as_not_found,
        )
        decision = authorize(subject.actor, ctx)
        if not decision.allowed:
            self._audit_repo.append(
                session,
                request_id=request_id,
                actor_id=subject.user_uuid,
                action=audit_action,
                resource_type=resource_type,
                resource_id=resource_uuid,
                company_id=company_uuid,
                sensitivity_level=sensitivity.value if sensitivity else None,
                decision="DENY",
                reason_code=decision.reason_code,
                context={"permission": permission.value},
            )
            session.commit()
            if (
                mask_as_not_found
                and decision.error_code == ErrorCode.AUTH_FORBIDDEN
                and resource_uuid is not None
            ):
                # Prevent ID probing on resources the caller cannot access (API §2.2)
                raise ApdContractError(
                    ErrorCode.RESOURCE_NOT_FOUND, "Resource not found"
                )
            raise ApdContractError(
                decision.error_code or ErrorCode.AUTH_FORBIDDEN,
                f"Authorization denied: {decision.reason_code}",
            )

    def _authorize_fill_task_read(
        self,
        session: Session,
        *,
        subject: AuthenticatedSubject,
        request_id: uuid.UUID,
        task_uuid: uuid.UUID,
        permission: Permission = Permission.COMPANY_DATA_READ,
        audit_action: str = "FILL_READ",
    ) -> tuple[TaskModel, FillTaskModel, UploadBatchModel]:
        task_row = session.get(TaskModel, task_uuid)
        fill_row = session.get(FillTaskModel, task_uuid)
        if task_row is None or fill_row is None or task_row.kind != TaskKind.FILL.value:
            raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Fill task not found")
        batch = session.get(UploadBatchModel, fill_row.batch_id)
        if batch is None:
            raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Batch not found")

        effective_company_uuid = task_row.company_id or batch.company_id
        self._require_access(
            session,
            subject=subject,
            request_id=request_id,
            permission=permission,
            audit_action=audit_action,
            resource_type="fill_task",
            resource_uuid=task_uuid,
            company_uuid=effective_company_uuid,
            batch_uuid=batch.id if effective_company_uuid is None else None,
            uploaded_by_uuid=batch.uploaded_by if effective_company_uuid is None else None,
            sensitivity=SensitivityLevel(fill_row.sensitivity_level),
            mask_as_not_found=(permission == Permission.COMPANY_DATA_READ),
        )
        return task_row, fill_row, batch

    def _validate_application_entries(
        self,
        application: dict[str, Any],
        ir_refs: list[IRRef],
    ) -> dict[str, TaskContextEntry]:
        ir_by_doc: dict[str, tuple[IRRef, ParseIR]] = {}
        out: dict[str, TaskContextEntry] = {}

        for path, item in application.items():
            val_str = str(item.value) if item.value is not None else ""
            if val_str and scan_credentials(val_str).has_credentials:
                raise ApdContractError(
                    ErrorCode.POLICY_EGRESS_DENIED,
                    "Credential pattern forbidden in application parameter",
                )
            for ev in item.evidence:
                if ev.evidence_snippet and scan_credentials(ev.evidence_snippet).has_credentials:
                    raise ApdContractError(
                        ErrorCode.POLICY_EGRESS_DENIED,
                        "Credential pattern forbidden in application evidence",
                    )
                matched_ref = next((r for r in ir_refs if r.doc_id == ev.doc_id), None)
                if matched_ref is None:
                    raise ApdContractError(
                        ErrorCode.FIELD_EVIDENCE_INVALID,
                        f"Application evidence doc_id {ev.doc_id!r} not in batch IRs",
                    )
                if ev.page in set(matched_ref.failed_pages):
                    raise ApdContractError(
                        ErrorCode.FIELD_EVIDENCE_INVALID,
                        f"Application evidence references failed page {ev.page}",
                    )
                if ev.doc_id not in ir_by_doc:
                    ir_by_doc[ev.doc_id] = (matched_ref, self._ir_loader.load_ir(matched_ref))
                _, ir = ir_by_doc[ev.doc_id]
                visual_pages = {
                    p
                    for cls in ir.classifications
                    if cls.category in VISUAL_EVIDENCE_CATEGORIES
                    for p in cls.pages
                }
                if ev.page in visual_pages:
                    raise ApdContractError(
                        ErrorCode.FIELD_EVIDENCE_INVALID,
                        f"Visual evidence page {ev.page} cannot ground application field",
                    )
                page_obj = next((pg for pg in ir.pages if pg.page == ev.page), None)
                if page_obj is None:
                    raise ApdContractError(
                        ErrorCode.FIELD_EVIDENCE_INVALID,
                        f"Evidence page {ev.page} not found in IR",
                    )
                if ev.evidence_snippet:
                    needle = normalize_whitespace(ev.evidence_snippet).casefold()
                    hay = normalize_whitespace(
                        "\n".join([page_obj.markdown] + [el.text for el in page_obj.elements])
                    ).casefold()
                    if needle not in hay:
                        raise ApdContractError(
                            ErrorCode.FIELD_EVIDENCE_INVALID,
                            f"Application evidence snippet not found on page {ev.page}",
                        )

            if item.value is None:
                out[path] = TaskContextEntry(
                    field_path=path,
                    value=None,
                    value_source_tier=ValueSourceTier.ABSTAIN_NULL,
                    evidence=list(item.evidence),
                    confidence_score=0.0,
                    alert_level=AlertLevel.YELLOW,
                    reason="CLIENT_PROVIDED_NULL",
                )
            else:
                out[path] = TaskContextEntry(
                    field_path=path,
                    value=item.value,
                    value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                    evidence=list(item.evidence),
                    confidence_score=0.95 if item.evidence else 0.78,
                    alert_level=AlertLevel.GREEN if item.evidence else AlertLevel.YELLOW,
                )
        return out

    # ------------------------------------------------------------------
    # 1. POST /fill-tasks
    # ------------------------------------------------------------------

    def create_fill_task(
        self,
        *,
        subject: AuthenticatedSubject,
        request_id: uuid.UUID,
        idempotency_key: str | None,
        payload: CreateFillTaskRequest,
    ) -> FillingServiceResult[CreateFillTaskResponse]:
        """Enqueue an asynchronous FILL task from batch_id or base_profile_version_id."""
        idem_key = self._idempotency.require_key(idempotency_key)
        now = datetime.now(UTC)
        tpl_uuid = _parse_uuid(payload.template_id, field_name="template_id")
        req_company_uuid = (
            _parse_uuid(payload.company_id, field_name="company_id")
            if payload.company_id
            else None
        )
        batch_uuid = (
            _parse_uuid(payload.batch_id, field_name="batch_id")
            if payload.batch_id
            else None
        )
        base_ver_uuid = (
            _parse_uuid(payload.base_profile_version_id, field_name="base_profile_version_id")
            if payload.base_profile_version_id
            else None
        )
        effective_date = payload.as_of_date or now.date()

        req_digest = self._idempotency.compute_request_digest(
            payload=payload.model_dump(mode="json")
        )
        task_uuid = uuid.uuid4()

        with session_scope(self._session_factory) as session:
            tpl_row = session.get(FormTemplateModel, tpl_uuid)
            if tpl_row is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Template not found")
            if tpl_row.mode == "COORDINATE_OVERLAY":
                raise ApdContractError(
                    ErrorCode.TEMPLATE_UNSUPPORTED,
                    "COORDINATE_OVERLAY templates cannot be filled",
                )
            if tpl_row.status != TemplateStatus.PUBLISHED.value:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Template must be PUBLISHED before filling",
                )

            field_count = int(
                session.execute(
                    sa.select(sa.func.count(TemplateFieldModel.id)).where(
                        TemplateFieldModel.template_id == tpl_uuid
                    )
                ).scalar_one()
            )

            resolved_company_uuid: uuid.UUID | None = None
            resolved_batch: UploadBatchModel | None = None
            sensitivity: SensitivityLevel
            ir_refs: list[IRRef]
            resolution_dict: dict[str, Any]

            if base_ver_uuid is not None:
                ver_row = session.get(CompanyProfileVersionModel, base_ver_uuid)
                if ver_row is None:
                    raise ApdContractError(
                        ErrorCode.RESOURCE_NOT_FOUND, "Base profile version not found"
                    )
                if req_company_uuid is not None and req_company_uuid != ver_row.company_id:
                    raise ApdContractError(
                        ErrorCode.TASK_STATE_CONFLICT,
                        "company_id does not match base_profile_version_id owner",
                    )
                # Ensure version is not isolated by REBIND/MERGE
                load_base_profile_from_db(session, base_ver_uuid)
                resolved_company_uuid = ver_row.company_id
                resolved_batch = session.get(UploadBatchModel, ver_row.batch_id)
                if resolved_batch is None:
                    raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Batch not found")
                self._require_access(
                    session,
                    subject=subject,
                    request_id=request_id,
                    permission=Permission.FILL_TRIGGER,
                    audit_action="FILL_TRIGGER",
                    resource_type="company_profile_version",
                    resource_uuid=ver_row.id,
                    company_uuid=resolved_company_uuid,
                    mask_as_not_found=True,
                )
                sensitivity = SensitivityLevel(ver_row.sensitivity_level)
                ir_refs = load_batch_latest_ir_refs(session, resolved_batch.id)
                resolution_dict = dict(
                    resolved_batch.resolution
                    or {"method": "EXPLICIT", "alert_level": None}
                )
            else:
                assert batch_uuid is not None
                resolved_batch = session.get(UploadBatchModel, batch_uuid)
                if resolved_batch is None:
                    raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Batch not found")
                if resolved_batch.company_id is not None:
                    if (
                        req_company_uuid is not None
                        and req_company_uuid != resolved_batch.company_id
                    ):
                        raise ApdContractError(
                            ErrorCode.TASK_STATE_CONFLICT,
                            "company_id disagrees with bound batch company",
                        )
                    resolved_company_uuid = resolved_batch.company_id
                else:
                    resolved_company_uuid = req_company_uuid

                self._require_access(
                    session,
                    subject=subject,
                    request_id=request_id,
                    permission=Permission.FILL_TRIGGER,
                    audit_action="FILL_TRIGGER",
                    resource_type="upload_batch",
                    resource_uuid=resolved_batch.id,
                    company_uuid=resolved_company_uuid,
                    batch_uuid=resolved_batch.id if resolved_company_uuid is None else None,
                    uploaded_by_uuid=(
                        resolved_batch.uploaded_by if resolved_company_uuid is None else None
                    ),
                    mask_as_not_found=True,
                )
                if resolved_batch.status != "SEALED":
                    raise ApdContractError(
                        ErrorCode.TASK_STATE_CONFLICT,
                        "Batch must be SEALED before triggering fill task",
                    )
                ir_refs = load_batch_latest_ir_refs(session, resolved_batch.id)
                sensitivity = SensitivityLevel(resolved_batch.sensitivity_level)
                resolution_dict = dict(
                    resolved_batch.resolution or {"method": "PENDING", "alert_level": None}
                )

            lookup = self._idempotency.begin_or_replay(
                session,
                user_id=subject.user_uuid,
                method="POST",
                actual_path="/api/v1/fill-tasks",
                idempotency_key=idem_key,
                request_digest=req_digest,
            )
            if lookup.outcome == "REPLAY":
                ref = lookup.response_ref or {}
                replay_data = CreateFillTaskResponse.model_validate(ref)
                return FillingServiceResult(
                    data=replay_data,
                    status_code=lookup.response_status or 202,
                    code="ACCEPTED",
                    message="已受理",
                    location=f"/api/v1/tasks/{replay_data.task_id}",
                )

            app_entries = self._validate_application_entries(payload.application, ir_refs)
            encrypted_payload = encrypt_task_context_payload(
                self._settings.encryption_key,
                application={k: v.model_dump(mode="json") for k, v in app_entries.items()},
                ad_hoc={},
            )
            task_context_json: dict[str, Any] = {
                "binding_revision": resolved_batch.binding_revision,
                "resolution": resolution_dict,
                "ir_refs": [r.model_dump(mode="json") for r in ir_refs],
                "encrypted_payload": encrypted_payload,
            }

            task_id_str = str(task_uuid)
            task_row = TaskModel(
                id=task_uuid,
                kind=TaskKind.FILL.value,
                company_id=resolved_company_uuid,
                created_by=subject.user_uuid,
                status=TaskStatus.QUEUED.value,
                stage=TaskStage.VALIDATE.value,
                completed_units=0,
                total_units=field_count,
                revision=0,
                attempt=0,
                next_attempt_at=now,
                snapshot={
                    "batch_id": str(resolved_batch.id),
                    "template_id": str(tpl_row.id),
                    "base_profile_version_id": str(base_ver_uuid) if base_ver_uuid else None,
                    "as_of_date": effective_date.isoformat(),
                    "ir_refs": [r.model_dump(mode="json") for r in ir_refs],
                },
            )
            session.add(task_row)
            session.flush()

            session.add(
                FillTaskModel(
                    task_id=task_uuid,
                    batch_id=resolved_batch.id,
                    template_id=tpl_row.id,
                    base_profile_version_id=base_ver_uuid,
                    as_of_date=effective_date,
                    sensitivity_level=sensitivity.value,
                    task_context=task_context_json,
                    source_task_id=None,
                    defaults_applied=False,
                )
            )

            evt = TaskEvent(
                task_id=task_id_str,
                id=1,
                event=SseEventType.STAGE_CHANGED,
                data=StageChangedEventData(
                    task_id=task_id_str,
                    revision=0,
                    status=TaskStatus.QUEUED,
                    stage=TaskStage.VALIDATE,
                    completed_units=0,
                    total_units=field_count,
                ),
            )
            session.add(
                TaskEventModel(
                    task_id=task_uuid,
                    seq=1,
                    event_type=evt.event.value,
                    payload=evt.data.model_dump(mode="json"),
                )
            )

            resp_data = CreateFillTaskResponse(
                task_id=task_id_str,
                status=TaskStatus.QUEUED,
                stage=TaskStage.VALIDATE,
            )
            self._idempotency.complete(
                session,
                record_id=lookup.record_id,
                resource_id=task_uuid,
                response_status=202,
                response_ref=resp_data.model_dump(mode="json"),
            )

        if self._outbox_dispatcher is not None:
            self._outbox_dispatcher.dispatch_task(
                task_id=str(task_uuid),
                attempt=0,
                queue="filling",
            )

        return FillingServiceResult(
            data=resp_data,
            status_code=202,
            code="ACCEPTED",
            message="已受理",
            location=f"/api/v1/tasks/{task_uuid}",
        )

    # ------------------------------------------------------------------
    # 2. POST /fill-tasks/{task_id}/apply-defaults
    # ------------------------------------------------------------------

    def apply_defaults(
        self,
        *,
        subject: AuthenticatedSubject,
        request_id: uuid.UUID,
        task_id: str,
        idempotency_key: str | None,
        payload: ApplyDefaultsRequest,
    ) -> FillingServiceResult[ApplyDefaultsResponse]:
        """Idempotently derive a new FILL task applying eligible defaults."""
        if not payload.confirmed:
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                "confirmed=true is required to apply template defaults",
            )
        source_uuid = _parse_uuid(task_id, field_name="task_id")
        idem_key = self._idempotency.require_key(idempotency_key)
        req_digest = self._idempotency.compute_request_digest(
            payload=payload.model_dump(mode="json")
        )
        route_path = f"/api/v1/fill-tasks/{source_uuid}/apply-defaults"
        new_task_uuid = uuid.uuid4()
        now = datetime.now(UTC)

        with session_scope(self._session_factory) as session:
            src_task, src_fill, batch = self._authorize_fill_task_read(
                session,
                subject=subject,
                request_id=request_id,
                task_uuid=source_uuid,
                permission=Permission.FILL_APPLY_DEFAULTS,
                audit_action="FILL_APPLY_DEFAULTS",
            )

            lookup = self._idempotency.begin_or_replay(
                session,
                user_id=subject.user_uuid,
                method="POST",
                actual_path=route_path,
                idempotency_key=idem_key,
                request_digest=req_digest,
            )
            if lookup.outcome == "REPLAY":
                ref = lookup.response_ref or {}
                replay_data = ApplyDefaultsResponse.model_validate(ref)
                return FillingServiceResult(
                    data=replay_data,
                    status_code=lookup.response_status or 202,
                    code="ACCEPTED",
                    message="已受理",
                    location=f"/api/v1/tasks/{replay_data.task_id}",
                )

            if not is_download_binding_valid(session, fill_task_id=source_uuid):
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Source fill task binding is no longer valid",
                )
            if src_task.status not in (
                TaskStatus.SUCCEEDED.value,
                TaskStatus.PARTIAL_SUCCESS.value,
            ):
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Source fill task must be SUCCEEDED or PARTIAL_SUCCESS",
                )
            if src_fill.defaults_applied:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Defaults have already been applied on this task",
                )
            if src_fill.pdf_object_id is None or src_fill.base_profile_version_id is None:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Source fill task has no usable rendered artifact or base profile",
                )

            tpl_row, _, schema = load_template_schema_from_db(session, src_fill.template_id)
            if tpl_row.status != TemplateStatus.PUBLISHED.value:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Template is no longer PUBLISHED",
                )

            base_profile = load_base_profile_from_db(
                session, src_fill.base_profile_version_id
            )
            raw_ctx = dict(src_fill.task_context or {})
            app_entries, adhoc_entries = decrypt_task_context_payload(
                self._settings.encryption_key, raw_ctx
            )
            rules = load_rule_snapshot(session, tpl_row.rule_version)
            enabled_ids = set(rules.definitions.get("enabled_default_rules", []))
            for tf_spec in schema.fields:
                if tf_spec.default_rule is not None and tf_spec.default_rule.enabled:
                    enabled_ids.add(tf_spec.default_rule.rule_id)
            effective_rules = rules.model_copy(
                update={
                    "definitions": {
                        **rules.definitions,
                        "enabled_default_rules": sorted(enabled_ids),
                    }
                }
            )
            task_ctx = TaskContext(
                binding_revision=batch.binding_revision,
                resolution=CompanyResolution.model_validate(batch.resolution),
                application=app_entries,
                ad_hoc=adhoc_entries,
            )

            # Verify at least one blank field in the source task has an applicable default
            blank_tf_ids = set(
                session.execute(
                    sa.select(FillFieldResultModel.template_field_id).where(
                        FillFieldResultModel.fill_task_id == source_uuid,
                        FillFieldResultModel.output_value.is_(None),
                    )
                )
                .scalars()
                .all()
            )
            preview_plan = LocalTemplateRegistry(self._object_store).resolve(
                schema,
                base_profile,
                task_ctx,
                effective_rules,
                src_fill.as_of_date,
                defaults_applied=True,
            )
            has_applicable_default = any(
                fp.value_source_tier == ValueSourceTier.TEMPLATE_DEFAULT
                and fp.template_field_id is not None
                and uuid.UUID(fp.template_field_id) in blank_tf_ids
                for fp in preview_plan.fields
            )
            if not has_applicable_default:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "No applicable blank fields qualify for template defaults",
                )

            total_units = len(schema.fields)
            new_task_str = str(new_task_uuid)
            frozen_ir_refs = (
                (src_task.snapshot or {}).get("ir_refs")
                or raw_ctx.get("ir_refs")
                or []
            )
            new_task = TaskModel(
                id=new_task_uuid,
                kind=TaskKind.FILL.value,
                company_id=src_task.company_id,
                created_by=subject.user_uuid,
                status=TaskStatus.QUEUED.value,
                stage=TaskStage.VALIDATE.value,
                completed_units=0,
                total_units=total_units,
                revision=0,
                attempt=0,
                next_attempt_at=now,
                snapshot={
                    "batch_id": str(src_fill.batch_id),
                    "template_id": str(src_fill.template_id),
                    "base_profile_version_id": str(src_fill.base_profile_version_id),
                    "source_task_id": str(source_uuid),
                    "as_of_date": src_fill.as_of_date.isoformat(),
                    "ir_refs": frozen_ir_refs,
                },
            )
            session.add(new_task)
            session.flush()

            session.add(
                FillTaskModel(
                    task_id=new_task_uuid,
                    batch_id=src_fill.batch_id,
                    template_id=src_fill.template_id,
                    base_profile_version_id=src_fill.base_profile_version_id,
                    as_of_date=src_fill.as_of_date,
                    sensitivity_level=src_fill.sensitivity_level,
                    task_context=raw_ctx,
                    source_task_id=source_uuid,
                    defaults_applied=True,
                )
            )
            evt = TaskEvent(
                task_id=new_task_str,
                id=1,
                event=SseEventType.STAGE_CHANGED,
                data=StageChangedEventData(
                    task_id=new_task_str,
                    revision=0,
                    status=TaskStatus.QUEUED,
                    stage=TaskStage.VALIDATE,
                    completed_units=0,
                    total_units=total_units,
                ),
            )
            session.add(
                TaskEventModel(
                    task_id=new_task_uuid,
                    seq=1,
                    event_type=evt.event.value,
                    payload=evt.data.model_dump(mode="json"),
                )
            )

            self._audit_repo.append(
                session,
                request_id=request_id,
                actor_id=subject.user_uuid,
                action="FILL_DEFAULTS_APPLIED",
                resource_type="fill_task",
                resource_id=new_task_uuid,
                company_id=src_task.company_id,
                sensitivity_level=src_fill.sensitivity_level,
                decision="ALLOW",
                context={
                    "source_task_id": str(source_uuid),
                    "base_profile_version_id": str(src_fill.base_profile_version_id),
                },
            )

            resp_data = ApplyDefaultsResponse(
                task_id=new_task_str,
                source_task_id=str(source_uuid),
                status=TaskStatus.QUEUED,
                stage=TaskStage.VALIDATE,
                defaults_applied=True,
            )
            self._idempotency.complete(
                session,
                record_id=lookup.record_id,
                resource_id=new_task_uuid,
                response_status=202,
                response_ref=resp_data.model_dump(mode="json"),
            )

        if self._outbox_dispatcher is not None:
            self._outbox_dispatcher.dispatch_task(
                task_id=str(new_task_uuid),
                attempt=0,
                queue="filling",
            )

        return FillingServiceResult(
            data=resp_data,
            status_code=202,
            code="ACCEPTED",
            message="已受理",
            location=f"/api/v1/tasks/{new_task_uuid}",
        )

    # ------------------------------------------------------------------
    # 2b. PATCH /fill-tasks/{task_id}/application
    # ------------------------------------------------------------------

    def update_fill_application(
        self,
        *,
        subject: AuthenticatedSubject,
        request_id: uuid.UUID,
        task_id: str,
        idempotency_key: str | None,
        payload: UpdateFillApplicationRequest,
    ) -> FillingServiceResult[UpdateFillApplicationResponse]:
        """Update task-level application.* entries and enqueue a regenerated FILL task."""
        source_uuid = _parse_uuid(task_id, field_name="task_id")
        idem_key = self._idempotency.require_key(idempotency_key)
        req_digest = self._idempotency.compute_request_digest(
            payload={"task_id": str(source_uuid), **payload.model_dump(mode="json")}
        )
        route_path = f"/api/v1/fill-tasks/{source_uuid}/application"
        new_task_uuid = uuid.uuid4()
        now = datetime.now(UTC)

        with session_scope(self._session_factory) as session:
            src_task, src_fill, batch = self._authorize_fill_task_read(
                session,
                subject=subject,
                request_id=request_id,
                task_uuid=source_uuid,
                permission=Permission.FILL_TRIGGER,
                audit_action="FILL_APPLICATION_UPDATED",
            )

            lookup = self._idempotency.begin_or_replay(
                session,
                user_id=subject.user_uuid,
                method="PATCH",
                actual_path=route_path,
                idempotency_key=idem_key,
                request_digest=req_digest,
            )
            if lookup.outcome == "REPLAY":
                ref = lookup.response_ref or {}
                replay_data = UpdateFillApplicationResponse.model_validate(ref)
                return FillingServiceResult(
                    data=replay_data,
                    status_code=lookup.response_status or 202,
                    code="ACCEPTED",
                    message="已受理",
                    location=f"/api/v1/tasks/{replay_data.task_id}",
                )

            if batch.status != "SEALED":
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Source batch must be SEALED before regenerating fill task",
                )
            if src_task.status not in (
                TaskStatus.SUCCEEDED.value,
                TaskStatus.PARTIAL_SUCCESS.value,
            ):
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Source fill task must be SUCCEEDED or PARTIAL_SUCCESS",
                )

            tpl_row, _, schema = load_template_schema_from_db(session, src_fill.template_id)
            if tpl_row.status != TemplateStatus.PUBLISHED.value:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Template is no longer PUBLISHED",
                )

            raw_ctx = dict(src_fill.task_context or {})
            existing_app, existing_adhoc = decrypt_task_context_payload(
                self._settings.encryption_key, raw_ctx
            )
            raw_ir_refs = (src_task.snapshot or {}).get("ir_refs") or raw_ctx.get("ir_refs") or []
            frozen_ir_refs = [IRRef.model_validate(item) for item in raw_ir_refs]
            if not frozen_ir_refs:
                frozen_ir_refs = load_batch_latest_ir_refs(session, batch.id)

            new_app_entries = self._validate_application_entries(
                payload.application, frozen_ir_refs
            )
            merged_app = {**existing_app, **new_app_entries}

            resolved_company_uuid = batch.company_id or src_task.company_id
            base_ver_uuid = src_fill.base_profile_version_id
            if payload.use_latest_profile and resolved_company_uuid is not None:
                comp = session.get(CompanyModel, resolved_company_uuid)
                if comp is not None and comp.active_profile_version_id is not None:
                    base_ver_uuid = comp.active_profile_version_id

            encrypted_payload = encrypt_task_context_payload(
                self._settings.encryption_key,
                application={k: v.model_dump(mode="json") for k, v in merged_app.items()},
                ad_hoc={k: v.model_dump(mode="json") for k, v in existing_adhoc.items()},
            )
            resolution_dict = dict(
                raw_ctx.get("resolution")
                or batch.resolution
                or {"method": ResolutionMethod.PENDING.value, "alert_level": None}
            )
            new_ctx_json: dict[str, Any] = {
                "binding_revision": batch.binding_revision,
                "resolution": resolution_dict,
                "ir_refs": [r.model_dump(mode="json") for r in frozen_ir_refs],
                "encrypted_payload": encrypted_payload,
            }

            total_units = len(schema.fields)
            new_task_str = str(new_task_uuid)
            new_task = TaskModel(
                id=new_task_uuid,
                kind=TaskKind.FILL.value,
                company_id=resolved_company_uuid,
                created_by=subject.user_uuid,
                status=TaskStatus.QUEUED.value,
                stage=TaskStage.VALIDATE.value,
                completed_units=0,
                total_units=total_units,
                revision=0,
                attempt=0,
                next_attempt_at=now,
                snapshot={
                    "batch_id": str(src_fill.batch_id),
                    "template_id": str(src_fill.template_id),
                    "base_profile_version_id": str(base_ver_uuid) if base_ver_uuid else None,
                    "source_task_id": str(source_uuid),
                    "as_of_date": src_fill.as_of_date.isoformat(),
                    "ir_refs": [r.model_dump(mode="json") for r in frozen_ir_refs],
                },
            )
            session.add(new_task)
            session.flush()

            session.add(
                FillTaskModel(
                    task_id=new_task_uuid,
                    batch_id=src_fill.batch_id,
                    template_id=src_fill.template_id,
                    base_profile_version_id=base_ver_uuid,
                    as_of_date=src_fill.as_of_date,
                    sensitivity_level=src_fill.sensitivity_level,
                    task_context=new_ctx_json,
                    source_task_id=source_uuid,
                    defaults_applied=src_fill.defaults_applied,
                )
            )
            evt = TaskEvent(
                task_id=new_task_str,
                id=1,
                event=SseEventType.STAGE_CHANGED,
                data=StageChangedEventData(
                    task_id=new_task_str,
                    revision=0,
                    status=TaskStatus.QUEUED,
                    stage=TaskStage.VALIDATE,
                    completed_units=0,
                    total_units=total_units,
                ),
            )
            session.add(
                TaskEventModel(
                    task_id=new_task_uuid,
                    seq=1,
                    event_type=evt.event.value,
                    payload=evt.data.model_dump(mode="json"),
                )
            )

            self._audit_repo.append(
                session,
                request_id=request_id,
                actor_id=subject.user_uuid,
                action="FILL_APPLICATION_UPDATED",
                resource_type="fill_task",
                resource_id=new_task_uuid,
                company_id=resolved_company_uuid,
                sensitivity_level=src_fill.sensitivity_level,
                decision="ALLOW",
                context={
                    "source_task_id": str(source_uuid),
                    "base_profile_version_id": str(base_ver_uuid) if base_ver_uuid else None,
                    "application_keys": sorted(merged_app.keys()),
                },
            )

            resp_data = UpdateFillApplicationResponse(
                task_id=new_task_str,
                source_task_id=str(source_uuid),
                status=TaskStatus.QUEUED,
                stage=TaskStage.VALIDATE,
                base_profile_version_id=str(base_ver_uuid) if base_ver_uuid else None,
                application_keys=sorted(merged_app.keys()),
            )
            self._idempotency.complete(
                session,
                record_id=lookup.record_id,
                resource_id=new_task_uuid,
                response_status=202,
                response_ref=resp_data.model_dump(mode="json"),
            )

        if self._outbox_dispatcher is not None:
            self._outbox_dispatcher.dispatch_task(
                task_id=str(new_task_uuid),
                attempt=0,
                queue="filling",
            )

        return FillingServiceResult(
            data=resp_data,
            status_code=202,
            code="ACCEPTED",
            message="已受理",
            location=f"/api/v1/tasks/{new_task_str}",
        )

    # ------------------------------------------------------------------
    # 3. GET /fill-tasks/{task_id}
    # ------------------------------------------------------------------

    def get_fill_task(
        self,
        *,
        subject: AuthenticatedSubject,
        request_id: uuid.UUID,
        task_id: str,
    ) -> FillingServiceResult[FillTaskDetailResponse]:
        """Get authoritative fill task status, quality summary, and PDF availability."""
        task_uuid = _parse_uuid(task_id, field_name="task_id")
        with session_scope(self._session_factory) as session:
            task_row, fill_row, batch = self._authorize_fill_task_read(
                session,
                subject=subject,
                request_id=request_id,
                task_uuid=task_uuid,
            )
            raw_ctx = dict(fill_row.task_context or {})
            raw_res = raw_ctx.get("resolution") or batch.resolution or {
                "method": ResolutionMethod.PENDING.value,
                "alert_level": None,
            }
            binding_valid = is_download_binding_valid(session, fill_task_id=task_uuid)
            rc_failed = (
                int((fill_row.render_check or {}).get("failed_count", 0))
                if fill_row.render_check
                else 0
            )
            pdf_available = (
                binding_valid
                and fill_row.pdf_object_id is not None
                and rc_failed == 0
                and task_row.status
                in (TaskStatus.SUCCEEDED.value, TaskStatus.PARTIAL_SUCCESS.value)
            )
            app_entries, _ = decrypt_task_context_payload(self._settings.encryption_key, raw_ctx)
            app_view = {
                k: ApplicationInputItem(value=v.value, evidence=list(v.evidence))
                for k, v in app_entries.items()
            }
            errors = [ErrorItem.model_validate(e) for e in (task_row.errors or [])]
            data = FillTaskDetailResponse(
                task_id=str(task_row.id),
                status=TaskStatus(task_row.status),
                stage=TaskStage(task_row.stage),
                company_id=str(task_row.company_id) if task_row.company_id else None,
                batch_id=str(fill_row.batch_id),
                resolution=CompanyResolution.model_validate(raw_res),
                template_id=str(fill_row.template_id),
                base_profile_version_id=(
                    str(fill_row.base_profile_version_id)
                    if fill_row.base_profile_version_id
                    else None
                ),
                as_of_date=fill_row.as_of_date,
                source_task_id=(
                    str(fill_row.source_task_id) if fill_row.source_task_id else None
                ),
                defaults_applied=fill_row.defaults_applied,
                application=app_view,
                task_trust_score=(
                    float(fill_row.task_trust_score)
                    if fill_row.task_trust_score is not None
                    else None
                ),
                has_red_alerts=fill_row.has_red_alerts,
                render_check=(
                    RenderCheck.model_validate(fill_row.render_check)
                    if fill_row.render_check
                    else None
                ),
                pdf_available=pdf_available,
                errors=errors,
            )
            is_partial = task_row.status == TaskStatus.PARTIAL_SUCCESS.value
            return FillingServiceResult(
                data=data,
                status_code=200,
                code=TaskStatus.PARTIAL_SUCCESS.value if is_partial else "OK",
                message="成品可用，存在待补字段" if is_partial else "成功",
                errors=errors if is_partial else [],
            )

    # ------------------------------------------------------------------
    # 4. GET /fill-tasks/{task_id}/fields
    # ------------------------------------------------------------------

    def list_fill_fields(
        self,
        *,
        subject: AuthenticatedSubject,
        request_id: uuid.UUID,
        task_id: str,
        value_source_tier: str | None = None,
        render_status: str | None = None,
        alert_level: str | None = None,
        sort: str | None = None,
        cursor: str | None = None,
        limit: int = 20,
    ) -> tuple[list[FillTaskFieldItem], dict[str, Any]]:
        """List per-field fill results with filtering and signed cursor pagination."""
        if limit < 1 or limit > 100:
            raise ApdContractError(ErrorCode.REQ_INVALID, "limit must be between 1 and 100")

        task_uuid = _parse_uuid(task_id, field_name="task_id")
        sort_field, descending = resolve_sort_spec("/fill-tasks/{task_id}/fields", sort)

        parsed_tier: ValueSourceTier | None = None
        if value_source_tier is not None:
            try:
                parsed_tier = ValueSourceTier(value_source_tier)
            except ValueError as exc:
                raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid value_source_tier") from exc

        parsed_rs: RenderStatus | None = None
        if render_status is not None:
            try:
                parsed_rs = RenderStatus(render_status)
            except ValueError as exc:
                raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid render_status") from exc

        parsed_alert: AlertLevel | None = None
        if alert_level is not None:
            try:
                parsed_alert = AlertLevel(alert_level)
            except ValueError as exc:
                raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid alert_level") from exc

        filters: dict[str, Any] = {
            "task_id": str(task_uuid),
            "value_source_tier": parsed_tier.value if parsed_tier else None,
            "render_status": parsed_rs.value if parsed_rs else None,
            "alert_level": parsed_alert.value if parsed_alert else None,
        }
        cursor_tuple: list[Any] | None = None
        if cursor:
            cursor_tuple = decode_signed_cursor(
                cursor,
                secret=self._settings.hmac_key,
                user_id=str(subject.user_uuid),
                permission_fingerprint=subject.permission_fingerprint,
                filters=filters,
                sort_field=sort_field,
                descending=descending,
            )

        with session_scope(self._session_factory) as session:
            self._authorize_fill_task_read(
                session,
                subject=subject,
                request_id=request_id,
                task_uuid=task_uuid,
            )

            stmt = (
                sa.select(FillFieldResultModel, TemplateFieldModel.field_id)
                .join(
                    TemplateFieldModel,
                    FillFieldResultModel.template_field_id == TemplateFieldModel.id,
                )
                .where(FillFieldResultModel.fill_task_id == task_uuid)
            )
            if parsed_tier is not None:
                stmt = stmt.where(FillFieldResultModel.value_source_tier == parsed_tier.value)
            if parsed_rs is not None:
                stmt = stmt.where(FillFieldResultModel.render_status == parsed_rs.value)
            if parsed_alert is not None:
                stmt = stmt.where(FillFieldResultModel.alert_level == parsed_alert.value)

            if sort_field == "created_at":
                primary_col: Any = FillFieldResultModel.created_at
            elif sort_field == "render_status":
                primary_col = FillFieldResultModel.render_status
            else:
                primary_col = TemplateFieldModel.field_id

            if cursor_tuple is not None:
                if len(cursor_tuple) != 2:
                    raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid fill field cursor")
                raw_primary, raw_tie = cursor_tuple
                last_primary: Any = (
                    datetime.fromisoformat(str(raw_primary))
                    if sort_field == "created_at"
                    else str(raw_primary)
                )
                last_tie = _parse_uuid(str(raw_tie), field_name="cursor_id")
                if descending:
                    stmt = stmt.where(
                        sa.or_(
                            primary_col < last_primary,
                            sa.and_(
                                primary_col == last_primary, FillFieldResultModel.id < last_tie
                            ),
                        )
                    )
                else:
                    stmt = stmt.where(
                        sa.or_(
                            primary_col > last_primary,
                            sa.and_(
                                primary_col == last_primary, FillFieldResultModel.id > last_tie
                            ),
                        )
                    )

            order_primary = primary_col.desc() if descending else primary_col.asc()
            order_tie = (
                FillFieldResultModel.id.desc() if descending else FillFieldResultModel.id.asc()
            )
            rows = session.execute(stmt.order_by(order_primary, order_tie).limit(limit + 1)).all()

            has_more = len(rows) > limit
            page_rows = rows[:limit]

            items: list[FillTaskFieldItem] = []
            for ffr, field_id_str in page_rows:
                prov = ffr.provenance or {}
                raw_inputs = prov.get("inputs") or []
                items.append(
                    FillTaskFieldItem(
                        template_field_id=str(ffr.template_field_id),
                        field_id=field_id_str,
                        output_value=ffr.output_value,
                        value_source_tier=ValueSourceTier(ffr.value_source_tier),
                        confidence_score=float(ffr.confidence_score),
                        alert_level=AlertLevel(ffr.alert_level),
                        conflicts=[ConflictRecord.model_validate(c) for c in (ffr.conflicts or [])],
                        render_status=RenderStatus(ffr.render_status),
                        reason=ffr.reason,
                        inputs=[ProvenanceInput.model_validate(i) for i in raw_inputs],
                    )
                )

            next_cursor: str | None = None
            if has_more and page_rows:
                last_ffr, last_fid = page_rows[-1]
                if sort_field == "created_at":
                    last_val: Any = last_ffr.created_at.isoformat()
                elif sort_field == "render_status":
                    last_val = last_ffr.render_status
                else:
                    last_val = last_fid
                next_cursor = encode_signed_cursor(
                    secret=self._settings.hmac_key,
                    user_id=str(subject.user_uuid),
                    permission_fingerprint=subject.permission_fingerprint,
                    filters=filters,
                    sort_field=sort_field,
                    descending=descending,
                    last_values=[last_val, str(last_ffr.id)],
                )

            return items, {"next_cursor": next_cursor, "has_more": has_more, "limit": limit}

    # ------------------------------------------------------------------
    # 5. GET /fill-tasks/{task_id}/report
    # ------------------------------------------------------------------

    def get_fill_report(
        self,
        *,
        subject: AuthenticatedSubject,
        request_id: uuid.UUID,
        task_id: str,
        exceptions_only: bool = False,
        sort: str | None = None,
        cursor: str | None = None,
        limit: int = 20,
    ) -> tuple[FillTaskReportResponse, dict[str, Any]]:
        """Get full quality report summary (unaffected by pagination) and paginated field items."""
        if limit < 1 or limit > 100:
            raise ApdContractError(ErrorCode.REQ_INVALID, "limit must be between 1 and 100")

        task_uuid = _parse_uuid(task_id, field_name="task_id")
        sort_field, descending = resolve_sort_spec("/fill-tasks/{task_id}/report", sort)

        filters: dict[str, Any] = {
            "task_id": str(task_uuid),
            "exceptions_only": exceptions_only,
        }
        cursor_tuple: list[Any] | None = None
        if cursor:
            cursor_tuple = decode_signed_cursor(
                cursor,
                secret=self._settings.hmac_key,
                user_id=str(subject.user_uuid),
                permission_fingerprint=subject.permission_fingerprint,
                filters=filters,
                sort_field=sort_field,
                descending=descending,
            )

        with session_scope(self._session_factory) as session:
            task_row, fill_row, batch = self._authorize_fill_task_read(
                session,
                subject=subject,
                request_id=request_id,
                task_uuid=task_uuid,
            )
            if fill_row.report_object_id is None:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Fill task report is not ready yet",
                )
            rep_obj = session.get(ObjectModel, fill_row.report_object_id)
            if rep_obj is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Report object not found")
            rep_ref = SourceRef(
                object_id=str(rep_obj.id),
                version_id=rep_obj.version_id,
                sha256=bytes32_to_hex(rep_obj.sha256),
                media_type=rep_obj.media_type,
                sensitivity_level=SensitivityLevel(rep_obj.sensitivity_level),
                size_bytes=rep_obj.size_bytes,
            )

            stmt = (
                sa.select(
                    FillFieldResultModel,
                    TemplateFieldModel.field_id,
                    TemplateFieldModel.required,
                )
                .join(
                    TemplateFieldModel,
                    FillFieldResultModel.template_field_id == TemplateFieldModel.id,
                )
                .where(FillFieldResultModel.fill_task_id == task_uuid)
            )
            if exceptions_only:
                stmt = stmt.where(
                    sa.or_(
                        FillFieldResultModel.alert_level.in_(
                            [AlertLevel.YELLOW.value, AlertLevel.RED.value]
                        ),
                        FillFieldResultModel.render_status != RenderStatus.VERIFIED.value,
                    )
                )

            if sort_field == "created_at":
                primary_col: Any = FillFieldResultModel.created_at
            elif sort_field == "render_status":
                primary_col = FillFieldResultModel.render_status
            else:
                primary_col = TemplateFieldModel.field_id

            if cursor_tuple is not None:
                if len(cursor_tuple) != 2:
                    raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid report cursor")
                raw_primary, raw_tie = cursor_tuple
                last_primary: Any = (
                    datetime.fromisoformat(str(raw_primary))
                    if sort_field == "created_at"
                    else str(raw_primary)
                )
                last_tie = _parse_uuid(str(raw_tie), field_name="cursor_id")
                if descending:
                    stmt = stmt.where(
                        sa.or_(
                            primary_col < last_primary,
                            sa.and_(
                                primary_col == last_primary, FillFieldResultModel.id < last_tie
                            ),
                        )
                    )
                else:
                    stmt = stmt.where(
                        sa.or_(
                            primary_col > last_primary,
                            sa.and_(
                                primary_col == last_primary, FillFieldResultModel.id > last_tie
                            ),
                        )
                    )

            order_primary = primary_col.desc() if descending else primary_col.asc()
            order_tie = (
                FillFieldResultModel.id.desc() if descending else FillFieldResultModel.id.asc()
            )
            rows = session.execute(stmt.order_by(order_primary, order_tie).limit(limit + 1)).all()
            has_more = len(rows) > limit
            page_rows = rows[:limit]

            items: list[FillReportFieldItem] = []
            for ffr, field_id_str, is_req in page_rows:
                prov = ffr.provenance or {}
                raw_inputs = prov.get("inputs") or []
                raw_ev = prov.get("evidence") or []
                pending_action: str | None = None
                if ffr.render_status == RenderStatus.FAILED.value:
                    pending_action = "FIX_RENDER_OR_TEMPLATE"
                elif ffr.render_status == RenderStatus.BLANK.value and is_req:
                    pending_action = "PROVIDE_REQUIRED_INPUT"
                elif ffr.alert_level == AlertLevel.RED.value:
                    pending_action = "REVIEW_RED_ALERT"
                elif ffr.alert_level == AlertLevel.YELLOW.value:
                    pending_action = "REVIEW_YELLOW_ALERT"

                items.append(
                    FillReportFieldItem(
                        template_field_id=str(ffr.template_field_id),
                        field_id=field_id_str,
                        output_value=ffr.output_value,
                        value_source_tier=ValueSourceTier(ffr.value_source_tier),
                        confidence_score=float(ffr.confidence_score),
                        alert_level=AlertLevel(ffr.alert_level),
                        conflicts=[ConflictRecord.model_validate(c) for c in (ffr.conflicts or [])],
                        render_status=RenderStatus(ffr.render_status),
                        reason=ffr.reason,
                        inputs=[ProvenanceInput.model_validate(i) for i in raw_inputs],
                        evidence=[EvidenceRef.model_validate(e) for e in raw_ev],
                        pending_action=pending_action,
                    )
                )

            next_cursor: str | None = None
            if has_more and page_rows:
                last_ffr, last_fid, _ = page_rows[-1]
                if sort_field == "created_at":
                    last_val: Any = last_ffr.created_at.isoformat()
                elif sort_field == "render_status":
                    last_val = last_ffr.render_status
                else:
                    last_val = last_fid
                next_cursor = encode_signed_cursor(
                    secret=self._settings.hmac_key,
                    user_id=str(subject.user_uuid),
                    permission_fingerprint=subject.permission_fingerprint,
                    filters=filters,
                    sort_field=sort_field,
                    descending=descending,
                    last_values=[last_val, str(last_ffr.id)],
                )

            task_status = TaskStatus(task_row.status)
            has_red_db = fill_row.has_red_alerts
            trust_db = (
                float(fill_row.task_trust_score)
                if fill_row.task_trust_score is not None
                else None
            )
            raw_res = (fill_row.task_context or {}).get("resolution") or batch.resolution

        # Read summary from verified report object outside DB lock
        rep_raw = json.loads(self._object_store.open_version(rep_ref).decode("utf-8"))
        report = FillTaskReportResponse(
            task_id=str(task_uuid),
            status=task_status,
            task_trust_score=(
                trust_db if trust_db is not None else rep_raw.get("task_trust_score")
            ),
            has_red_alerts=(
                has_red_db if has_red_db is not None else rep_raw.get("has_red_alerts")
            ),
            resolution=CompanyResolution.model_validate(rep_raw.get("resolution") or raw_res),
            conflicts=[ConflictRecord.model_validate(c) for c in (rep_raw.get("conflicts") or [])],
            summary=dict(rep_raw.get("summary") or {}),
            missing_required=list(rep_raw.get("missing_required") or []),
            uncovered_documents=list(rep_raw.get("uncovered_documents") or []),
            checks=[QualityCheckItem.model_validate(c) for c in (rep_raw.get("checks") or [])],
            items=items,
        )
        return report, {"next_cursor": next_cursor, "has_more": has_more, "limit": limit}

    # ------------------------------------------------------------------
    # 6. POST /fill-tasks/{task_id}/download
    # ------------------------------------------------------------------

    def issue_download(
        self,
        *,
        subject: AuthenticatedSubject,
        request_id: uuid.UUID,
        task_id: str,
        idempotency_key: str | None,
        payload: IssueDownloadRequest,
    ) -> FillingServiceResult[IssueDownloadResponse]:
        """Issue a short-lived signed internal download URL bound to caller & audit ID."""
        task_uuid = _parse_uuid(task_id, field_name="task_id")
        idem_key = self._idempotency.require_key(idempotency_key)
        if scan_credentials(payload.purpose).has_credentials:
            raise ApdContractError(
                ErrorCode.POLICY_EGRESS_DENIED,
                "Credential pattern forbidden in download purpose",
            )

        req_digest = self._idempotency.compute_request_digest(
            payload=payload.model_dump(mode="json")
        )
        route_path = f"/api/v1/fill-tasks/{task_uuid}/download"
        now = datetime.now(UTC)

        with session_scope(self._session_factory) as session:
            task_row, fill_row, batch = self._authorize_fill_task_read(
                session,
                subject=subject,
                request_id=request_id,
                task_uuid=task_uuid,
                permission=Permission.COMPANY_DATA_READ,
                audit_action="DOWNLOAD_ISSUE",
            )
            sensitivity = SensitivityLevel(fill_row.sensitivity_level)
            effective_company = task_row.company_id or batch.company_id
            if sensitivity == SensitivityLevel.SENSITIVE:
                self._require_access(
                    session,
                    subject=subject,
                    request_id=request_id,
                    permission=Permission.SENSITIVE_DOWNLOAD,
                    audit_action="DOWNLOAD_ISSUE",
                    resource_type="fill_task",
                    resource_uuid=task_uuid,
                    company_uuid=effective_company,
                    sensitivity=sensitivity,
                    mask_as_not_found=False,
                )

            lookup = self._idempotency.begin_or_replay(
                session,
                user_id=subject.user_uuid,
                method="POST",
                actual_path=route_path,
                idempotency_key=idem_key,
                request_digest=req_digest,
            )
            if lookup.outcome == "REPLAY":
                # Do NOT extend original expiry window on replay (API §1)
                ref = lookup.response_ref or {}
                replay_data = IssueDownloadResponse.model_validate(ref)
                return FillingServiceResult(
                    data=replay_data,
                    status_code=lookup.response_status or 200,
                )

            if task_row.status not in (
                TaskStatus.SUCCEEDED.value,
                TaskStatus.PARTIAL_SUCCESS.value,
            ):
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Only completed tasks with verified PDFs may be downloaded",
                )
            rc_failed = (
                int((fill_row.render_check or {}).get("failed_count", 0))
                if fill_row.render_check
                else 0
            )
            if fill_row.pdf_object_id is None or rc_failed > 0:
                raise ApdContractError(
                    ErrorCode.PDF_VERIFY_FAILED,
                    "No verified PDF artifact is available for download",
                )
            if not is_download_binding_valid(session, fill_task_id=task_uuid):
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Download has been revoked due to company rebind or merge",
                )

            pdf_obj = session.get(ObjectModel, fill_row.pdf_object_id)
            if pdf_obj is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "PDF object not found")

            ttl_seconds = 60 if sensitivity == SensitivityLevel.SENSITIVE else 300
            expires_at = (now + timedelta(seconds=ttl_seconds)).replace(microsecond=0)
            exp_ts = int(expires_at.timestamp())

            audit_row = self._audit_repo.append(
                session,
                request_id=request_id,
                actor_id=subject.user_uuid,
                action=AuditAction.DOWNLOAD_ISSUED.value,
                resource_type="fill_task",
                resource_id=task_uuid,
                company_id=effective_company,
                sensitivity_level=sensitivity.value,
                decision="ALLOW",
                context={
                    "purpose": payload.purpose,
                    "object_id": str(pdf_obj.id),
                    "version_id": pdf_obj.version_id,
                    "sid": subject.sid,
                    "exp": exp_ts,
                    "has_red_alerts": bool(fill_row.has_red_alerts),
                },
            )

            ticket_id = str(audit_row.id)
            sig = _sign_download_ticket(
                self._settings.hmac_key,
                ticket_id=ticket_id,
                user_id=str(subject.user_uuid),
                sid=subject.sid,
                object_id=str(pdf_obj.id),
                version_id=pdf_obj.version_id,
                purpose=payload.purpose,
                exp_ts=exp_ts,
            )
            signed_url = f"/api/v1/downloads/{ticket_id}?exp={exp_ts}&sig={sig}"
            resp_data = IssueDownloadResponse(
                url=signed_url,
                expires_at=expires_at,
                sha256=bytes32_to_hex(pdf_obj.sha256),
                has_red_alerts=bool(fill_row.has_red_alerts),
            )
            self._idempotency.complete(
                session,
                record_id=lookup.record_id,
                resource_id=audit_row.id,
                response_status=200,
                response_ref=resp_data.model_dump(mode="json"),
            )
            return FillingServiceResult(data=resp_data, status_code=200)

    # ------------------------------------------------------------------
    # 7. GET /downloads/{ticket_id}
    # ------------------------------------------------------------------

    def stream_download(
        self,
        *,
        subject: AuthenticatedSubject,
        request_id: uuid.UUID,
        ticket_id: str,
        exp: int | None,
        sig: str | None,
    ) -> DownloadStreamResult:
        """Verify ticket signature, principal/sid, binding validity, and stream PDF bytes."""
        ticket_uuid = _parse_uuid(ticket_id, field_name="ticket_id")
        if exp is None or not sig or not sig.strip():
            raise ApdContractError(
                ErrorCode.AUTH_FORBIDDEN,
                "Missing download signature parameters",
            )

        now_ts = int(datetime.now(UTC).timestamp())
        with session_scope(self._session_factory) as session:
            audit_row = session.get(AuditLogModel, ticket_uuid)
            if (
                audit_row is None
                or audit_row.action != AuditAction.DOWNLOAD_ISSUED.value
                or audit_row.resource_id is None
            ):
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Download ticket not found")

            if audit_row.actor_id != subject.user_uuid:
                raise ApdContractError(
                    ErrorCode.AUTH_FORBIDDEN,
                    "Download ticket belongs to another caller",
                )

            ctx = dict(audit_row.context or {})
            if ctx.get("sid") != subject.sid:
                raise ApdContractError(
                    ErrorCode.AUTH_FORBIDDEN,
                    "Download ticket session mismatch",
                )

            stored_exp = int(ctx.get("exp", 0))
            if exp != stored_exp or now_ts > stored_exp:
                raise ApdContractError(
                    ErrorCode.AUTH_FORBIDDEN,
                    "Download ticket has expired",
                )

            object_id_str = str(ctx.get("object_id", ""))
            version_id_str = str(ctx.get("version_id", ""))
            purpose_str = str(ctx.get("purpose", ""))
            expected_sig = _sign_download_ticket(
                self._settings.hmac_key,
                ticket_id=str(ticket_uuid),
                user_id=str(subject.user_uuid),
                sid=subject.sid,
                object_id=object_id_str,
                version_id=version_id_str,
                purpose=purpose_str,
                exp_ts=stored_exp,
            )
            if not hmac.compare_digest(sig.strip(), expected_sig):
                raise ApdContractError(
                    ErrorCode.AUTH_FORBIDDEN,
                    "Invalid download ticket signature",
                )

            fill_uuid = audit_row.resource_id
            task_row, fill_row, batch = self._authorize_fill_task_read(
                session,
                subject=subject,
                request_id=request_id,
                task_uuid=fill_uuid,
                permission=Permission.COMPANY_DATA_READ,
                audit_action="DOWNLOAD_ACCESS",
            )
            sensitivity = SensitivityLevel(fill_row.sensitivity_level)
            effective_company = task_row.company_id or batch.company_id
            if sensitivity == SensitivityLevel.SENSITIVE:
                self._require_access(
                    session,
                    subject=subject,
                    request_id=request_id,
                    permission=Permission.SENSITIVE_DOWNLOAD,
                    audit_action="DOWNLOAD_ACCESS",
                    resource_type="fill_task",
                    resource_uuid=fill_uuid,
                    company_uuid=effective_company,
                    sensitivity=sensitivity,
                    mask_as_not_found=False,
                )

            if not is_download_binding_valid(session, fill_task_id=fill_uuid):
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Download revoked by company rebind or merge",
                )

            if fill_row.pdf_object_id is None or str(fill_row.pdf_object_id) != object_id_str:
                raise ApdContractError(
                    ErrorCode.RESOURCE_NOT_FOUND,
                    "PDF artifact mismatch or unavailable",
                )
            pdf_obj = session.get(ObjectModel, fill_row.pdf_object_id)
            if pdf_obj is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "PDF object not found")

            pdf_ref = SourceRef(
                object_id=str(pdf_obj.id),
                version_id=pdf_obj.version_id,
                sha256=bytes32_to_hex(pdf_obj.sha256),
                media_type=pdf_obj.media_type,
                sensitivity_level=sensitivity,
                company_id=str(effective_company) if effective_company else None,
                size_bytes=pdf_obj.size_bytes,
            )
            has_red_alerts = bool(fill_row.has_red_alerts)

            self._audit_repo.append(
                session,
                request_id=request_id,
                actor_id=subject.user_uuid,
                action=AuditAction.PDF_DOWNLOAD_EXPORT.value,
                resource_type="fill_task",
                resource_id=fill_uuid,
                company_id=effective_company,
                sensitivity_level=sensitivity.value,
                decision="ALLOW",
                reason_code="PDF_DOWNLOAD_EXPORT",
                context={
                    "audit_track": "PDF_DOWNLOAD_EXPORT",
                    "risk_tier": "HIGH",
                    "ticket_id": str(ticket_uuid),
                    "object_id": str(pdf_obj.id),
                    "has_red_alerts": has_red_alerts,
                    "purpose": purpose_str,
                },
            )

        presigned_internal: str | None = None
        if hasattr(self._object_store, "presigned_get_url"):
            remaining = max(1, min(30, stored_exp - now_ts))
            presigned_internal = self._object_store.presigned_get_url(
                pdf_ref, expires_seconds=remaining
            )

        pdf_bytes = self._object_store.open_version(pdf_ref)
        return DownloadStreamResult(
            pdf_bytes=pdf_bytes,
            filename=f"filled_{fill_uuid}.pdf",
            has_red_alerts=has_red_alerts,
            presigned_internal_url=presigned_internal,
        )

    # ------------------------------------------------------------------
    # 8. GET /companies/{company_id}/profile
    # ------------------------------------------------------------------

    def get_company_profile(
        self,
        *,
        subject: AuthenticatedSubject,
        request_id: uuid.UUID,
        company_id: str,
    ) -> FillingServiceResult[CompanyProfileResponse]:
        """Fetch current active BaseProfile metadata and strong company ETag."""
        company_uuid = _parse_uuid(company_id, field_name="company_id")
        with session_scope(self._session_factory) as session:
            company = session.get(CompanyModel, company_uuid)
            if company is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Company not found")
            self._require_access(
                session,
                subject=subject,
                request_id=request_id,
                permission=Permission.COMPANY_DATA_READ,
                audit_action=AuditAction.PROFILE_READ.value,
                resource_type="company",
                resource_uuid=company.id,
                company_uuid=company.id,
                mask_as_not_found=True,
            )
            if company.active_profile_version_id is None:
                raise ApdContractError(
                    ErrorCode.RESOURCE_NOT_FOUND,
                    "Company has no active profile version",
                )
            ver = session.get(CompanyProfileVersionModel, company.active_profile_version_id)
            if ver is None or ver.company_id != company.id:
                raise ApdContractError(
                    ErrorCode.RESOURCE_NOT_FOUND,
                    "Active profile version not found",
                )
            # Ensure active version is not isolated
            load_base_profile_from_db(session, ver.id)

            self._audit_repo.append(
                session,
                request_id=request_id,
                actor_id=subject.user_uuid,
                action=AuditAction.PROFILE_READ.value,
                resource_type="company_profile_version",
                resource_id=ver.id,
                company_id=company.id,
                sensitivity_level=ver.sensitivity_level,
                decision="ALLOW",
                context={"version_no": ver.version_no},
            )
            data = CompanyProfileResponse(
                company_id=str(company.id),
                profile_version_id=str(ver.id),
                version_no=ver.version_no,
                parent_id=str(ver.parent_id) if ver.parent_id else None,
                batch_id=str(ver.batch_id) if ver.batch_id else None,
                schema_version=ver.schema_version,
                rule_version=ver.rule_version,
                as_of_date=ver.as_of_date,
                sensitivity_level=SensitivityLevel(ver.sensitivity_level),
                revision=company.revision,
            )
            return FillingServiceResult(
                data=data,
                status_code=200,
                etag=format_etag(company.revision),
            )

    # ------------------------------------------------------------------
    # 9. GET /companies/{company_id}/profile-versions
    # ------------------------------------------------------------------

    def list_profile_versions(
        self,
        *,
        subject: AuthenticatedSubject,
        request_id: uuid.UUID,
        company_id: str,
        batch_id: str | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
        sort: str | None = None,
        cursor: str | None = None,
        limit: int = 20,
    ) -> tuple[list[ProfileVersionListItem], dict[str, Any]]:
        """List non-isolated BaseProfile versions for a company."""
        if limit < 1 or limit > 100:
            raise ApdContractError(ErrorCode.REQ_INVALID, "limit must be between 1 and 100")

        company_uuid = _parse_uuid(company_id, field_name="company_id")
        batch_uuid = _parse_uuid(batch_id, field_name="batch_id") if batch_id else None
        sort_field, descending = resolve_sort_spec(
            "/companies/{company_id}/profile-versions", sort
        )
        dt_from = parse_iso_datetime(created_from, param_name="created_from")
        dt_to = parse_iso_datetime(created_to, param_name="created_to")

        filters: dict[str, Any] = {
            "company_id": str(company_uuid),
            "batch_id": str(batch_uuid) if batch_uuid else None,
            "created_from": dt_from.isoformat() if dt_from else None,
            "created_to": dt_to.isoformat() if dt_to else None,
        }
        cursor_tuple: list[Any] | None = None
        if cursor:
            cursor_tuple = decode_signed_cursor(
                cursor,
                secret=self._settings.hmac_key,
                user_id=str(subject.user_uuid),
                permission_fingerprint=subject.permission_fingerprint,
                filters=filters,
                sort_field=sort_field,
                descending=descending,
            )

        with session_scope(self._session_factory) as session:
            company = session.get(CompanyModel, company_uuid)
            if company is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Company not found")
            self._require_access(
                session,
                subject=subject,
                request_id=request_id,
                permission=Permission.COMPANY_DATA_READ,
                audit_action="PROFILE_VERSIONS_LIST",
                resource_type="company",
                resource_uuid=company.id,
                company_uuid=company.id,
                mask_as_not_found=True,
            )

            # Exclude profile versions isolated by REBIND/MERGE (batch moved away)
            stmt = (
                sa.select(CompanyProfileVersionModel)
                .join(
                    UploadBatchModel,
                    CompanyProfileVersionModel.batch_id == UploadBatchModel.id,
                )
                .where(
                    CompanyProfileVersionModel.company_id == company_uuid,
                    UploadBatchModel.company_id == company_uuid,
                )
            )
            if batch_uuid is not None:
                stmt = stmt.where(CompanyProfileVersionModel.batch_id == batch_uuid)
            if dt_from is not None:
                stmt = stmt.where(CompanyProfileVersionModel.created_at >= dt_from)
            if dt_to is not None:
                stmt = stmt.where(CompanyProfileVersionModel.created_at < dt_to)

            primary_col: Any = (
                CompanyProfileVersionModel.created_at
                if sort_field == "created_at"
                else CompanyProfileVersionModel.version_no
            )
            if cursor_tuple is not None:
                if len(cursor_tuple) != 2:
                    raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid version cursor")
                raw_primary, raw_tie = cursor_tuple
                last_primary: Any = (
                    datetime.fromisoformat(str(raw_primary))
                    if sort_field == "created_at"
                    else int(raw_primary)
                )
                last_tie = _parse_uuid(str(raw_tie), field_name="cursor_id")
                if descending:
                    stmt = stmt.where(
                        sa.or_(
                            primary_col < last_primary,
                            sa.and_(
                                primary_col == last_primary,
                                CompanyProfileVersionModel.id < last_tie,
                            ),
                        )
                    )
                else:
                    stmt = stmt.where(
                        sa.or_(
                            primary_col > last_primary,
                            sa.and_(
                                primary_col == last_primary,
                                CompanyProfileVersionModel.id > last_tie,
                            ),
                        )
                    )

            order_primary = primary_col.desc() if descending else primary_col.asc()
            order_tie = (
                CompanyProfileVersionModel.id.desc()
                if descending
                else CompanyProfileVersionModel.id.asc()
            )
            rows = (
                session.execute(stmt.order_by(order_primary, order_tie).limit(limit + 1))
                .scalars()
                .all()
            )
            has_more = len(rows) > limit
            page_rows = rows[:limit]

            items = [
                ProfileVersionListItem(
                    profile_version_id=str(r.id),
                    parent_id=str(r.parent_id) if r.parent_id else None,
                    version_no=r.version_no,
                    batch_id=str(r.batch_id),
                    rule_version=r.rule_version,
                    as_of_date=r.as_of_date,
                    sensitivity_level=SensitivityLevel(r.sensitivity_level),
                    created_at=r.created_at,
                )
                for r in page_rows
            ]

            next_cursor: str | None = None
            if has_more and page_rows:
                last = page_rows[-1]
                last_val: Any = (
                    last.created_at.isoformat()
                    if sort_field == "created_at"
                    else last.version_no
                )
                next_cursor = encode_signed_cursor(
                    secret=self._settings.hmac_key,
                    user_id=str(subject.user_uuid),
                    permission_fingerprint=subject.permission_fingerprint,
                    filters=filters,
                    sort_field=sort_field,
                    descending=descending,
                    last_values=[last_val, str(last.id)],
                )

            return items, {"next_cursor": next_cursor, "has_more": has_more, "limit": limit}

    # ------------------------------------------------------------------
    # 10. GET /companies/{company_id}/profile-versions/{profile_version_id}/fields
    # ------------------------------------------------------------------

    def list_profile_fields(
        self,
        *,
        subject: AuthenticatedSubject,
        request_id: uuid.UUID,
        company_id: str,
        profile_version_id: str,
        confirmation_status: str | None = None,
        exceptions_only: bool = False,
        created_from: str | None = None,
        created_to: str | None = None,
        sort: str | None = None,
        cursor: str | None = None,
        limit: int = 20,
    ) -> tuple[list[ProfileFieldItem], dict[str, Any]]:
        """List fields, confidence, evidence, and conflicts for a BaseProfile version."""
        if limit < 1 or limit > 100:
            raise ApdContractError(ErrorCode.REQ_INVALID, "limit must be between 1 and 100")

        company_uuid = _parse_uuid(company_id, field_name="company_id")
        ver_uuid = _parse_uuid(profile_version_id, field_name="profile_version_id")
        sort_field, descending = resolve_sort_spec(
            "/companies/{company_id}/profile-versions/{profile_version_id}/fields",
            sort,
        )

        parsed_cs: ConfirmationStatus | None = None
        if confirmation_status is not None:
            try:
                parsed_cs = ConfirmationStatus(confirmation_status)
            except ValueError as exc:
                raise ApdContractError(
                    ErrorCode.REQ_INVALID, "Invalid confirmation_status filter"
                ) from exc

        dt_from = parse_iso_datetime(created_from, param_name="created_from")
        dt_to = parse_iso_datetime(created_to, param_name="created_to")

        filters: dict[str, Any] = {
            "company_id": str(company_uuid),
            "profile_version_id": str(ver_uuid),
            "confirmation_status": parsed_cs.value if parsed_cs else None,
            "exceptions_only": exceptions_only,
            "created_from": dt_from.isoformat() if dt_from else None,
            "created_to": dt_to.isoformat() if dt_to else None,
        }
        cursor_tuple: list[Any] | None = None
        if cursor:
            cursor_tuple = decode_signed_cursor(
                cursor,
                secret=self._settings.hmac_key,
                user_id=str(subject.user_uuid),
                permission_fingerprint=subject.permission_fingerprint,
                filters=filters,
                sort_field=sort_field,
                descending=descending,
            )

        with session_scope(self._session_factory) as session:
            ver = session.get(CompanyProfileVersionModel, ver_uuid)
            if ver is None or ver.company_id != company_uuid:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Profile version not found")
            self._require_access(
                session,
                subject=subject,
                request_id=request_id,
                permission=Permission.COMPANY_DATA_READ,
                audit_action="PROFILE_FIELDS_READ",
                resource_type="company_profile_version",
                resource_uuid=ver.id,
                company_uuid=company_uuid,
                sensitivity=SensitivityLevel(ver.sensitivity_level),
                mask_as_not_found=True,
            )
            # Block access to versions isolated by REBIND/MERGE
            load_base_profile_from_db(session, ver.id)

            stmt = sa.select(CompanyProfileFieldModel).where(
                CompanyProfileFieldModel.profile_version_id == ver_uuid
            )
            if parsed_cs is not None:
                stmt = stmt.where(CompanyProfileFieldModel.confirmation_status == parsed_cs.value)
            if exceptions_only:
                stmt = stmt.where(
                    sa.or_(
                        CompanyProfileFieldModel.confirmation_status.in_(
                            [
                                ConfirmationStatus.LOW_CONFIDENCE.value,
                                ConfirmationStatus.CONFLICT.value,
                                ConfirmationStatus.MISSING.value,
                            ]
                        ),
                        CompanyProfileFieldModel.alert_level.in_(
                            [AlertLevel.YELLOW.value, AlertLevel.RED.value]
                        ),
                    )
                )
            if dt_from is not None:
                stmt = stmt.where(CompanyProfileFieldModel.created_at >= dt_from)
            if dt_to is not None:
                stmt = stmt.where(CompanyProfileFieldModel.created_at < dt_to)

            if sort_field == "created_at":
                primary_col: Any = CompanyProfileFieldModel.created_at
            elif sort_field == "confirmation_status":
                primary_col = CompanyProfileFieldModel.confirmation_status
            else:
                primary_col = CompanyProfileFieldModel.field_path

            if cursor_tuple is not None:
                if len(cursor_tuple) != 2:
                    raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid profile field cursor")
                raw_primary, raw_tie = cursor_tuple
                last_primary: Any = (
                    datetime.fromisoformat(str(raw_primary))
                    if sort_field == "created_at"
                    else str(raw_primary)
                )
                last_tie = _parse_uuid(str(raw_tie), field_name="cursor_id")
                if descending:
                    stmt = stmt.where(
                        sa.or_(
                            primary_col < last_primary,
                            sa.and_(
                                primary_col == last_primary,
                                CompanyProfileFieldModel.id < last_tie,
                            ),
                        )
                    )
                else:
                    stmt = stmt.where(
                        sa.or_(
                            primary_col > last_primary,
                            sa.and_(
                                primary_col == last_primary,
                                CompanyProfileFieldModel.id > last_tie,
                            ),
                        )
                    )

            order_primary = primary_col.desc() if descending else primary_col.asc()
            order_tie = (
                CompanyProfileFieldModel.id.desc()
                if descending
                else CompanyProfileFieldModel.id.asc()
            )
            rows = (
                session.execute(stmt.order_by(order_primary, order_tie).limit(limit + 1))
                .scalars()
                .all()
            )
            has_more = len(rows) > limit
            page_rows = rows[:limit]

            pf_ids = [r.id for r in page_rows]
            ev_by_pf: dict[uuid.UUID, list[EvidenceRef]] = {}
            if pf_ids:
                for ev in session.execute(
                    sa.select(FieldEvidenceModel)
                    .where(FieldEvidenceModel.profile_field_id.in_(pf_ids))
                    .order_by(FieldEvidenceModel.created_at.asc())
                ).scalars().all():
                    bbox_tuple: tuple[float, float, float, float] | None = None
                    if isinstance(ev.bbox, list) and len(ev.bbox) == 4:
                        bbox_tuple = (
                            float(ev.bbox[0]),
                            float(ev.bbox[1]),
                            float(ev.bbox[2]),
                            float(ev.bbox[3]),
                        )
                    ev_by_pf.setdefault(ev.profile_field_id, []).append(
                        EvidenceRef(
                            artifact_id=str(ev.artifact_id),
                            doc_id=str(ev.doc_id),
                            page=ev.page,
                            element_id=ev.element_id,
                            evidence_snippet=ev.evidence_snippet,
                            bbox=bbox_tuple,
                            match_method=MatchMethod(ev.match_method),
                        )
                    )

            items = [
                ProfileFieldItem(
                    profile_field_id=str(r.id),
                    field_path=r.field_path,
                    raw_value=r.raw_value,
                    normalized_value=r.normalized_value,
                    value_source_tier=ValueSourceTier(r.value_source_tier),
                    confidence_score=float(r.confidence_score),
                    alert_level=AlertLevel(r.alert_level),
                    confirmation_status=ConfirmationStatus(r.confirmation_status),
                    reason=r.reason,
                    conflicts=[ConflictRecord.model_validate(c) for c in (r.conflicts or [])],
                    evidence=ev_by_pf.get(r.id, []),
                )
                for r in page_rows
            ]

            next_cursor: str | None = None
            if has_more and page_rows:
                last = page_rows[-1]
                if sort_field == "created_at":
                    last_val: Any = last.created_at.isoformat()
                elif sort_field == "confirmation_status":
                    last_val = last.confirmation_status
                else:
                    last_val = last.field_path
                next_cursor = encode_signed_cursor(
                    secret=self._settings.hmac_key,
                    user_id=str(subject.user_uuid),
                    permission_fingerprint=subject.permission_fingerprint,
                    filters=filters,
                    sort_field=sort_field,
                    descending=descending,
                    last_values=[last_val, str(last.id)],
                )

            return items, {"next_cursor": next_cursor, "has_more": has_more, "limit": limit}

    # ------------------------------------------------------------------
    # 11. GET /documents/{doc_id}/pages/{page}
    # ------------------------------------------------------------------

    def get_document_page(
        self,
        *,
        subject: AuthenticatedSubject,
        request_id: uuid.UUID,
        doc_id: str,
        page: int,
        artifact_id: str | None = None,
    ) -> FillingServiceResult[DocumentPageResponse]:
        """Return authorized frozen ParseIR page layout and element coordinates."""
        if page < 1:
            raise ApdContractError(ErrorCode.REQ_INVALID, "page must be >= 1")
        doc_uuid = _parse_uuid(doc_id, field_name="doc_id")
        art_uuid = _parse_uuid(artifact_id, field_name="artifact_id") if artifact_id else None

        with session_scope(self._session_factory) as session:
            doc = session.get(DocumentModel, doc_uuid)
            if doc is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Document not found")
            batch = session.get(UploadBatchModel, doc.batch_id)
            if batch is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Batch not found")

            self._require_access(
                session,
                subject=subject,
                request_id=request_id,
                permission=Permission.COMPANY_DATA_READ,
                audit_action="DOCUMENT_PAGE_READ",
                resource_type="document",
                resource_uuid=doc.id,
                company_uuid=batch.company_id,
                batch_uuid=batch.id if batch.company_id is None else None,
                uploaded_by_uuid=batch.uploaded_by if batch.company_id is None else None,
                sensitivity=SensitivityLevel(batch.sensitivity_level),
                mask_as_not_found=True,
            )

            if art_uuid is not None:
                art_row = session.execute(
                    sa.select(ParseArtifactModel)
                    .join(ParseJobModel, ParseArtifactModel.parse_task_id == ParseJobModel.task_id)
                    .where(
                        ParseArtifactModel.id == art_uuid,
                        ParseJobModel.doc_id == doc_uuid,
                    )
                ).scalar_one_or_none()
            else:
                art_row = session.execute(
                    sa.select(ParseArtifactModel)
                    .join(ParseJobModel, ParseArtifactModel.parse_task_id == ParseJobModel.task_id)
                    .where(ParseJobModel.doc_id == doc_uuid)
                    .order_by(ParseArtifactModel.created_at.desc())
                    .limit(1)
                ).scalar_one_or_none()

            if art_row is None:
                raise ApdContractError(
                    ErrorCode.RESOURCE_NOT_FOUND, "Parse artifact not found for document"
                )

            ir_ref = IRRef(
                doc_id=str(doc.id),
                parse_task_id=str(art_row.parse_task_id),
                artifact_id=str(art_row.id),
                ir_object_id=str(art_row.ir_object_id),
                ir_hash=bytes32_to_hex(art_row.ir_hash),
                schema_version=art_row.schema_version,
                parser_version=art_row.parser_version,
                route=art_row.route,  # type: ignore[arg-type]
                sensitivity_level=SensitivityLevel(batch.sensitivity_level),
            )
            artifact_id_str = str(art_row.id)

        ir = self._ir_loader.load_ir(ir_ref)
        page_obj = next((pg for pg in ir.pages if pg.page == page), None)
        if page_obj is None:
            raise ApdContractError(
                ErrorCode.RESOURCE_NOT_FOUND,
                f"Page {page} not available in ParseIR",
            )

        data = DocumentPageResponse(
            doc_id=str(doc_uuid),
            artifact_id=artifact_id_str,
            page=page_obj.page,
            page_kind=PageKind(page_obj.page_kind),
            width=page_obj.width,
            height=page_obj.height,
            rotation=page_obj.rotation,
            source_ref=page_obj.source_ref,
            elements=[el.model_dump(mode="json") for el in page_obj.elements],
            tables=[tb.model_dump(mode="json") for tb in page_obj.tables],
        )
        return FillingServiceResult(data=data, status_code=200)

    # ------------------------------------------------------------------
    # 12. POST /companies/{company_id}/corrections
    # ------------------------------------------------------------------

    def create_profile_correction(
        self,
        *,
        subject: AuthenticatedSubject,
        request_id: uuid.UUID,
        company_id: str,
        if_match: str | None,
        idempotency_key: str | None,
        payload: CreateProfileCorrectionRequest,
    ) -> FillingServiceResult[CreateProfileCorrectionResponse]:
        """Apply REVIEWER evidence-verified correction and mint a new BASE version."""
        company_uuid = _parse_uuid(company_id, field_name="company_id")
        base_ver_uuid = _parse_uuid(
            payload.base_profile_version_id, field_name="base_profile_version_id"
        )
        idem_key = self._idempotency.require_key(idempotency_key)
        expected_rev = parse_if_match(if_match)

        req_digest = self._idempotency.compute_request_digest(
            payload=payload.model_dump(mode="json"),
            if_match=str(expected_rev),
        )
        route_path = f"/api/v1/companies/{company_uuid}/corrections"

        with session_scope(self._session_factory) as session:
            company_exists = session.get(CompanyModel, company_uuid)
            if company_exists is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Company not found")

            self._require_access(
                session,
                subject=subject,
                request_id=request_id,
                permission=Permission.PROFILE_CORRECT,
                audit_action=AuditAction.PROFILE_CORRECTED.value,
                resource_type="company",
                resource_uuid=company_uuid,
                company_uuid=company_uuid,
                mask_as_not_found=False,
            )

            lookup = self._idempotency.begin_or_replay(
                session,
                user_id=subject.user_uuid,
                method="POST",
                actual_path=route_path,
                idempotency_key=idem_key,
                request_digest=req_digest,
            )
            if lookup.outcome == "REPLAY":
                ref = lookup.response_ref or {}
                replay_data = CreateProfileCorrectionResponse.model_validate(ref)
                return FillingServiceResult(
                    data=replay_data,
                    status_code=lookup.response_status or 201,
                    etag=format_etag(replay_data.revision),
                )

            company_row = session.execute(
                sa.select(CompanyModel)
                .where(CompanyModel.id == company_uuid)
                .with_for_update(key_share=True)
            ).scalar_one()
            if company_row.revision != expected_rev:
                raise ApdContractError(
                    ErrorCode.REQ_VERSION_CONFLICT,
                    "Company If-Match revision conflict",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.REQUEST,
                            ref_id=str(company_row.id),
                            code=ErrorCode.REQ_VERSION_CONFLICT,
                            retryable=False,
                        )
                    ],
                )
            if company_row.active_profile_version_id != base_ver_uuid:
                raise ApdContractError(
                    ErrorCode.REQ_VERSION_CONFLICT,
                    "base_profile_version_id is not the active profile version",
                )

            base_profile = load_base_profile_from_db(session, base_ver_uuid)
            rules = load_rule_snapshot(session, base_profile.rule_version)

            # Delegate validation, evidence grounding, normalization, and rule recomputation
            corr_svc = ProfileCorrectionService(
                ir_loader=self._ir_loader,
                session_factory=None,
            )
            corr_res = corr_svc.apply_correction(
                base_profile=base_profile,
                request=ProfileCorrectionRequest(
                    base_profile_version_id=str(base_ver_uuid),
                    profile_field_id=payload.profile_field_id,
                    field_path=payload.field_path,
                    standard_path=payload.standard_path,
                    new_value=payload.new_value,
                    reason=payload.reason,
                    evidence=list(payload.evidence),
                    expected_company_revision=expected_rev,
                ),
                rules=rules,
                actor=subject.actor,
                request_id=request_id,
            )

            parent_ver = session.get(CompanyProfileVersionModel, base_ver_uuid)
            assert parent_ver is not None
            new_ver = CompanyProfileVersionModel(
                company_id=company_uuid,
                version_no=corr_res.new_profile.version_no,
                parent_id=base_ver_uuid,
                batch_id=parent_ver.batch_id,
                document_refs=[
                    d.model_dump(mode="json") for d in corr_res.new_profile.document_refs
                ],
                schema_version=corr_res.new_profile.schema_version,
                rule_version=corr_res.new_profile.rule_version,
                as_of_date=corr_res.new_profile.as_of_date,
                sensitivity_level=corr_res.new_profile.sensitivity_level.value,
                input_hash=hex_to_bytes32(corr_res.new_profile.input_hash or "0" * 64),
                created_by=subject.user_uuid,
            )
            session.add(new_ver)
            session.flush()

            # Locate old target field row for HumanCorrectionModel FK (None when supplementing)
            requested_path = payload.standard_path or payload.field_path
            target_field_path = next(
                (
                    f.field_path
                    for f in base_profile.fields
                    if (payload.profile_field_id and f.profile_field_id == payload.profile_field_id)
                    or (requested_path and f.field_path == requested_path)
                ),
                requested_path,
            )
            assert target_field_path is not None
            old_target_row = session.execute(
                sa.select(CompanyProfileFieldModel).where(
                    CompanyProfileFieldModel.profile_version_id == base_ver_uuid,
                    CompanyProfileFieldModel.field_path == target_field_path,
                )
            ).scalar_one_or_none()
            new_target_row: CompanyProfileFieldModel | None = None

            for pf in corr_res.new_profile.fields:
                defn = ensure_field_definition(
                    session,
                    schema_version=corr_res.new_profile.schema_version,
                    field_path=pf.field_path,
                )
                person_uuid = uuid.UUID(pf.person_id) if pf.person_id else None
                if person_uuid is None and pf.field_path.startswith("people."):
                    person_row = CompanyPersonModel(
                        company_id=company_uuid,
                        created_by=subject.user_uuid,
                    )
                    session.add(person_row)
                    session.flush()
                    person_uuid = person_row.id
                f_row = CompanyProfileFieldModel(
                    profile_version_id=new_ver.id,
                    definition_id=defn.id,
                    field_path=pf.field_path,
                    person_id=person_uuid,
                    raw_value=pf.raw_value,
                    normalized_value=pf.normalized_value,
                    value_source_tier=pf.value_source_tier.value,
                    confidence_score=Decimal(str(round(pf.confidence_score, 5))),
                    alert_level=pf.alert_level.value,
                    confirmation_status=pf.confirmation_status.value,
                    provenance=pf.provenance.model_dump(mode="json"),
                    conflicts=[c.model_dump(mode="json") for c in pf.conflicts],
                    reason=pf.reason,
                )
                session.add(f_row)
                session.flush()
                if pf.field_path == target_field_path:
                    new_target_row = f_row

                for ev in pf.evidence:
                    if ev.artifact_id is None:
                        continue
                    try:
                        art_uuid = uuid.UUID(ev.artifact_id)
                        doc_uuid = uuid.UUID(ev.doc_id)
                    except ValueError:
                        continue
                    if session.get(ParseArtifactModel, art_uuid) is None:
                        continue
                    session.add(
                        FieldEvidenceModel(
                            profile_field_id=f_row.id,
                            artifact_id=art_uuid,
                            doc_id=doc_uuid,
                            page=ev.page,
                            element_id=ev.element_id,
                            evidence_snippet=ev.evidence_snippet,
                            bbox=list(ev.bbox) if ev.bbox else None,
                            match_method=(ev.match_method or MatchMethod.EXACT).value,
                        )
                    )

            corr_field_row = old_target_row or new_target_row
            assert corr_field_row is not None
            corr_row = HumanCorrectionModel(
                actor_id=subject.user_uuid,
                profile_field_id=corr_field_row.id,
                old_value=corr_res.old_value,
                new_value=corr_res.new_value,
                evidence=[ev.model_dump(mode="json") for ev in payload.evidence],
                reason=payload.reason,
                result_version_id=new_ver.id,
                review_status="PENDING",
            )
            session.add(corr_row)
            session.flush()

            company_row.active_profile_version_id = new_ver.id
            company_row.revision += 1

            self._audit_repo.append(
                session,
                request_id=request_id,
                actor_id=subject.user_uuid,
                action=AuditAction.PROFILE_CORRECTED.value,
                resource_type="company_profile_version",
                resource_id=new_ver.id,
                company_id=company_uuid,
                sensitivity_level=corr_res.new_profile.sensitivity_level.value,
                decision="ALLOW",
                context={
                    "old_version_id": str(base_ver_uuid),
                    "new_version_no": new_ver.version_no,
                    "field_path": target_field_path,
                    "changed_paths": corr_res.changed_paths,
                },
            )

            resp_data = CreateProfileCorrectionResponse(
                correction_id=str(corr_row.id),
                profile_version_id=str(new_ver.id),
                version_no=new_ver.version_no,
                changed_paths=corr_res.changed_paths,
                revision=company_row.revision,
            )
            self._idempotency.complete(
                session,
                record_id=lookup.record_id,
                resource_id=new_ver.id,
                response_status=201,
                response_ref=resp_data.model_dump(mode="json"),
            )
            return FillingServiceResult(
                data=resp_data,
                status_code=201,
                etag=format_etag(company_row.revision),
            )

    # ------------------------------------------------------------------
    # 13. Server-side per-page raster preview & dual-track audit
    # ------------------------------------------------------------------

    def _ensure_preview_role(
        self,
        session: Session,
        *,
        subject: AuthenticatedSubject,
        request_id: uuid.UUID,
        resource_type: str,
        resource_uuid: uuid.UUID,
    ) -> None:
        """Deny callers lacking COMPANY_DATA_READ (e.g. ADMIN) with 403 AUTH_FORBIDDEN."""
        probe = authorize(
            subject.actor,
            AccessContext(
                permission=Permission.COMPANY_DATA_READ,
                resource_id=str(resource_uuid),
                mask_unauthorized_as_not_found=True,
            ),
        )
        if probe.reason_code in (
            "PERMISSION_DENIED",
            "NO_ACTIVE_ROLE_GRANTS",
            "USER_DISABLED",
            "SERVICE_ACCOUNT_INTERACTIVE_FORBIDDEN",
        ):
            self._audit_repo.append(
                session,
                request_id=request_id,
                actor_id=subject.user_uuid,
                action=AuditAction.PREVIEW_PAGE_VIEW.value,
                resource_type=resource_type,
                resource_id=resource_uuid,
                decision="DENY",
                reason_code=probe.reason_code,
                context={"permission": Permission.COMPANY_DATA_READ.value},
            )
            session.commit()
            raise ApdContractError(
                probe.error_code or ErrorCode.AUTH_FORBIDDEN,
                f"Authorization denied: {probe.reason_code}",
            )

    def _load_fill_preview_target(
        self,
        *,
        subject: AuthenticatedSubject,
        request_id: uuid.UUID,
        task_id: str,
    ) -> tuple[
        uuid.UUID,
        uuid.UUID | None,
        SensitivityLevel,
        TaskStatus,
        bool,
        SourceRef,
    ]:
        task_uuid = _parse_uuid(task_id, field_name="task_id")
        with session_scope(self._session_factory) as session:
            self._ensure_preview_role(
                session,
                subject=subject,
                request_id=request_id,
                resource_type="fill_task",
                resource_uuid=task_uuid,
            )
            task_row, fill_row, batch = self._authorize_fill_task_read(
                session,
                subject=subject,
                request_id=request_id,
                task_uuid=task_uuid,
                permission=Permission.COMPANY_DATA_READ,
                audit_action=AuditAction.PREVIEW_PAGE_VIEW.value,
            )
            if task_row.status not in (
                TaskStatus.SUCCEEDED.value,
                TaskStatus.PARTIAL_SUCCESS.value,
            ):
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Only completed fill tasks may be previewed",
                )
            rc_failed = (
                int((fill_row.render_check or {}).get("failed_count", 0))
                if fill_row.render_check
                else 0
            )
            if fill_row.pdf_object_id is None or rc_failed > 0:
                raise ApdContractError(
                    ErrorCode.PDF_VERIFY_FAILED,
                    "No verified PDF artifact is available for preview",
                )
            if not is_download_binding_valid(session, fill_task_id=task_uuid):
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Preview revoked due to company rebind or merge",
                )

            pdf_obj = session.get(ObjectModel, fill_row.pdf_object_id)
            if pdf_obj is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "PDF object not found")

            sensitivity = SensitivityLevel(fill_row.sensitivity_level)
            effective_company = task_row.company_id or batch.company_id
            pdf_ref = SourceRef(
                object_id=str(pdf_obj.id),
                version_id=pdf_obj.version_id,
                sha256=bytes32_to_hex(pdf_obj.sha256),
                media_type=pdf_obj.media_type,
                sensitivity_level=sensitivity,
                company_id=str(effective_company) if effective_company else None,
                size_bytes=pdf_obj.size_bytes,
            )
            return (
                task_uuid,
                effective_company,
                sensitivity,
                TaskStatus(task_row.status),
                bool(fill_row.has_red_alerts),
                pdf_ref,
            )

    def _load_document_preview_target(
        self,
        *,
        subject: AuthenticatedSubject,
        request_id: uuid.UUID,
        doc_id: str,
    ) -> tuple[
        uuid.UUID,
        uuid.UUID,
        uuid.UUID | None,
        SensitivityLevel,
        str,
        SourceRef,
    ]:
        doc_uuid = _parse_uuid(doc_id, field_name="doc_id")
        with session_scope(self._session_factory) as session:
            self._ensure_preview_role(
                session,
                subject=subject,
                request_id=request_id,
                resource_type="document",
                resource_uuid=doc_uuid,
            )
            doc = session.get(DocumentModel, doc_uuid)
            if doc is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Document not found")
            batch = session.get(UploadBatchModel, doc.batch_id)
            if batch is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Batch not found")

            sensitivity = SensitivityLevel(batch.sensitivity_level)
            self._require_access(
                session,
                subject=subject,
                request_id=request_id,
                permission=Permission.COMPANY_DATA_READ,
                audit_action=AuditAction.PREVIEW_PAGE_VIEW.value,
                resource_type="document",
                resource_uuid=doc.id,
                company_uuid=batch.company_id,
                batch_uuid=batch.id if batch.company_id is None else None,
                uploaded_by_uuid=batch.uploaded_by if batch.company_id is None else None,
                sensitivity=sensitivity,
                mask_as_not_found=True,
            )

            if (
                doc.upload_status != DocumentUploadStatus.READY.value
                or doc.object_id is None
            ):
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Document upload is not READY for preview",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.DOCUMENT,
                            ref_id=str(doc.id),
                            code=ErrorCode.TASK_STATE_CONFLICT,
                            retryable=False,
                        )
                    ],
                )
            src_obj = session.get(ObjectModel, doc.object_id)
            if src_obj is None:
                raise ApdContractError(
                    ErrorCode.RESOURCE_NOT_FOUND,
                    "Document source object not found",
                )

            src_ref = SourceRef(
                object_id=str(src_obj.id),
                version_id=src_obj.version_id,
                sha256=bytes32_to_hex(src_obj.sha256),
                media_type=doc.media_type,
                sensitivity_level=sensitivity,
                doc_id=str(doc.id),
                batch_id=str(batch.id),
                company_id=str(batch.company_id) if batch.company_id else None,
                size_bytes=src_obj.size_bytes,
            )
            return (
                doc.id,
                batch.id,
                batch.company_id,
                sensitivity,
                doc.media_type,
                src_ref,
            )

    def get_fill_task_preview(
        self,
        *,
        subject: AuthenticatedSubject,
        request_id: uuid.UUID,
        task_id: str,
    ) -> FillingServiceResult[FillTaskPreviewMetaResponse]:
        """Return preview page metadata for a completed filled PDF."""
        (
            task_uuid,
            _company_uuid,
            sensitivity,
            task_status,
            has_red_alerts,
            pdf_ref,
        ) = self._load_fill_preview_target(
            subject=subject,
            request_id=request_id,
            task_id=task_id,
        )
        pdf_bytes = self._object_store.open_version(pdf_ref)
        inspected = inspect_preview_metadata(
            pdf_bytes,
            media_type="application/pdf",
            resource_id=str(task_uuid),
            sensitivity=sensitivity,
            default_dpi=DEFAULT_PREVIEW_DPI,
        )
        data = FillTaskPreviewMetaResponse(
            task_id=str(task_uuid),
            status=task_status,
            pdf_available=True,
            has_red_alerts=has_red_alerts,
            media_type="application/pdf",
            render_mode=inspected.render_mode,
            page_count=inspected.page_count or 1,
            pages=[
                PreviewPageDimension(page=p.page, width=p.width, height=p.height)
                for p in inspected.pages
            ],
            supported_formats=list(SUPPORTED_PREVIEW_FORMATS),
            default_dpi=DEFAULT_PREVIEW_DPI,
            max_dpi=MAX_PREVIEW_DPI,
        )
        return FillingServiceResult(data=data, status_code=200)

    def render_fill_task_preview_page(
        self,
        *,
        subject: AuthenticatedSubject,
        request_id: uuid.UUID,
        task_id: str,
        page: int,
        dpi: int = DEFAULT_PREVIEW_DPI,
        fmt: str = "png",
    ) -> PreviewPageStreamResult:
        """Render a watermarked single-page raster preview for a filled PDF and record audit."""
        eff_dpi, eff_fmt = validate_preview_params(page=page, dpi=dpi, fmt=fmt)
        (
            task_uuid,
            company_uuid,
            sensitivity,
            _task_status,
            has_red_alerts,
            pdf_ref,
        ) = self._load_fill_preview_target(
            subject=subject,
            request_id=request_id,
            task_id=task_id,
        )
        pdf_bytes = self._object_store.open_version(pdf_ref)
        rendered = render_preview_page(
            pdf_bytes,
            media_type="application/pdf",
            resource_id=f"fill:{task_uuid}",
            sensitivity=sensitivity,
            user_label=subject.principal.subject,
            page=page,
            dpi=eff_dpi,
            fmt=eff_fmt,
        )
        with session_scope(self._session_factory) as session:
            self._audit_repo.append(
                session,
                request_id=request_id,
                actor_id=subject.user_uuid,
                action=AuditAction.PREVIEW_PAGE_VIEW.value,
                resource_type="fill_task",
                resource_id=task_uuid,
                company_id=company_uuid,
                sensitivity_level=sensitivity.value,
                decision="ALLOW",
                reason_code="PREVIEW_PAGE_VIEW",
                context={
                    "audit_track": "PREVIEW_PAGE_VIEW",
                    "risk_tier": "LOW",
                    "object_id": pdf_ref.object_id,
                    "page": rendered.page,
                    "page_count": rendered.page_count,
                    "dpi": eff_dpi,
                    "format": eff_fmt,
                    "render_mode": rendered.render_mode,
                    "has_red_alerts": has_red_alerts,
                },
            )
        return PreviewPageStreamResult(
            image_bytes=rendered.image_bytes,
            media_type=rendered.media_type,
            page=rendered.page,
            page_count=rendered.page_count,
            width=rendered.width,
            height=rendered.height,
            render_mode=rendered.render_mode,
            has_red_alerts=has_red_alerts,
        )

    def get_document_preview(
        self,
        *,
        subject: AuthenticatedSubject,
        request_id: uuid.UUID,
        doc_id: str,
    ) -> FillingServiceResult[DocumentPreviewMetaResponse]:
        """Return preview capability and page metadata for an uploaded source document."""
        doc_uuid, batch_uuid, _company_uuid, sensitivity, media_type, src_ref = (
            self._load_document_preview_target(
                subject=subject,
                request_id=request_id,
                doc_id=doc_id,
            )
        )
        raw_bytes = self._object_store.open_version(src_ref)
        inspected = inspect_preview_metadata(
            raw_bytes,
            media_type=media_type,
            resource_id=str(doc_uuid),
            sensitivity=sensitivity,
            default_dpi=DEFAULT_PREVIEW_DPI,
        )
        data = DocumentPreviewMetaResponse(
            doc_id=str(doc_uuid),
            batch_id=str(batch_uuid),
            media_type=media_type,
            sensitivity_level=sensitivity,
            preview_supported=inspected.preview_supported,
            render_mode=inspected.render_mode,
            page_count=inspected.page_count,
            pages=[
                PreviewPageDimension(page=p.page, width=p.width, height=p.height)
                for p in inspected.pages
            ],
            unsupported_reason=inspected.unsupported_reason,
            supported_formats=list(SUPPORTED_PREVIEW_FORMATS),
            default_dpi=DEFAULT_PREVIEW_DPI,
            max_dpi=MAX_PREVIEW_DPI,
        )
        return FillingServiceResult(data=data, status_code=200)

    def render_document_preview_page(
        self,
        *,
        subject: AuthenticatedSubject,
        request_id: uuid.UUID,
        doc_id: str,
        page: int,
        dpi: int = DEFAULT_PREVIEW_DPI,
        fmt: str = "png",
    ) -> PreviewPageStreamResult:
        """Render a watermarked single-page raster preview for an uploaded document."""
        eff_dpi, eff_fmt = validate_preview_params(page=page, dpi=dpi, fmt=fmt)
        doc_uuid, _batch_uuid, company_uuid, sensitivity, media_type, src_ref = (
            self._load_document_preview_target(
                subject=subject,
                request_id=request_id,
                doc_id=doc_id,
            )
        )
        raw_bytes = self._object_store.open_version(src_ref)
        rendered = render_preview_page(
            raw_bytes,
            media_type=media_type,
            resource_id=f"doc:{doc_uuid}",
            sensitivity=sensitivity,
            user_label=subject.principal.subject,
            page=page,
            dpi=eff_dpi,
            fmt=eff_fmt,
        )
        with session_scope(self._session_factory) as session:
            self._audit_repo.append(
                session,
                request_id=request_id,
                actor_id=subject.user_uuid,
                action=AuditAction.PREVIEW_PAGE_VIEW.value,
                resource_type="document",
                resource_id=doc_uuid,
                company_id=company_uuid,
                sensitivity_level=sensitivity.value,
                decision="ALLOW",
                reason_code="PREVIEW_PAGE_VIEW",
                context={
                    "audit_track": "PREVIEW_PAGE_VIEW",
                    "risk_tier": "LOW",
                    "object_id": src_ref.object_id,
                    "media_type": media_type,
                    "page": rendered.page,
                    "page_count": rendered.page_count,
                    "dpi": eff_dpi,
                    "format": eff_fmt,
                    "render_mode": rendered.render_mode,
                },
            )
        return PreviewPageStreamResult(
            image_bytes=rendered.image_bytes,
            media_type=rendered.media_type,
            page=rendered.page,
            page_count=rendered.page_count,
            width=rendered.width,
            height=rendered.height,
            render_mode=rendered.render_mode,
        )
