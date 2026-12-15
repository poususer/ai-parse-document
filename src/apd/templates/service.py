"""Transactional template service implementing all 7 API §4.1 routes."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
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
    ApdContractError,
    AuditAction,
    DefaultRuleSpec,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    MappingStatus,
    ObjectPurpose,
    ObjectStore,
    SensitivityLevel,
    SourceRef,
    SseEventType,
    StageChangedEventData,
    StorageBucket,
    TaskEvent,
    TaskKind,
    TaskStage,
    TaskStatus,
    TemplateMode,
    TemplateStatus,
    WidgetSpec,
    resolve_sort_spec,
)
from apd.policy import AccessContext, Permission, scan_credentials
from apd.storage import (
    AuditLogRepository,
    OutboxDispatcher,
    PostgresAdvisoryLockManager,
    PostgresTaskStore,
    SeedRepository,
    StorageSettings,
    build_template_source_key,
    bytes32_to_hex,
    hex_to_bytes32,
    session_scope,
    sha256_bytes,
    sha256_hex,
)
from apd.storage.models import (
    FieldDefinitionModel,
    FormTemplateModel,
    HumanCorrectionModel,
    RuleSetModel,
    TaskEventModel,
    TaskModel,
    TemplateFieldModel,
    TemplateImportModel,
    TemplateMappingModel,
)
from apd.templates.runner import ensure_field_definition
from apd.templates.schemas import (
    PatchTemplateFieldRequest,
    PatchTemplateFieldResponse,
    PublishTemplateRequest,
    PublishTemplateResponse,
    TemplateCorrectionRequest,
    TemplateCorrectionResponse,
    TemplateDetailResponse,
    TemplateFieldItem,
    TemplateImportResponse,
    TemplateListItem,
    validate_template_mapping_payload,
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


@dataclass(frozen=True)
class TemplateServiceResult[T]:
    """Service result carrying response payload, optional ETag, and optional Location."""

    data: T
    status_code: int = 200
    etag: str | None = None
    location: str | None = None


class TemplateService:
    """Implements API §4.1 (7 template management & mapping routes)."""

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

    def _can_manage_templates(self, subject: AuthenticatedSubject) -> bool:
        return Permission.TEMPLATE_MANAGE.value in set(subject.principal.permissions)

    def _require_template_manage(
        self,
        session: Session,
        *,
        subject: AuthenticatedSubject,
        request_id: uuid.UUID,
        action: str,
        resource_uuid: uuid.UUID | None = None,
    ) -> None:
        # Lightweight auth container check via authorize_and_audit helper
        from apd.policy import authorize

        decision = authorize(
            subject.actor,
            AccessContext(
                permission=Permission.TEMPLATE_MANAGE,
                resource_id=str(resource_uuid) if resource_uuid else None,
                mask_unauthorized_as_not_found=False,
            ),
        )
        if not decision.allowed:
            self._audit_repo.append(
                session,
                request_id=request_id,
                actor_id=subject.user_uuid,
                action=action,
                resource_type="form_template",
                resource_id=resource_uuid,
                decision="DENY",
                reason_code=decision.reason_code,
                context={"permission": Permission.TEMPLATE_MANAGE.value},
            )
            session.commit()
            raise ApdContractError(
                decision.error_code or ErrorCode.AUTH_FORBIDDEN,
                f"Authorization denied: {decision.reason_code}",
            )

    def _require_template_read(
        self,
        session: Session,
        *,
        subject: AuthenticatedSubject,
        request_id: uuid.UUID,
        tpl: FormTemplateModel | None,
    ) -> FormTemplateModel:
        if tpl is None:
            raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Template not found")
        if self._can_manage_templates(subject):
            return tpl
        from apd.policy import authorize

        list_decision = authorize(
            subject.actor,
            AccessContext(
                permission=Permission.TEMPLATE_LIST_PUBLISHED,
                resource_id=str(tpl.id),
                mask_unauthorized_as_not_found=True,
            ),
        )
        if not list_decision.allowed or tpl.status != TemplateStatus.PUBLISHED.value:
            # Non-admin cannot probe non-published template IDs (API §2.2)
            raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Template not found")
        return tpl

    # ------------------------------------------------------------------
    # 1. POST /templates
    # ------------------------------------------------------------------

    def upload_template(
        self,
        *,
        subject: AuthenticatedSubject,
        request_id: uuid.UUID,
        idempotency_key: str | None,
        template_key: str,
        sha256: str,
        file_bytes: bytes,
        filename: str,
        content_type: str | None,
        parent_id: str | None = None,
    ) -> TemplateServiceResult[TemplateImportResponse]:
        """Upload a blank PDF template and enqueue an asynchronous TEMPLATE_IMPORT task."""
        idem_key = self._idempotency.require_key(idempotency_key)
        clean_key = template_key.strip()
        if not clean_key:
            raise ApdContractError(ErrorCode.REQ_INVALID, "template_key must not be empty")
        if scan_credentials(clean_key).has_credentials:
            raise ApdContractError(
                ErrorCode.POLICY_EGRESS_DENIED,
                "Credential pattern forbidden in template_key",
            )
        declared_sha = sha256.strip().lower()
        if len(declared_sha) != 64 or any(c not in "0123456789abcdef" for c in declared_sha):
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                "sha256 must be a 64-character lowercase hex digest",
            )
        parent_uuid = _parse_uuid(parent_id, field_name="parent_id") if parent_id else None

        now = datetime.now(UTC)
        if len(file_bytes) == 0:
            raise ApdContractError(ErrorCode.UPLOAD_FORMAT, "Template file is empty")
        if len(file_bytes) > self._settings.max_template_bytes:
            raise ApdContractError(
                ErrorCode.UPLOAD_LIMIT,
                f"Template exceeds max_template_bytes ({self._settings.max_template_bytes})",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.REQUEST,
                        ref_id="file",
                        code=ErrorCode.UPLOAD_LIMIT,
                        retryable=False,
                    )
                ],
            )
        if not file_bytes.lstrip().startswith(b"%PDF"):
            raise ApdContractError(
                ErrorCode.UPLOAD_FORMAT,
                "Only blank PDF files are accepted for templates",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.REQUEST,
                        ref_id=filename or "file",
                        code=ErrorCode.UPLOAD_FORMAT,
                        retryable=False,
                    )
                ],
            )
        if content_type and content_type.strip().lower() not in {
            "application/pdf",
            "application/octet-stream",
        }:
            raise ApdContractError(
                ErrorCode.UPLOAD_FORMAT,
                f"Unsupported template media_type: {content_type!r}",
            )

        actual_sha = sha256_hex(file_bytes)
        if actual_sha != declared_sha:
            raise ApdContractError(
                ErrorCode.UPLOAD_CHECKSUM,
                "Template file SHA-256 does not match declared sha256",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.REQUEST,
                        ref_id="sha256",
                        code=ErrorCode.UPLOAD_CHECKSUM,
                        retryable=False,
                    )
                ],
            )

        req_digest = self._idempotency.compute_request_digest(
            payload={
                "template_key": clean_key,
                "sha256": declared_sha,
                "parent_id": str(parent_uuid) if parent_uuid else None,
            }
        )

        # Pre-allocate IDs and put verified blank PDF object before transaction commit
        template_uuid = uuid.uuid4()
        task_uuid = uuid.uuid4()
        obj_uuid = uuid.uuid4()

        with session_scope(self._session_factory) as session:
            self._require_template_manage(
                session,
                subject=subject,
                request_id=request_id,
                action="TEMPLATE_IMPORT_REQUEST",
            )
            lookup = self._idempotency.begin_or_replay(
                session,
                user_id=subject.user_uuid,
                method="POST",
                actual_path="/api/v1/templates",
                idempotency_key=idem_key,
                request_digest=req_digest,
            )
            if lookup.outcome == "REPLAY":
                ref = lookup.response_ref or {}
                replay_data = TemplateImportResponse.model_validate(ref)
                return TemplateServiceResult(
                    data=replay_data,
                    status_code=lookup.response_status or 202,
                    location=f"/api/v1/tasks/{replay_data.task_id}",
                )

            if parent_uuid is not None:
                parent_row = session.get(FormTemplateModel, parent_uuid)
                if parent_row is None:
                    raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "parent_id not found")
                if parent_row.template_key != clean_key:
                    raise ApdContractError(
                        ErrorCode.REQ_INVALID,
                        "parent_id belongs to a different template_key",
                    )

            self._lock_manager.xact_lock(session, f"template_key:{clean_key}")
            max_ver = session.execute(
                sa.select(sa.func.coalesce(sa.func.max(FormTemplateModel.version_no), 0)).where(
                    FormTemplateModel.template_key == clean_key
                )
            ).scalar_one()
            next_version = int(max_ver) + 1

            SeedRepository().ensure_rule_set(
                session,
                rule_version="rules@1",
                definitions={"cbp_importer_suffix": "00"},
                published_at=now,
            )

            source_ref = SourceRef(
                object_id=str(obj_uuid),
                version_id="pending",
                sha256=actual_sha,
                media_type="application/pdf",
                sensitivity_level=SensitivityLevel.NON_SENSITIVE,
                size_bytes=len(file_bytes),
            )
            put_kwargs: dict[str, Any] = {}
            if hasattr(self._object_store, "ensure_buckets"):
                put_kwargs = {
                    "bucket": StorageBucket.TEMPLATE_ASSETS,
                    "object_key": build_template_source_key(
                        template_id=str(template_uuid),
                        sha256=actual_sha,
                    ),
                    "purpose": ObjectPurpose.TEMPLATE_SOURCE,
                }
            stored_ref = self._object_store.put_verified(
                source_ref,
                file_bytes,
                expected_sha256=actual_sha,
                **put_kwargs,
            )

            tpl_row = FormTemplateModel(
                id=template_uuid,
                template_key=clean_key,
                version_no=next_version,
                parent_id=parent_uuid,
                object_id=uuid.UUID(stored_ref.object_id),
                mode=TemplateMode.ACROFORM.value,
                status=TemplateStatus.DRAFT.value,
                page_count=None,
                schema_version="profile.v1",
                rule_version="rules@1",
                font_policy={"allow_cjk": False, "cjk_allowed_fields": []},
                mapping_hash=None,
                created_by=subject.user_uuid,
                revision=1,
            )
            session.add(tpl_row)
            session.flush()

            task_id_str = str(task_uuid)
            task_row = TaskModel(
                id=task_uuid,
                kind=TaskKind.TEMPLATE_IMPORT.value,
                company_id=None,
                created_by=subject.user_uuid,
                status=TaskStatus.QUEUED.value,
                stage=TaskStage.VALIDATE.value,
                completed_units=0,
                total_units=0,
                revision=0,
                attempt=0,
                next_attempt_at=now,
                snapshot={
                    "template_id": str(template_uuid),
                    "template_key": clean_key,
                    "version_no": next_version,
                },
            )
            session.add(task_row)
            session.flush()

            session.add(
                TemplateImportModel(
                    task_id=task_uuid,
                    template_id=template_uuid,
                    source_hash=hex_to_bytes32(actual_sha),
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
                    total_units=0,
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

            resp_data = TemplateImportResponse(
                template_id=str(template_uuid),
                task_id=task_id_str,
                status=TaskStatus.QUEUED.value,
            )
            self._idempotency.complete(
                session,
                record_id=lookup.record_id,
                resource_id=template_uuid,
                response_status=202,
                response_ref=resp_data.model_dump(mode="json"),
            )

        if self._outbox_dispatcher is not None:
            self._outbox_dispatcher.dispatch_task(
                task_id=str(task_uuid),
                attempt=0,
                queue="templates",
            )

        return TemplateServiceResult(
            data=resp_data,
            status_code=202,
            location=f"/api/v1/tasks/{task_uuid}",
        )

    # ------------------------------------------------------------------
    # 2. GET /templates
    # ------------------------------------------------------------------

    def list_templates(
        self,
        *,
        subject: AuthenticatedSubject,
        request_id: uuid.UUID,
        status: str | None = None,
        template_key: str | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
        sort: str | None = None,
        cursor: str | None = None,
        limit: int = 20,
    ) -> tuple[list[TemplateListItem], dict[str, Any]]:
        """List templates with role visibility enforcement and signed cursor pagination."""
        if limit < 1 or limit > 100:
            raise ApdContractError(ErrorCode.REQ_INVALID, "limit must be between 1 and 100")

        sort_field, descending = resolve_sort_spec("/templates", sort)
        parsed_status: TemplateStatus | None = None
        if status is not None:
            try:
                parsed_status = TemplateStatus(status)
            except ValueError as exc:
                raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid status filter") from exc

        dt_from = parse_iso_datetime(created_from, param_name="created_from")
        dt_to = parse_iso_datetime(created_to, param_name="created_to")

        is_admin = self._can_manage_templates(subject)
        if not is_admin:
            from apd.policy import authorize

            if not authorize(
                subject.actor,
                AccessContext(permission=Permission.TEMPLATE_LIST_PUBLISHED),
            ).allowed:
                raise ApdContractError(ErrorCode.AUTH_FORBIDDEN, "Missing template list permission")
            if parsed_status is not None and parsed_status != TemplateStatus.PUBLISHED:
                raise ApdContractError(
                    ErrorCode.AUTH_FORBIDDEN,
                    "Only ADMIN may filter non-published templates",
                )
            effective_status: str | None = TemplateStatus.PUBLISHED.value
        else:
            effective_status = parsed_status.value if parsed_status else None

        filters: dict[str, Any] = {
            "status": effective_status,
            "template_key": template_key,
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
            stmt = sa.select(FormTemplateModel)
            if effective_status is not None:
                stmt = stmt.where(FormTemplateModel.status == effective_status)
            if template_key is not None:
                stmt = stmt.where(FormTemplateModel.template_key == template_key)
            if dt_from is not None:
                stmt = stmt.where(FormTemplateModel.created_at >= dt_from)
            if dt_to is not None:
                stmt = stmt.where(FormTemplateModel.created_at < dt_to)

            if sort_field == "template_key":
                primary_col: Any = FormTemplateModel.template_key
            elif sort_field == "version_no":
                primary_col = FormTemplateModel.version_no
            else:
                primary_col = FormTemplateModel.created_at

            if cursor_tuple is not None:
                if len(cursor_tuple) != 2:
                    raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid template cursor")
                raw_primary, raw_tie = cursor_tuple
                if sort_field == "created_at":
                    last_primary: Any = datetime.fromisoformat(str(raw_primary))
                elif sort_field == "version_no":
                    last_primary = int(raw_primary)
                else:
                    last_primary = str(raw_primary)
                last_tie = _parse_uuid(str(raw_tie), field_name="cursor_id")
                if descending:
                    stmt = stmt.where(
                        sa.or_(
                            primary_col < last_primary,
                            sa.and_(primary_col == last_primary, FormTemplateModel.id < last_tie),
                        )
                    )
                else:
                    stmt = stmt.where(
                        sa.or_(
                            primary_col > last_primary,
                            sa.and_(primary_col == last_primary, FormTemplateModel.id > last_tie),
                        )
                    )

            order_primary = primary_col.desc() if descending else primary_col.asc()
            order_tie = FormTemplateModel.id.desc() if descending else FormTemplateModel.id.asc()
            rows = (
                session.execute(stmt.order_by(order_primary, order_tie).limit(limit + 1))
                .scalars()
                .all()
            )

            has_more = len(rows) > limit
            page_rows = rows[:limit]
            tpl_ids = [r.id for r in page_rows]
            counts: dict[uuid.UUID, int] = {}
            if tpl_ids:
                for tid, cnt in session.execute(
                    sa.select(TemplateFieldModel.template_id, sa.func.count(TemplateFieldModel.id))
                    .where(TemplateFieldModel.template_id.in_(tpl_ids))
                    .group_by(TemplateFieldModel.template_id)
                ).all():
                    counts[tid] = int(cnt)

            items = [
                TemplateListItem(
                    template_id=str(r.id),
                    template_key=r.template_key,
                    version_no=r.version_no,
                    mode=TemplateMode(r.mode),
                    status=TemplateStatus(r.status),
                    page_count=r.page_count,
                    field_count=counts.get(r.id, 0),
                    revision=r.revision,
                    created_at=r.created_at,
                )
                for r in page_rows
            ]

            next_cursor: str | None = None
            if has_more and page_rows:
                last = page_rows[-1]
                if sort_field == "template_key":
                    last_val: Any = last.template_key
                elif sort_field == "version_no":
                    last_val = last.version_no
                else:
                    last_val = last.created_at.isoformat()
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
    # 3. GET /templates/{template_id}
    # ------------------------------------------------------------------

    def get_template(
        self,
        *,
        subject: AuthenticatedSubject,
        request_id: uuid.UUID,
        template_id: str,
    ) -> TemplateServiceResult[TemplateDetailResponse]:
        """Get template metadata and strong ETag."""
        tpl_uuid = _parse_uuid(template_id, field_name="template_id")
        with session_scope(self._session_factory) as session:
            tpl = self._require_template_read(
                session,
                subject=subject,
                request_id=request_id,
                tpl=session.get(FormTemplateModel, tpl_uuid),
            )
            field_count = int(
                session.execute(
                    sa.select(sa.func.count(TemplateFieldModel.id)).where(
                        TemplateFieldModel.template_id == tpl.id
                    )
                ).scalar_one()
            )
            data = TemplateDetailResponse(
                template_id=str(tpl.id),
                template_key=tpl.template_key,
                version_no=tpl.version_no,
                parent_id=str(tpl.parent_id) if tpl.parent_id else None,
                status=TemplateStatus(tpl.status),
                mode=TemplateMode(tpl.mode),
                page_count=tpl.page_count,
                field_count=field_count,
                schema_version=tpl.schema_version,
                rule_version=tpl.rule_version,
                mapping_hash=bytes32_to_hex(tpl.mapping_hash) if tpl.mapping_hash else None,
                font_policy=dict(tpl.font_policy or {}),
                revision=tpl.revision,
            )
            return TemplateServiceResult(data=data, etag=format_etag(tpl.revision))

    # ------------------------------------------------------------------
    # 4. GET /templates/{template_id}/fields
    # ------------------------------------------------------------------

    def list_template_fields(
        self,
        *,
        subject: AuthenticatedSubject,
        request_id: uuid.UUID,
        template_id: str,
        mapping_status: str | None = None,
        page: int | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
        sort: str | None = None,
        cursor: str | None = None,
        limit: int = 20,
    ) -> tuple[list[TemplateFieldItem], dict[str, Any]]:
        """List inspected fields and mappings for a template version."""
        if limit < 1 or limit > 100:
            raise ApdContractError(ErrorCode.REQ_INVALID, "limit must be between 1 and 100")

        tpl_uuid = _parse_uuid(template_id, field_name="template_id")
        sort_field, descending = resolve_sort_spec("/templates/{template_id}/fields", sort)

        parsed_ms: MappingStatus | None = None
        if mapping_status is not None:
            try:
                parsed_ms = MappingStatus(mapping_status)
            except ValueError as exc:
                raise ApdContractError(
                    ErrorCode.REQ_INVALID, "Invalid mapping_status filter"
                ) from exc
        if page is not None and page < 1:
            raise ApdContractError(ErrorCode.REQ_INVALID, "page filter must be >= 1")

        dt_from = parse_iso_datetime(created_from, param_name="created_from")
        dt_to = parse_iso_datetime(created_to, param_name="created_to")

        filters: dict[str, Any] = {
            "template_id": str(tpl_uuid),
            "mapping_status": parsed_ms.value if parsed_ms else None,
            "page": page,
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
            self._require_template_read(
                session,
                subject=subject,
                request_id=request_id,
                tpl=session.get(FormTemplateModel, tpl_uuid),
            )
            stmt = sa.select(TemplateFieldModel).where(TemplateFieldModel.template_id == tpl_uuid)
            if parsed_ms is not None:
                stmt = stmt.where(TemplateFieldModel.mapping_status == parsed_ms.value)
            if page is not None:
                stmt = stmt.where(TemplateFieldModel.page == page)
            if dt_from is not None:
                stmt = stmt.where(TemplateFieldModel.created_at >= dt_from)
            if dt_to is not None:
                stmt = stmt.where(TemplateFieldModel.created_at < dt_to)

            if sort_field == "field_id":
                primary_col: Any = TemplateFieldModel.field_id
            elif sort_field == "created_at":
                primary_col = TemplateFieldModel.created_at
            else:
                primary_col = TemplateFieldModel.page

            if cursor_tuple is not None:
                if len(cursor_tuple) != 2:
                    raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid template field cursor")
                raw_primary, raw_tie = cursor_tuple
                if sort_field == "created_at":
                    last_primary: Any = datetime.fromisoformat(str(raw_primary))
                elif sort_field == "page":
                    last_primary = int(raw_primary)
                else:
                    last_primary = str(raw_primary)
                last_tie = _parse_uuid(str(raw_tie), field_name="cursor_id")
                if descending:
                    stmt = stmt.where(
                        sa.or_(
                            primary_col < last_primary,
                            sa.and_(primary_col == last_primary, TemplateFieldModel.id < last_tie),
                        )
                    )
                else:
                    stmt = stmt.where(
                        sa.or_(
                            primary_col > last_primary,
                            sa.and_(primary_col == last_primary, TemplateFieldModel.id > last_tie),
                        )
                    )

            order_primary = primary_col.desc() if descending else primary_col.asc()
            order_tie = TemplateFieldModel.id.desc() if descending else TemplateFieldModel.id.asc()
            rows = (
                session.execute(stmt.order_by(order_primary, order_tie).limit(limit + 1))
                .scalars()
                .all()
            )

            has_more = len(rows) > limit
            page_rows = rows[:limit]
            tf_ids = [r.id for r in page_rows]
            mappings_by_tf: dict[uuid.UUID, list[tuple[TemplateMappingModel, str | None]]] = {}
            if tf_ids:
                for m_row, f_path in session.execute(
                    sa.select(TemplateMappingModel, FieldDefinitionModel.field_path)
                    .outerjoin(
                        FieldDefinitionModel,
                        TemplateMappingModel.definition_id == FieldDefinitionModel.id,
                    )
                    .where(TemplateMappingModel.template_field_id.in_(tf_ids))
                    .order_by(TemplateMappingModel.position.asc())
                ).all():
                    mappings_by_tf.setdefault(m_row.template_field_id, []).append((m_row, f_path))

            items: list[TemplateFieldItem] = []
            for r in page_rows:
                m_list = mappings_by_tf.get(r.id, [])
                field_paths = [fp for _, fp in m_list if fp is not None]
                primary_m = m_list[0][0] if m_list else None
                params = dict(primary_m.parameters) if primary_m else {}
                items.append(
                    TemplateFieldItem(
                        template_field_id=str(r.id),
                        field_id=r.field_id,
                        ft=r.ft,
                        tu=r.tu,
                        page=r.page,
                        rect=[float(c) for c in r.rect],
                        widgets=[WidgetSpec.model_validate(w) for w in (r.widgets or [])],
                        required=r.required,
                        constraints=dict(r.constraints or {}),
                        mapping_status=MappingStatus(r.mapping_status),
                        field_paths=field_paths,
                        transform_id=primary_m.transform_id if primary_m else None,
                        parameters=params,
                        default_rule=(
                            DefaultRuleSpec.model_validate(r.default_rule)
                            if r.default_rule is not None
                            else None
                        ),
                    )
                )

            next_cursor: str | None = None
            if has_more and page_rows:
                last = page_rows[-1]
                if sort_field == "field_id":
                    last_val: Any = last.field_id
                elif sort_field == "created_at":
                    last_val = last.created_at.isoformat()
                else:
                    last_val = last.page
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
    # 5. PATCH /templates/{template_id}/fields/{template_field_id}
    # ------------------------------------------------------------------

    def patch_template_field(
        self,
        *,
        subject: AuthenticatedSubject,
        request_id: uuid.UUID,
        template_id: str,
        template_field_id: str,
        if_match: str | None,
        idempotency_key: str | None,
        payload: PatchTemplateFieldRequest,
    ) -> TemplateServiceResult[PatchTemplateFieldResponse]:
        """Update field mappings/transforms/defaults on a DRAFT template with If-Match."""
        tpl_uuid = _parse_uuid(template_id, field_name="template_id")
        tf_uuid = _parse_uuid(template_field_id, field_name="template_field_id")
        idem_key = self._idempotency.require_key(idempotency_key)
        expected_rev = parse_if_match(if_match)

        req_digest = self._idempotency.compute_request_digest(
            payload=payload.model_dump(mode="json"),
            if_match=str(expected_rev),
        )
        route_path = f"/api/v1/templates/{tpl_uuid}/fields/{tf_uuid}"

        with session_scope(self._session_factory) as session:
            self._require_template_manage(
                session,
                subject=subject,
                request_id=request_id,
                action="TEMPLATE_FIELD_PATCH",
                resource_uuid=tpl_uuid,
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
                replay_data = PatchTemplateFieldResponse.model_validate(ref)
                return TemplateServiceResult(
                    data=replay_data,
                    status_code=lookup.response_status or 200,
                    etag=format_etag(replay_data.revision),
                )

            tpl = session.execute(
                sa.select(FormTemplateModel)
                .where(FormTemplateModel.id == tpl_uuid)
                .with_for_update()
            ).scalar_one_or_none()
            if tpl is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Template not found")
            if tpl.revision != expected_rev:
                raise ApdContractError(
                    ErrorCode.REQ_VERSION_CONFLICT,
                    "Template If-Match revision conflict",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.REQUEST,
                            ref_id=str(tpl.id),
                            code=ErrorCode.REQ_VERSION_CONFLICT,
                            retryable=False,
                        )
                    ],
                )
            if tpl.status != TemplateStatus.DRAFT.value:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Only DRAFT templates may be edited; use POST /corrections on PUBLISHED",
                )
            if tpl.mode == TemplateMode.COORDINATE_OVERLAY.value:
                raise ApdContractError(
                    ErrorCode.TEMPLATE_UNSUPPORTED,
                    "COORDINATE_OVERLAY templates cannot be mapped",
                )

            tf_row = session.execute(
                sa.select(TemplateFieldModel).where(
                    TemplateFieldModel.id == tf_uuid,
                    TemplateFieldModel.template_id == tpl_uuid,
                )
            ).scalar_one_or_none()
            if tf_row is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Template field not found")

            ad_hoc_spec = validate_template_mapping_payload(
                field_paths=list(payload.field_paths),
                transform_id=payload.transform_id,
                parameters=dict(payload.parameters),
                default_rule=payload.default_rule,
                mapping_status=payload.mapping_status,
                schema_version=tpl.schema_version,
            )

            self._replace_field_mappings(
                session,
                tf_row=tf_row,
                schema_version=tpl.schema_version,
                field_paths=list(payload.field_paths),
                transform_id=payload.transform_id,
                parameters=dict(payload.parameters),
                ad_hoc_spec=ad_hoc_spec,
                mapping_status=payload.mapping_status,
                default_rule=payload.default_rule,
                required=payload.required,
                mapping_source="ADMIN_EDIT",
            )

            tpl.revision += 1
            session.flush()

            resp_data = PatchTemplateFieldResponse(
                template_field_id=str(tf_row.id),
                mapping_status=MappingStatus(tf_row.mapping_status),
                revision=tpl.revision,
            )
            self._idempotency.complete(
                session,
                record_id=lookup.record_id,
                resource_id=tf_row.id,
                response_status=200,
                response_ref=resp_data.model_dump(mode="json"),
            )
            return TemplateServiceResult(
                data=resp_data,
                status_code=200,
                etag=format_etag(tpl.revision),
            )

    # ------------------------------------------------------------------
    # 6. POST /templates/{template_id}/corrections
    # ------------------------------------------------------------------

    def create_template_correction(
        self,
        *,
        subject: AuthenticatedSubject,
        request_id: uuid.UUID,
        template_id: str,
        if_match: str | None,
        idempotency_key: str | None,
        payload: TemplateCorrectionRequest,
    ) -> TemplateServiceResult[TemplateCorrectionResponse]:
        """Derive a new DRAFT template version from a PUBLISHED template with a correction."""
        tpl_uuid = _parse_uuid(template_id, field_name="template_id")
        tf_uuid = _parse_uuid(payload.template_field_id, field_name="template_field_id")
        idem_key = self._idempotency.require_key(idempotency_key)
        expected_rev = parse_if_match(if_match)

        if scan_credentials(payload.reason).has_credentials:
            raise ApdContractError(
                ErrorCode.POLICY_EGRESS_DENIED,
                "Credential pattern forbidden in template correction reason",
            )

        req_digest = self._idempotency.compute_request_digest(
            payload=payload.model_dump(mode="json"),
            if_match=str(expected_rev),
        )
        route_path = f"/api/v1/templates/{tpl_uuid}/corrections"

        with session_scope(self._session_factory) as session:
            self._require_template_manage(
                session,
                subject=subject,
                request_id=request_id,
                action="TEMPLATE_CORRECTION",
                resource_uuid=tpl_uuid,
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
                replay_data = TemplateCorrectionResponse.model_validate(ref)
                return TemplateServiceResult(
                    data=replay_data,
                    status_code=lookup.response_status or 201,
                    etag=format_etag(replay_data.revision),
                )

            source_tpl = session.execute(
                sa.select(FormTemplateModel)
                .where(FormTemplateModel.id == tpl_uuid)
                .with_for_update()
            ).scalar_one_or_none()
            if source_tpl is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Template not found")
            if source_tpl.revision != expected_rev:
                raise ApdContractError(
                    ErrorCode.REQ_VERSION_CONFLICT,
                    "Template If-Match revision conflict",
                )
            if source_tpl.status != TemplateStatus.PUBLISHED.value:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Template corrections require a PUBLISHED source template",
                )

            target_tf = session.execute(
                sa.select(TemplateFieldModel).where(
                    TemplateFieldModel.id == tf_uuid,
                    TemplateFieldModel.template_id == tpl_uuid,
                )
            ).scalar_one_or_none()
            if target_tf is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Template field not found")

            ad_hoc_spec = validate_template_mapping_payload(
                field_paths=list(payload.field_paths),
                transform_id=payload.transform_id,
                parameters=dict(payload.parameters),
                default_rule=payload.default_rule,
                mapping_status=MappingStatus.APPROVED,
                schema_version=source_tpl.schema_version,
            )

            self._lock_manager.xact_lock(session, f"template_key:{source_tpl.template_key}")
            max_ver = session.execute(
                sa.select(sa.func.coalesce(sa.func.max(FormTemplateModel.version_no), 0)).where(
                    FormTemplateModel.template_key == source_tpl.template_key
                )
            ).scalar_one()
            new_version_no = int(max_ver) + 1

            new_tpl = FormTemplateModel(
                template_key=source_tpl.template_key,
                version_no=new_version_no,
                parent_id=source_tpl.id,
                object_id=source_tpl.object_id,
                mode=source_tpl.mode,
                status=TemplateStatus.DRAFT.value,
                page_count=source_tpl.page_count,
                schema_version=source_tpl.schema_version,
                rule_version=source_tpl.rule_version,
                font_policy=dict(source_tpl.font_policy or {}),
                mapping_hash=None,
                created_by=subject.user_uuid,
                revision=1,
            )
            session.add(new_tpl)
            session.flush()

            # Snapshot old mapping value for HumanCorrectionModel
            old_mappings = session.execute(
                sa.select(TemplateMappingModel, FieldDefinitionModel.field_path)
                .outerjoin(
                    FieldDefinitionModel,
                    TemplateMappingModel.definition_id == FieldDefinitionModel.id,
                )
                .where(TemplateMappingModel.template_field_id == target_tf.id)
                .order_by(TemplateMappingModel.position.asc())
            ).all()
            old_snapshot = {
                "field_paths": [fp for _, fp in old_mappings if fp is not None],
                "transform_id": old_mappings[0][0].transform_id if old_mappings else None,
                "parameters": dict(old_mappings[0][0].parameters) if old_mappings else {},
                "default_rule": target_tf.default_rule,
            }

            # Clone all fields & mappings into new DRAFT
            source_fields = session.execute(
                sa.select(TemplateFieldModel)
                .where(TemplateFieldModel.template_id == source_tpl.id)
                .order_by(TemplateFieldModel.page.asc(), TemplateFieldModel.field_id.asc())
            ).scalars().all()
            src_tf_ids = [f.id for f in source_fields]
            src_mappings: dict[uuid.UUID, list[TemplateMappingModel]] = {}
            if src_tf_ids:
                for m_row in session.execute(
                    sa.select(TemplateMappingModel)
                    .where(TemplateMappingModel.template_field_id.in_(src_tf_ids))
                    .order_by(TemplateMappingModel.position.asc())
                ).scalars().all():
                    src_mappings.setdefault(m_row.template_field_id, []).append(m_row)

            for sf in source_fields:
                cloned_tf = TemplateFieldModel(
                    template_id=new_tpl.id,
                    field_id=sf.field_id,
                    ft=sf.ft,
                    tu=sf.tu,
                    page=sf.page,
                    rect=list(sf.rect),
                    widgets=list(sf.widgets or []),
                    required=sf.required,
                    constraints=dict(sf.constraints or {}),
                    default_rule=dict(sf.default_rule) if sf.default_rule is not None else None,
                    mapping_status=sf.mapping_status,
                )
                session.add(cloned_tf)
                session.flush()

                if sf.id == target_tf.id:
                    self._replace_field_mappings(
                        session,
                        tf_row=cloned_tf,
                        schema_version=new_tpl.schema_version,
                        field_paths=list(payload.field_paths),
                        transform_id=payload.transform_id,
                        parameters=dict(payload.parameters),
                        ad_hoc_spec=ad_hoc_spec,
                        mapping_status=MappingStatus.APPROVED,
                        default_rule=payload.default_rule,
                        required=payload.required,
                        mapping_source="HUMAN_CORRECTION",
                    )
                else:
                    for sm in src_mappings.get(sf.id, []):
                        session.add(
                            TemplateMappingModel(
                                template_field_id=cloned_tf.id,
                                definition_id=sm.definition_id,
                                position=sm.position,
                                transform_id=sm.transform_id,
                                parameters=dict(sm.parameters or {}),
                                mapping_source=sm.mapping_source,
                                confidence=sm.confidence,
                            )
                        )

            new_snapshot = {
                "field_paths": list(payload.field_paths),
                "transform_id": payload.transform_id,
                "parameters": dict(payload.parameters),
                "default_rule": (
                    payload.default_rule.model_dump(mode="json")
                    if payload.default_rule is not None
                    else None
                ),
            }
            corr = HumanCorrectionModel(
                actor_id=subject.user_uuid,
                template_field_id=target_tf.id,
                old_value=old_snapshot,
                new_value=new_snapshot,
                evidence=[],
                reason=payload.reason,
                result_template_id=new_tpl.id,
                review_status="PENDING",
            )
            session.add(corr)
            session.flush()

            resp_data = TemplateCorrectionResponse(
                correction_id=str(corr.id),
                template_id=str(new_tpl.id),
                status=TemplateStatus.DRAFT,
                version_no=new_tpl.version_no,
                revision=new_tpl.revision,
            )
            self._idempotency.complete(
                session,
                record_id=lookup.record_id,
                resource_id=new_tpl.id,
                response_status=201,
                response_ref=resp_data.model_dump(mode="json"),
            )
            return TemplateServiceResult(
                data=resp_data,
                status_code=201,
                etag=format_etag(new_tpl.revision),
            )

    # ------------------------------------------------------------------
    # 7. POST /templates/{template_id}/publish
    # ------------------------------------------------------------------

    def publish_template(
        self,
        *,
        subject: AuthenticatedSubject,
        request_id: uuid.UUID,
        template_id: str,
        if_match: str | None,
        idempotency_key: str | None,
        payload: PublishTemplateRequest,
    ) -> TemplateServiceResult[PublishTemplateResponse]:
        """Validate semantics, required coverage, and rules, then freeze template as PUBLISHED."""
        tpl_uuid = _parse_uuid(template_id, field_name="template_id")
        idem_key = self._idempotency.require_key(idempotency_key)
        expected_rev = parse_if_match(if_match)

        req_digest = self._idempotency.compute_request_digest(
            payload=payload.model_dump(mode="json"),
            if_match=str(expected_rev),
        )
        route_path = f"/api/v1/templates/{tpl_uuid}/publish"

        with session_scope(self._session_factory) as session:
            self._require_template_manage(
                session,
                subject=subject,
                request_id=request_id,
                action="TEMPLATE_PUBLISH",
                resource_uuid=tpl_uuid,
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
                replay_data = PublishTemplateResponse.model_validate(ref)
                return TemplateServiceResult(
                    data=replay_data,
                    status_code=lookup.response_status or 200,
                    etag=format_etag(replay_data.revision),
                )

            tpl = session.execute(
                sa.select(FormTemplateModel)
                .where(FormTemplateModel.id == tpl_uuid)
                .with_for_update()
            ).scalar_one_or_none()
            if tpl is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Template not found")
            if tpl.revision != expected_rev:
                raise ApdContractError(
                    ErrorCode.REQ_VERSION_CONFLICT,
                    "Template If-Match revision conflict",
                )
            if tpl.mode == TemplateMode.COORDINATE_OVERLAY.value:
                raise ApdContractError(
                    ErrorCode.TEMPLATE_UNSUPPORTED,
                    "COORDINATE_OVERLAY templates cannot be published",
                )
            if tpl.status != TemplateStatus.DRAFT.value:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Only DRAFT templates can be published",
                )

            now = datetime.now(UTC)
            rule_row = session.execute(
                sa.select(RuleSetModel).where(RuleSetModel.rule_version == payload.rule_version)
            ).scalar_one_or_none()
            if rule_row is None:
                if payload.rule_version == "rules@1":
                    rule_row = SeedRepository().ensure_rule_set(
                        session,
                        rule_version="rules@1",
                        definitions={"cbp_importer_suffix": "00"},
                        published_at=now,
                    )
                else:
                    raise ApdContractError(
                        ErrorCode.TEMPLATE_MAPPING_INVALID,
                        f"Unknown rule_version: {payload.rule_version!r}",
                    )

            tf_rows = session.execute(
                sa.select(TemplateFieldModel)
                .where(TemplateFieldModel.template_id == tpl.id)
                .order_by(TemplateFieldModel.field_id.asc())
            ).scalars().all()
            if not tf_rows:
                raise ApdContractError(
                    ErrorCode.TEMPLATE_UNSUPPORTED,
                    "Cannot publish template with zero inspected fields",
                )

            tf_ids = [r.id for r in tf_rows]
            mappings_by_tf: dict[uuid.UUID, list[tuple[TemplateMappingModel, str | None]]] = {}
            for m_row, f_path in session.execute(
                sa.select(TemplateMappingModel, FieldDefinitionModel.field_path)
                .outerjoin(
                    FieldDefinitionModel,
                    TemplateMappingModel.definition_id == FieldDefinitionModel.id,
                )
                .where(TemplateMappingModel.template_field_id.in_(tf_ids))
                .order_by(TemplateMappingModel.position.asc())
            ).all():
                mappings_by_tf.setdefault(m_row.template_field_id, []).append((m_row, f_path))

            canonical_items: list[dict[str, Any]] = []
            for tf in tf_rows:
                m_list = mappings_by_tf.get(tf.id, [])
                field_paths = [fp for _, fp in m_list if fp is not None]
                primary_m = m_list[0][0] if m_list else None
                params = dict(primary_m.parameters) if primary_m else {}
                default_rule = (
                    DefaultRuleSpec.model_validate(tf.default_rule)
                    if tf.default_rule is not None
                    else None
                )

                if tf.required and not m_list and default_rule is None:
                    raise ApdContractError(
                        ErrorCode.TEMPLATE_MAPPING_INVALID,
                        f"Required template field {tf.field_id!r} must be mapped before publish",
                        errors=[
                            ErrorItem(
                                scope=ErrorScope.FIELD,
                                ref_id=str(tf.id),
                                code=ErrorCode.TEMPLATE_MAPPING_INVALID,
                                retryable=False,
                            )
                        ],
                    )

                if m_list:
                    validate_template_mapping_payload(
                        field_paths=field_paths,
                        transform_id=primary_m.transform_id if primary_m else "identity",
                        parameters=params,
                        default_rule=default_rule,
                        mapping_status=MappingStatus(tf.mapping_status),
                        schema_version=tpl.schema_version,
                    )
                    if tf.mapping_status == MappingStatus.PROPOSED.value:
                        tf.mapping_status = MappingStatus.APPROVED.value

                canonical_items.append(
                    {
                        "field_id": tf.field_id,
                        "required": tf.required,
                        "mapping_status": tf.mapping_status,
                        "field_paths": field_paths,
                        "transform_id": primary_m.transform_id if primary_m else None,
                        "parameters": params,
                        "default_rule": tf.default_rule,
                    }
                )

            hash_payload = json.dumps(
                {
                    "template_id": str(tpl.id),
                    "schema_version": tpl.schema_version,
                    "rule_version": payload.rule_version,
                    "fields": canonical_items,
                },
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
            mapping_digest = sha256_bytes(hash_payload)
            mapping_hash_hex = mapping_digest.hex()

            tpl.rule_version = payload.rule_version
            tpl.mapping_hash = mapping_digest
            tpl.status = TemplateStatus.PUBLISHED.value
            tpl.published_at = now
            tpl.revision += 1
            session.flush()

            self._audit_repo.append(
                session,
                request_id=request_id,
                actor_id=subject.user_uuid,
                action=AuditAction.TEMPLATE_PUBLISHED.value,
                resource_type="form_template",
                resource_id=tpl.id,
                decision="ALLOW",
                context={
                    "template_key": tpl.template_key,
                    "version_no": tpl.version_no,
                    "rule_version": payload.rule_version,
                    "mapping_hash": mapping_hash_hex,
                },
            )

            resp_data = PublishTemplateResponse(
                template_id=str(tpl.id),
                status=TemplateStatus.PUBLISHED,
                mapping_hash=mapping_hash_hex,
                revision=tpl.revision,
            )
            self._idempotency.complete(
                session,
                record_id=lookup.record_id,
                resource_id=tpl.id,
                response_status=200,
                response_ref=resp_data.model_dump(mode="json"),
            )
            return TemplateServiceResult(
                data=resp_data,
                status_code=200,
                etag=format_etag(tpl.revision),
            )

    def _replace_field_mappings(
        self,
        session: Session,
        *,
        tf_row: TemplateFieldModel,
        schema_version: str,
        field_paths: list[str],
        transform_id: str,
        parameters: dict[str, Any],
        ad_hoc_spec: Any,
        mapping_status: MappingStatus,
        default_rule: DefaultRuleSpec | None,
        required: bool | None,
        mapping_source: str,
    ) -> None:
        session.execute(
            sa.delete(TemplateMappingModel).where(
                TemplateMappingModel.template_field_id == tf_row.id
            )
        )
        tf_row.mapping_status = mapping_status.value
        tf_row.default_rule = (
            default_rule.model_dump(mode="json") if default_rule is not None else None
        )
        if required is not None:
            tf_row.required = required

        if mapping_status == MappingStatus.UNMAPPED:
            return

        if ad_hoc_spec is not None:
            params = dict(parameters)
            params["ad_hoc"] = ad_hoc_spec.model_dump(mode="json")
            session.add(
                TemplateMappingModel(
                    template_field_id=tf_row.id,
                    definition_id=None,
                    position=1,
                    transform_id=transform_id,
                    parameters=params,
                    mapping_source=mapping_source,
                    confidence=Decimal("1.00000"),
                )
            )
            return

        for pos, f_path in enumerate(field_paths, start=1):
            defn = ensure_field_definition(
                session,
                schema_version=schema_version,
                field_path=f_path,
            )
            params = dict(parameters) if pos == 1 else {}
            params.pop("ad_hoc", None)
            session.add(
                TemplateMappingModel(
                    template_field_id=tf_row.id,
                    definition_id=defn.id,
                    position=pos,
                    transform_id=transform_id if pos == 1 else "identity",
                    parameters=params,
                    mapping_source=mapping_source,
                    confidence=Decimal("1.00000"),
                )
            )
