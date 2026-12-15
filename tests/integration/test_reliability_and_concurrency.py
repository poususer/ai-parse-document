"""Wave 2 integration tests: reliability, Redis outage, fencing, cleanup & mutex."""

from __future__ import annotations

import hashlib
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from redis.exceptions import RedisError

from apd.contracts import (
    ApdContractError,
    ErrorCode,
    ObjectPurpose,
    ParseIR,
    ParseRequest,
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
from apd.filling import FillTaskRunner
from apd.ingest import ParseTaskRunner
from apd.maintenance import OrphanCleanupService, run_outbox_rescan_once
from apd.parsing import LocalParserAdapter
from apd.runtime.worker_eval import execute_eval_task_with_container
from apd.storage import (
    OutboxDispatcher,
    RedisCoordinationStore,
    SeedRepository,
    build_eval_asset_key,
    session_scope,
    sha256_hex,
)
from apd.storage.models import (
    DocumentModel,
    FillFieldResultModel,
    FillTaskModel,
    ObjectModel,
    ParseArtifactModel,
    TaskModel,
)
from apd.tasks import TaskOutboxCoordinator
from tests.integration.conftest import (
    IntegrationHarness,
    make_fillable_template_pdf,
    make_text_pdf_bytes,
)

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


def test_parse_and_fill_long_task_lease_renewal_and_fencing_abort(
    integration_harness: IntegrationHarness,
) -> None:
    """Blocker 3 regression: PARSE/FILL renew leases past TTL and abort on fencing conflict."""
    h = integration_harness
    op_headers = h.login_headers("user@local.dev")
    admin_headers = h.login_headers("admin@local.dev")
    suffix = uuid.uuid4().hex[:8]
    legal_name = f"SYNTHETIC LEASE CORP {suffix}"
    pdf_bytes = make_text_pdf_bytes([f"Legal Name: {legal_name}\nEIN: 00-1234567\nState: NY\n"])

    # 1. Slow PARSE (>1s lease TTL) succeeds thanks to LeaseHeartbeat renewal
    batch1_id, tasks1 = h.upload_and_seal_batch(
        op_headers,
        docs=[(f"lease_ok_{suffix}.pdf", "application/pdf", pdf_bytes)],
        sensitivity=SensitivityLevel.NON_SENSITIVE,
    )
    parse_tid1 = tasks1[0]["task_id"]

    class _SlowParserAdapter(LocalParserAdapter):
        def __init__(
            self,
            object_store: Any,
            *,
            delay_seconds: float,
            on_during_parse: Any = None,
        ) -> None:
            super().__init__(object_store)
            self._delay_seconds = delay_seconds
            self._on_during_parse = on_during_parse

        def parse(self, request: ParseRequest) -> ParseIR:
            time.sleep(self._delay_seconds)
            if self._on_during_parse is not None:
                self._on_during_parse()
            return super().parse(request)

    slow_parse_runner = ParseTaskRunner(
        session_factory=h.container.session_factory,
        task_store=h.container.task_store,
        object_store=h.container.object_store,
        parser_adapter=_SlowParserAdapter(h.container.object_store, delay_seconds=1.3),
        lease_owner="worker-parse-slow",
        lease_seconds=1,
        renew_interval_seconds=0.2,
    )
    snap_p1 = slow_parse_runner.run_task(parse_tid1)
    assert snap_p1 is not None and snap_p1.status == TaskStatus.SUCCEEDED

    # 2. Stolen/fenced PARSE lease aborts BEFORE writing ParseArtifactModel or leaving IR object
    batch2_id, tasks2 = h.upload_and_seal_batch(
        op_headers,
        docs=[(f"lease_fence_{suffix}.pdf", "application/pdf", pdf_bytes)],
        sensitivity=SensitivityLevel.NON_SENSITIVE,
    )
    parse_tid2 = tasks2[0]["task_id"]

    def _steal_parse_lease() -> None:
        with session_scope(h.container.session_factory) as session:
            row = session.get(TaskModel, uuid.UUID(parse_tid2))
            assert row is not None
            row.lease_owner = "rival-worker"
            row.revision += 1

    fenced_parse_runner = ParseTaskRunner(
        session_factory=h.container.session_factory,
        task_store=h.container.task_store,
        object_store=h.container.object_store,
        parser_adapter=_SlowParserAdapter(
            h.container.object_store,
            delay_seconds=0.35,
            on_during_parse=_steal_parse_lease,
        ),
        lease_owner="worker-parse-stale",
        lease_seconds=2,
        renew_interval_seconds=0.1,
    )
    with pytest.raises(ApdContractError) as exc_p_fence:
        fenced_parse_runner.run_task(parse_tid2)
    assert exc_p_fence.value.code == ErrorCode.TASK_STATE_CONFLICT

    with session_scope(h.container.session_factory) as session:
        art = session.execute(
            sa.select(ParseArtifactModel).where(
                ParseArtifactModel.parse_task_id == uuid.UUID(parse_tid2)
            )
        ).scalar_one_or_none()
        assert art is None
        doc2 = session.execute(
            sa.select(DocumentModel).where(DocumentModel.batch_id == uuid.UUID(batch2_id))
        ).scalar_one()
        assert doc2.page_count is None

    # Clean up batch2 task state so online queue is idle
    with session_scope(h.container.session_factory) as session:
        t2 = session.get(TaskModel, uuid.UUID(parse_tid2))
        if t2 is not None:
            t2.status = TaskStatus.CANCELLED.value
            t2.lease_owner = None
            t2.lease_until = None

    # 3. Slow FILL (>1s lease TTL) succeeds via LeaseHeartbeat renewal
    tpl_id, _ = h.create_and_publish_template(
        admin_headers,
        template_key=f"lease-tpl-{suffix}",
        pdf_bytes=make_fillable_template_pdf([("f_legal", "Legal Name", True)]),
        field_mappings={
            "f_legal": {
                "field_paths": ["company.legal_name"],
                "transform_id": "identity",
                "required": True,
                "mapping_status": "APPROVED",
            }
        },
    )
    r_fill1 = h.client.post(
        "/api/v1/fill-tasks",
        headers={**op_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"batch_id": batch1_id, "template_id": tpl_id},
    )
    assert r_fill1.status_code == 202
    fill_tid1 = r_fill1.json()["data"]["task_id"]

    class _SlowFillRunner(FillTaskRunner):
        def __init__(self, *args: Any, delay_seconds: float, on_render: Any = None, **kwargs: Any):
            super().__init__(*args, **kwargs)
            self._delay_seconds = delay_seconds
            self._on_render = on_render

        def _render_with_optional_permit(
            self, pdf_engine: Any, tpl_source: Any, fill_plan: Any
        ) -> Any:
            time.sleep(self._delay_seconds)
            if self._on_render is not None:
                self._on_render()
            return super()._render_with_optional_permit(pdf_engine, tpl_source, fill_plan)

    slow_fill_runner = _SlowFillRunner(
        session_factory=h.container.session_factory,
        task_store=h.container.task_store,
        object_store=h.container.object_store,
        settings=h.container.storage_settings,
        delay_seconds=1.3,
        lease_owner="worker-fill-slow",
        lease_seconds=1,
        renew_interval_seconds=0.2,
    )
    snap_f1 = slow_fill_runner.run_task(fill_tid1)
    assert snap_f1 is not None and snap_f1.status == TaskStatus.SUCCEEDED

    # 4. Stolen/fenced FILL lease aborts cleanly with zero dirty FillFieldResultModel & zero PDF
    r_fill2 = h.client.post(
        "/api/v1/fill-tasks",
        headers={**op_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"batch_id": batch1_id, "template_id": tpl_id},
    )
    assert r_fill2.status_code == 202
    fill_tid2 = r_fill2.json()["data"]["task_id"]

    def _steal_fill_lease() -> None:
        with session_scope(h.container.session_factory) as session:
            row = session.get(TaskModel, uuid.UUID(fill_tid2))
            assert row is not None
            row.lease_owner = "rival-fill-worker"
            row.revision += 1

    with session_scope(h.container.session_factory) as session:
        obj_count_before = session.execute(
            sa.select(sa.func.count()).select_from(ObjectModel)
        ).scalar_one()

    fenced_fill_runner = _SlowFillRunner(
        session_factory=h.container.session_factory,
        task_store=h.container.task_store,
        object_store=h.container.object_store,
        settings=h.container.storage_settings,
        delay_seconds=0.35,
        on_render=_steal_fill_lease,
        lease_owner="worker-fill-stale",
        lease_seconds=2,
        renew_interval_seconds=0.1,
    )
    with pytest.raises(ApdContractError) as exc_f_fence:
        fenced_fill_runner.run_task(fill_tid2)
    assert exc_f_fence.value.code == ErrorCode.TASK_STATE_CONFLICT

    with session_scope(h.container.session_factory) as session:
        obj_count_after = session.execute(
            sa.select(sa.func.count()).select_from(ObjectModel)
        ).scalar_one()
        assert obj_count_after == obj_count_before
        fill_row2 = session.get(FillTaskModel, uuid.UUID(fill_tid2))
        assert fill_row2 is not None
        assert fill_row2.pdf_object_id is None
        assert fill_row2.report_object_id is None
        res_cnt = session.execute(
            sa.select(sa.func.count())
            .select_from(FillFieldResultModel)
            .where(FillFieldResultModel.fill_task_id == uuid.UUID(fill_tid2))
        ).scalar_one()
        assert res_cnt == 0
        t_f2 = session.get(TaskModel, uuid.UUID(fill_tid2))
        if t_f2 is not None:
            t_f2.status = TaskStatus.CANCELLED.value
            t_f2.lease_owner = None
            t_f2.lease_until = None


def test_fill_credential_and_render_failure_zero_object_store_residue(
    integration_harness: IntegrationHarness,
) -> None:
    """Blocker 4 regression: credential leak, render failure & commit failure leave zero PDFs."""
    h = integration_harness
    op_headers = h.login_headers("user@local.dev")
    admin_headers = h.login_headers("admin@local.dev")
    suffix = uuid.uuid4().hex[:8]
    legal_name = f"SYNTHETIC RESIDUE CO {suffix}"
    pdf_bytes = make_text_pdf_bytes([f"Legal Name: {legal_name}\nEIN: 00-5555555\n"])

    batch_id, _ = h.upload_and_seal_batch(
        op_headers,
        docs=[(f"res_{suffix}.pdf", "application/pdf", pdf_bytes)],
        sensitivity=SensitivityLevel.NON_SENSITIVE,
    )
    h.drain_online_tasks()

    tpl_id, _ = h.create_and_publish_template(
        admin_headers,
        template_key=f"res-tpl-{suffix}",
        pdf_bytes=make_fillable_template_pdf(
            [
                ("f_legal", "Legal Name", True),
                ("f_note", "Service Note", False),
            ]
        ),
        field_mappings={
            "f_legal": {
                "field_paths": ["company.legal_name"],
                "transform_id": "identity",
                "required": True,
                "mapping_status": "APPROVED",
            }
        },
    )

    # 1. Credential leak detected in rendered output/report -> zero PDF AND zero report stored!
    r_cred = h.client.post(
        "/api/v1/fill-tasks",
        headers={**op_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"batch_id": batch_id, "template_id": tpl_id},
    )
    assert r_cred.status_code == 202
    cred_tid = r_cred.json()["data"]["task_id"]

    class _LeakyRenderFillRunner(FillTaskRunner):
        def _render_with_optional_permit(
            self, pdf_engine: Any, tpl_source: Any, fill_plan: Any
        ) -> Any:
            res = super()._render_with_optional_permit(pdf_engine, tpl_source, fill_plan)
            leaked_token = "sk-" + "SyntheticSecretToken999999"
            if res.field_results:
                res.field_results[0] = res.field_results[0].model_copy(
                    update={"output_value": leaked_token}
                )
            return res

    with session_scope(h.container.session_factory) as session:
        objs_before_cred = session.execute(
            sa.select(sa.func.count()).select_from(ObjectModel)
        ).scalar_one()

    cred_runner = _LeakyRenderFillRunner(
        session_factory=h.container.session_factory,
        task_store=h.container.task_store,
        object_store=h.container.object_store,
        settings=h.container.storage_settings,
    )
    snap_cred = cred_runner.run_task(cred_tid)
    assert snap_cred is not None
    assert snap_cred.status == TaskStatus.FAILED
    assert snap_cred.error_code == ErrorCode.POLICY_EGRESS_DENIED

    with session_scope(h.container.session_factory) as session:
        objs_after_cred = session.execute(
            sa.select(sa.func.count()).select_from(ObjectModel)
        ).scalar_one()
        assert objs_after_cred == objs_before_cred
        fill_cred = session.get(FillTaskModel, uuid.UUID(cred_tid))
        assert fill_cred is not None
        assert fill_cred.pdf_object_id is None
        assert fill_cred.report_object_id is None

    # 2. Render verification failure -> zero PDF object stored (only report), download 409
    r_render_fail = h.client.post(
        "/api/v1/fill-tasks",
        headers={**op_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"batch_id": batch_id, "template_id": tpl_id},
    )
    assert r_render_fail.status_code == 202
    rf_tid = r_render_fail.json()["data"]["task_id"]

    class _FailedRenderFillRunner(FillTaskRunner):
        def _render_with_optional_permit(
            self, pdf_engine: Any, tpl_source: Any, fill_plan: Any
        ) -> Any:
            res = super()._render_with_optional_permit(pdf_engine, tpl_source, fill_plan)
            return res.model_copy(
                update={
                    "render_check": res.render_check.model_copy(
                        update={"failed_count": 1, "verified_count": 0}
                    )
                }
            )

    with session_scope(h.container.session_factory) as session:
        pdf_objs_before = session.execute(
            sa.select(sa.func.count())
            .select_from(ObjectModel)
            .where(ObjectModel.purpose == ObjectPurpose.PDF.value)
        ).scalar_one()

    rf_runner = _FailedRenderFillRunner(
        session_factory=h.container.session_factory,
        task_store=h.container.task_store,
        object_store=h.container.object_store,
        settings=h.container.storage_settings,
    )
    snap_rf = rf_runner.run_task(rf_tid)
    assert snap_rf is not None
    assert snap_rf.status == TaskStatus.FAILED
    assert snap_rf.error_code == ErrorCode.PDF_VERIFY_FAILED

    with session_scope(h.container.session_factory) as session:
        pdf_objs_after = session.execute(
            sa.select(sa.func.count())
            .select_from(ObjectModel)
            .where(ObjectModel.purpose == ObjectPurpose.PDF.value)
        ).scalar_one()
        assert pdf_objs_after == pdf_objs_before
        fill_rf = session.get(FillTaskModel, uuid.UUID(rf_tid))
        assert fill_rf is not None
        assert fill_rf.pdf_object_id is None

    assert (
        h.client.post(
            f"/api/v1/fill-tasks/{rf_tid}/download",
            headers={**op_headers, "Idempotency-Key": str(uuid.uuid4())},
            json={"purpose": "MUST_FAIL"},
        ).status_code
        == 409
    )

    # 3. Post-upload DB commit failure -> uploaded PDF + report are deleted from MinIO & PG
    r_abort = h.client.post(
        "/api/v1/fill-tasks",
        headers={**op_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"batch_id": batch_id, "template_id": tpl_id},
    )
    assert r_abort.status_code == 202
    abort_tid = r_abort.json()["data"]["task_id"]

    class _AbortOnCommitTaskStore:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

        def commit(self, snapshot: Any, events: Any, **kwargs: Any) -> Any:
            if snapshot.stage == TaskStage.STORE:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Simulated commit conflict after object upload",
                )
            return self._inner.commit(snapshot, events, **kwargs)

    with session_scope(h.container.session_factory) as session:
        objs_before_abort = session.execute(
            sa.select(sa.func.count()).select_from(ObjectModel)
        ).scalar_one()

    abort_runner = FillTaskRunner(
        session_factory=h.container.session_factory,
        task_store=_AbortOnCommitTaskStore(h.container.task_store),  # type: ignore[arg-type]
        object_store=h.container.object_store,
        settings=h.container.storage_settings,
    )
    with pytest.raises(ApdContractError) as exc_abort:
        abort_runner.run_task(abort_tid)
    assert exc_abort.value.code == ErrorCode.TASK_STATE_CONFLICT

    with session_scope(h.container.session_factory) as session:
        objs_after_abort = session.execute(
            sa.select(sa.func.count()).select_from(ObjectModel)
        ).scalar_one()
        assert objs_after_abort == objs_before_abort
        t_ab = session.get(TaskModel, uuid.UUID(abort_tid))
        if t_ab is not None:
            t_ab.status = TaskStatus.CANCELLED.value
            t_ab.lease_owner = None
            t_ab.lease_until = None
