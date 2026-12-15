"""Live tests for orphan object cleanup (MinIO+PG) and recompute backpressure."""

from __future__ import annotations

import io
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from minio import Minio
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from apd.contracts import (
    ApdContractError,
    ErrorCode,
    ObjectPurpose,
    SensitivityLevel,
    SourceRef,
    StorageBucket,
    TaskKind,
    TaskStage,
    TaskStatus,
)
from apd.maintenance import (
    BackpressureConfig,
    BackpressureController,
    MemoryBudget,
    OrphanCleanupService,
    is_online_queue_busy,
    should_run_daily_cleanup,
)
from apd.storage import (
    MinioObjectStore,
    PostgresAdvisoryLockManager,
    SeedRepository,
    create_session_factory,
    hex_to_bytes32,
    session_scope,
    sha256_hex,
)
from apd.storage.models import (
    AuditLogModel,
    CompanyModel,
    CompanyProfileVersionModel,
    DocumentModel,
    ObjectModel,
    TaskModel,
    UploadBatchModel,
    UserModel,
)


def _put_prefixed(
    store: MinioObjectStore,
    *,
    prefix: str,
    name: str,
    payload: bytes,
    legal_hold: bool = False,
    retain_until: datetime | None = None,
) -> SourceRef:
    digest = sha256_hex(payload)
    ref = SourceRef(
        object_id=str(uuid.uuid4()),
        version_id="v1",
        sha256=digest,
        media_type="application/pdf",
        sensitivity_level=SensitivityLevel.SENSITIVE,
        size_bytes=len(payload),
    )
    return store.put_verified(
        ref,
        payload,
        bucket=StorageBucket.CASE_ARTIFACTS,
        object_key=f"{prefix}/{name}/{digest}",
        purpose=ObjectPurpose.PDF,
        legal_hold=legal_hold,
        retain_until=retain_until,
    )


def test_orphan_cleanup_protects_attached_and_active_objects_and_cleans_orphans(
    pg_engine: Engine,
    pg_session_factory: sessionmaker[Session],
    minio_client: Minio,
    minio_object_store: MinioObjectStore,
    seed_test_user: UserModel,
    lock_manager: PostgresAdvisoryLockManager,
) -> None:
    prefix = f"w21-maint-test-{uuid.uuid4().hex[:10]}"
    now = datetime.now(UTC)

    # 1. Create protected & orphan objects under isolated test prefix.
    fk_ref = _put_prefixed(
        minio_object_store, prefix=prefix, name="fk", payload=b"fk-protected-bytes"
    )
    jsonb_ref = _put_prefixed(
        minio_object_store, prefix=prefix, name="jsonb", payload=b"jsonb-protected-bytes"
    )
    active_task_ref = _put_prefixed(
        minio_object_store, prefix=prefix, name="task", payload=b"active-task-bytes"
    )
    hold_ref = _put_prefixed(
        minio_object_store,
        prefix=prefix,
        name="hold",
        payload=b"legal-hold-bytes",
        legal_hold=True,
    )
    retain_ref = _put_prefixed(
        minio_object_store,
        prefix=prefix,
        name="retain",
        payload=b"retained-bytes",
        retain_until=now + timedelta(days=5),
    )
    recent_orphan_ref = _put_prefixed(
        minio_object_store, prefix=prefix, name="recent", payload=b"recent-orphan-bytes"
    )
    aged_orphan_ref = _put_prefixed(
        minio_object_store, prefix=prefix, name="aged", payload=b"aged-orphan-bytes"
    )

    # Also put an unindexed MinIO object directly (no `objects` row) for min_age=0 test.
    unindexed_key = f"{prefix}/unindexed/{sha256_hex(b'unindexed')}"
    minio_client.put_object(
        StorageBucket.CASE_ARTIFACTS.value,
        unindexed_key,
        io.BytesIO(b"unindexed-orphan"),
        length=16,
    )

    with session_scope(pg_session_factory) as session:
        rule = SeedRepository().ensure_rule_set(
            session,
            rule_version=f"rules@maint-{uuid.uuid4().hex[:8]}",
            definitions={"k": "v"},
        )
        company = CompanyModel(
            external_ref=f"maint-{uuid.uuid4().hex[:8]}",
            display_name="Maintenance Protected Corp",
        )
        session.add(company)
        session.flush()

        batch = UploadBatchModel(
            company_id=company.id,
            uploaded_by=seed_test_user.id,
            sensitivity_level=SensitivityLevel.SENSITIVE.value,
            status="OPEN",
            expires_at=now + timedelta(hours=24),
        )
        session.add(batch)
        session.flush()

        doc = DocumentModel(
            batch_id=batch.id,
            client_ref="doc-1",
            filename_enc=b"enc",
            media_type="application/pdf",
            size_bytes=len(b"fk-protected-bytes"),
            sha256=hex_to_bytes32(fk_ref.sha256),
            object_id=uuid.UUID(fk_ref.object_id),
            upload_status="UPLOADING",
            part_count=1,
        )
        session.add(doc)
        session.flush()

        profile = CompanyProfileVersionModel(
            company_id=company.id,
            version_no=1,
            batch_id=batch.id,
            document_refs=[{"doc_id": str(doc.id), "artifact_id": jsonb_ref.object_id}],
            schema_version="profile.v1",
            rule_version=rule.rule_version,
            as_of_date=now.date(),
            sensitivity_level=SensitivityLevel.SENSITIVE.value,
            input_hash=hex_to_bytes32("b" * 64),
            created_by=seed_test_user.id,
        )
        session.add(profile)

        active_task = TaskModel(
            kind=TaskKind.FILL.value,
            company_id=company.id,
            created_by=seed_test_user.id,
            status=TaskStatus.RUNNING.value,
            stage=TaskStage.RENDER.value,
            snapshot={"target_object_id": active_task_ref.object_id},
        )
        session.add(active_task)

        # Age all test objects by 48 hours EXCEPT recent_orphan_ref!
        old_ts = now - timedelta(hours=48)
        for ref in (fk_ref, jsonb_ref, active_task_ref, hold_ref, retain_ref, aged_orphan_ref):
            obj_row = session.get(ObjectModel, uuid.UUID(ref.object_id))
            assert obj_row is not None
            obj_row.created_at = old_ts

    cleanup_lock_name = f"maintenance:test:{uuid.uuid4().hex[:8]}"
    service = OrphanCleanupService(
        engine=pg_engine,
        session_factory=pg_session_factory,
        minio_client=minio_client,
        object_store=minio_object_store,
        lock_manager=lock_manager,
        lock_name=cleanup_lock_name,
    )

    # Single-instance advisory lock: if held elsewhere, cleanup skips immediately.
    with pg_engine.connect() as raw_conn:
        conn = raw_conn.execution_options(isolation_level="AUTOCOMMIT")
        assert lock_manager.try_session_lock(conn, cleanup_lock_name) is True
        try:
            busy_summary = service.run(
                min_age_hours=24,
                buckets=(StorageBucket.CASE_ARTIFACTS,),
                object_prefix=prefix,
            )
            assert busy_summary.lock_acquired is False
        finally:
            lock_manager.release_session_lock(conn, cleanup_lock_name)

    # Run with 24h grace window: deletes ONLY aged_orphan_ref, protects recent + all 5 protected!
    req_id = uuid.uuid4()
    summary = service.run(
        min_age_hours=24,
        buckets=(StorageBucket.CASE_ARTIFACTS,),
        object_prefix=prefix,
        request_id=req_id,
    )
    assert summary.lock_acquired is True
    assert summary.failed_count == 0
    assert aged_orphan_ref.object_id in summary.deleted_object_ids
    assert recent_orphan_ref.object_id not in summary.deleted_object_ids
    assert summary.skipped_reasons[recent_orphan_ref.object_id] == "within_grace_window"
    assert summary.skipped_reasons[active_task_ref.object_id] == "active_task_lease"
    assert summary.skipped_reasons[fk_ref.object_id] == "active_upload"
    assert summary.skipped_reasons[jsonb_ref.object_id] == "jsonb:profile_document_refs"
    assert summary.skipped_reasons[hold_ref.object_id] == "legal_hold"
    assert summary.skipped_reasons[retain_ref.object_id] == "retention_active"

    # All protected objects & recent orphan remain readable!
    for keep_ref in (fk_ref, jsonb_ref, active_task_ref, hold_ref, retain_ref, recent_orphan_ref):
        assert minio_object_store.get_metadata(keep_ref.object_id) is not None
        assert minio_object_store.open_version(keep_ref)

    # Audit log recorded without leaking object keys or filenames.
    with session_scope(pg_session_factory) as session:
        audit_row = session.execute(
            sa.select(AuditLogModel).where(AuditLogModel.request_id == req_id)
        ).scalar_one()
        assert audit_row.action == "ORPHAN_CLEANUP"
        assert audit_row.context["deleted_count"] >= 1
        assert prefix not in str(audit_row.context)

    # Run with min_age_hours=0 to verify unindexed MinIO orphan cleanup.
    summary_0 = service.run(
        min_age_hours=0,
        buckets=(StorageBucket.CASE_ARTIFACTS,),
        object_prefix=prefix,
    )
    assert recent_orphan_ref.object_id in summary_0.deleted_object_ids
    assert any(d.startswith("unindexed:") for d in summary_0.deleted_object_ids)
    # Protected objects STILL intact!
    for keep_ref in (fk_ref, jsonb_ref, active_task_ref, hold_ref, retain_ref):
        assert minio_object_store.open_version(keep_ref)

    # Fail closed if DB is unreachable: MinIO objects must NOT be deleted.
    bad_engine = sa.create_engine(
        "postgresql+psycopg://dev:bad@127.0.0.1:1/nonexistent",
        connect_args={"connect_timeout": 1},
    )
    try:
        bad_service = OrphanCleanupService(
            engine=pg_engine,
            session_factory=create_session_factory(bad_engine),
            minio_client=minio_client,
            object_store=minio_object_store,
            lock_manager=lock_manager,
            lock_name=f"maint:bad:{uuid.uuid4().hex[:6]}",
        )
        fail_summary = bad_service.run(
            min_age_hours=0,
            buckets=(StorageBucket.CASE_ARTIFACTS,),
            object_prefix=prefix,
        )
        assert fail_summary.failed_count >= 1
        assert fail_summary.deleted_count == 0
        assert minio_object_store.open_version(fk_ref) == b"fk-protected-bytes"
    finally:
        bad_engine.dispose()


def test_daily_cleanup_schedule_window() -> None:
    day1_before = datetime(2026, 12, 12, 1, 59, tzinfo=UTC)
    day1_after = datetime(2026, 12, 12, 2, 0, tzinfo=UTC)
    day2_after = datetime(2026, 12, 13, 2, 5, tzinfo=UTC)

    assert should_run_daily_cleanup(day1_before, last_run_date=None) is False
    assert should_run_daily_cleanup(day1_after, last_run_date=None) is True
    assert should_run_daily_cleanup(day1_after, last_run_date=day1_after) is False
    assert should_run_daily_cleanup(day2_after, last_run_date=day1_after) is True


def test_backpressure_watermarks_scope_caps_and_memory_guard(
    pg_session_factory: sessionmaker[Session],
    seed_test_user: UserModel,
) -> None:
    cfg = BackpressureConfig(
        max_global_inflight_bytes=1000,
        max_global_queued_pages=100,
        max_global_inflight_tokens=1000,
        max_company_inflight_bytes=600,
        max_company_queued_pages=60,
        max_company_inflight_tokens=600,
        max_user_inflight_bytes=400,
        max_user_queued_pages=40,
        max_user_inflight_tokens=400,
        high_watermark_ratio=0.80,
        low_watermark_ratio=0.50,
        min_free_memory_ratio=0.25,
        retry_after_seconds=12,
    )
    bp = BackpressureController(config=cfg)

    # 1. Normal admission works.
    d1 = bp.acquire_or_raise(
        company_id="comp-1",
        user_id="user-1",
        request_bytes=300,
        request_pages=30,
        request_tokens=300,
    )
    assert d1.allowed is True
    assert d1.state == "NORMAL"

    # 2. User cap exceeded -> SYS_OVERLOADED with Retry-After.
    with pytest.raises(ApdContractError) as user_exc:
        bp.acquire_or_raise(
            company_id="comp-1",
            user_id="user-1",
            request_bytes=150,
            request_pages=15,
            request_tokens=150,
        )
    assert user_exc.value.code == ErrorCode.SYS_OVERLOADED
    assert user_exc.value.http_status == 503
    assert user_exc.value.errors[0].retry_after_seconds == 12

    # 3. Another user pushes company-1 over company cap (300 + 350 > 600).
    with pytest.raises(ApdContractError) as comp_exc:
        bp.acquire_or_raise(
            company_id="comp-1",
            user_id="user-2",
            request_bytes=350,
            request_pages=10,
            request_tokens=100,
        )
    assert comp_exc.value.code == ErrorCode.SYS_OVERLOADED

    # 4. Different companies/users push global load to 85% (high watermark >= 80%).
    bp.acquire_or_raise(
        company_id="comp-2",
        user_id="user-2",
        request_bytes=150,
        request_pages=30,
        request_tokens=100,
    )
    bp.acquire_or_raise(
        company_id="comp-2",
        user_id="user-3",
        request_bytes=150,
        request_pages=25,  # total pages = 30 + 30 + 25 = 85 (85%)
        request_tokens=100,
    )

    # At high watermark: shadow & offline eval are shed FIRST, while online still passes up to 100%!
    for flag in ({"is_eval": True}, {"is_shadow": True}):
        with pytest.raises(ApdContractError) as shed_exc:
            bp.acquire_or_raise(
                company_id="comp-3",
                user_id="user-4",
                request_bytes=10,
                request_pages=1,
                request_tokens=10,
                **flag,
            )
        assert shed_exc.value.code == ErrorCode.SYS_OVERLOADED

    online_ok = bp.acquire_or_raise(
        company_id="comp-3",
        user_id="user-4",
        request_bytes=10,
        request_pages=5,
        request_tokens=10,
    )
    assert online_ok.allowed is True
    assert online_ok.state == "SHEDDING_EVAL"

    # 5. Hysteresis: dropping to 60% (above low_watermark 50%) keeps eval shedding active;
    #    dropping below 50% restores normal eval admission!
    bp.release(
        company_id="comp-2",
        user_id="user-2",
        request_bytes=150,
        request_pages=30,
        request_tokens=100,
    )
    # Now global pages = 30 + 25 + 5 = 60 (60% > 50% low watermark)
    assert bp.evaluate_admission(is_eval=True, request_pages=1).allowed is False

    bp.release(
        company_id="comp-1",
        user_id="user-1",
        request_bytes=300,
        request_pages=30,
        request_tokens=300,
    )
    # Now global pages = 30 <= 50% low watermark -> recovered!
    recovered_eval = bp.evaluate_admission(is_eval=True, request_pages=1)
    assert recovered_eval.allowed is True
    assert recovered_eval.state == "NORMAL"

    # 6. Memory headroom guard (<25% free memory, page exceeds headroom, or unknown budget).
    assert (
        bp.evaluate_admission(
            memory_budget=MemoryBudget(
                total_memory_bytes=1000, available_memory_bytes=200, estimated_page_bytes=10
            )
        ).allowed
        is False
    )
    assert (
        bp.evaluate_admission(
            memory_budget=MemoryBudget(
                total_memory_bytes=1000, available_memory_bytes=400, estimated_page_bytes=200
            )
        ).allowed
        is False
    )
    assert (
        bp.evaluate_admission(require_known_memory_budget=True, memory_budget=None).allowed
        is False
    )
    assert (
        bp.evaluate_admission(
            require_known_memory_budget=True,
            memory_budget=MemoryBudget(
                total_memory_bytes=1000, available_memory_bytes=600, estimated_page_bytes=100
            ),
        ).allowed
        is True
    )

    # 7. Online queue busyness check for heavy_compute_permit eval yielding.
    with session_scope(pg_session_factory) as session:
        t = TaskModel(
            kind=TaskKind.PARSE.value,
            created_by=seed_test_user.id,
            status=TaskStatus.RUNNING.value,
            stage=TaskStage.PARSE.value,
        )
        session.add(t)
        session.flush()
        assert is_online_queue_busy(session) is True
        t.status = TaskStatus.SUCCEEDED.value
        session.flush()
