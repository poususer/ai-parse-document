"""Live PostgreSQL TaskStore and Redis OutboxDispatcher tests."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from apd.contracts import (
    ApdContractError,
    ErrorCode,
    SseEventType,
    StageChangedEventData,
    TaskEvent,
    TaskKind,
    TaskSnapshot,
    TaskStage,
    TaskStatus,
    TaskStore,
)
from apd.storage import OutboxDispatcher, PostgresTaskStore, RedisCoordinationStore


def _make_queued_snapshot(task_id: str) -> TaskSnapshot:
    return TaskSnapshot(
        task_id=task_id,
        kind=TaskKind.FILL,
        status=TaskStatus.QUEUED,
        stage=TaskStage.VALIDATE,
        completed_units=0,
        total_units=10,
        revision=0,
        last_event_id="1",
    )


def _stage_event(
    task_id: str,
    seq: int,
    revision: int,
    status: TaskStatus,
    stage: TaskStage,
    completed: int,
) -> TaskEvent:
    return TaskEvent(
        task_id=task_id,
        id=seq,
        event=SseEventType.STAGE_CHANGED,
        data=StageChangedEventData(
            task_id=task_id,
            revision=revision,
            status=status,
            stage=stage,
            completed_units=completed,
            total_units=10,
        ),
    )


def test_task_store_protocol_lifecycle_and_fencing(task_store: PostgresTaskStore) -> None:
    assert isinstance(task_store, TaskStore)
    task_id = str(uuid.uuid4())
    initial = _make_queued_snapshot(task_id)
    evt1 = _stage_event(task_id, 1, 0, TaskStatus.QUEUED, TaskStage.VALIDATE, 0)

    enqueued = task_store.enqueue(initial, [evt1])
    assert enqueued.status == TaskStatus.QUEUED
    assert enqueued.last_event_id == "1"

    lease_until = datetime.now(UTC) + timedelta(seconds=30)
    claimed = task_store.claim(task_id, "worker-1", lease_until)
    assert claimed is not None
    assert claimed.status == TaskStatus.RUNNING
    assert claimed.revision == 1

    # Second concurrent claim must return None.
    assert task_store.claim(task_id, "worker-2", lease_until) is None

    # Renew succeeds only with matching owner and revision.
    assert task_store.renew(task_id, "worker-1", 1, lease_until + timedelta(seconds=30))
    assert not task_store.renew(task_id, "worker-2", 1, lease_until + timedelta(seconds=30))
    assert not task_store.renew(task_id, "worker-1", 99, lease_until + timedelta(seconds=30))

    # Stale revision or wrong lease owner must reject late commit.
    running_update = claimed.model_copy(
        update={"stage": TaskStage.RENDER, "completed_units": 5, "revision": 2}
    )
    evt2 = _stage_event(task_id, 2, 2, TaskStatus.RUNNING, TaskStage.RENDER, 5)
    with pytest.raises(ApdContractError) as stale_exc:
        task_store.commit(
            running_update,
            [evt2],
            expected_revision=0,
            lease_owner="worker-1",
        )
    assert stale_exc.value.code == ErrorCode.TASK_STATE_CONFLICT

    with pytest.raises(ApdContractError) as wrong_owner_exc:
        task_store.commit(
            running_update,
            [evt2],
            expected_revision=1,
            lease_owner="worker-2",
        )
    assert wrong_owner_exc.value.code == ErrorCode.TASK_STATE_CONFLICT

    committed = task_store.commit(
        running_update,
        [evt2],
        expected_revision=1,
        lease_owner="worker-1",
    )
    assert committed.revision == 2
    assert committed.last_event_id == "2"

    done_snap = committed.model_copy(
        update={
            "status": TaskStatus.SUCCEEDED,
            "stage": TaskStage.STORE,
            "completed_units": 10,
            "revision": 3,
        }
    )
    evt3 = _stage_event(task_id, 3, 3, TaskStatus.SUCCEEDED, TaskStage.STORE, 10)
    final = task_store.commit(done_snap, [evt3], expected_revision=2, lease_owner="worker-1")
    assert final.status == TaskStatus.SUCCEEDED
    assert final.last_event_id == "3"

    replayed = task_store.replay(task_id, after_event_id=1)
    assert [e.id for e in replayed] == [2, 3]


def test_task_store_cancel_and_expired_lease_recovery(task_store: PostgresTaskStore) -> None:
    queued_id = str(uuid.uuid4())
    task_store.enqueue(
        _make_queued_snapshot(queued_id),
        [_stage_event(queued_id, 1, 0, TaskStatus.QUEUED, TaskStage.VALIDATE, 0)],
    )
    cancelled = task_store.request_cancel(queued_id)
    assert cancelled.status == TaskStatus.CANCELLED
    assert cancelled.cancel_requested is True
    lease_end = datetime.now(UTC) + timedelta(seconds=30)
    assert task_store.claim(queued_id, "worker-1", lease_end) is None

    expired_id = str(uuid.uuid4())
    task_store.enqueue(
        _make_queued_snapshot(expired_id),
        [_stage_event(expired_id, 1, 0, TaskStatus.QUEUED, TaskStage.VALIDATE, 0)],
    )
    past_lease = datetime.now(UTC) - timedelta(seconds=5)
    claimed = task_store.claim(expired_id, "worker-dead", past_lease)
    assert claimed is not None

    recovered = task_store.requeue_expired_leases(max_attempts=2, retry_delay_seconds=0)
    recovered_ids = {item.task_id for item in recovered}
    assert expired_id in recovered_ids
    refreshed = task_store.get_snapshot(expired_id)
    assert refreshed is not None
    assert refreshed.status == TaskStatus.QUEUED


def test_outbox_dedup_rescan_and_redis_outage_resilience(
    task_store: PostgresTaskStore,
    redis_store: RedisCoordinationStore,
) -> None:
    dispatched: list[tuple[str, str]] = []
    dispatcher = OutboxDispatcher(
        task_store,
        redis_store,
        lambda queue, tid: dispatched.append((queue, tid)),
        dedup_ttl_seconds=60,
    )

    task_id = str(uuid.uuid4())
    task_store.enqueue(
        _make_queued_snapshot(task_id),
        [_stage_event(task_id, 1, 0, TaskStatus.QUEUED, TaskStage.VALIDATE, 0)],
    )

    # First rescan dispatches once; immediate second rescan is suppressed by 60s dedup key.
    assert dispatcher.rescan_due_tasks(queue="online") >= 1
    first_count = dispatched.count(("online", task_id))
    assert first_count == 1
    dispatcher.rescan_due_tasks(queue="online")
    assert dispatched.count(("online", task_id)) == 1

    # Simulate Redis flush/recovery -> rescan re-dispatches due QUEUED task from DB.
    redis_store._client.flushdb()
    dispatcher.rescan_due_tasks(queue="online")
    assert dispatched.count(("online", task_id)) == 2

    # Simulate Redis failure during notify/dispatch -> DB task remains intact and no crash.
    class _BrokenRedis(RedisCoordinationStore):
        def mark_dispatch_sent(
            self, task_id: str, attempt: int, *, ttl_seconds: int = 60
        ) -> bool:
            raise RedisConnectionError("redis down")

    broken_dispatcher = OutboxDispatcher(
        task_store,
        _BrokenRedis(redis_store._client),
        lambda queue, tid: dispatched.append((queue, tid)),
    )
    assert broken_dispatcher.dispatch_task(task_id, 0) is False
    snap = task_store.get_snapshot(task_id)
    assert snap is not None
    assert snap.status == TaskStatus.QUEUED
