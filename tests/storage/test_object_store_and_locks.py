"""Live MinIO ObjectStore, orphan safety, and PostgreSQL advisory compute lock tests."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from apd.contracts import (
    ApdContractError,
    ErrorCode,
    ObjectPurpose,
    ObjectStore,
    SensitivityLevel,
    SourceRef,
    StorageBucket,
)
from apd.storage import (
    MinioObjectStore,
    PostgresAdvisoryLockManager,
    SeedRepository,
    build_case_artifact_key,
    build_case_input_part_key,
    build_case_input_source_key,
    build_eval_asset_key,
    build_eval_run_key,
    build_model_trace_key,
    build_template_source_key,
    hex_to_bytes32,
    session_scope,
    sha256_hex,
)
from apd.storage.models import (
    CompanyModel,
    CompanyProfileVersionModel,
    DocumentModel,
    UploadBatchModel,
    UserModel,
)


def _make_ref(
    data: bytes,
    *,
    sensitivity: SensitivityLevel = SensitivityLevel.SENSITIVE,
    company_id: str | None = None,
    batch_id: str | None = None,
    doc_id: str | None = None,
) -> SourceRef:
    return SourceRef(
        object_id=str(uuid.uuid4()),
        version_id="v1",
        sha256=sha256_hex(data),
        media_type="application/pdf",
        sensitivity_level=sensitivity,
        company_id=company_id,
        batch_id=batch_id or str(uuid.uuid4()),
        doc_id=doc_id or str(uuid.uuid4()),
        size_bytes=len(data),
    )


def test_bucket_key_builders_match_data_design() -> None:
    assert build_case_input_part_key(
        company_id=None, batch_id="b1", doc_id="d1", part_no=1, sha256="a" * 64
    ) == f"pending/b1/b1/d1/parts/1/{'a' * 64}"
    assert build_case_input_source_key(
        company_id="c1", batch_id="b1", doc_id="d1", sha256="b" * 64
    ) == f"c1/b1/d1/source/{'b' * 64}"
    assert build_case_artifact_key(
        company_id="c1", batch_id="b1", task_id="t1", kind="pdf", sha256="c" * 64
    ) == f"c1/t1/pdf/{'c' * 64}"
    assert build_template_source_key(
        template_id="tpl1", sha256="d" * 64
    ) == f"tpl1/source/{'d' * 64}"
    assert build_eval_asset_key(
        dataset_id="ds1", sample_id="s1", kind="gold", sha256="e" * 64
    ) == f"ds1/s1/gold/{'e' * 64}"
    assert build_eval_run_key(
        task_id="t2", kind="report", sha256="f" * 64
    ) == f"runs/t2/report/{'f' * 64}"
    assert build_model_trace_key(
        task_id="t3", call_id="call1", direction="input", sha256="1" * 64
    ) == f"t3/call1/input/{'1' * 64}"


def test_minio_object_store_put_open_presign_and_checksum_guards(
    minio_object_store: MinioObjectStore,
) -> None:
    assert isinstance(minio_object_store, ObjectStore)
    buckets = minio_object_store.ensure_buckets(enable_versioning=True)
    assert set(buckets) == set(StorageBucket)

    payload = b"%PDF-1.4 synthetic object store test payload"
    ref = _make_ref(payload, sensitivity=SensitivityLevel.SENSITIVE)

    # Checksum mismatch rejected before upload.
    with pytest.raises(ApdContractError) as bad_sha:
        minio_object_store.put_verified(ref, payload, expected_sha256="0" * 64)
    assert bad_sha.value.code == ErrorCode.UPLOAD_CHECKSUM

    stored_ref = minio_object_store.put_verified(ref, payload, purpose=ObjectPurpose.SOURCE)
    assert stored_ref.object_id == ref.object_id
    assert stored_ref.version_id != ""

    loaded = minio_object_store.open_version(stored_ref)
    assert loaded == payload

    meta = minio_object_store.get_metadata(stored_ref.object_id)
    assert meta is not None
    assert meta.bucket == StorageBucket.CASE_INPUT
    assert meta.sha256 == ref.sha256

    # Presigned URL TTL enforcement (SENSITIVE max 60s).
    url = minio_object_store.presigned_get_url(stored_ref, expires_seconds=60)
    assert "X-Amz-Signature" in url
    with pytest.raises(ApdContractError) as ttl_exc:
        minio_object_store.presigned_get_url(stored_ref, expires_seconds=61)
    assert ttl_exc.value.code == ErrorCode.REQ_INVALID

    # Missing version returns RESOURCE_NOT_FOUND.
    missing_ref = stored_ref.model_copy(update={"version_id": "nonexistent-version"})
    with pytest.raises(ApdContractError) as not_found_exc:
        minio_object_store.open_version(missing_ref)
    assert not_found_exc.value.code == ErrorCode.RESOURCE_NOT_FOUND

    # Unreferenced candidate is deleted cleanly when min_age_hours=0.
    summary: dict[str, Any] = minio_object_store.delete_unreferenced(
        [stored_ref], min_age_hours=0
    )
    assert summary["deleted_count"] == 1
    assert summary["failed_count"] == 0
    assert minio_object_store.get_metadata(stored_ref.object_id) is None


def test_orphan_cleanup_protects_fk_jsonb_and_legal_hold(
    minio_object_store: MinioObjectStore,
    pg_session_factory: sessionmaker[Session],
    seed_test_user: UserModel,
) -> None:
    fk_ref = minio_object_store.put_verified(_make_ref(b"fk-protected"), b"fk-protected")
    jsonb_ref = minio_object_store.put_verified(_make_ref(b"jsonb-protected"), b"jsonb-protected")
    hold_ref = minio_object_store.put_verified(
        _make_ref(b"legal-hold-protected"), b"legal-hold-protected", legal_hold=True
    )
    orphan_ref = minio_object_store.put_verified(_make_ref(b"orphan-object"), b"orphan-object")

    with session_scope(pg_session_factory) as session:
        seed = SeedRepository()
        rule = seed.ensure_rule_set(
            session,
            rule_version=f"rules@test-{uuid.uuid4().hex[:8]}",
            definitions={"k": "v"},
        )
        company = CompanyModel(
            external_ref=f"comp-{uuid.uuid4().hex[:8]}",
            display_name="Synthetic Protected LLC",
        )
        session.add(company)
        session.flush()

        batch = UploadBatchModel(
            company_id=company.id,
            uploaded_by=seed_test_user.id,
            sensitivity_level=SensitivityLevel.SENSITIVE.value,
            status="SEALED",
            expires_at=datetime.now(UTC) + timedelta(hours=24),
        )
        session.add(batch)
        session.flush()

        doc = DocumentModel(
            batch_id=batch.id,
            client_ref="d1",
            filename_enc=b"encrypted-name",
            media_type="application/pdf",
            size_bytes=12,
            sha256=hex_to_bytes32(fk_ref.sha256),
            object_id=uuid.UUID(fk_ref.object_id),
            upload_status="READY",
            part_count=1,
        )
        session.add(doc)

        profile = CompanyProfileVersionModel(
            company_id=company.id,
            version_no=1,
            batch_id=batch.id,
            document_refs=[{"doc_id": str(doc.id), "artifact_id": jsonb_ref.object_id}],
            schema_version="profile.v1",
            rule_version=rule.rule_version,
            as_of_date=datetime.now(UTC).date(),
            sensitivity_level=SensitivityLevel.SENSITIVE.value,
            input_hash=hex_to_bytes32("a" * 64),
            created_by=seed_test_user.id,
        )
        session.add(profile)

    # Grace window check protects recent orphan when min_age_hours=24.
    grace_summary = minio_object_store.delete_unreferenced([orphan_ref], min_age_hours=24)
    assert grace_summary["deleted_count"] == 0
    assert grace_summary["skipped_reasons"][orphan_ref.object_id] == "within_grace_window"

    # With min_age_hours=0, only the truly unreferenced orphan is deleted; all 3 protected stay.
    result = minio_object_store.delete_unreferenced(
        [fk_ref, jsonb_ref, hold_ref, orphan_ref],
        min_age_hours=0,
    )
    assert result["deleted_count"] == 1
    assert result["deleted_ids"] == [orphan_ref.object_id]
    assert result["skipped_reasons"][fk_ref.object_id] == "fk:documents"
    assert result["skipped_reasons"][jsonb_ref.object_id] == "jsonb:profile_document_refs"
    assert result["skipped_reasons"][hold_ref.object_id] == "legal_hold"
    assert minio_object_store.open_version(fk_ref) == b"fk-protected"
    assert minio_object_store.open_version(jsonb_ref) == b"jsonb-protected"
    assert minio_object_store.open_version(hold_ref) == b"legal-hold-protected"


def test_heavy_compute_advisory_lock_mutex_and_eval_yield(
    pg_engine: Engine,
    lock_manager: PostgresAdvisoryLockManager,
) -> None:
    lock_name = f"heavy_compute:test:{uuid.uuid4().hex[:8]}"

    # Eval worker yields immediately when online queue is busy.
    with lock_manager.heavy_compute_permit(
        pg_engine,
        is_eval=True,
        online_queue_busy_check=lambda: True,
        lock_name=lock_name,
    ) as busy_eval_acquired:
        assert busy_eval_acquired is False

    # First holder acquires concurrency=1 permit; second concurrent attempt gets False.
    with lock_manager.heavy_compute_permit(pg_engine, lock_name=lock_name) as first:
        assert first is True
        with lock_manager.heavy_compute_permit(pg_engine, lock_name=lock_name) as second:
            assert second is False

    # Once released, next attempt succeeds.
    with lock_manager.heavy_compute_permit(pg_engine, lock_name=lock_name) as third:
        assert third is True
