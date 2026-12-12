"""Wave 2 integration tests: reliability, Redis outage, fencing, cleanup & mutex."""

from __future__ import annotations

import hashlib
import threading
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from redis.exceptions import RedisError

from apd.contracts import (
    ApdContractError,
    ErrorCode,
    ObjectPurpose,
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
from apd.maintenance import OrphanCleanupService, run_outbox_rescan_once
from apd.runtime.worker_eval import execute_eval_task_with_container
from apd.storage import (
    OutboxDispatcher,
    RedisCoordinationStore,
    SeedRepository,
    build_eval_asset_key,
    session_scope,
    sha256_hex,
)
from apd.storage.models import ObjectModel, TaskModel
from apd.tasks import TaskOutboxCoordinator
from tests.integration.conftest import IntegrationHarness, make_text_pdf_bytes

pytestmark = pytest.mark.wave2


def test_duplicate_seal_single_dispatch_and_redis_dedup(
    integration_harness: IntegrationHarness,
) -> None:
    """Repeated seal (same Idempotency-Key + Redis 60s dedup) dispatches each task once."""
    h = integration_harness
    op_headers = h.login_headers("user@local.dev")
    suffix = uuid.uuid4().hex[:8]
    pdf = make_text_pdf_bytes([f"Legal Name: DEDUP CO {suffix}"])

    create_resp = h.client.post(
        "/api/v1/batches",
        headers={**op_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "sensitivity_level": "SENSITIVE",
            "documents": [
                {
                    "client_ref": "d1",
                    "filename": f"dedup_{suffix}.pdf",
                    "media_type": "application/pdf",
                    "size_bytes": len(pdf),
                    "part_count": 1,
                    "sha256": hashlib.sha256(pdf).hexdigest(),
                }
            ],
        },
    )
    assert create_resp.status_code == 201
    batch_id = create_resp.json()["data"]["batch_id"]
    doc_id = create_resp.json()["data"]["documents"][0]["doc_id"]

    assert (
        h.client.put(
            f"/api/v1/batches/{batch_id}/documents/{doc_id}/parts/1",
            headers={
                **op_headers,
                "Content-Range": f"bytes 0-{len(pdf) - 1}/{len(pdf)}",
                "X-Part-SHA256": hashlib.sha256(pdf).hexdigest(),
                "Content-Type": "application/octet-stream",
            },
            content=pdf,
        ).status_code
        == 200
    )
    assert (
        h.client.post(
            f"/api/v1/batches/{batch_id}/documents/{doc_id}/complete",
            headers={**op_headers, "Idempotency-Key": str(uuid.uuid4())},
            json={"part_count": 1, "sha256": hashlib.sha256(pdf).hexdigest()},
        ).status_code
        == 200
    )

    seal_key = str(uuid.uuid4())
    r1 = h.client.post(
        f"/api/v1/batches/{batch_id}/seal",
        headers={**op_headers, "Idempotency-Key": seal_key},
        json={"route": "LOCAL"},
    )
    r2 = h.client.post(
        f"/api/v1/batches/{batch_id}/seal",
        headers={**op_headers, "Idempotency-Key": seal_key},
        json={"route": "LOCAL"},
    )
    assert r1.status_code == 202
    assert r2.status_code == 202
    task_id = r1.json()["data"]["tasks"][0]["task_id"]
    assert r2.json()["data"]["tasks"][0]["task_id"] == task_id
    assert [tid for _, tid in h.dispatched].count(task_id) == 1

    # Also verify OutboxDispatcher suppresses a duplicate push for the same (task_id, attempt).
    pushed_again = h.container.outbox_dispatcher.dispatch_task(task_id, 0, queue="online")
    assert pushed_again is False
    assert [tid for _, tid in h.dispatched].count(task_id) == 1


def test_redis_outage_recovery_and_late_commit_fencing(
    integration_harness: IntegrationHarness,
) -> None:
    """Redis outage keeps tasks queued in PG; rescan recovers; stale worker commit fails."""
    h = integration_harness

    with session_scope(h.container.session_factory) as session:
        user_row = SeedRepository().ensure_user(
            session,
            subject="user@local.dev",
            display_name="Local Dev Operator",
        )
        user_uuid = user_row.id

    class _DownRedisStore:
        def ping(self) -> bool:
            raise RedisError("redis unreachable")

        def cache_task_snapshot(self, _snapshot: TaskSnapshot) -> None:
            raise RedisError("redis unreachable")

        def publish_event_seq(self, _task_id: str, _seq: int) -> int:
            raise RedisError("redis unreachable")

        def mark_dispatch_sent(
            self, _task_id: str, _attempt: int, *, ttl_seconds: int = 60
        ) -> bool:
            raise RedisError("redis unreachable")

    task_id = str(uuid.uuid4())
    requeued_dispatches: list[tuple[str, str]] = []
    down_store = _DownRedisStore()
    outage_dispatcher = OutboxDispatcher(
        h.container.task_store,
        down_store,  # type: ignore[arg-type]
        lambda q, tid: requeued_dispatches.append((q, tid)),
    )
    h.container.task_store.enqueue(
        TaskSnapshot(
            task_id=task_id,
            kind=TaskKind.PARSE,
            status=TaskStatus.QUEUED,
            stage=TaskStage.VALIDATE,
            completed_units=0,
            total_units=1,
            revision=0,
            last_event_id="1",
        ),
        [
            TaskEvent(
                task_id=task_id,
                id=1,
                event=SseEventType.STAGE_CHANGED,
                data=StageChangedEventData(
                    task_id=task_id,
                    revision=0,
                    status=TaskStatus.QUEUED,
                    stage=TaskStage.VALIDATE,
                    completed_units=0,
                    total_units=1,
                ),
            )
        ],
        created_by=user_uuid,
    )
    assert outage_dispatcher.dispatch_task(task_id, 0, queue="online") is False
    assert requeued_dispatches == []

    # Once Redis returns, 15s outbox rescan recovers and dispatches the due QUEUED task.
    coordinator = TaskOutboxCoordinator(
        session_factory=h.container.session_factory,
        task_store=h.container.task_store,
        redis_store=RedisCoordinationStore(h.container.redis_client),
        enqueue_broker=lambda q, tid: requeued_dispatches.append((q, tid)),
    )
    report = run_outbox_rescan_once(coordinator)
    assert report.redis_available is True
    assert ("online", task_id) in requeued_dispatches

    # Late-result fencing: worker-a claims with an already-expired lease -> worker-b takes over.
    past_deadline = datetime.now(UTC) - timedelta(seconds=10)
    claim_a = h.container.task_store.claim(task_id, "worker-a", past_deadline)
    assert claim_a is not None

    recovered = h.container.task_store.requeue_expired_leases(
        now=datetime.now(UTC),
        max_attempts=3,
        retry_delay_seconds=0,
    )
    assert any(s.task_id == task_id for s in recovered)

    claim_b = h.container.task_store.claim(
        task_id, "worker-b", datetime.now(UTC) + timedelta(seconds=60)
    )
    assert claim_b is not None

    # Stale worker-a tries to write late result -> rejected with TASK_STATE_CONFLICT
    with pytest.raises(ApdContractError) as exc_info:
        h.container.task_store.commit(
            TaskSnapshot(
                task_id=task_id,
                kind=TaskKind.PARSE,
                status=TaskStatus.SUCCEEDED,
                stage=TaskStage.STORE,
                completed_units=1,
                total_units=1,
                revision=claim_a.revision,
                last_event_id="2",
            ),
            [],
            expected_revision=claim_a.revision,
            lease_owner="worker-a",
        )
    assert exc_info.value.code == ErrorCode.TASK_STATE_CONFLICT


def test_orphan_cleanup_preserves_active_objects_and_deletes_old_orphans(
    integration_harness: IntegrationHarness,
) -> None:
    """OrphanCleanupService deletes unreferenced >24h objects and preserves active refs."""
    h = integration_harness
    prefix = f"int-orphan-{uuid.uuid4().hex[:8]}/"

    active_bytes = b"active-referenced-eval-asset"
    orphan_bytes = b"stale-unreferenced-orphan-asset"
    active_sha = sha256_hex(active_bytes)
    orphan_sha = sha256_hex(orphan_bytes)

    active_id = uuid.uuid4()
    orphan_id = uuid.uuid4()

    active_sub = build_eval_asset_key(
        dataset_id="ds1", sample_id="s1", kind="active", sha256=active_sha
    )
    active_key = f"{prefix}{active_sub}"
    active_ref = h.container.object_store.put_verified(
        SourceRef(
            object_id=str(active_id),
            version_id="v1",
            sha256=active_sha,
            media_type="application/octet-stream",
            sensitivity_level=SensitivityLevel.NON_SENSITIVE,
            size_bytes=len(active_bytes),
        ),
        active_bytes,
        expected_sha256=active_sha,
        bucket=StorageBucket.EVAL_ASSETS,
        object_key=active_key,
        purpose=ObjectPurpose.EVAL_INPUT,
    )
    orphan_sub = build_eval_asset_key(
        dataset_id="ds1", sample_id="s2", kind="orphan", sha256=orphan_sha
    )
    orphan_key = f"{prefix}{orphan_sub}"
    orphan_ref = h.container.object_store.put_verified(
        SourceRef(
            object_id=str(orphan_id),
            version_id="v1",
            sha256=orphan_sha,
            media_type="application/octet-stream",
            sensitivity_level=SensitivityLevel.NON_SENSITIVE,
            size_bytes=len(orphan_bytes),
        ),
        orphan_bytes,
        expected_sha256=orphan_sha,
        bucket=StorageBucket.EVAL_ASSETS,
        object_key=orphan_key,
        purpose=ObjectPurpose.EVAL_INPUT,
    )

    # Mark active_id with legal_hold=True (or referenced) and age both rows past 24h.
    old_ts = datetime.now(UTC) - timedelta(hours=30)
    with session_scope(h.container.session_factory) as session:
        session.execute(
            sa.update(ObjectModel)
            .where(ObjectModel.id == active_id)
            .values(created_at=old_ts, legal_hold=True)
        )
        session.execute(
            sa.update(ObjectModel)
            .where(ObjectModel.id == orphan_id)
            .values(created_at=old_ts)
        )

    cleaner = OrphanCleanupService(
        engine=h.container.engine,
        session_factory=h.container.session_factory,
        minio_client=h.container.minio_client,
        object_store=h.container.object_store,
        lock_manager=h.container.lock_manager,
        lock_name=f"test:cleanup:{uuid.uuid4().hex[:8]}",
    )
    summary = cleaner.run(
        min_age_hours=24,
        buckets=(StorageBucket.EVAL_ASSETS,),
        object_prefix=prefix,
        expire_open_batches=False,
    )
    assert summary.lock_acquired is True
    assert str(orphan_id) in summary.deleted_object_ids
    assert str(active_id) not in summary.deleted_object_ids
    assert h.container.object_store.open_version(active_ref) == active_bytes
    with pytest.raises(ApdContractError) as exc_info:
        h.container.object_store.open_version(orphan_ref)
    assert exc_info.value.code == ErrorCode.RESOURCE_NOT_FOUND


def test_heavy_compute_mutex_and_eval_yields_when_online_busy(
    integration_harness: IntegrationHarness,
) -> None:
    """Global heavy-compute lock is mutually exclusive and eval yields while online is busy."""
    h = integration_harness
    lock_name = f"test:heavy:{uuid.uuid4().hex[:8]}"

    # 1. Single-slot advisory lock mutual exclusion across two connections/threads.
    held = threading.Event()
    release = threading.Event()
    second_acquired: list[bool] = []

    def _holder() -> None:
        with h.container.lock_manager.heavy_compute_permit(
            h.container.engine,
            lock_name=lock_name,
            blocking=True,
        ) as ok:
            assert ok is True
            held.set()
            release.wait(timeout=5.0)

    t = threading.Thread(target=_holder, daemon=True)
    t.start()
    assert held.wait(timeout=5.0)

    with h.container.lock_manager.heavy_compute_permit(
        h.container.engine,
        lock_name=lock_name,
        blocking=False,
    ) as ok2:
        second_acquired.append(ok2)

    release.set()
    t.join(timeout=5.0)
    assert second_acquired == [False]

    # 2. Eval worker yields immediately when an online task is QUEUED or RUNNING.
    op_headers = h.login_headers("user@local.dev")
    suffix = uuid.uuid4().hex[:8]
    pdf = make_text_pdf_bytes([f"Legal Name: MUTEX CO {suffix}"])
    _, tasks = h.upload_and_seal_batch(
        op_headers,
        docs=[(f"mutex_{suffix}.pdf", "application/pdf", pdf)],
        sensitivity=SensitivityLevel.SENSITIVE,
    )
    online_tid = tasks[0]["task_id"]

    with session_scope(h.container.session_factory) as session:
        user_row = session.execute(
            sa.select(TaskModel.created_by).where(TaskModel.id == uuid.UUID(online_tid))
        ).scalar_one()

    eval_tid = str(uuid.uuid4())
    h.container.task_store.enqueue(
        TaskSnapshot(
            task_id=eval_tid,
            kind=TaskKind.PARSER_EVAL,
            status=TaskStatus.QUEUED,
            stage=TaskStage.VALIDATE,
            completed_units=0,
            total_units=1,
            revision=0,
            last_event_id="1",
        ),
        [
            TaskEvent(
                task_id=eval_tid,
                id=1,
                event=SseEventType.STAGE_CHANGED,
                data=StageChangedEventData(
                    task_id=eval_tid,
                    revision=0,
                    status=TaskStatus.QUEUED,
                    stage=TaskStage.VALIDATE,
                    completed_units=0,
                    total_units=1,
                ),
            )
        ],
        created_by=user_row,
    )

    executed, snap = execute_eval_task_with_container(h.container, eval_tid)
    assert executed is False
    assert snap is None

    # Drain online task so apd_test online queue returns to idle.
    h.drain_online_tasks()
