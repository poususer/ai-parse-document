"""Task query, authorization, cursor pagination, cancellation, and SSE orchestration."""

from __future__ import annotations

import contextlib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from redis.exceptions import RedisError
from sqlalchemy.orm import Session, sessionmaker

from apd.auth.dependencies import (
    AuthContainer,
    AuthenticatedSubject,
    authorize_and_audit,
    load_authenticated_subject,
)
from apd.auth.envelope import (
    decode_signed_cursor,
    encode_signed_cursor,
    parse_iso_datetime,
)
from apd.contracts import (
    ApdContractError,
    AuditAction,
    ContractModel,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    RoleCode,
    SseEventType,
    StageChangedEventData,
    TaskEvent,
    TaskKind,
    TaskSnapshot,
    TaskStage,
    TaskStatus,
    resolve_sort_spec,
)
from apd.policy import AccessContext, Permission, authorize
from apd.storage import PostgresTaskStore, RedisCoordinationStore, session_scope
from apd.storage.models import (
    DocumentModel,
    FillTaskModel,
    LlmEvalRunModel,
    ParseJobModel,
    ParserEvalRunModel,
    TaskEventModel,
    TaskModel,
    TemplateImportModel,
    UploadBatchModel,
)
from apd.tasks.engine import TERMINAL_TASK_STATUSES
from apd.tasks.outbox import TaskOutboxCoordinator
from apd.tasks.sse import SseEventStreamer, SseValidationResult, parse_last_event_id


class CancelTaskRequest(ContractModel):
    """`POST /tasks/{task_id}/cancel` payload."""

    reason: str


@dataclass
class TasksContainer:
    """Dependency container attached to `app.state.tasks_container`."""

    session_factory: sessionmaker[Session]
    task_store: PostgresTaskStore
    auth_container: AuthContainer
    redis_store: RedisCoordinationStore | None = None
    outbox_coordinator: TaskOutboxCoordinator | None = None
    sse_streamer: SseEventStreamer | None = None

    @classmethod
    def build(
        cls,
        *,
        session_factory: sessionmaker[Session],
        auth_container: AuthContainer,
        redis_store: RedisCoordinationStore | None = None,
        task_store: PostgresTaskStore | None = None,
        outbox_coordinator: TaskOutboxCoordinator | None = None,
        sse_retention_days: int = 7,
        sse_heartbeat_seconds: float = 15.0,
        sse_poll_seconds: float = 0.25,
    ) -> TasksContainer:
        store = task_store or PostgresTaskStore(session_factory)
        streamer = SseEventStreamer(
            session_factory=session_factory,
            task_store=store,
            redis_store=redis_store,
            retention_days=sse_retention_days,
            heartbeat_interval_seconds=sse_heartbeat_seconds,
            poll_interval_seconds=sse_poll_seconds,
        )
        return cls(
            session_factory=session_factory,
            task_store=store,
            auth_container=auth_container,
            redis_store=redis_store,
            outbox_coordinator=outbox_coordinator,
            sse_streamer=streamer,
        )


def _parse_uuid(value: str, *, field_name: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            f"{field_name} must be a valid UUID",
            errors=[
                ErrorItem(
                    scope=ErrorScope.TASK,
                    ref_id=field_name,
                    code=ErrorCode.REQ_INVALID,
                    retryable=False,
                )
            ],
        ) from exc


def _execution_permission_for_kind(kind: TaskKind) -> Permission:
    if kind == TaskKind.PARSE:
        return Permission.PARSE_TRIGGER
    if kind == TaskKind.FILL:
        return Permission.FILL_TRIGGER
    if kind == TaskKind.TEMPLATE_IMPORT:
        return Permission.TEMPLATE_MANAGE
    return Permission.EVAL_MANAGE


def _resolve_unbound_batch(
    session: Session,
    task_row: TaskModel,
) -> tuple[str | None, str | None]:
    kind = TaskKind(task_row.kind)
    batch_id: uuid.UUID | None = None
    if kind == TaskKind.PARSE:
        batch_id = session.execute(
            sa.select(DocumentModel.batch_id)
            .join(ParseJobModel, ParseJobModel.doc_id == DocumentModel.id)
            .where(ParseJobModel.task_id == task_row.id)
        ).scalar_one_or_none()
    elif kind == TaskKind.FILL:
        batch_id = session.execute(
            sa.select(FillTaskModel.batch_id).where(FillTaskModel.task_id == task_row.id)
        ).scalar_one_or_none()

    if batch_id is None:
        raw_bid = (task_row.snapshot or {}).get("batch_id")
        if isinstance(raw_bid, str):
            try:
                batch_id = uuid.UUID(raw_bid)
            except ValueError:
                batch_id = None

    if batch_id is None:
        return None, str(task_row.created_by)

    batch_row = session.get(UploadBatchModel, batch_id)
    if batch_row is None:
        return str(batch_id), str(task_row.created_by)
    return str(batch_row.id), str(batch_row.uploaded_by)


def _build_read_access_context(session: Session, task_row: TaskModel) -> AccessContext:
    kind = TaskKind(task_row.kind)
    if kind == TaskKind.TEMPLATE_IMPORT:
        return AccessContext(
            permission=Permission.TEMPLATE_MANAGE,
            resource_id=str(task_row.id),
            mask_unauthorized_as_not_found=True,
        )
    if kind in {TaskKind.PARSER_EVAL, TaskKind.LLM_EVAL}:
        return AccessContext(
            permission=Permission.EVAL_MANAGE,
            resource_id=str(task_row.id),
            mask_unauthorized_as_not_found=True,
        )

    if task_row.company_id is not None:
        return AccessContext(
            permission=Permission.COMPANY_DATA_READ,
            company_id=str(task_row.company_id),
            resource_id=str(task_row.id),
            mask_unauthorized_as_not_found=True,
        )

    batch_id, uploaded_by = _resolve_unbound_batch(session, task_row)
    return AccessContext(
        permission=Permission.COMPANY_DATA_READ,
        batch_id=batch_id,
        uploaded_by=uploaded_by,
        resource_id=str(task_row.id),
        mask_unauthorized_as_not_found=True,
    )


def _can_read_task(session: Session, subject: AuthenticatedSubject, task_row: TaskModel) -> bool:
    ctx = _build_read_access_context(session, task_row)
    return authorize(subject.actor, ctx).allowed


def _row_to_snapshot(session: Session, row: TaskModel) -> TaskSnapshot:
    max_seq = int(
        session.execute(
            sa.select(sa.func.coalesce(sa.func.max(TaskEventModel.seq), 0)).where(
                TaskEventModel.task_id == row.id
            )
        ).scalar_one()
    )
    errors = [ErrorItem.model_validate(item) for item in (row.errors or [])]
    snap = row.snapshot if isinstance(row.snapshot, dict) else {}
    company_id: str | None = (
        str(row.company_id)
        if row.company_id is not None
        else (str(snap["company_id"]) if isinstance(snap.get("company_id"), str) else None)
    )
    batch_id: str | None = str(snap["batch_id"]) if isinstance(snap.get("batch_id"), str) else None
    template_id: str | None = (
        str(snap["template_id"]) if isinstance(snap.get("template_id"), str) else None
    )
    resource_id: str | None = (
        str(snap["resource_id"]) if isinstance(snap.get("resource_id"), str) else None
    )

    kind = TaskKind(row.kind)
    if kind == TaskKind.PARSE:
        parse_doc_id = (
            str(snap["doc_id"]) if isinstance(snap.get("doc_id"), str) else None
        )
        if batch_id is None or parse_doc_id is None:
            parse_row = session.execute(
                sa.select(ParseJobModel.doc_id, DocumentModel.batch_id)
                .join(DocumentModel, DocumentModel.id == ParseJobModel.doc_id)
                .where(ParseJobModel.task_id == row.id)
            ).first()
            if parse_row is not None:
                if parse_doc_id is None:
                    parse_doc_id = str(parse_row[0])
                if batch_id is None:
                    batch_id = str(parse_row[1])
        if resource_id is None:
            resource_id = parse_doc_id or batch_id
    elif kind == TaskKind.FILL:
        if batch_id is None or template_id is None:
            fill_row = session.execute(
                sa.select(FillTaskModel.batch_id, FillTaskModel.template_id).where(
                    FillTaskModel.task_id == row.id
                )
            ).first()
            if fill_row is not None:
                if batch_id is None:
                    batch_id = str(fill_row[0])
                if template_id is None:
                    template_id = str(fill_row[1])
        if resource_id is None:
            resource_id = str(row.id)
    elif kind == TaskKind.TEMPLATE_IMPORT:
        if template_id is None:
            tmpl_id = session.execute(
                sa.select(TemplateImportModel.template_id).where(
                    TemplateImportModel.task_id == row.id
                )
            ).scalar_one_or_none()
            if tmpl_id is not None:
                template_id = str(tmpl_id)
        if resource_id is None:
            resource_id = template_id
    elif kind == TaskKind.PARSER_EVAL:
        dataset_id = (
            str(snap["dataset_id"]) if isinstance(snap.get("dataset_id"), str) else None
        )
        if dataset_id is None:
            ds_uuid = session.execute(
                sa.select(ParserEvalRunModel.dataset_id).where(
                    ParserEvalRunModel.task_id == row.id
                )
            ).scalar_one_or_none()
            if ds_uuid is not None:
                dataset_id = str(ds_uuid)
        if resource_id is None:
            resource_id = dataset_id
    elif kind == TaskKind.LLM_EVAL:
        dataset_id = (
            str(snap["dataset_id"]) if isinstance(snap.get("dataset_id"), str) else None
        )
        if dataset_id is None:
            ds_uuid = session.execute(
                sa.select(LlmEvalRunModel.dataset_id).where(LlmEvalRunModel.task_id == row.id)
            ).scalar_one_or_none()
            if ds_uuid is not None:
                dataset_id = str(ds_uuid)
        if resource_id is None:
            resource_id = dataset_id

    if resource_id is None:
        resource_id = str(row.id)

    return TaskSnapshot(
        task_id=str(row.id),
        kind=kind,
        status=TaskStatus(row.status),
        stage=TaskStage(row.stage),
        completed_units=row.completed_units,
        total_units=row.total_units,
        revision=row.revision,
        last_event_id=str(max_seq),
        cancel_requested=row.cancel_requested,
        company_id=company_id,
        batch_id=batch_id,
        template_id=template_id,
        resource_id=resource_id,
        created_at=row.created_at,
        error_code=ErrorCode(row.error_code) if row.error_code else None,
        errors=errors,
    )


class TaskQueryService:
    """Implements API §6 (`GET /tasks`, `GET /tasks/{id}`, `cancel`, `events`)."""

    def __init__(self, container: TasksContainer) -> None:
        self._container = container

    def get_task(
        self,
        *,
        subject: AuthenticatedSubject,
        task_id: str,
    ) -> TaskSnapshot:
        """Fetch authoritative task snapshot after RBAC resource verification."""
        task_uuid = _parse_uuid(task_id, field_name="task_id")
        with session_scope(self._container.session_factory) as session:
            row = session.get(TaskModel, task_uuid)
            if row is None or not _can_read_task(session, subject, row):
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Task not found")

            if self._container.redis_store is not None:
                with contextlib.suppress(RedisError):
                    cached = self._container.redis_store.get_cached_task_snapshot(task_id)
                    if cached is not None and cached.revision == row.revision:
                        return cached

            snap = _row_to_snapshot(session, row)

        if self._container.redis_store is not None:
            with contextlib.suppress(RedisError):
                self._container.redis_store.cache_task_snapshot(snap)
        return snap

    def list_tasks(
        self,
        *,
        subject: AuthenticatedSubject,
        kind: str | None = None,
        status: str | None = None,
        company_id: str | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
        sort: str | None = None,
        cursor: str | None = None,
        limit: int = 20,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """List authorized tasks with strict sort whitelist and signed cursor pagination."""
        if limit < 1 or limit > 100:
            raise ApdContractError(ErrorCode.REQ_INVALID, "limit must be between 1 and 100")

        sort_field, descending = resolve_sort_spec("/tasks", sort)

        parsed_kind: TaskKind | None = None
        if kind is not None:
            try:
                parsed_kind = TaskKind(kind)
            except ValueError as exc:
                raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid task kind filter") from exc

        parsed_status: TaskStatus | None = None
        if status is not None:
            try:
                parsed_status = TaskStatus(status)
            except ValueError as exc:
                raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid task status filter") from exc

        company_uuid = _parse_uuid(company_id, field_name="company_id") if company_id else None
        dt_from = parse_iso_datetime(created_from, param_name="created_from")
        dt_to = parse_iso_datetime(created_to, param_name="created_to")

        filters: dict[str, Any] = {
            "kind": parsed_kind.value if parsed_kind else None,
            "status": parsed_status.value if parsed_status else None,
            "company_id": str(company_uuid) if company_uuid else None,
            "created_from": dt_from.isoformat() if dt_from else None,
            "created_to": dt_to.isoformat() if dt_to else None,
        }

        cursor_tuple: list[Any] | None = None
        if cursor:
            cursor_tuple = decode_signed_cursor(
                cursor,
                secret=self._container.auth_container.storage_settings.hmac_key,
                user_id=str(subject.user_uuid),
                permission_fingerprint=subject.permission_fingerprint,
                filters=filters,
                sort_field=sort_field,
                descending=descending,
            )

        with session_scope(self._container.session_factory) as session:
            # Build coarse SQL authorization filter, then verify per-row for unbound batches.
            perm_values = set(subject.principal.permissions)
            now = datetime.now(UTC)
            active_grants = [
                g
                for g in subject.actor.grants
                if g.expires_at is None
                or (
                    (
                        g.expires_at
                        if g.expires_at.tzinfo is not None
                        else g.expires_at.replace(tzinfo=UTC)
                    )
                    > now
                )
            ]
            has_org_business = any(
                g.role in {RoleCode.OPERATOR, RoleCode.REVIEWER}
                and g.company_id is None
                and not g.batch_ids
                for g in active_grants
            )
            has_org_reviewer = any(
                g.role == RoleCode.REVIEWER and g.company_id is None and not g.batch_ids
                for g in active_grants
            )
            allowed_company_uuids: list[uuid.UUID] = []
            for cid in subject.principal.company_ids:
                allowed_company_uuids.append(uuid.UUID(cid))

            auth_clauses: list[sa.ColumnElement[bool]] = []
            if Permission.TEMPLATE_MANAGE.value in perm_values:
                auth_clauses.append(TaskModel.kind == TaskKind.TEMPLATE_IMPORT.value)
            if Permission.EVAL_MANAGE.value in perm_values:
                auth_clauses.append(
                    TaskModel.kind.in_([TaskKind.PARSER_EVAL.value, TaskKind.LLM_EVAL.value])
                )
            if has_org_business:
                auth_clauses.append(
                    sa.and_(
                        TaskModel.kind.in_([TaskKind.PARSE.value, TaskKind.FILL.value]),
                        TaskModel.company_id.is_not(None),
                    )
                )
            elif allowed_company_uuids:
                auth_clauses.append(
                    sa.and_(
                        TaskModel.kind.in_([TaskKind.PARSE.value, TaskKind.FILL.value]),
                        TaskModel.company_id.in_(allowed_company_uuids),
                    )
                )
            has_unbound_access = (
                RoleCode.OPERATOR in subject.principal.roles
                or has_org_reviewer
                or any(bool(g.batch_ids) for g in active_grants)
            )
            if has_unbound_access:
                auth_clauses.append(
                    sa.and_(
                        TaskModel.kind.in_([TaskKind.PARSE.value, TaskKind.FILL.value]),
                        TaskModel.company_id.is_(None),
                    )
                )

            if not auth_clauses:
                return [], {"next_cursor": None, "has_more": False, "limit": limit}

            stmt = sa.select(TaskModel).where(sa.or_(*auth_clauses))
            if parsed_kind is not None:
                stmt = stmt.where(TaskModel.kind == parsed_kind.value)
            if parsed_status is not None:
                stmt = stmt.where(TaskModel.status == parsed_status.value)
            if company_uuid is not None:
                stmt = stmt.where(TaskModel.company_id == company_uuid)
            if dt_from is not None:
                stmt = stmt.where(TaskModel.created_at >= dt_from)
            if dt_to is not None:
                stmt = stmt.where(TaskModel.created_at < dt_to)

            if sort_field == "kind":
                primary_col: Any = TaskModel.kind
            elif sort_field == "status":
                primary_col = TaskModel.status
            else:
                primary_col = TaskModel.created_at

            if cursor_tuple is not None:
                if len(cursor_tuple) != 2:
                    raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid task cursor tuple")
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
                            sa.and_(primary_col == last_primary, TaskModel.id < last_tie),
                        )
                    )
                else:
                    stmt = stmt.where(
                        sa.or_(
                            primary_col > last_primary,
                            sa.and_(primary_col == last_primary, TaskModel.id > last_tie),
                        )
                    )

            order_primary = primary_col.desc() if descending else primary_col.asc()
            order_tie = TaskModel.id.desc() if descending else TaskModel.id.asc()
            stmt = stmt.order_by(order_primary, order_tie)

            authorized_rows: list[TaskModel] = []
            for row in session.execute(stmt).scalars():
                if _can_read_task(session, subject, row):
                    authorized_rows.append(row)
                    if len(authorized_rows) > limit:
                        break

            has_more = len(authorized_rows) > limit
            page_rows = authorized_rows[:limit]
            items = [_row_to_snapshot(session, r).model_dump(mode="json") for r in page_rows]

            next_cursor: str | None = None
            if has_more and page_rows:
                last_row = page_rows[-1]
                if sort_field == "kind":
                    last_val: Any = last_row.kind
                elif sort_field == "status":
                    last_val = last_row.status
                else:
                    last_val = last_row.created_at.isoformat()
                next_cursor = encode_signed_cursor(
                    secret=self._container.auth_container.storage_settings.hmac_key,
                    user_id=str(subject.user_uuid),
                    permission_fingerprint=subject.permission_fingerprint,
                    filters=filters,
                    sort_field=sort_field,
                    descending=descending,
                    last_values=[last_val, str(last_row.id)],
                )

            return items, {"next_cursor": next_cursor, "has_more": has_more, "limit": limit}

    def cancel_task(
        self,
        *,
        request_id: uuid.UUID,
        subject: AuthenticatedSubject,
        task_id: str,
        payload: CancelTaskRequest,
        idempotency_key: str | None,
        actual_path: str,
    ) -> tuple[int, TaskSnapshot]:
        """Cancel a QUEUED task (200) or request cancellation of a RUNNING task (202)."""
        idem_svc = self._container.auth_container.idempotency_service
        key = idem_svc.require_key(idempotency_key)
        task_uuid = _parse_uuid(task_id, field_name="task_id")
        reason = payload.reason.strip()
        if not reason:
            raise ApdContractError(ErrorCode.REQ_INVALID, "Cancellation reason is required")

        req_digest = idem_svc.compute_request_digest(payload=payload.model_dump(mode="json"))

        with session_scope(self._container.session_factory) as session:
            row = session.execute(
                sa.select(TaskModel).where(TaskModel.id == task_uuid).with_for_update()
            ).scalar_one_or_none()
            if row is None or not _can_read_task(session, subject, row):
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Task not found")

            # Cancellation restricted to the original creator who still holds execution permission.
            exec_perm = _execution_permission_for_kind(TaskKind(row.kind))
            if row.created_by != subject.user_uuid:
                self._container.auth_container.audit_repo.append(
                    session,
                    request_id=request_id,
                    actor_id=subject.user_uuid,
                    action=AuditAction.TASK_CANCELLED.value,
                    resource_type="task",
                    resource_id=row.id,
                    company_id=row.company_id,
                    decision="DENY",
                    reason_code="NOT_TASK_CREATOR",
                    context={"kind": row.kind},
                )
                session.commit()
                raise ApdContractError(
                    ErrorCode.AUTH_FORBIDDEN,
                    "Only the task creator may cancel this task",
                )

            exec_ctx = _build_read_access_context(session, row).model_copy(
                update={"permission": exec_perm, "mask_unauthorized_as_not_found": False}
            )
            authorize_and_audit(
                session,
                container=self._container.auth_container,
                request_id=request_id,
                subject=subject,
                context=exec_ctx,
                audit_action=AuditAction.TASK_CANCELLED.value,
                resource_type="task",
                resource_uuid=row.id,
                company_uuid=row.company_id,
            )

            idem = idem_svc.begin_or_replay(
                session,
                user_id=subject.user_uuid,
                method="POST",
                actual_path=actual_path,
                idempotency_key=key,
                request_digest=req_digest,
            )
            if idem.outcome == "REPLAY":
                snap = _row_to_snapshot(session, row)
                http_status = 200 if snap.status == TaskStatus.CANCELLED else (
                    idem.response_status or 202
                )
                return http_status, snap

            current_status = TaskStatus(row.status)
            if current_status in TERMINAL_TASK_STATUSES:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    f"Task {task_id} is already in terminal status {current_status.value}",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.TASK,
                            ref_id=task_id,
                            code=ErrorCode.TASK_STATE_CONFLICT,
                            retryable=False,
                        )
                    ],
                )

            from datetime import UTC

            now_utc = datetime.now(UTC)
            max_seq = int(
                session.execute(
                    sa.select(sa.func.coalesce(sa.func.max(TaskEventModel.seq), 0)).where(
                        TaskEventModel.task_id == task_uuid
                    )
                ).scalar_one()
            )
            row.cancel_requested = True
            row.revision += 1

            emitted: list[TaskEvent] = []
            if current_status == TaskStatus.QUEUED:
                row.status = TaskStatus.CANCELLED.value
                row.finished_at = now_utc
                next_seq = max_seq + 1
                cancel_evt = TaskEvent(
                    task_id=str(row.id),
                    id=next_seq,
                    event=SseEventType.STAGE_CHANGED,
                    data=StageChangedEventData(
                        task_id=str(row.id),
                        revision=row.revision,
                        status=TaskStatus.CANCELLED,
                        stage=TaskStage(row.stage),
                        completed_units=row.completed_units,
                        total_units=row.total_units,
                    ),
                )
                session.add(
                    TaskEventModel(
                        task_id=task_uuid,
                        seq=cancel_evt.id,
                        event_type=cancel_evt.event.value,
                        payload=cancel_evt.data.model_dump(mode="json"),
                    )
                )
                emitted.append(cancel_evt)
                http_status = 200
            else:
                http_status = 202

            session.flush()
            snap = _row_to_snapshot(session, row)

            self._container.auth_container.audit_repo.append(
                session,
                request_id=request_id,
                actor_id=subject.user_uuid,
                action=AuditAction.TASK_CANCELLED.value,
                resource_type="task",
                resource_id=row.id,
                company_id=row.company_id,
                decision="ALLOW",
                reason_code=reason,
                context={"status": snap.status.value, "cancel_requested": snap.cancel_requested},
            )
            idem_svc.complete(
                session,
                record_id=idem.record_id,
                resource_id=row.id,
                response_status=http_status,
                response_ref={"task_id": snap.task_id, "status": snap.status.value},
            )

        if self._container.outbox_coordinator is not None:
            self._container.outbox_coordinator.on_committed(snap, emitted)
        elif self._container.redis_store is not None:
            with contextlib.suppress(RedisError):
                self._container.redis_store.cache_task_snapshot(snap)
                if emitted:
                    self._container.redis_store.publish_event_seq(snap.task_id, emitted[-1].id)

        return http_status, snap

    def prepare_sse_stream(
        self,
        *,
        subject: AuthenticatedSubject,
        task_id: str,
        last_event_id_header: str | None,
    ) -> SseValidationResult:
        """Verify task permission and validate `Last-Event-ID` before opening SSE stream."""
        task_uuid = _parse_uuid(task_id, field_name="task_id")
        last_event_id = parse_last_event_id(last_event_id_header)
        streamer = self._container.sse_streamer
        assert streamer is not None

        with session_scope(self._container.session_factory) as session:
            row = session.get(TaskModel, task_uuid)
            if row is None or not _can_read_task(session, subject, row):
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Task not found")
            return streamer.validate_resume(
                session,
                task_uuid=task_uuid,
                last_event_id=last_event_id,
            )

    def build_sse_auth_rechecker(
        self,
        *,
        subject: AuthenticatedSubject,
        task_id: str,
    ) -> Any:
        """Create a callback that re-checks DB auth_version, user status, and task access."""
        task_uuid = uuid.UUID(task_id)
        auth_c = self._container.auth_container

        def _recheck() -> bool:
            try:
                with session_scope(self._container.session_factory) as session:
                    refreshed = load_authenticated_subject(
                        session,
                        user_id=subject.principal.user_id,
                        expected_auth_version=subject.auth_version,
                        sid=subject.sid,
                        identity_verifier=auth_c.identity_verifier,
                    )
                    row = session.get(TaskModel, task_uuid)
                    if row is None:
                        return False
                    return _can_read_task(session, refreshed, row)
            except Exception:
                return False

        return _recheck
