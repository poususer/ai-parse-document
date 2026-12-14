"""Transactional task execution engine with leases, optimistic fencing, and retries."""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session, sessionmaker

from apd.contracts import (
    TASK_STAGE_SEQUENCE,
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
from apd.storage import PostgresTaskStore, session_scope
from apd.storage.models import TaskModel

TERMINAL_TASK_STATUSES: frozenset[TaskStatus] = frozenset(
    {
        TaskStatus.SUCCEEDED,
        TaskStatus.PARTIAL_SUCCESS,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
    }
)


def validate_stage_transition(kind: TaskKind, current: TaskStage, target: TaskStage) -> None:
    """Enforce monotonic stage progression along `TASK_STAGE_SEQUENCE[kind]`."""
    seq = TASK_STAGE_SEQUENCE[kind]
    if current not in seq or target not in seq:
        raise ApdContractError(
            ErrorCode.TASK_STATE_CONFLICT,
            f"Stage {target.value} is not valid for task kind {kind.value}",
        )
    if seq.index(target) < seq.index(current):
        raise ApdContractError(
            ErrorCode.TASK_STATE_CONFLICT,
            f"Cannot regress stage from {current.value} to {target.value}",
        )


@dataclass
class TaskLeaseSession:
    """Active worker lease handle enforcing revision fencing and sequential event IDs."""

    task_store: PostgresTaskStore
    lease_owner: str
    snapshot: TaskSnapshot
    lease_seconds: int = 60
    _next_seq: int = 1

    def __post_init__(self) -> None:
        self._next_seq = int(self.snapshot.last_event_id) + 1

    @property
    def task_id(self) -> str:
        return self.snapshot.task_id

    @property
    def revision(self) -> int:
        return self.snapshot.revision

    def renew(self, *, lease_seconds: int | None = None) -> bool:
        """Extend the active lease in PostgreSQL if owner, status, and revision still match."""
        ttl = lease_seconds if lease_seconds is not None else self.lease_seconds
        new_until = datetime.now(UTC) + timedelta(seconds=ttl)
        return self.task_store.renew(
            self.task_id,
            self.lease_owner,
            self.revision,
            new_until,
        )

    def is_cancel_requested(self) -> bool:
        """Poll authoritative DB state at unit boundaries to check for cancellation."""
        latest = self.task_store.get_snapshot(self.task_id)
        if latest is None:
            return False
        return latest.cancel_requested

    def commit_events(
        self,
        *,
        status: TaskStatus | None = None,
        stage: TaskStage | None = None,
        completed_units: int | None = None,
        total_units: int | None = None,
        error_code: ErrorCode | None = None,
        errors: list[ErrorItem] | None = None,
        event_datas: list[TaskEventData] | None = None,
        emit_stage_changed: bool = True,
    ) -> TaskSnapshot:
        """Commit state updates and ordered sanitized events under optimistic revision fencing."""
        next_status = status if status is not None else self.snapshot.status
        next_stage = stage if stage is not None else self.snapshot.stage
        validate_stage_transition(self.snapshot.kind, self.snapshot.stage, next_stage)

        next_completed = (
            completed_units if completed_units is not None else self.snapshot.completed_units
        )
        next_total = total_units if total_units is not None else self.snapshot.total_units
        next_revision = self.snapshot.revision + 1
        next_errors = errors if errors is not None else list(self.snapshot.errors)
        next_error_code = error_code if error_code is not None else self.snapshot.error_code

        events: list[TaskEvent] = []
        seq = self._next_seq
        for data in event_datas or []:
            # Rebind revision to the target commit revision for consistency.
            bound_data = data.model_copy(update={"revision": next_revision})
            events.append(
                TaskEvent(
                    task_id=self.task_id,
                    id=seq,
                    event=bound_data.event_type,
                    data=bound_data,
                )
            )
            seq += 1

        if emit_stage_changed:
            stage_data = StageChangedEventData(
                task_id=self.task_id,
                revision=next_revision,
                status=next_status,
                stage=next_stage,
                completed_units=next_completed,
                total_units=next_total,
            )
            events.append(
                TaskEvent(
                    task_id=self.task_id,
                    id=seq,
                    event=SseEventType.STAGE_CHANGED,
                    data=stage_data,
                )
            )
            seq += 1

        updated = TaskSnapshot(
            task_id=self.task_id,
            kind=self.snapshot.kind,
            status=next_status,
            stage=next_stage,
            completed_units=next_completed,
            total_units=next_total,
            revision=next_revision,
            last_event_id=str(seq - 1 if events else int(self.snapshot.last_event_id)),
            cancel_requested=self.snapshot.cancel_requested,
            error_code=next_error_code,
            errors=next_errors,
        )

        committed = self.task_store.commit(
            updated,
            events,
            expected_revision=self.snapshot.revision,
            lease_owner=self.lease_owner,
        )
        self.snapshot = committed
        self._next_seq = int(committed.last_event_id) + 1
        return committed

    def requeue_for_retry(
        self,
        *,
        error_item: ErrorItem | None = None,
        error_code: ErrorCode | None = None,
    ) -> TaskSnapshot:
        """Transition RUNNING -> QUEUED for controlled retry without resetting completed units."""
        extra: list[TaskEventData] = []
        if error_item is not None:
            from apd.contracts import ErrorEventData

            extra.append(
                ErrorEventData(
                    task_id=self.task_id,
                    revision=self.snapshot.revision + 1,
                    code=error_item.code,
                    scope=error_item.scope,
                    ref_id=error_item.ref_id,
                    retryable=error_item.retryable,
                )
            )
        errors = list(self.snapshot.errors)
        if error_item is not None:
            errors.append(error_item)
        return self.commit_events(
            status=TaskStatus.QUEUED,
            error_code=error_code or (error_item.code if error_item else self.snapshot.error_code),
            errors=errors,
            event_datas=extra,
            emit_stage_changed=True,
        )

    def complete_terminal(
        self,
        status: TaskStatus,
        *,
        stage: TaskStage | None = None,
        completed_units: int | None = None,
        total_units: int | None = None,
        error_code: ErrorCode | None = None,
        errors: list[ErrorItem] | None = None,
        pre_events: list[TaskEventData] | None = None,
    ) -> TaskSnapshot:
        """Commit a terminal state with `stage_changed` guaranteed as the final event."""
        if status not in TERMINAL_TASK_STATUSES:
            raise ApdContractError(
                ErrorCode.TASK_STATE_CONFLICT,
                f"Status {status.value} is not a terminal task status",
            )
        return self.commit_events(
            status=status,
            stage=stage,
            completed_units=completed_units,
            total_units=total_units,
            error_code=error_code,
            errors=errors,
            event_datas=pre_events,
            emit_stage_changed=True,
        )


class TaskLeaseLostError(ApdContractError):
    """Raised when a worker's lease expires or is fenced by a newer revision."""

    def __init__(self, task_id: str, message: str = "Task lease expired or fenced") -> None:
        super().__init__(
            ErrorCode.TASK_STATE_CONFLICT,
            message,
            errors=[
                ErrorItem(
                    scope=ErrorScope.TASK,
                    ref_id=task_id,
                    code=ErrorCode.TASK_STATE_CONFLICT,
                    retryable=False,
                )
            ],
        )


def assert_task_lease_in_session(
    session: Session,
    *,
    task_uuid: uuid.UUID,
    lease_owner: str,
    expected_revision: int,
) -> TaskModel:
    """Lock the `tasks` row and verify active lease + fencing revision before domain writes."""
    now_utc = datetime.now(UTC)
    row = session.execute(
        sa.select(TaskModel).where(TaskModel.id == task_uuid).with_for_update()
    ).scalar_one_or_none()
    if (
        row is None
        or row.status != TaskStatus.RUNNING.value
        or row.lease_owner != lease_owner
        or row.revision != expected_revision
        or row.lease_until is None
        or row.lease_until <= now_utc
    ):
        raise TaskLeaseLostError(
            str(task_uuid),
            "Task lease or fencing revision is stale; aborting domain write",
        )
    return row


class LeaseHeartbeat:
    """Periodic background lease renewer bound to a fixed fencing revision."""

    def __init__(
        self,
        *,
        task_store: PostgresTaskStore,
        task_id: str,
        lease_owner: str,
        revision: int,
        lease_seconds: int,
        interval_seconds: float | None = None,
    ) -> None:
        self._task_store = task_store
        self._task_id = task_id
        self._lease_owner = lease_owner
        self._revision = revision
        self._lease_seconds = lease_seconds
        self._interval_seconds = (
            interval_seconds
            if interval_seconds is not None
            else max(0.05, min(float(lease_seconds) / 3.0, 30.0))
        )
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lease_lost = False

    @property
    def lease_lost(self) -> bool:
        """Return True if a periodic renewal detected lease expiry or fencing conflict."""
        return self._lease_lost

    def assert_active(self) -> None:
        """Raise TaskLeaseLostError if background renewal lost the lease."""
        if self._lease_lost:
            raise TaskLeaseLostError(self._task_id)

    def _run(self) -> None:
        while not self._stop_event.wait(timeout=self._interval_seconds):
            try:
                ok = self._task_store.renew(
                    self._task_id,
                    self._lease_owner,
                    self._revision,
                    datetime.now(UTC) + timedelta(seconds=self._lease_seconds),
                )
            except Exception:
                self._lease_lost = True
                break
            if not ok:
                self._lease_lost = True
                break

    def __enter__(self) -> LeaseHeartbeat:
        self._thread = threading.Thread(
            target=self._run,
            name=f"apd-lease-{self._task_id[:8]}",
            daemon=True,
        )
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None


class TaskExecutionEngine:
    """High-level task creation, lease claiming, DB-poll fallback, and expiry recovery."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        task_store: PostgresTaskStore,
        default_lease_seconds: int = 60,
    ) -> None:
        self._session_factory = session_factory
        self._task_store = task_store
        self._default_lease_seconds = default_lease_seconds

    def enqueue_task(
        self,
        *,
        kind: TaskKind,
        created_by: uuid.UUID | str,
        company_id: uuid.UUID | str | None = None,
        total_units: int = 0,
        snapshot_params: dict[str, Any] | None = None,
        next_attempt_at: datetime | None = None,
        task_id: str | None = None,
    ) -> TaskSnapshot:
        """Create a new QUEUED task at its initial stage with `stage_changed` event seq=1."""
        tid = task_id or str(uuid.uuid4())
        initial_stage = TASK_STAGE_SEQUENCE[kind][0]
        initial_snap = TaskSnapshot(
            task_id=tid,
            kind=kind,
            status=TaskStatus.QUEUED,
            stage=initial_stage,
            completed_units=0,
            total_units=total_units,
            revision=0,
            last_event_id="1",
        )
        initial_evt = TaskEvent(
            task_id=tid,
            id=1,
            event=SseEventType.STAGE_CHANGED,
            data=StageChangedEventData(
                task_id=tid,
                revision=0,
                status=TaskStatus.QUEUED,
                stage=initial_stage,
                completed_units=0,
                total_units=total_units,
            ),
        )
        return self._task_store.enqueue(
            initial_snap,
            [initial_evt],
            created_by=created_by,
            company_id=company_id,
            snapshot_params=snapshot_params,
            next_attempt_at=next_attempt_at,
        )

    def claim_task(
        self,
        task_id: str,
        *,
        lease_owner: str,
        lease_seconds: int | None = None,
    ) -> TaskLeaseSession | None:
        """Attempt to claim a specific task ID and return a fenced `TaskLeaseSession`."""
        ttl = lease_seconds if lease_seconds is not None else self._default_lease_seconds
        lease_until = datetime.now(UTC) + timedelta(seconds=ttl)
        claimed = self._task_store.claim(task_id, lease_owner, lease_until)
        if claimed is None:
            return None
        return TaskLeaseSession(
            task_store=self._task_store,
            lease_owner=lease_owner,
            snapshot=claimed,
            lease_seconds=ttl,
        )

    def claim_next_due(
        self,
        *,
        lease_owner: str,
        kinds: tuple[TaskKind, ...] | None = None,
        lease_seconds: int | None = None,
    ) -> TaskLeaseSession | None:
        """DB-polling fallback: claim the oldest due QUEUED task directly from PostgreSQL."""
        now_utc = datetime.now(UTC)
        with session_scope(self._session_factory) as session:
            stmt = (
                sa.select(TaskModel.id)
                .where(
                    TaskModel.status == TaskStatus.QUEUED.value,
                    TaskModel.cancel_requested.is_(False),
                    sa.or_(
                        TaskModel.next_attempt_at.is_(None),
                        TaskModel.next_attempt_at <= now_utc,
                    ),
                )
                .order_by(TaskModel.next_attempt_at.asc().nullsfirst(), TaskModel.created_at.asc())
                .limit(20)
            )
            if kinds:
                stmt = stmt.where(TaskModel.kind.in_([k.value for k in kinds]))
            candidate_ids = [str(row[0]) for row in session.execute(stmt).all()]

        for candidate_id in candidate_ids:
            leased = self.claim_task(
                candidate_id,
                lease_owner=lease_owner,
                lease_seconds=lease_seconds,
            )
            if leased is not None:
                return leased
        return None
