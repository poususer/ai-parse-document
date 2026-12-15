"""MinIO + PostgreSQL ObjectStore implementation and canonical bucket/key builders."""

from __future__ import annotations

import contextlib
import io
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from minio import Minio
from minio.commonconfig import ENABLED
from minio.versioningconfig import VersioningConfig
from sqlalchemy.orm import Session, sessionmaker

from apd.contracts import (
    ApdContractError,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    ObjectMetadata,
    ObjectPurpose,
    SensitivityLevel,
    SourceRef,
    StorageBucket,
)
from apd.storage.crypto import bytes32_to_hex, hex_to_bytes32, sha256_bytes, sha256_hex
from apd.storage.db import PostgresAdvisoryLockManager, session_scope
from apd.storage.models import (
    CompanyProfileVersionModel,
    DocumentModel,
    EvalSampleModel,
    FillFieldResultModel,
    FillTaskModel,
    FormTemplateModel,
    HumanCorrectionModel,
    LlmEvalRunModel,
    ModelCallModel,
    ObjectModel,
    ParseArtifactModel,
    ParserEvalMetricModel,
    ParserEvalRunModel,
    UploadPartModel,
)


def company_key_prefix(company_id: str | None, batch_id: str | None) -> str:
    """Resolve Data design §5 object key prefix (`{company_id}` or `pending/{batch_id}`)."""
    if company_id:
        return company_id
    if batch_id:
        return f"pending/{batch_id}"
    return "pending/unassigned"


def build_case_input_part_key(
    *,
    company_id: str | None,
    batch_id: str,
    doc_id: str,
    part_no: int,
    sha256: str,
) -> str:
    """Build canonical `case-input` part key."""
    prefix = company_key_prefix(company_id, batch_id)
    return f"{prefix}/{batch_id}/{doc_id}/parts/{part_no}/{sha256}"


def build_case_input_source_key(
    *,
    company_id: str | None,
    batch_id: str,
    doc_id: str,
    sha256: str,
) -> str:
    """Build canonical `case-input` assembled source key."""
    prefix = company_key_prefix(company_id, batch_id)
    return f"{prefix}/{batch_id}/{doc_id}/source/{sha256}"


def build_case_artifact_key(
    *,
    company_id: str | None,
    batch_id: str | None,
    task_id: str,
    kind: str,
    sha256: str,
) -> str:
    """Build canonical `case-artifacts` key (`ir`, `pdf`, `report`)."""
    prefix = company_key_prefix(company_id, batch_id)
    return f"{prefix}/{task_id}/{kind}/{sha256}"


def build_template_source_key(*, template_id: str, sha256: str) -> str:
    """Build canonical `template-assets` key."""
    return f"{template_id}/source/{sha256}"


def build_eval_asset_key(
    *,
    dataset_id: str,
    sample_id: str,
    kind: str,
    sha256: str,
) -> str:
    """Build canonical `eval-assets` sample key (`input` or `gold`)."""
    return f"{dataset_id}/{sample_id}/{kind}/{sha256}"


def build_eval_run_key(*, task_id: str, kind: str, sha256: str) -> str:
    """Build canonical `eval-assets` run artifact key."""
    return f"runs/{task_id}/{kind}/{sha256}"


def build_model_trace_key(
    *,
    task_id: str,
    call_id: str,
    direction: str,
    sha256: str,
) -> str:
    """Build canonical `model-traces` key (`input` or `output`)."""
    return f"{task_id}/{call_id}/{direction}/{sha256}"


def _parse_uuid(value: str, *, field_name: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            f"{field_name} must be a valid UUID string",
            errors=[
                ErrorItem(
                    scope=ErrorScope.DOCUMENT,
                    ref_id=value or field_name,
                    code=ErrorCode.REQ_INVALID,
                    retryable=False,
                )
            ],
        ) from exc


class MinioObjectStore:
    """MinIO + PostgreSQL `ObjectStore` implementation with checksum & orphan safety."""

    def __init__(
        self,
        client: Minio,
        session_factory: sessionmaker[Session],
        *,
        lock_manager: PostgresAdvisoryLockManager | None = None,
    ) -> None:
        self._client = client
        self._session_factory = session_factory
        self._lock_manager = lock_manager or PostgresAdvisoryLockManager()

    def ensure_buckets(self, *, enable_versioning: bool = True) -> list[StorageBucket]:
        """Ensure all 5 canonical buckets exist and enable object versioning."""
        created_or_verified: list[StorageBucket] = []
        for bucket in StorageBucket:
            if not self._client.bucket_exists(bucket.value):
                self._client.make_bucket(bucket.value)
            if enable_versioning:
                self._client.set_bucket_versioning(
                    bucket.value,
                    VersioningConfig(ENABLED),
                )
            created_or_verified.append(bucket)
        return created_or_verified

    def put_verified(
        self,
        ref: SourceRef,
        data: bytes,
        *,
        expected_sha256: str | None = None,
        bucket: StorageBucket | None = None,
        object_key: str | None = None,
        purpose: ObjectPurpose = ObjectPurpose.SOURCE,
        retain_until: datetime | None = None,
        legal_hold: bool = False,
    ) -> SourceRef:
        """Verify length and SHA-256, upload to MinIO, and persist immutable `objects` row."""
        actual_hex = sha256_hex(data)
        if actual_hex != ref.sha256:
            raise ApdContractError(
                ErrorCode.UPLOAD_CHECKSUM,
                "Object SHA-256 does not match SourceRef",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.DOCUMENT,
                        ref_id=ref.doc_id or ref.object_id,
                        code=ErrorCode.UPLOAD_CHECKSUM,
                        retryable=False,
                    )
                ],
            )
        if expected_sha256 is not None and actual_hex != expected_sha256.strip().lower():
            raise ApdContractError(
                ErrorCode.UPLOAD_CHECKSUM,
                "Object SHA-256 does not match expected digest",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.DOCUMENT,
                        ref_id=ref.doc_id or ref.object_id,
                        code=ErrorCode.UPLOAD_CHECKSUM,
                        retryable=False,
                    )
                ],
            )
        if ref.size_bytes is not None and len(data) != ref.size_bytes:
            raise ApdContractError(
                ErrorCode.UPLOAD_CHECKSUM,
                "Object byte length does not match SourceRef.size_bytes",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.DOCUMENT,
                        ref_id=ref.doc_id or ref.object_id,
                        code=ErrorCode.UPLOAD_CHECKSUM,
                        retryable=False,
                    )
                ],
            )

        object_uuid = _parse_uuid(ref.object_id, field_name="object_id")
        company_uuid = (
            _parse_uuid(ref.company_id, field_name="company_id") if ref.company_id else None
        )

        target_bucket, target_key = self._resolve_location(
            ref, bucket=bucket, object_key=object_key
        )

        result = self._client.put_object(
            target_bucket.value,
            target_key,
            io.BytesIO(data),
            length=len(data),
            content_type=ref.media_type,
        )
        persisted_version = result.version_id or ref.version_id or "null"

        try:
            with session_scope(self._session_factory) as session:
                self._lock_manager.xact_lock(
                    session,
                    f"object_attach:{target_bucket.value}:{target_key}:{persisted_version}",
                )
                existing = session.get(ObjectModel, object_uuid)
                if existing is not None:
                    if (
                        existing.bucket != target_bucket.value
                        or existing.object_key != target_key
                        or existing.version_id != persisted_version
                        or existing.sha256 != sha256_bytes(data)
                    ):
                        raise ApdContractError(
                            ErrorCode.REQ_VERSION_CONFLICT,
                            f"Object ID {ref.object_id} already bound to another version",
                        )
                else:
                    session.add(
                        ObjectModel(
                            id=object_uuid,
                            bucket=target_bucket.value,
                            object_key=target_key,
                            version_id=persisted_version,
                            sha256=hex_to_bytes32(actual_hex),
                            size_bytes=len(data),
                            media_type=ref.media_type,
                            sensitivity_level=ref.sensitivity_level.value,
                            company_id=company_uuid,
                            purpose=purpose.value,
                            retain_until=retain_until,
                            legal_hold=legal_hold,
                        )
                    )
        except Exception:
            with contextlib.suppress(Exception):
                self._client.remove_object(
                    target_bucket.value,
                    target_key,
                    version_id=result.version_id,
                )
            raise

        return SourceRef(
            object_id=str(object_uuid),
            version_id=persisted_version,
            sha256=actual_hex,
            media_type=ref.media_type,
            sensitivity_level=ref.sensitivity_level,
            doc_id=ref.doc_id,
            batch_id=ref.batch_id,
            company_id=ref.company_id,
            size_bytes=len(data),
        )

    def open_version(self, ref: SourceRef) -> bytes:
        """Read and verify bytes for a pinned SourceRef version."""
        object_uuid = _parse_uuid(ref.object_id, field_name="object_id")
        with session_scope(self._session_factory) as session:
            row = session.execute(
                sa.select(ObjectModel).where(
                    ObjectModel.id == object_uuid,
                    ObjectModel.version_id == ref.version_id,
                )
            ).scalar_one_or_none()
            if row is None:
                raise ApdContractError(
                    ErrorCode.RESOURCE_NOT_FOUND,
                    "Source object version not found",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.DOCUMENT,
                            ref_id=ref.doc_id or ref.object_id,
                            code=ErrorCode.RESOURCE_NOT_FOUND,
                            retryable=False,
                        )
                    ],
                )
            bucket_name = row.bucket
            object_key = row.object_key
            version_id = row.version_id
            db_sha_hex = bytes32_to_hex(row.sha256)
            expected_size = row.size_bytes

        minio_version = None if version_id == "null" else version_id
        response = self._client.get_object(bucket_name, object_key, version_id=minio_version)
        try:
            data = response.read()
        finally:
            response.close()
            response.release_conn()

        actual_hex = sha256_hex(data)
        if actual_hex != ref.sha256 or actual_hex != db_sha_hex or len(data) != expected_size:
            raise ApdContractError(
                ErrorCode.UPLOAD_CHECKSUM,
                "Stored object failed SHA-256 or length integrity verification",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.DOCUMENT,
                        ref_id=ref.doc_id or ref.object_id,
                        code=ErrorCode.UPLOAD_CHECKSUM,
                        retryable=False,
                    )
                ],
            )
        return data

    def get_metadata(self, object_id: str) -> ObjectMetadata | None:
        """Fetch immutable ObjectMetadata for an `objects` row."""
        object_uuid = _parse_uuid(object_id, field_name="object_id")
        with session_scope(self._session_factory) as session:
            row = session.get(ObjectModel, object_uuid)
            if row is None:
                return None
            return ObjectMetadata(
                object_id=str(row.id),
                bucket=StorageBucket(row.bucket),
                object_key=row.object_key,
                version_id=row.version_id,
                sha256=bytes32_to_hex(row.sha256),
                size_bytes=row.size_bytes,
                media_type=row.media_type,
                sensitivity_level=SensitivityLevel(row.sensitivity_level),
                company_id=str(row.company_id) if row.company_id else None,
                purpose=ObjectPurpose(row.purpose),
                retain_until=row.retain_until,
                legal_hold=row.legal_hold,
            )

    def presigned_get_url(self, ref: SourceRef, *, expires_seconds: int = 60) -> str:
        """Issue short-lived internal MinIO presigned GET URL (max 60s SENSITIVE, 300s other)."""
        max_ttl = 60 if ref.sensitivity_level == SensitivityLevel.SENSITIVE else 300
        if expires_seconds < 1 or expires_seconds > max_ttl:
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                f"Presigned URL TTL must be in [1, {max_ttl}] seconds",
            )
        object_uuid = _parse_uuid(ref.object_id, field_name="object_id")
        with session_scope(self._session_factory) as session:
            row = session.execute(
                sa.select(ObjectModel).where(
                    ObjectModel.id == object_uuid,
                    ObjectModel.version_id == ref.version_id,
                )
            ).scalar_one_or_none()
            if row is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Object version not found")
            bucket_name = row.bucket
            object_key = row.object_key
            version_id = row.version_id

        minio_version = None if version_id == "null" else version_id
        return str(
            self._client.presigned_get_object(
                bucket_name,
                object_key,
                expires=timedelta(seconds=expires_seconds),
                version_id=minio_version,
            )
        )

    def delete_unreferenced(
        self,
        candidates: list[SourceRef],
        *,
        min_age_hours: int = 24,
    ) -> dict[str, Any]:
        """Safely delete unreferenced orphan object versions (Data design §5)."""
        deleted_ids: list[str] = []
        skipped_reasons: dict[str, str] = {}
        errors: list[str] = []
        now_utc = datetime.now(UTC)

        for ref in candidates:
            try:
                object_uuid = _parse_uuid(ref.object_id, field_name="object_id")
            except ApdContractError:
                errors.append(ref.object_id)
                continue

            try:
                with session_scope(self._session_factory) as session:
                    row = session.execute(
                        sa.select(ObjectModel).where(
                            ObjectModel.id == object_uuid,
                            ObjectModel.version_id == ref.version_id,
                        )
                    ).scalar_one_or_none()

                    if row is None:
                        skipped_reasons[ref.object_id] = "not_found"
                        continue

                    lock_key = f"object_attach:{row.bucket}:{row.object_key}:{row.version_id}"
                    if not self._lock_manager.try_xact_lock(session, lock_key):
                        skipped_reasons[ref.object_id] = "lock_busy"
                        continue

                    if row.legal_hold:
                        skipped_reasons[ref.object_id] = "legal_hold"
                        continue
                    if row.retain_until is not None and row.retain_until > now_utc:
                        skipped_reasons[ref.object_id] = "retention_active"
                        continue
                    if min_age_hours > 0 and row.created_at > now_utc - timedelta(
                        hours=min_age_hours
                    ):
                        skipped_reasons[ref.object_id] = "within_grace_window"
                        continue

                    ref_reason = self._find_reference_reason(session, object_uuid)
                    if ref_reason is not None:
                        skipped_reasons[ref.object_id] = ref_reason
                        continue

                    bucket_name = row.bucket
                    object_key = row.object_key
                    version_id = row.version_id
                    minio_version = None if version_id == "null" else version_id

                    self._client.remove_object(
                        bucket_name,
                        object_key,
                        version_id=minio_version,
                    )
                    session.delete(row)
                    deleted_ids.append(ref.object_id)
            except Exception as exc:
                errors.append(f"{ref.object_id}: {type(exc).__name__}")

        return {
            "requested_count": len(candidates),
            "deleted_count": len(deleted_ids),
            "skipped_count": len(skipped_reasons),
            "failed_count": len(errors),
            "deleted_ids": deleted_ids,
            "skipped_reasons": skipped_reasons,
            "errors": errors,
        }

    def _resolve_location(
        self,
        ref: SourceRef,
        *,
        bucket: StorageBucket | None,
        object_key: str | None,
    ) -> tuple[StorageBucket, str]:
        if bucket is not None and object_key is not None:
            return bucket, object_key
        if ref.doc_id and ref.batch_id:
            return (
                bucket or StorageBucket.CASE_INPUT,
                build_case_input_source_key(
                    company_id=ref.company_id,
                    batch_id=ref.batch_id,
                    doc_id=ref.doc_id,
                    sha256=ref.sha256,
                ),
            )
        prefix = company_key_prefix(ref.company_id, ref.batch_id)
        return (
            bucket or StorageBucket.CASE_ARTIFACTS,
            f"{prefix}/objects/{ref.object_id}/{ref.sha256}",
        )

    def _find_reference_reason(self, session: Session, object_uuid: uuid.UUID) -> str | None:
        fk_checks: tuple[tuple[str, sa.ColumnElement[bool]], ...] = (
            ("fk:documents", DocumentModel.object_id == object_uuid),
            ("fk:upload_parts", UploadPartModel.object_id == object_uuid),
            ("fk:parse_artifacts", ParseArtifactModel.ir_object_id == object_uuid),
            ("fk:form_templates", FormTemplateModel.object_id == object_uuid),
            ("fk:fill_tasks_pdf", FillTaskModel.pdf_object_id == object_uuid),
            ("fk:fill_tasks_report", FillTaskModel.report_object_id == object_uuid),
            ("fk:model_calls_input", ModelCallModel.input_object_id == object_uuid),
            ("fk:model_calls_output", ModelCallModel.output_object_id == object_uuid),
            ("fk:eval_samples_input", EvalSampleModel.input_object_id == object_uuid),
            ("fk:eval_samples_gold", EvalSampleModel.gold_object_id == object_uuid),
            ("fk:parser_eval_runs", ParserEvalRunModel.report_object_id == object_uuid),
            ("fk:parser_eval_metrics", ParserEvalMetricModel.ir_object_id == object_uuid),
            ("fk:llm_eval_runs", LlmEvalRunModel.report_object_id == object_uuid),
        )
        for reason, predicate in fk_checks:
            exists = session.execute(sa.select(sa.literal(1)).where(predicate).limit(1)).scalar()
            if exists is not None:
                return reason

        obj_str = str(object_uuid)
        jsonb_checks: tuple[tuple[str, sa.ColumnElement[bool]], ...] = (
            (
                "jsonb:profile_document_refs",
                sa.cast(CompanyProfileVersionModel.document_refs, sa.Text).contains(obj_str),
            ),
            (
                "jsonb:fill_field_provenance",
                sa.cast(FillFieldResultModel.provenance, sa.Text).contains(obj_str),
            ),
            (
                "jsonb:fill_task_context",
                sa.cast(FillTaskModel.task_context, sa.Text).contains(obj_str),
            ),
            (
                "jsonb:human_corrections_evidence",
                sa.cast(HumanCorrectionModel.evidence, sa.Text).contains(obj_str),
            ),
        )
        for reason, predicate in jsonb_checks:
            exists = session.execute(sa.select(sa.literal(1)).where(predicate).limit(1)).scalar()
            if exists is not None:
                return reason

        return None
