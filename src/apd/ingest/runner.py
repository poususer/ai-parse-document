"""Worker-side PARSE task runner and binding/download validity checks."""

from __future__ import annotations

import contextlib
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from apd.contracts import (
    ApdContractError,
    AuditAction,
    DocParsedEventData,
    ErrorCode,
    ErrorEventData,
    ErrorItem,
    ErrorScope,
    ObjectPurpose,
    ObjectStore,
    ParseIR,
    ParserAdapter,
    ParseRequest,
    ParseRoute,
    SensitivityLevel,
    SourceRef,
    SseEventType,
    StageChangedEventData,
    StorageBucket,
    TaskEvent,
    TaskKind,
    TaskSnapshot,
    TaskStage,
    TaskStatus,
)
from apd.parsing.redaction import detect_credentials
from apd.storage import (
    AuditLogRepository,
    MinioObjectStore,
    PostgresAdvisoryLockManager,
    PostgresTaskStore,
    build_case_artifact_key,
    bytes32_to_hex,
    hex_to_bytes32,
    session_scope,
    sha256_hex,
)
from apd.storage.models import (
    AuditLogModel,
    DocumentModel,
    FillTaskModel,
    ObjectModel,
    ParseArtifactModel,
    ParseJobModel,
    TaskModel,
    UploadBatchModel,
)
from apd.tasks import LeaseHeartbeat, TaskLeaseLostError, assert_task_lease_in_session


def is_download_binding_valid(
    session: Session,
    *,
    fill_task_id: uuid.UUID,
) -> bool:
    """Verify a fill task's download has not been invalidated by REBIND/MERGE."""
    fill = session.get(FillTaskModel, fill_task_id)
    if fill is None:
        return False
    batch = session.get(UploadBatchModel, fill.batch_id)
    if batch is None:
        return False

    ctx = fill.task_context if isinstance(fill.task_context, dict) else {}
    ctx_binding_rev = ctx.get("binding_revision")
    if ctx_binding_rev is not None and int(ctx_binding_rev) != int(batch.binding_revision):
        return False

    task_row = session.get(TaskModel, fill_task_id)
    if task_row is not None and task_row.company_id != batch.company_id:
        return False

    revoked_exists = session.execute(
        sa.select(sa.literal(1))
        .where(
            AuditLogModel.action == "DOWNLOAD_REVOKED",
            AuditLogModel.resource_type == "FILL_TASK",
            AuditLogModel.resource_id == fill_task_id,
        )
        .limit(1)
    ).scalar_one_or_none()
    return revoked_exists is None


class ParseTaskRunner:
    """Executes queued `PARSE` tasks through VALIDATE -> PARSE -> CLASSIFY -> STORE."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        task_store: PostgresTaskStore,
        object_store: ObjectStore,
        parser_adapter: ParserAdapter,
        engine: Engine | None = None,
        lock_manager: PostgresAdvisoryLockManager | None = None,
        audit_repo: AuditLogRepository | None = None,
        lease_owner: str = "worker-online",
        lease_seconds: int = 120,
        renew_interval_seconds: float | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._task_store = task_store
        self._object_store = object_store
        self._parser_adapter = parser_adapter
        self._engine = engine
        self._lock_manager = lock_manager or PostgresAdvisoryLockManager()
        self._audit_repo = audit_repo or AuditLogRepository()
        self._lease_owner = lease_owner
        self._lease_seconds = lease_seconds
        self._renew_interval_seconds = renew_interval_seconds

    def _renew_lease_or_abort(self, task_id: str, revision: int) -> None:
        lease_until = datetime.now(UTC) + timedelta(seconds=self._lease_seconds)
        if not self._task_store.renew(task_id, self._lease_owner, revision, lease_until):
            raise TaskLeaseLostError(
                task_id,
                "PARSE task lease expired or fenced before stage commit",
            )

    def _cleanup_unpublished_object(self, ref: SourceRef | None) -> None:
        if ref is None:
            return
        with contextlib.suppress(Exception):
            if isinstance(self._object_store, MinioObjectStore):
                self._object_store.delete_unreferenced([ref], min_age_hours=0)
            else:
                self._object_store.delete_unreferenced([ref])

    def run_task(self, task_id: str) -> TaskSnapshot | None:
        """Claim and execute a single queued PARSE task; return None if claim missed."""
        lease_until = datetime.now(UTC) + timedelta(seconds=self._lease_seconds)
        claimed = self._task_store.claim(task_id, self._lease_owner, lease_until)
        if claimed is None:
            return None

        seq = int(claimed.last_event_id)
        rev = claimed.revision

        with session_scope(self._session_factory) as session:
            task_uuid = uuid.UUID(task_id)
            job = session.get(ParseJobModel, task_uuid)
            if job is None:
                return self._fail_task(
                    claimed,
                    seq=seq,
                    stage=TaskStage.VALIDATE,
                    code=ErrorCode.RESOURCE_NOT_FOUND,
                    scope=ErrorScope.TASK,
                    ref_id=task_id,
                )
            doc = session.get(DocumentModel, job.doc_id)
            if doc is None or doc.object_id is None:
                return self._fail_task(
                    claimed,
                    seq=seq,
                    stage=TaskStage.VALIDATE,
                    code=ErrorCode.RESOURCE_NOT_FOUND,
                    scope=ErrorScope.DOCUMENT,
                    ref_id=str(job.doc_id),
                )
            batch = session.get(UploadBatchModel, doc.batch_id)
            obj = session.get(ObjectModel, doc.object_id)
            if batch is None or obj is None:
                return self._fail_task(
                    claimed,
                    seq=seq,
                    stage=TaskStage.VALIDATE,
                    code=ErrorCode.RESOURCE_NOT_FOUND,
                    scope=ErrorScope.DOCUMENT,
                    ref_id=str(doc.id),
                )

            # Authoritative re-read from DB before executing parser.
            sensitivity = SensitivityLevel(batch.sensitivity_level)
            obj_sensitivity = SensitivityLevel(obj.sensitivity_level)
            requested_route = ParseRoute(job.route)
            if (
                sensitivity == SensitivityLevel.SENSITIVE
                or obj_sensitivity == SensitivityLevel.SENSITIVE
            ) and requested_route == ParseRoute.EXTERNAL:
                self._audit_repo.append(
                    session,
                    request_id=uuid.uuid4(),
                    action=AuditAction.ROUTE_DENIED.value,
                    resource_type="DOCUMENT",
                    resource_id=doc.id,
                    company_id=batch.company_id,
                    sensitivity_level=SensitivityLevel.SENSITIVE.value,
                    decision="DENIED",
                    reason_code=ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE.value,
                    context={"task_id": task_id, "doc_id": str(doc.id)},
                )
                return self._fail_task(
                    claimed,
                    seq=seq,
                    stage=TaskStage.VALIDATE,
                    code=ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE,
                    scope=ErrorScope.DOCUMENT,
                    ref_id=str(doc.id),
                )

            source_ref = SourceRef(
                object_id=str(obj.id),
                version_id=obj.version_id,
                sha256=bytes32_to_hex(obj.sha256),
                media_type=doc.media_type,
                sensitivity_level=sensitivity,
                doc_id=str(doc.id),
                batch_id=str(batch.id),
                company_id=str(batch.company_id) if batch.company_id else None,
                size_bytes=obj.size_bytes,
            )
            doc_id_str = str(doc.id)
            batch_id_str = str(batch.id)
            company_id_str = str(batch.company_id) if batch.company_id else None
            parser_version = job.parser_version

        # Transition VALIDATE -> PARSE
        self._renew_lease_or_abort(task_id, rev)
        seq += 1
        snap = self._task_store.commit(
            TaskSnapshot(
                task_id=task_id,
                kind=TaskKind.PARSE,
                status=TaskStatus.RUNNING,
                stage=TaskStage.PARSE,
                completed_units=0,
                total_units=0,
                revision=rev,
                last_event_id=str(seq),
            ),
            [
                TaskEvent(
                    task_id=task_id,
                    id=seq,
                    event=SseEventType.STAGE_CHANGED,
                    data=StageChangedEventData(
                        task_id=task_id,
                        revision=rev + 1,
                        status=TaskStatus.RUNNING,
                        stage=TaskStage.PARSE,
                        completed_units=0,
                        total_units=0,
                    ),
                )
            ],
            expected_revision=rev,
            lease_owner=self._lease_owner,
        )
        rev = snap.revision

        parse_req = ParseRequest(
            doc_id=doc_id_str,
            source_ref=source_ref,
            route=requested_route,
            parser_version=parser_version,
            task_id=task_id,
        )
        try:
            with LeaseHeartbeat(
                task_store=self._task_store,
                task_id=task_id,
                lease_owner=self._lease_owner,
                revision=rev,
                lease_seconds=self._lease_seconds,
                interval_seconds=self._renew_interval_seconds,
            ) as hb:
                ir = self._parse_with_optional_permit(parse_req)
            hb.assert_active()
        except TaskLeaseLostError:
            raise
        except ApdContractError as exc:
            return self._fail_task(
                snap,
                seq=seq,
                stage=TaskStage.PARSE,
                code=exc.code,
                scope=ErrorScope.DOCUMENT,
                ref_id=doc_id_str,
            )
        except Exception:
            return self._fail_task(
                snap,
                seq=seq,
                stage=TaskStage.PARSE,
                code=ErrorCode.PARSE_INVALID_IR,
                scope=ErrorScope.DOCUMENT,
                ref_id=doc_id_str,
            )

        # Verify cleaned IR contains zero residual credentials before storage.
        ir_json_str = ir.model_dump_json()
        if detect_credentials(ir_json_str) > 0:
            return self._fail_task(
                snap,
                seq=seq,
                stage=TaskStage.CLASSIFY,
                code=ErrorCode.PARSE_INVALID_IR,
                scope=ErrorScope.DOCUMENT,
                ref_id=doc_id_str,
            )

        if not ir.pages:
            return self._fail_task(
                snap,
                seq=seq,
                stage=TaskStage.PARSE,
                code=ErrorCode.PARSE_PAGE_FAILED,
                scope=ErrorScope.DOCUMENT,
                ref_id=doc_id_str,
            )

        ir_bytes = ir_json_str.encode("utf-8")
        ir_sha = sha256_hex(ir_bytes)
        ir_obj_uuid = uuid.uuid4()
        ir_key = build_case_artifact_key(
            company_id=company_id_str,
            batch_id=batch_id_str,
            task_id=task_id,
            kind="ir",
            sha256=ir_sha,
        )
        ir_ref = SourceRef(
            object_id=str(ir_obj_uuid),
            version_id="pending",
            sha256=ir_sha,
            media_type="application/json",
            sensitivity_level=sensitivity,
            doc_id=doc_id_str,
            batch_id=batch_id_str,
            company_id=company_id_str,
            size_bytes=len(ir_bytes),
        )
        put_kwargs: dict[str, Any] = {}
        if hasattr(self._object_store, "ensure_buckets"):
            put_kwargs = {
                "bucket": StorageBucket.CASE_ARTIFACTS,
                "object_key": ir_key,
                "purpose": ObjectPurpose.IR,
            }
        self._renew_lease_or_abort(task_id, rev)
        stored_ir = self._object_store.put_verified(
            ir_ref,
            ir_bytes,
            expected_sha256=ir_sha,
            **put_kwargs,
        )

        final_status = (
            TaskStatus.PARTIAL_SUCCESS if ir.failed_pages else TaskStatus.SUCCEEDED
        )
        errors = [
            ErrorItem(
                scope=ErrorScope.PAGE,
                ref_id=doc_id_str,
                code=fp.error_code,
                retryable=False,
                page=fp.page,
            )
            for fp in ir.failed_pages
        ]

        next_rev = rev + 1
        events: list[TaskEvent] = []
        seq += 1
        events.append(
            TaskEvent(
                task_id=task_id,
                id=seq,
                event=SseEventType.DOC_PARSED,
                data=DocParsedEventData(
                    task_id=task_id,
                    revision=next_rev,
                    doc_id=doc_id_str,
                    page_count=ir.page_count,
                    failed_page_count=len(ir.failed_pages),
                ),
            )
        )
        for fp in ir.failed_pages:
            seq += 1
            events.append(
                TaskEvent(
                    task_id=task_id,
                    id=seq,
                    event=SseEventType.ERROR,
                    data=ErrorEventData(
                        task_id=task_id,
                        revision=next_rev,
                        code=fp.error_code,
                        scope=ErrorScope.PAGE,
                        ref_id=doc_id_str,
                        retryable=False,
                    ),
                )
            )
        seq += 1
        events.append(
            TaskEvent(
                task_id=task_id,
                id=seq,
                event=SseEventType.STAGE_CHANGED,
                data=StageChangedEventData(
                    task_id=task_id,
                    revision=next_rev,
                    status=final_status,
                    stage=TaskStage.STORE,
                    completed_units=len(ir.pages),
                    total_units=ir.page_count,
                ),
            )
        )

        try:
            with session_scope(self._session_factory) as session:
                assert_task_lease_in_session(
                    session,
                    task_uuid=uuid.UUID(task_id),
                    lease_owner=self._lease_owner,
                    expected_revision=rev,
                )
                session.add(
                    ParseArtifactModel(
                        parse_task_id=uuid.UUID(task_id),
                        ir_object_id=uuid.UUID(stored_ir.object_id),
                        schema_version=ir.schema_version,
                        parser_version=ir.parser_version,
                        route=ir.route.value,
                        page_count=ir.page_count,
                        failed_pages=[fp.model_dump(mode="json") for fp in ir.failed_pages],
                        classifications=[c.model_dump(mode="json") for c in ir.classifications],
                        duration_ms=ir.duration_ms,
                        peak_rss_bytes=ir.peak_rss_bytes,
                        cost=ir.cost,
                        currency=ir.currency,
                        ir_hash=hex_to_bytes32(ir_sha),
                    )
                )
                session.execute(
                    sa.update(DocumentModel)
                    .where(DocumentModel.id == uuid.UUID(doc_id_str))
                    .values(page_count=ir.page_count)
                )

            return self._task_store.commit(
                TaskSnapshot(
                    task_id=task_id,
                    kind=TaskKind.PARSE,
                    status=final_status,
                    stage=TaskStage.STORE,
                    completed_units=len(ir.pages),
                    total_units=ir.page_count,
                    revision=rev,
                    last_event_id=str(seq),
                    error_code=ErrorCode.PARSE_PAGE_FAILED if ir.failed_pages else None,
                    errors=errors,
                ),
                events,
                expected_revision=rev,
                lease_owner=self._lease_owner,
            )
        except Exception:
            with contextlib.suppress(Exception), session_scope(self._session_factory) as session:
                session.execute(
                    sa.delete(ParseArtifactModel).where(
                        ParseArtifactModel.parse_task_id == uuid.UUID(task_id),
                        ParseArtifactModel.ir_object_id == uuid.UUID(stored_ir.object_id),
                    )
                )
            self._cleanup_unpublished_object(stored_ir)
            raise

    def _parse_with_optional_permit(self, parse_req: ParseRequest) -> ParseIR:
        if self._engine is not None:
            with self._lock_manager.heavy_compute_permit(
                self._engine,
                is_eval=False,
                blocking=True,
            ):
                return self._parser_adapter.parse(parse_req)
        return self._parser_adapter.parse(parse_req)

    def _fail_task(
        self,
        snap: TaskSnapshot,
        *,
        seq: int,
        stage: TaskStage,
        code: ErrorCode,
        scope: ErrorScope,
        ref_id: str,
    ) -> TaskSnapshot:
        next_rev = snap.revision + 1
        err_item = ErrorItem(scope=scope, ref_id=ref_id, code=code, retryable=False)
        ev1 = TaskEvent(
            task_id=snap.task_id,
            id=seq + 1,
            event=SseEventType.ERROR,
            data=ErrorEventData(
                task_id=snap.task_id,
                revision=next_rev,
                code=code,
                scope=scope,
                ref_id=ref_id,
                retryable=False,
            ),
        )
        ev2 = TaskEvent(
            task_id=snap.task_id,
            id=seq + 2,
            event=SseEventType.STAGE_CHANGED,
            data=StageChangedEventData(
                task_id=snap.task_id,
                revision=next_rev,
                status=TaskStatus.FAILED,
                stage=stage,
                completed_units=snap.completed_units,
                total_units=snap.total_units,
            ),
        )
        return self._task_store.commit(
            TaskSnapshot(
                task_id=snap.task_id,
                kind=TaskKind.PARSE,
                status=TaskStatus.FAILED,
                stage=stage,
                completed_units=snap.completed_units,
                total_units=snap.total_units,
                revision=snap.revision,
                last_event_id=str(seq + 2),
                error_code=code,
                errors=[err_item],
            ),
            [ev1, ev2],
            expected_revision=snap.revision,
            lease_owner=self._lease_owner,
        )
