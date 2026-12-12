"""SSE event stream protocol with Last-Event-ID replay, 410 recovery, dedup, and auth checks."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from redis.exceptions import RedisError
from sqlalchemy.orm import Session, sessionmaker

from apd.contracts import (
    ApdContractError,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    SseEventType,
    StageChangedEventData,
    TaskEvent,
    TaskStatus,
)
from apd.storage import PostgresTaskStore, RedisCoordinationStore
from apd.storage.models import TaskEventModel, TaskModel
from apd.tasks.engine import TERMINAL_TASK_STATUSES


@dataclass(frozen=True)
class SseValidationResult:
    """Pre-stream validation outcome for `GET /tasks/{task_id}/events`."""

    task_id: str
    after_event_id: int
    already_completed: bool


def parse_last_event_id(raw: str | None) -> int:
    """Parse `Last-Event-ID` header as a non-negative integer; reject invalid formats."""
    if raw is None:
        return 0
    cleaned = raw.strip()
    if not cleaned or not cleaned.isdigit():
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            "Last-Event-ID must be a non-negative integer",
            errors=[
                ErrorItem(
                    scope=ErrorScope.TASK,
                    ref_id="Last-Event-ID",
                    code=ErrorCode.REQ_INVALID,
                    retryable=False,
                )
            ],
        )
    return int(cleaned)


def format_sse_frame(event: TaskEvent, *, include_retry: bool = False) -> str:
    """Serialize a validated `TaskEvent` into a single-line UTF-8 SSE frame (API §6.1)."""
    payload_dict = event.data.model_dump(mode="json", exclude={"event_type"})
    data_line = json.dumps(payload_dict, separators=(",", ":"), ensure_ascii=False)
    lines: list[str] = []
    if include_retry:
        lines.append("retry: 3000")
    lines.append(f"id: {event.id}")
    lines.append(f"event: {event.event.value}")
    lines.append(f"data: {data_line}")
    return "\n".join(lines) + "\n\n"


class SseEventStreamer:
    """Handles subscribe-then-replay SSE streaming, (task_id,id) dedup, and 410 expiry."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        task_store: PostgresTaskStore,
        redis_store: RedisCoordinationStore | None = None,
        retention_days: int = 7,
        heartbeat_interval_seconds: float = 15.0,
        poll_interval_seconds: float = 0.25,
    ) -> None:
        self._session_factory = session_factory
        self._task_store = task_store
        self._redis_store = redis_store
        self._retention_days = retention_days
        self._heartbeat_interval_seconds = heartbeat_interval_seconds
        self._poll_interval_seconds = poll_interval_seconds

    def validate_resume(
        self,
        session: Session,
        *,
        task_uuid: uuid.UUID,
        last_event_id: int,
        now: datetime | None = None,
    ) -> SseValidationResult:
        """Validate `Last-Event-ID` against retained `task_events`, detecting 400/410/204."""
        task_row = session.get(TaskModel, task_uuid)
        if task_row is None:
            raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Task not found")

        stats = session.execute(
            sa.select(
                sa.func.min(TaskEventModel.seq),
                sa.func.max(TaskEventModel.seq),
            ).where(TaskEventModel.task_id == task_uuid)
        ).one()
        min_seq: int | None = int(stats[0]) if stats[0] is not None else None
        max_seq: int = int(stats[1]) if stats[1] is not None else 0

        purged_before_raw = (task_row.snapshot or {}).get("events_purged_before_seq")
        purged_before = int(purged_before_raw) if isinstance(purged_before_raw, int) else None
        known_max_raw = (task_row.snapshot or {}).get("last_event_id")
        known_max = max(max_seq, int(known_max_raw) if isinstance(known_max_raw, int) else 0)

        if last_event_id > known_max:
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                "Last-Event-ID is ahead of task event sequence",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.TASK,
                        ref_id=str(task_uuid),
                        code=ErrorCode.REQ_INVALID,
                        retryable=False,
                    )
                ],
            )

        # Detect expired cursor (410 EVENT_CURSOR_EXPIRED).
        if min_seq is not None and min_seq > 1 and last_event_id < min_seq - 1:
            raise ApdContractError(
                ErrorCode.EVENT_CURSOR_EXPIRED,
                "Event cursor expired; fetch task snapshot to resynchronize",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.TASK,
                        ref_id=str(task_uuid),
                        code=ErrorCode.EVENT_CURSOR_EXPIRED,
                        retryable=False,
                    )
                ],
            )
        if purged_before is not None and purged_before > 1 and last_event_id < purged_before - 1:
            raise ApdContractError(
                ErrorCode.EVENT_CURSOR_EXPIRED,
                "Event cursor expired; fetch task snapshot to resynchronize",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.TASK,
                        ref_id=str(task_uuid),
                        code=ErrorCode.EVENT_CURSOR_EXPIRED,
                        retryable=False,
                    )
                ],
            )

        now_utc = now or datetime.now(UTC)
        status = TaskStatus(task_row.status)
        if (
            min_seq is None
            and status in TERMINAL_TASK_STATUSES
            and task_row.finished_at is not None
        ):
            finished_utc = (
                task_row.finished_at.replace(tzinfo=UTC)
                if task_row.finished_at.tzinfo is None
                else task_row.finished_at
            )
            if finished_utc <= now_utc - timedelta(days=self._retention_days):
                raise ApdContractError(
                    ErrorCode.EVENT_CURSOR_EXPIRED,
                    "Task event history retention window has expired",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.TASK,
                            ref_id=str(task_uuid),
                            code=ErrorCode.EVENT_CURSOR_EXPIRED,
                            retryable=False,
                        )
                    ],
                )

        already_completed = (
            status in TERMINAL_TASK_STATUSES and max_seq > 0 and last_event_id == max_seq
        )
        return SseValidationResult(
            task_id=str(task_uuid),
            after_event_id=last_event_id,
            already_completed=already_completed,
        )

    async def stream(
        self,
        *,
        task_id: str,
        after_event_id: int,
        recheck_auth: Callable[[], bool],
        max_cycles: int | None = None,
    ) -> AsyncIterator[str]:
        """Stream ordered, deduplicated SSE frames using subscribe-then-replay."""
        pubsub: Any | None = None
        if self._redis_store is not None:
            try:
                pubsub = self._redis_store.subscribe_task_events(task_id)
            except RedisError:
                pubsub = None

        seen_keys: set[tuple[str, int]] = set()
        last_sent_seq = after_event_id
        first_frame = True
        last_activity = time.monotonic()
        cycles = 0

        try:
            while max_cycles is None or cycles < max_cycles:
                cycles += 1
                if not recheck_auth():
                    return

                events = self._task_store.replay(task_id, after_event_id=last_sent_seq)
                terminal_sent = False
                for evt in events:
                    key = (evt.task_id, evt.id)
                    if key in seen_keys:
                        continue
                    if not recheck_auth():
                        return
                    seen_keys.add(key)
                    if evt.id > last_sent_seq:
                        last_sent_seq = evt.id
                    yield format_sse_frame(evt, include_retry=first_frame)
                    first_frame = False
                    last_activity = time.monotonic()
                    if (
                        evt.event == SseEventType.STAGE_CHANGED
                        and isinstance(evt.data, StageChangedEventData)
                        and evt.data.status in TERMINAL_TASK_STATUSES
                    ):
                        terminal_sent = True
                        break

                if terminal_sent:
                    return

                snap = self._task_store.get_snapshot(task_id)
                if snap is None:
                    return
                if snap.status in TERMINAL_TASK_STATUSES:
                    # One final DB replay check before exiting terminal stream.
                    tail = self._task_store.replay(task_id, after_event_id=last_sent_seq)
                    if not tail:
                        return
                    for evt in tail:
                        key = (evt.task_id, evt.id)
                        if key in seen_keys:
                            continue
                        if not recheck_auth():
                            return
                        seen_keys.add(key)
                        if evt.id > last_sent_seq:
                            last_sent_seq = evt.id
                        yield format_sse_frame(evt, include_retry=first_frame)
                        first_frame = False
                    return

                now_mono = time.monotonic()
                if now_mono - last_activity >= self._heartbeat_interval_seconds:
                    # Check DB for missed events right before emitting heartbeat.
                    if not recheck_auth():
                        return
                    missed = self._task_store.replay(task_id, after_event_id=last_sent_seq)
                    if missed:
                        continue
                    yield ": heartbeat\n\n"
                    last_activity = time.monotonic()

                # Wait for Redis Pub/Sub wake-up or fall back to DB poll interval.
                notified = False
                if pubsub is not None:
                    try:
                        msg = pubsub.get_message(timeout=0.05)
                        if msg is not None:
                            notified = True
                    except RedisError:
                        pubsub = None
                if not notified:
                    await asyncio.sleep(self._poll_interval_seconds)
        finally:
            if pubsub is not None:
                with contextlib.suppress(Exception):
                    pubsub.close()
