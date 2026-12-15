"""Outbox relay, Redis outage fallback, and periodic expired-lease recovery."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

import sqlalchemy as sa
from redis.exceptions import RedisError
from sqlalchemy.orm import Session, sessionmaker

from apd.contracts import TaskEvent, TaskKind, TaskSnapshot, TaskStatus
from apd.storage import PostgresTaskStore, RedisCoordinationStore, session_scope
from apd.storage.models import TaskModel


def queue_for_task_kind(kind: TaskKind) -> str:
    """Route online tasks vs evaluation tasks to isolated Celery queues."""
    if kind in {TaskKind.PARSER_EVAL, TaskKind.LLM_EVAL}:
        return "eval"
    return "online"


@dataclass(frozen=True)
class OutboxRecoveryReport:
    """Summary of a single outbox rescan & lease recovery tick."""

    requeued_expired_count: int
    scanned_due_count: int
    dispatched_count: int
    redis_available: bool


class TaskOutboxCoordinator:
    """Coordinates DB commits -> Redis notifications, 60s dedup dispatch, and DB recovery."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        task_store: PostgresTaskStore,
        redis_store: RedisCoordinationStore | None,
        enqueue_broker: Callable[[str, str], None],
        dedup_ttl_seconds: int = 60,
    ) -> None:
        self._session_factory = session_factory
        self._task_store = task_store
        self._redis_store = redis_store
        self._enqueue_broker = enqueue_broker
        self._dedup_ttl_seconds = dedup_ttl_seconds

    def on_committed(self, snapshot: TaskSnapshot, events: list[TaskEvent]) -> None:
        """Best-effort cache & Pub/Sub notification hook for `PostgresTaskStore`."""
        if self._redis_store is None:
            return
        try:
            self._redis_store.cache_task_snapshot(snapshot)
            if events:
                max_seq = max(evt.id for evt in events)
                self._redis_store.publish_event_seq(snapshot.task_id, max_seq)
        except RedisError:
            pass

    def dispatch_task(self, task_id: str, attempt: int, *, kind: TaskKind) -> bool:
        """Dispatch a due task to its queue if the 60s Redis dedup key is absent."""
        if self._redis_store is None:
            return False
        queue = queue_for_task_kind(kind)
        try:
            should_send = self._redis_store.mark_dispatch_sent(
                task_id,
                attempt,
                ttl_seconds=self._dedup_ttl_seconds,
            )
            if not should_send:
                return False
            self._enqueue_broker(queue, task_id)
            return True
        except RedisError:
            return False

    def rescan_and_recover(
        self,
        *,
        now: datetime | None = None,
        max_attempts: int = 3,
        retry_delay_seconds: int = 5,
        limit: int = 100,
    ) -> OutboxRecoveryReport:
        """Recover expired RUNNING leases and re-dispatch due QUEUED tasks (15s timer)."""
        cutoff = now or datetime.now(UTC)
        recovered = self._task_store.requeue_expired_leases(
            now=cutoff,
            max_attempts=max_attempts,
            retry_delay_seconds=retry_delay_seconds,
        )

        with session_scope(self._session_factory) as session:
            due_rows = session.execute(
                sa.select(TaskModel.id, TaskModel.attempt, TaskModel.kind)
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

        redis_ok = False
        if self._redis_store is not None:
            try:
                redis_ok = self._redis_store.ping()
            except RedisError:
                redis_ok = False

        dispatched = 0
        if redis_ok:
            for tid, attempt, kind_str in due_rows:
                if self.dispatch_task(str(tid), int(attempt), kind=TaskKind(kind_str)):
                    dispatched += 1

        return OutboxRecoveryReport(
            requeued_expired_count=len(recovered),
            scanned_due_count=len(due_rows),
            dispatched_count=dispatched,
            redis_available=redis_ok,
        )
