"""PostgreSQL transactional TaskStore implementation (outbox, leases, optimistic fencing)."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import sqlalchemy as sa
from pydantic import TypeAdapter
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session, sessionmaker

from apd.contracts import (
    ApdContractError,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    SseEventType,
    StageChangedEventData,
    TaskEvent,
    TaskEventData,
    TaskKind,
    TaskSnapshot,
    TaskStage,
    TaskStatus,
)
from apd.storage.db import session_scope
from apd.storage.models import TaskEventModel, TaskModel

_EVENT_DATA_ADAPTER: TypeAdapter[TaskEventData] = TypeAdapter(
    cast(Any, TaskEventData)
)
_TERMINAL_STATUSES: frozenset[TaskStatus] = frozenset(
    {
        TaskStatus.SUCCEEDED,
        TaskStatus.PARTIAL_SUCCESS,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
    }
)


def _parse_uuid(value: str, *, field_name: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            f"{field_name} must be a valid UUID string",
            errors=[
                ErrorItem(
                    scope=ErrorScope.TASK,
                    ref_id=value or field_name,
                    code=ErrorCode.REQ_INVALID,
                    retryable=False,
                )
            ],
        ) from exc


def _row_to_snapshot(row: TaskModel, *, last_event_id: int) -> TaskSnapshot:
    errors = [ErrorItem.model_validate(item) for item in (row.errors or [])]
    snap = row.snapshot if isinstance(row.snapshot, dict) else {}
    kind = TaskKind(row.kind)
    company_id = str(row.company_id) if row.company_id is not None else snap.get("company_id")
    batch_id = snap.get("batch_id")
    template_id = snap.get("template_id")
    if snap.get("resource_id"):
        resource_id = snap.get("resource_id")
    elif kind == TaskKind.FILL:
        resource_id = str(row.id)
    else:
        resource_id = (
            snap.get("doc_id")
            or template_id
            or snap.get("dataset_id")
            or batch_id
            or str(row.id)
        )
    return TaskSnapshot(
        task_id=str(row.id),
        kind=kind,
        status=TaskStatus(row.status),
        stage=TaskStage(row.stage),
        completed_units=row.completed_units,
        total_units=row.total_units,
        revision=row.revision,
        last_event_id=str(last_event_id),
        cancel_requested=row.cancel_requested,
        company_id=str(company_id) if isinstance(company_id, str) else None,
        batch_id=str(batch_id) if isinstance(batch_id, str) else None,
        template_id=str(template_id) if isinstance(template_id, str) else None,
        resource_id=str(resource_id) if resource_id is not None else None,
        created_at=row.created_at,
        error_code=ErrorCode(row.error_code) if row.error_code else None,
        errors=errors,
    )


def _row_to_event(row: TaskEventModel) -> TaskEvent:
    event_data = _EVENT_DATA_ADAPTER.validate_python(row.payload)
    return TaskEvent(
        task_id=str(row.task_id),
        id=row.seq,
        event=SseEventType(row.event_type),
        data=event_data,
    )


class PostgresTaskStore:
    """PostgreSQL implementation of the `TaskStore` Protocol with simplified outbox & leases."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        default_created_by: uuid.UUID | None = None,
        on_committed: Callable[[TaskSnapshot, list[TaskEvent]], None] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._default_created_by = default_created_by
        self._on_committed = on_committed

    def enqueue(
        self,
        snapshot: TaskSnapshot,
        events: list[TaskEvent],
        *,
        created_by: uuid.UUID | str | None = None,
        company_id: uuid.UUID | str | None = None,
        snapshot_params: dict[str, Any] | None = None,
        next_attempt_at: datetime | None = None,
    ) -> TaskSnapshot:
        """Persist initial QUEUED task and outbox events in one transaction."""
        if snapshot.status != TaskStatus.QUEUED:
            raise ApdContractError(
                ErrorCode.TASK_STATE_CONFLICT,
                "Newly enqueued task must start in QUEUED status",
            )

        task_uuid = _parse_uuid(snapshot.task_id, field_name="task_id")
        creator_uuid: uuid.UUID | None
        if isinstance(created_by, uuid.UUID):
            creator_uuid = created_by
        elif isinstance(created_by, str):
            creator_uuid = _parse_uuid(created_by, field_name="created_by")
        else:
            creator_uuid = self._default_created_by
        if creator_uuid is None:
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                "created_by is required when enqueueing a task",
            )

        company_uuid: uuid.UUID | None = None
        if isinstance(company_id, uuid.UUID):
            company_uuid = company_id
        elif isinstance(company_id, str):
            company_uuid = _parse_uuid(company_id, field_name="company_id")

        now_utc = datetime.now(UTC)
        last_seq = 0

        with session_scope(self._session_factory) as session:
            task_row = TaskModel(
                id=task_uuid,
                kind=snapshot.kind.value,
                company_id=company_uuid,
                created_by=creator_uuid,
                status=snapshot.status.value,
                stage=snapshot.stage.value,
                completed_units=snapshot.completed_units,
                total_units=snapshot.total_units,
                revision=snapshot.revision,
                attempt=0,
                lease_until=None,
                lease_owner=None,
                next_attempt_at=next_attempt_at or now_utc,
                cancel_requested=snapshot.cancel_requested,
                error_code=snapshot.error_code.value if snapshot.error_code else None,
                errors=[err.model_dump(mode="json") for err in snapshot.errors],
                snapshot=snapshot_params or {},
            )
            session.add(task_row)
            session.flush()

            last_seq = self._insert_events(session, task_uuid, events, prev_max_seq=0)
            committed_snapshot = _row_to_snapshot(task_row, last_event_id=last_seq)

        self._notify(committed_snapshot, events)
        return committed_snapshot

    def claim(
        self,
        task_id: str,
        lease_owner: str,
        lease_until: datetime,
    ) -> TaskSnapshot | None:
        """Atomically claim a queued/due task and increment attempt and revision."""
        task_uuid = _parse_uuid(task_id, field_name="task_id")
        now_utc = datetime.now(UTC)

        with session_scope(self._session_factory) as session:
            row = session.execute(
                sa.select(TaskModel)
                .where(
                    TaskModel.id == task_uuid,
                    TaskModel.status == TaskStatus.QUEUED.value,
                    TaskModel.cancel_requested.is_(False),
                    sa.or_(
                        TaskModel.next_attempt_at.is_(None),
                        TaskModel.next_attempt_at <= now_utc,
                    ),
                )
                .with_for_update(skip_locked=True)
            ).scalar_one_or_none()

            if row is None:
                return None

            row.status = TaskStatus.RUNNING.value
            row.attempt += 1
            row.revision += 1
            row.lease_owner = lease_owner
            row.lease_until = lease_until
            if row.started_at is None:
                row.started_at = now_utc
            session.flush()

            last_seq = self._max_event_seq(session, task_uuid)
            return _row_to_snapshot(row, last_event_id=last_seq)

    def renew(
        self,
        task_id: str,
        lease_owner: str,
        revision: int,
        lease_until: datetime,
    ) -> bool:
        """Renew an active lease matching RUNNING status, owner, revision, and active lease."""
        task_uuid = _parse_uuid(task_id, field_name="task_id")
        now_utc = datetime.now(UTC)

        with session_scope(self._session_factory) as session:
            result = cast(
                CursorResult[Any],
                session.execute(
                    sa.update(TaskModel)
                    .where(
                        TaskModel.id == task_uuid,
                        TaskModel.status == TaskStatus.RUNNING.value,
                        TaskModel.lease_owner == lease_owner,
                        TaskModel.revision == revision,
                        TaskModel.lease_until.is_not(None),
                        TaskModel.lease_until > now_utc,
                    )
                    .values(lease_until=lease_until)
                ),
            )
            return int(result.rowcount or 0) == 1

    def commit(
        self,
        snapshot: TaskSnapshot,
        events: list[TaskEvent],
        *,
        expected_revision: int,
        lease_owner: str,
    ) -> TaskSnapshot:
        """Commit updated task state and ordered events if lease and revision match."""
        task_uuid = _parse_uuid(snapshot.task_id, field_name="task_id")
        now_utc = datetime.now(UTC)

        with session_scope(self._session_factory) as session:
            row = session.execute(
                sa.select(TaskModel).where(TaskModel.id == task_uuid).with_for_update()
            ).scalar_one_or_none()

            if row is None:
                raise ApdContractError(
                    ErrorCode.RESOURCE_NOT_FOUND,
                    f"Task {snapshot.task_id} not found",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.TASK,
                            ref_id=snapshot.task_id,
                            code=ErrorCode.RESOURCE_NOT_FOUND,
                            retryable=False,
                        )
                    ],
                )

            if (
                row.status != TaskStatus.RUNNING.value
                or row.lease_owner != lease_owner
                or row.revision != expected_revision
                or row.lease_until is None
                or row.lease_until <= now_utc
            ):
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Task lease or revision is stale; rejecting late commit",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.TASK,
                            ref_id=snapshot.task_id,
                            code=ErrorCode.TASK_STATE_CONFLICT,
                            retryable=False,
                        )
                    ],
                )

            next_revision = expected_revision + 1
            row.status = snapshot.status.value
            row.stage = snapshot.stage.value
            row.completed_units = snapshot.completed_units
            row.total_units = snapshot.total_units
            row.revision = next_revision
            row.error_code = snapshot.error_code.value if snapshot.error_code else None
            row.errors = [err.model_dump(mode="json") for err in snapshot.errors]

            if snapshot.status == TaskStatus.QUEUED:
                row.lease_owner = None
                row.lease_until = None
                row.next_attempt_at = now_utc
            elif snapshot.status in _TERMINAL_STATUSES:
                row.lease_owner = None
                row.lease_until = None
                row.finished_at = now_utc

            prev_max_seq = self._max_event_seq(session, task_uuid)
            last_seq = self._insert_events(session, task_uuid, events, prev_max_seq=prev_max_seq)
            session.flush()
            committed_snapshot = _row_to_snapshot(row, last_event_id=last_seq)

        self._notify(committed_snapshot, events)
        return committed_snapshot

    def replay(self, task_id: str, after_event_id: int = 0) -> list[TaskEvent]:
        """Replay ordered task events strictly after `after_event_id`."""
        task_uuid = _parse_uuid(task_id, field_name="task_id")
        with session_scope(self._session_factory) as session:
            rows = session.execute(
                sa.select(TaskEventModel)
                .where(
                    TaskEventModel.task_id == task_uuid,
                    TaskEventModel.seq > after_event_id,
                )
                .order_by(TaskEventModel.seq.asc())
            ).scalars().all()
            return [_row_to_event(row) for row in rows]

    def get_snapshot(self, task_id: str) -> TaskSnapshot | None:
        """Load the authoritative current TaskSnapshot from PostgreSQL."""
        task_uuid = _parse_uuid(task_id, field_name="task_id")
        with session_scope(self._session_factory) as session:
            row = session.get(TaskModel, task_uuid)
            if row is None:
                return None
            last_seq = self._max_event_seq(session, task_uuid)
            return _row_to_snapshot(row, last_event_id=last_seq)

    def list_due_queued(
        self,
        *,
        now: datetime | None = None,
        limit: int = 100,
    ) -> list[tuple[str, int]]:
        """List due QUEUED tasks (task_id, attempt) for the outbox periodic scanner."""
        cutoff = now or datetime.now(UTC)
        with session_scope(self._session_factory) as session:
            rows = session.execute(
                sa.select(TaskModel.id, TaskModel.attempt)
                .where(
                    TaskModel.status == TaskStatus.QUEUED.value,
                    TaskModel.cancel_requested.is_(False),
                    sa.or_(
                        TaskModel.next_attempt_at.is_(None),
                        TaskModel.next_attempt_at <= cutoff,
                    ),
                )
                .order_by(TaskModel.next_attempt_at.asc().nullsfirst(), TaskModel.created_at.asc())
                .limit(limit)
            ).all()
            return [(str(row[0]), int(row[1])) for row in rows]

    def request_cancel(self, task_id: str) -> TaskSnapshot:
        """Cancel a QUEUED task immediately or flag cancel_requested on a RUNNING task."""
        task_uuid = _parse_uuid(task_id, field_name="task_id")
        now_utc = datetime.now(UTC)
        emitted: list[TaskEvent] = []

        with session_scope(self._session_factory) as session:
            row = session.execute(
                sa.select(TaskModel).where(TaskModel.id == task_uuid).with_for_update()
            ).scalar_one_or_none()

            if row is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, f"Task {task_id} not found")

            current_status = TaskStatus(row.status)
            if current_status in _TERMINAL_STATUSES:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    f"Task {task_id} is already in terminal status {current_status}",
                )

            last_seq = self._max_event_seq(session, task_uuid)
            row.cancel_requested = True
            row.revision += 1

            if current_status == TaskStatus.QUEUED:
                row.status = TaskStatus.CANCELLED.value
                row.finished_at = now_utc
                next_seq = last_seq + 1
                cancel_event = TaskEvent(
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
                last_seq = self._insert_events(
                    session, task_uuid, [cancel_event], prev_max_seq=last_seq
                )
                emitted = [cancel_event]

            session.flush()
            snap = _row_to_snapshot(row, last_event_id=last_seq)

        if emitted:
            self._notify(snap, emitted)
        return snap

    def requeue_expired_leases(
        self,
        *,
        now: datetime | None = None,
        max_attempts: int = 3,
        retry_delay_seconds: int = 5,
    ) -> list[TaskSnapshot]:
        """Recover expired RUNNING leases by requeuing within budget or failing."""
        cutoff = now or datetime.now(UTC)
        recovered: list[tuple[TaskSnapshot, list[TaskEvent]]] = []

        with session_scope(self._session_factory) as session:
            rows = session.execute(
                sa.select(TaskModel)
                .where(
                    TaskModel.status == TaskStatus.RUNNING.value,
                    TaskModel.lease_until.is_not(None),
                    TaskModel.lease_until <= cutoff,
                )
                .with_for_update(skip_locked=True)
            ).scalars().all()

            for row in rows:
                row.revision += 1
                row.lease_owner = None
                row.lease_until = None
                last_seq = self._max_event_seq(session, row.id)

                if row.attempt < max_attempts and not row.cancel_requested:
                    row.status = TaskStatus.QUEUED.value
                    row.next_attempt_at = cutoff + timedelta(seconds=retry_delay_seconds)
                    target_status = TaskStatus.QUEUED
                else:
                    row.status = TaskStatus.FAILED.value
                    row.finished_at = cutoff
                    row.error_code = ErrorCode.SYS_UNAVAILABLE.value
                    target_status = TaskStatus.FAILED

                evt = TaskEvent(
                    task_id=str(row.id),
                    id=last_seq + 1,
                    event=SseEventType.STAGE_CHANGED,
                    data=StageChangedEventData(
                        task_id=str(row.id),
                        revision=row.revision,
                        status=target_status,
                        stage=TaskStage(row.stage),
                        completed_units=row.completed_units,
                        total_units=row.total_units,
                    ),
                )
                last_seq = self._insert_events(session, row.id, [evt], prev_max_seq=last_seq)
                recovered.append((_row_to_snapshot(row, last_event_id=last_seq), [evt]))

        for snap, evts in recovered:
            self._notify(snap, evts)
        return [snap for snap, _ in recovered]

    def _max_event_seq(self, session: Session, task_uuid: uuid.UUID) -> int:
        val = session.execute(
            sa.select(sa.func.coalesce(sa.func.max(TaskEventModel.seq), 0)).where(
                TaskEventModel.task_id == task_uuid
            )
        ).scalar_one()
        return int(val)

    def _insert_events(
        self,
        session: Session,
        task_uuid: uuid.UUID,
        events: list[TaskEvent],
        *,
        prev_max_seq: int,
    ) -> int:
        current_seq = prev_max_seq
        for event in events:
            if event.task_id != str(task_uuid):
                raise ApdContractError(
                    ErrorCode.REQ_INVALID,
                    f"Event task_id {event.task_id!r} does not match target task {task_uuid}",
                )
            if event.id <= current_seq:
                raise ApdContractError(
                    ErrorCode.REQ_INVALID,
                    f"TaskEvent id {event.id} must be strictly greater than {current_seq}",
                )
            current_seq = event.id
            session.add(
                TaskEventModel(
                    task_id=task_uuid,
                    seq=event.id,
                    event_type=event.event.value,
                    payload=event.data.model_dump(mode="json"),
                )
            )
        return current_seq

    def _notify(self, snapshot: TaskSnapshot, events: list[TaskEvent]) -> None:
        if self._on_committed is not None:
            self._on_committed(snapshot, events)
