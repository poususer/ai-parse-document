"""Scheduled orphan object cleanup and MinIO/PostgreSQL reconciliation (Data design §5)."""

from __future__ import annotations

import contextlib
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from minio import Minio
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from apd.contracts import SensitivityLevel, SourceRef, StorageBucket
from apd.storage import (
    AuditLogRepository,
    MinioObjectStore,
    PostgresAdvisoryLockManager,
    bytes32_to_hex,
    session_scope,
)
from apd.storage.models import (
    DocumentModel,
    ObjectModel,
    TaskModel,
    UploadBatchModel,
    UploadPartModel,
)


@dataclass(frozen=True)
class OrphanCleanupSummary:
    """Desensitized counts and diagnostic summary for a cleanup run."""

    lock_acquired: bool
    expired_batches_count: int = 0
    scanned_db_objects: int = 0
    scanned_minio_versions: int = 0
    deleted_count: int = 0
    skipped_count: int = 0
    aborted_multipart_count: int = 0
    failed_count: int = 0
    deleted_object_ids: list[str] = field(default_factory=list)
    skipped_reasons: dict[str, str] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


class OrphanCleanupService:
    """Single-instance locked daily orphan object & incomplete upload cleaner."""

    def __init__(
        self,
        *,
        engine: Engine,
        session_factory: sessionmaker[Session],
        minio_client: Minio,
        object_store: MinioObjectStore,
        lock_manager: PostgresAdvisoryLockManager | None = None,
        audit_repo: AuditLogRepository | None = None,
        lock_name: str = "maintenance:orphan_cleanup",
    ) -> None:
        self._engine = engine
        self._session_factory = session_factory
        self._client = minio_client
        self._object_store = object_store
        self._lock_manager = lock_manager or PostgresAdvisoryLockManager()
        self._audit_repo = audit_repo or AuditLogRepository(self._lock_manager)
        self._lock_name = lock_name

    def run(
        self,
        *,
        min_age_hours: int = 24,
        buckets: tuple[StorageBucket, ...] | None = None,
        object_prefix: str | None = None,
        batch_size: int = 100,
        expire_open_batches: bool = True,
        now: datetime | None = None,
        request_id: uuid.UUID | None = None,
    ) -> OrphanCleanupSummary:
        """Acquire single-instance lock and reconcile DB `objects` + MinIO versions."""
        with self._engine.connect() as raw_conn:
            conn = raw_conn.execution_options(isolation_level="AUTOCOMMIT")
            if not self._lock_manager.try_session_lock(conn, self._lock_name):
                return OrphanCleanupSummary(lock_acquired=False)

            try:
                return self._run_locked(
                    min_age_hours=min_age_hours,
                    buckets=buckets or tuple(StorageBucket),
                    object_prefix=object_prefix,
                    batch_size=batch_size,
                    expire_open_batches=expire_open_batches,
                    now=now or datetime.now(UTC),
                    request_id=request_id or uuid.uuid4(),
                )
            finally:
                with contextlib.suppress(Exception):
                    self._lock_manager.release_session_lock(conn, self._lock_name)

    def _run_locked(
        self,
        *,
        min_age_hours: int,
        buckets: tuple[StorageBucket, ...],
        object_prefix: str | None,
        batch_size: int,
        expire_open_batches: bool,
        now: datetime,
        request_id: uuid.UUID,
    ) -> OrphanCleanupSummary:
        cutoff = now - timedelta(hours=min_age_hours)
        expired_batches_count = 0
        scanned_db_objects = 0
        scanned_minio_versions = 0
        deleted_ids: list[str] = []
        skipped_reasons: dict[str, str] = {}
        aborted_multipart_count = 0
        errors: list[str] = []

        if expire_open_batches and object_prefix is None:
            try:
                with session_scope(self._session_factory) as session:
                    expired_batches_count = self._expire_overdue_batches(session, now=now)
            except Exception as exc:
                errors.append(f"db_expire_batches:{type(exc).__name__}")
                return OrphanCleanupSummary(
                    lock_acquired=True,
                    failed_count=len(errors),
                    errors=errors,
                )

        # Phase 1: Paginated reconciliation of DB `objects` rows against active leases/uploads/refs.
        target_bucket_names = [b.value for b in buckets]
        last_seen_id: uuid.UUID | None = None
        last_seen_created: datetime | None = None

        while True:
            try:
                with session_scope(self._session_factory) as session:
                    stmt = sa.select(ObjectModel).where(
                        ObjectModel.bucket.in_(target_bucket_names)
                    )
                    if object_prefix is not None:
                        stmt = stmt.where(ObjectModel.object_key.startswith(object_prefix))
                    if last_seen_created is not None and last_seen_id is not None:
                        stmt = stmt.where(
                            sa.or_(
                                ObjectModel.created_at > last_seen_created,
                                sa.and_(
                                    ObjectModel.created_at == last_seen_created,
                                    ObjectModel.id > last_seen_id,
                                ),
                            )
                        )
                    stmt = stmt.order_by(ObjectModel.created_at.asc(), ObjectModel.id.asc()).limit(
                        batch_size
                    )
                    rows = list(session.execute(stmt).scalars().all())
                    if not rows:
                        break

                    candidates: list[SourceRef] = []
                    for row in rows:
                        scanned_db_objects += 1
                        last_seen_created = row.created_at
                        last_seen_id = row.id

                        active_reason = self._check_active_upload_or_lease(session, row, now=now)
                        if active_reason is not None:
                            skipped_reasons[str(row.id)] = active_reason
                            continue

                        candidates.append(
                            SourceRef(
                                object_id=str(row.id),
                                version_id=row.version_id,
                                sha256=bytes32_to_hex(row.sha256),
                                media_type=row.media_type,
                                sensitivity_level=SensitivityLevel(row.sensitivity_level),
                                company_id=str(row.company_id) if row.company_id else None,
                                size_bytes=row.size_bytes,
                            )
                        )
            except Exception as exc:
                errors.append(f"db_scan:{type(exc).__name__}")
                break

            if candidates:
                res = self._object_store.delete_unreferenced(
                    candidates,
                    min_age_hours=min_age_hours,
                )
                deleted_ids.extend(res["deleted_ids"])
                skipped_reasons.update(res["skipped_reasons"])
                errors.extend(res["errors"])

        # Phase 2: Reconcile MinIO unindexed orphan object versions & incomplete uploads.
        # Fail closed: if DB scan failed, skip MinIO deletions entirely until next round.
        if not any(err.startswith("db_") for err in errors):
            for bucket in buckets:
                try:
                    obj_iter = self._client.list_objects(
                        bucket.value,
                        prefix=object_prefix or "",
                        recursive=True,
                        include_version=True,
                    )
                    for obj in obj_iter:
                        scanned_minio_versions += 1
                        obj_name = getattr(obj, "object_name", None)
                        ver_id = getattr(obj, "version_id", None) or "null"
                        last_mod = getattr(obj, "last_modified", None)
                        is_delete_marker = bool(getattr(obj, "is_delete_marker", False))
                        if not isinstance(obj_name, str) or is_delete_marker:
                            continue

                        if last_mod is not None:
                            lm_utc = (
                                last_mod.replace(tzinfo=UTC)
                                if last_mod.tzinfo is None
                                else last_mod
                            )
                            if min_age_hours > 0 and lm_utc > cutoff:
                                skipped_reasons[f"{bucket.value}:{ver_id}"] = "within_grace_window"
                                continue

                        deleted_unindexed, skip_reason, err = (
                            self._cleanup_unindexed_minio_version(
                                bucket=bucket.value,
                                object_key=obj_name,
                                version_id=ver_id,
                            )
                        )
                        if err is not None:
                            errors.append(err)
                        elif skip_reason is not None and skip_reason != "attached_in_db":
                            skipped_reasons[f"{bucket.value}:{ver_id}"] = skip_reason
                        elif deleted_unindexed:
                            deleted_ids.append(f"unindexed:{bucket.value}:{ver_id}")
                except Exception as exc:
                    errors.append(f"minio_scan:{bucket.value}:{type(exc).__name__}")

                aborted_multipart_count += self._cleanup_incomplete_multiparts(
                    bucket=bucket.value,
                    prefix=object_prefix or "",
                    cutoff=cutoff,
                    min_age_hours=min_age_hours,
                    errors=errors,
                )

        with contextlib.suppress(Exception), session_scope(self._session_factory) as session:
            self._audit_repo.append(
                session,
                request_id=request_id,
                actor_id=None,
                action="ORPHAN_CLEANUP",
                resource_type="maintenance",
                decision="ALLOW" if not errors else "PARTIAL",
                reason_code="OK" if not errors else "PARTIAL_ERRORS",
                context={
                    "expired_batches_count": expired_batches_count,
                    "scanned_db_objects": scanned_db_objects,
                    "scanned_minio_versions": scanned_minio_versions,
                    "deleted_count": len(deleted_ids),
                    "skipped_count": len(skipped_reasons),
                    "aborted_multipart_count": aborted_multipart_count,
                    "failed_count": len(errors),
                },
            )

        return OrphanCleanupSummary(
            lock_acquired=True,
            expired_batches_count=expired_batches_count,
            scanned_db_objects=scanned_db_objects,
            scanned_minio_versions=scanned_minio_versions,
            deleted_count=len(deleted_ids),
            skipped_count=len(skipped_reasons),
            aborted_multipart_count=aborted_multipart_count,
            failed_count=len(errors),
            deleted_object_ids=deleted_ids,
            skipped_reasons=skipped_reasons,
            errors=errors,
        )

    def _expire_overdue_batches(self, session: Session, *, now: datetime) -> int:
        result = session.execute(
            sa.update(UploadBatchModel)
            .where(
                UploadBatchModel.status == "OPEN",
                UploadBatchModel.expires_at <= now,
            )
            .values(status="EXPIRED")
        )
        return int(getattr(result, "rowcount", 0) or 0)

    def _check_active_upload_or_lease(
        self,
        session: Session,
        row: ObjectModel,
        *,
        now: datetime,
    ) -> str | None:
        # Check if attached to an active (non-expired) OPEN upload batch via document or part.
        active_doc = session.execute(
            sa.select(sa.literal(1))
            .select_from(DocumentModel)
            .join(UploadBatchModel, DocumentModel.batch_id == UploadBatchModel.id)
            .where(
                DocumentModel.object_id == row.id,
                UploadBatchModel.status == "OPEN",
                UploadBatchModel.expires_at > now,
            )
            .limit(1)
        ).scalar()
        if active_doc is not None:
            return "active_upload"

        active_part = session.execute(
            sa.select(sa.literal(1))
            .select_from(UploadPartModel)
            .join(DocumentModel, UploadPartModel.doc_id == DocumentModel.id)
            .join(UploadBatchModel, DocumentModel.batch_id == UploadBatchModel.id)
            .where(
                UploadPartModel.object_id == row.id,
                UploadBatchModel.status == "OPEN",
                UploadBatchModel.expires_at > now,
            )
            .limit(1)
        ).scalar()
        if active_part is not None:
            return "active_upload_part"

        # Protect objects referenced in snapshot of QUEUED or RUNNING tasks.
        active_task = session.execute(
            sa.select(sa.literal(1))
            .where(
                TaskModel.status.in_(["QUEUED", "RUNNING"]),
                sa.cast(TaskModel.snapshot, sa.Text).contains(str(row.id)),
            )
            .limit(1)
        ).scalar()
        if active_task is not None:
            return "active_task_lease"

        return None

    def _cleanup_unindexed_minio_version(
        self,
        *,
        bucket: str,
        object_key: str,
        version_id: str,
    ) -> tuple[bool, str | None, str | None]:
        """Verify under attach-lock that an object version is truly unattached before removal."""
        try:
            with session_scope(self._session_factory) as session:
                lock_key = f"object_attach:{bucket}:{object_key}:{version_id}"
                if not self._lock_manager.try_xact_lock(session, lock_key):
                    return False, "lock_busy", None

                attached = session.execute(
                    sa.select(ObjectModel.id).where(
                        ObjectModel.bucket == bucket,
                        ObjectModel.object_key == object_key,
                        ObjectModel.version_id == version_id,
                    )
                ).scalar_one_or_none()
                if attached is not None:
                    return False, "attached_in_db", None

                # Fail closed if MinIO reports legal hold or retention cannot be checked.
                minio_ver = None if version_id == "null" else version_id
                try:
                    stat = self._client.stat_object(bucket, object_key, version_id=minio_ver)
                    legal_hold = getattr(stat, "legal_hold_status", None)
                    if legal_hold and str(legal_hold).upper() == "ON":
                        return False, "legal_hold", None
                    retain_until = getattr(stat, "retention_retain_until_date", None)
                    if retain_until is not None:
                        ru = (
                            retain_until.replace(tzinfo=UTC)
                            if retain_until.tzinfo is None
                            else retain_until
                        )
                        if ru > datetime.now(UTC):
                            return False, "retention_active", None
                except Exception as exc:
                    return False, None, f"stat_failed:{bucket}:{type(exc).__name__}"

                self._client.remove_object(bucket, object_key, version_id=minio_ver)
                return True, None, None
        except Exception as exc:
            return False, None, f"unindexed_cleanup:{bucket}:{type(exc).__name__}"

    def _cleanup_incomplete_multiparts(
        self,
        *,
        bucket: str,
        prefix: str,
        cutoff: datetime,
        min_age_hours: int,
        errors: list[str],
    ) -> int:
        list_fn = getattr(self._client, "list_incomplete_uploads", None)
        remove_fn = getattr(self._client, "remove_incomplete_upload", None)
        if not callable(list_fn) or not callable(remove_fn):
            return 0

        aborted = 0
        try:
            uploads = list_fn(bucket, prefix=prefix, recursive=True)
            for upload in uploads:
                obj_name = getattr(upload, "object_name", None)
                initiated = getattr(upload, "initiated", None)
                if not isinstance(obj_name, str):
                    continue
                if initiated is not None and min_age_hours > 0:
                    init_utc = (
                        initiated.replace(tzinfo=UTC)
                        if initiated.tzinfo is None
                        else initiated
                    )
                    if init_utc > cutoff:
                        continue
                remove_fn(bucket, obj_name)
                aborted += 1
        except Exception as exc:
            errors.append(f"incomplete_multipart:{bucket}:{type(exc).__name__}")
        return aborted
