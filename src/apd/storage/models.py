"""SQLAlchemy 2.0 ORM models for all 36 physical tables (Data design §3.1-§3.7)."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import sqlalchemy as sa
from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

NAMING_CONVENTION: dict[str, str] = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """Declarative base with deterministic constraint naming convention."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)


def _created_at() -> Mapped[datetime]:
    return mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


# ---------------------------------------------------------------------------
# §3.1 Identity, Companies, Objects & Audit (7 tables)
# ---------------------------------------------------------------------------


class UserModel(Base):
    """`users` table."""

    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("subject"),
        CheckConstraint("status IN ('ACTIVE', 'DISABLED')", name="users_status"),
        CheckConstraint("auth_version >= 1", name="users_auth_version_pos"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    subject: Mapped[str] = mapped_column(Text, nullable=False)
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="ACTIVE")
    auth_version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")


class RoleModel(Base):
    """`roles` table."""

    __tablename__ = "roles"
    __table_args__ = (
        UniqueConstraint("code"),
        CheckConstraint("code IN ('OPERATOR', 'REVIEWER', 'ADMIN')", name="roles_code"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    code: Mapped[str] = mapped_column(Text, nullable=False)
    permissions: Mapped[Any] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )


class UserRoleModel(Base):
    """`user_roles` table."""

    __tablename__ = "user_roles"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "role_id",
            "company_id",
            postgresql_nulls_not_distinct=True,
        ),
        Index("ix_user_roles_user_id", "user_id"),
        Index("ix_user_roles_role_id", "role_id"),
        Index("ix_user_roles_company_id", "company_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    role_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("roles.id", ondelete="RESTRICT"), nullable=False
    )
    company_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("companies.id", ondelete="RESTRICT"), nullable=True
    )
    permissions: Mapped[Any] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class CompanyModel(Base):
    """`companies` table."""

    __tablename__ = "companies"
    __table_args__ = (
        UniqueConstraint("external_ref"),
        Index(
            "uq_companies_ein_digest_not_null",
            "ein_digest",
            unique=True,
            postgresql_where=text("ein_digest IS NOT NULL"),
        ),
        Index("ix_companies_name_state_digest", "name_state_digest"),
        Index("ix_companies_active_profile_version_id", "active_profile_version_id"),
        CheckConstraint("revision >= 0", name="companies_revision_nonneg"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    external_ref: Mapped[str] = mapped_column(Text, nullable=False)
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    ein_digest: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    name_state_digest: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    active_profile_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "company_profile_versions.id",
            name="fk_companies_active_profile_version_id",
            ondelete="RESTRICT",
            use_alter=True,
        ),
        nullable=True,
    )
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")


class CompanyPersonModel(Base):
    """`company_people` table."""

    __tablename__ = "company_people"
    __table_args__ = (
        Index("ix_company_people_company_id_identity_digest", "company_id", "identity_digest"),
        Index("ix_company_people_created_by", "created_by"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    company_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("companies.id", ondelete="RESTRICT"), nullable=False
    )
    identity_digest: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    created_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )


class ObjectModel(Base):
    """`objects` table."""

    __tablename__ = "objects"
    __table_args__ = (
        UniqueConstraint("bucket", "object_key", "version_id"),
        Index("ix_objects_company_id_purpose", "company_id", "purpose"),
        CheckConstraint("size_bytes >= 0", name="objects_size_bytes_nonneg"),
        CheckConstraint(
            "sensitivity_level IN ('SENSITIVE', 'NON_SENSITIVE')",
            name="objects_sensitivity_level",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    bucket: Mapped[str] = mapped_column(Text, nullable=False)
    object_key: Mapped[str] = mapped_column(Text, nullable=False)
    version_id: Mapped[str] = mapped_column(Text, nullable=False)
    sha256: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    media_type: Mapped[str] = mapped_column(Text, nullable=False)
    sensitivity_level: Mapped[str] = mapped_column(Text, nullable=False)
    company_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("companies.id", ondelete="RESTRICT"), nullable=True
    )
    purpose: Mapped[str] = mapped_column(Text, nullable=False)
    retain_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    legal_hold: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )


class AuditLogModel(Base):
    """`audit_logs` table (append-only hash chain)."""

    __tablename__ = "audit_logs"
    __table_args__ = (
        UniqueConstraint("seq"),
        Index(
            "ix_audit_logs_resource_type_resource_id_created_at",
            "resource_type",
            "resource_id",
            "created_at",
        ),
        Index("ix_audit_logs_request_id", "request_id"),
        Index("ix_audit_logs_actor_id_created_at", "actor_id", "created_at"),
        Index("ix_audit_logs_company_id", "company_id"),
        CheckConstraint(
            "sensitivity_level IS NULL OR sensitivity_level IN ('SENSITIVE', 'NON_SENSITIVE')",
            name="audit_logs_sensitivity_level",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    seq: Mapped[int] = mapped_column(BigInteger, sa.Identity(always=False), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    request_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    resource_type: Mapped[str] = mapped_column(Text, nullable=False)
    resource_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    company_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("companies.id", ondelete="RESTRICT"), nullable=True
    )
    sensitivity_level: Mapped[str | None] = mapped_column(Text, nullable=True)
    decision: Mapped[str] = mapped_column(Text, nullable=False)
    reason_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    context: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    prev_hash: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    entry_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)


# ---------------------------------------------------------------------------
# §3.2 Tasks, Outbox Events & Idempotency (3 tables)
# ---------------------------------------------------------------------------


class TaskModel(Base):
    """`tasks` table."""

    __tablename__ = "tasks"
    __table_args__ = (
        Index("ix_tasks_status_next_attempt_at", "status", "next_attempt_at"),
        Index("ix_tasks_company_id_created_at_id", "company_id", "created_at", "id"),
        Index(
            "ix_tasks_lease_until_running",
            "lease_until",
            postgresql_where=text("status = 'RUNNING'"),
        ),
        Index("ix_tasks_created_by", "created_by"),
        CheckConstraint(
            "kind IN ('PARSE', 'TEMPLATE_IMPORT', 'FILL', 'PARSER_EVAL', 'LLM_EVAL')",
            name="tasks_kind",
        ),
        CheckConstraint(
            "status IN ('QUEUED', 'RUNNING', 'SUCCEEDED', 'PARTIAL_SUCCESS', "
            "'FAILED', 'CANCELLED')",
            name="tasks_status",
        ),
        CheckConstraint(
            "stage IN ('VALIDATE', 'PARSE', 'CLASSIFY', 'INSPECT', 'EXTRACT', 'FUSE', "
            "'MAP', 'RENDER', 'VERIFY', 'STORE', 'SCORE', 'REPORT')",
            name="tasks_stage",
        ),
        CheckConstraint("completed_units >= 0", name="tasks_completed_units_nonneg"),
        CheckConstraint("total_units >= 0", name="tasks_total_units_nonneg"),
        CheckConstraint(
            "total_units = 0 OR completed_units <= total_units",
            name="tasks_progress_le_total",
        ),
        CheckConstraint("revision >= 0", name="tasks_revision_nonneg"),
        CheckConstraint("attempt >= 0", name="tasks_attempt_nonneg"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    company_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("companies.id", ondelete="RESTRICT"), nullable=True
    )
    created_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    status: Mapped[str] = mapped_column(Text, nullable=False)
    stage: Mapped[str] = mapped_column(Text, nullable=False)
    completed_units: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    total_units: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_owner: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    cancel_requested: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    error_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    errors: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    snapshot: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class TaskEventModel(Base):
    """`task_events` table."""

    __tablename__ = "task_events"
    __table_args__ = (
        UniqueConstraint("task_id", "seq"),
        CheckConstraint("seq >= 1", name="task_events_seq_pos"),
        CheckConstraint(
            "event_type IN ('stage_changed', 'doc_parsed', 'field_extracted', "
            "'pdf_ready', 'eval_progress', 'error')",
            name="task_events_event_type",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    task_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="RESTRICT"), nullable=False
    )
    seq: Mapped[int] = mapped_column(BigInteger, nullable=False)
    event_type: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)


class IdempotencyKeyModel(Base):
    """`idempotency_keys` table."""

    __tablename__ = "idempotency_keys"
    __table_args__ = (
        UniqueConstraint("user_id", "method", "route", "key_digest"),
        Index("ix_idempotency_keys_expires_at", "expires_at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    method: Mapped[str] = mapped_column(Text, nullable=False)
    route: Mapped[str] = mapped_column(Text, nullable=False)
    key_digest: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    request_digest: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    resource_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    response_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    response_ref: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


# ---------------------------------------------------------------------------
# §3.3 Documents & Parsing (5 tables)
# ---------------------------------------------------------------------------


class UploadBatchModel(Base):
    """`upload_batches` table."""

    __tablename__ = "upload_batches"
    __table_args__ = (
        Index("ix_upload_batches_company_id_created_at_id", "company_id", "created_at", "id"),
        Index("ix_upload_batches_uploaded_by_created_at", "uploaded_by", "created_at"),
        CheckConstraint(
            "sensitivity_level IN ('SENSITIVE', 'NON_SENSITIVE')",
            name="upload_batches_sensitivity_level",
        ),
        CheckConstraint(
            "status IN ('OPEN', 'SEALED', 'EXPIRED')",
            name="upload_batches_status",
        ),
        CheckConstraint("binding_revision >= 0", name="upload_batches_binding_revision_nonneg"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    company_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("companies.id", ondelete="RESTRICT"), nullable=True
    )
    uploaded_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    sensitivity_level: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    manifest_hash: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    sealed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    binding_revision: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    resolution: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'{\"method\": \"PENDING\", \"alert_level\": null}'::jsonb"),
    )


class DocumentModel(Base):
    """`documents` table."""

    __tablename__ = "documents"
    __table_args__ = (
        UniqueConstraint("batch_id", "client_ref"),
        Index("ix_documents_batch_id_sha256", "batch_id", "sha256"),
        Index("ix_documents_object_id", "object_id"),
        CheckConstraint("size_bytes >= 0", name="documents_size_bytes_nonneg"),
        CheckConstraint(
            "upload_status IN ('UPLOADING', 'READY', 'REJECTED')",
            name="documents_upload_status",
        ),
        CheckConstraint("part_count >= 1", name="documents_part_count_pos"),
        CheckConstraint("page_count IS NULL OR page_count >= 1", name="documents_page_count_pos"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    batch_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("upload_batches.id", ondelete="RESTRICT"), nullable=False
    )
    client_ref: Mapped[str] = mapped_column(Text, nullable=False)
    filename_enc: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    media_type: Mapped[str] = mapped_column(Text, nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sha256: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    object_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("objects.id", ondelete="RESTRICT"), nullable=True
    )
    upload_status: Mapped[str] = mapped_column(Text, nullable=False)
    part_count: Mapped[int] = mapped_column(Integer, nullable=False)
    page_count: Mapped[int | None] = mapped_column(Integer, nullable=True)


class UploadPartModel(Base):
    """`upload_parts` table."""

    __tablename__ = "upload_parts"
    __table_args__ = (
        UniqueConstraint("doc_id", "part_no"),
        Index("ix_upload_parts_object_id", "object_id"),
        CheckConstraint("part_no >= 1", name="upload_parts_part_no_pos"),
        CheckConstraint("size_bytes >= 0", name="upload_parts_size_bytes_nonneg"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    doc_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("documents.id", ondelete="RESTRICT"), nullable=False
    )
    part_no: Mapped[int] = mapped_column(Integer, nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sha256: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    object_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("objects.id", ondelete="RESTRICT"), nullable=False
    )


class ParseJobModel(Base):
    """`parse_jobs` table."""

    __tablename__ = "parse_jobs"
    __table_args__ = (
        Index("ix_parse_jobs_doc_id_created_at", "doc_id", "created_at"),
        Index("ix_parse_jobs_supersedes_task_id", "supersedes_task_id"),
        CheckConstraint("route IN ('LOCAL', 'EXTERNAL')", name="parse_jobs_route"),
    )

    task_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="RESTRICT"), primary_key=True
    )
    created_at: Mapped[datetime] = _created_at()
    doc_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("documents.id", ondelete="RESTRICT"), nullable=False
    )
    route: Mapped[str] = mapped_column(Text, nullable=False)
    parser_version: Mapped[str] = mapped_column(Text, nullable=False)
    source_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    supersedes_task_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("parse_jobs.task_id", ondelete="RESTRICT"), nullable=True
    )


class ParseArtifactModel(Base):
    """`parse_artifacts` table."""

    __tablename__ = "parse_artifacts"
    __table_args__ = (
        UniqueConstraint("parse_task_id"),
        UniqueConstraint("ir_object_id"),
        Index("ix_parse_artifacts_parser_version_created_at", "parser_version", "created_at"),
        CheckConstraint("route IN ('LOCAL', 'EXTERNAL')", name="parse_artifacts_route"),
        CheckConstraint("page_count >= 1", name="parse_artifacts_page_count_pos"),
        CheckConstraint("duration_ms >= 0", name="parse_artifacts_duration_ms_nonneg"),
        CheckConstraint(
            "peak_rss_bytes IS NULL OR peak_rss_bytes >= 0",
            name="parse_artifacts_peak_rss_nonneg",
        ),
        CheckConstraint("cost IS NULL OR cost >= 0", name="parse_artifacts_cost_nonneg"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    parse_task_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("parse_jobs.task_id", ondelete="RESTRICT"), nullable=False
    )
    ir_object_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("objects.id", ondelete="RESTRICT"), nullable=False
    )
    schema_version: Mapped[str] = mapped_column(Text, nullable=False)
    parser_version: Mapped[str] = mapped_column(Text, nullable=False)
    route: Mapped[str] = mapped_column(Text, nullable=False)
    page_count: Mapped[int] = mapped_column(Integer, nullable=False)
    failed_pages: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    classifications: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    duration_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    peak_rss_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    cost: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    ir_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)


# ---------------------------------------------------------------------------
# §3.6 Versioned Prompts, Rules, Auxiliary Knowledge & Model Calls (4 tables)
# (Defined before §3.4/§3.5 because company_profile_versions & form_templates FK rule_sets)
# ---------------------------------------------------------------------------


class PromptVersionModel(Base):
    """`prompt_versions` table."""

    __tablename__ = "prompt_versions"
    __table_args__ = (
        UniqueConstraint("purpose", "prompt_version"),
        CheckConstraint(
            "purpose IN ('CLASSIFY', 'EXTRACT', 'MAP', 'JUDGE')",
            name="prompt_versions_purpose",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    purpose: Mapped[str] = mapped_column(Text, nullable=False)
    prompt_version: Mapped[str] = mapped_column(Text, nullable=False)
    system_text: Mapped[str] = mapped_column(Text, nullable=False)
    slots: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    output_schema: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    examples: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    digest: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RuleSetModel(Base):
    """`rule_sets` table."""

    __tablename__ = "rule_sets"
    __table_args__ = (
        UniqueConstraint("rule_version"),
        Index("ix_rule_sets_approved_by", "approved_by"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    rule_version: Mapped[str] = mapped_column(Text, nullable=False)
    definitions: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    digest: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )


class KnowledgeEntryModel(Base):
    """`knowledge_entries` table (non-sensitive rules & mapping examples with pgvector)."""

    __tablename__ = "knowledge_entries"
    __table_args__ = (
        UniqueConstraint("kind", "source_ref", "version", "locale"),
        Index("ix_knowledge_entries_kind_locale_valid_from", "kind", "locale", "valid_from"),
        Index("ix_knowledge_entries_approved_by", "approved_by"),
        CheckConstraint("kind IN ('RULE', 'MAPPING')", name="knowledge_entries_kind"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    source_ref: Mapped[str] = mapped_column(Text, nullable=False)
    version: Mapped[str] = mapped_column(Text, nullable=False)
    locale: Mapped[str] = mapped_column(Text, nullable=False)
    valid_from: Mapped[date] = mapped_column(Date, nullable=False)
    valid_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    embedding_version: Mapped[str] = mapped_column(Text, nullable=False)
    dense: Mapped[Any | None] = mapped_column(Vector(1024), nullable=True)
    sparse: Mapped[dict[str, float] | None] = mapped_column(JSONB, nullable=True)
    approved_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )


class ModelCallModel(Base):
    """`model_calls` table."""

    __tablename__ = "model_calls"
    __table_args__ = (
        Index("ix_model_calls_task_id_purpose", "task_id", "purpose"),
        Index(
            "ix_model_calls_prompt_id_model_name_created_at",
            "prompt_id",
            "model_name",
            "created_at",
        ),
        Index("ix_model_calls_input_object_id", "input_object_id"),
        Index("ix_model_calls_output_object_id", "output_object_id"),
        CheckConstraint(
            "purpose IN ('CLASSIFY', 'EXTRACT', 'MAP', 'JUDGE')",
            name="model_calls_purpose",
        ),
        CheckConstraint("attempt >= 1", name="model_calls_attempt_pos"),
        CheckConstraint("masking_mode IN ('NONE', 'PII_MASKED')", name="model_calls_masking_mode"),
        CheckConstraint(
            "input_tokens IS NULL OR input_tokens >= 0",
            name="model_calls_input_tokens_nonneg",
        ),
        CheckConstraint(
            "output_tokens IS NULL OR output_tokens >= 0",
            name="model_calls_output_tokens_nonneg",
        ),
        CheckConstraint("duration_ms >= 0", name="model_calls_duration_ms_nonneg"),
        CheckConstraint("cost IS NULL OR cost >= 0", name="model_calls_cost_nonneg"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    task_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="RESTRICT"), nullable=False
    )
    purpose: Mapped[str] = mapped_column(Text, nullable=False)
    prompt_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("prompt_versions.id", ondelete="RESTRICT"), nullable=False
    )
    parser_version: Mapped[str] = mapped_column(Text, nullable=False)
    model_name: Mapped[str] = mapped_column(Text, nullable=False)
    model_revision: Mapped[str] = mapped_column(Text, nullable=False)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False)
    input_object_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("objects.id", ondelete="RESTRICT"), nullable=False
    )
    output_object_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("objects.id", ondelete="RESTRICT"), nullable=True
    )
    input_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    output_hash: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    masking_mode: Mapped[str] = mapped_column(Text, nullable=False)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    cost: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    error_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    parameters: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )


# ---------------------------------------------------------------------------
# §3.4 Profiles, Fields & Evidence (4 tables)
# ---------------------------------------------------------------------------


class FieldDefinitionModel(Base):
    """`field_definitions` table."""

    __tablename__ = "field_definitions"
    __table_args__ = (
        UniqueConstraint("schema_version", "field_path"),
        CheckConstraint(
            "scope IN ('COMPANY', 'BATCH', 'TASK', 'TEMPLATE')",
            name="field_definitions_scope",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    schema_version: Mapped[str] = mapped_column(Text, nullable=False)
    field_path: Mapped[str] = mapped_column(Text, nullable=False)
    value_type: Mapped[str] = mapped_column(Text, nullable=False)
    scope: Mapped[str] = mapped_column(Text, nullable=False)
    constraints: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )


class CompanyProfileVersionModel(Base):
    """`company_profile_versions` table (BASE snapshots only)."""

    __tablename__ = "company_profile_versions"
    __table_args__ = (
        UniqueConstraint("company_id", "version_no"),
        Index("ix_cpv_company_id_input_hash", "company_id", "input_hash"),
        Index("ix_cpv_parent_id", "parent_id"),
        Index("ix_cpv_batch_id", "batch_id"),
        Index("ix_cpv_rule_version", "rule_version"),
        Index("ix_cpv_created_by", "created_by"),
        CheckConstraint("version_no >= 1", name="version_no_pos"),
        CheckConstraint(
            "sensitivity_level IN ('SENSITIVE', 'NON_SENSITIVE')",
            name="sensitivity_level",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    company_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("companies.id", ondelete="RESTRICT"), nullable=False
    )
    version_no: Mapped[int] = mapped_column(BigInteger, nullable=False)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("company_profile_versions.id", ondelete="RESTRICT"),
        nullable=True,
    )
    batch_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("upload_batches.id", ondelete="RESTRICT"), nullable=False
    )
    document_refs: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    schema_version: Mapped[str] = mapped_column(Text, nullable=False)
    rule_version: Mapped[str] = mapped_column(
        Text, ForeignKey("rule_sets.rule_version", ondelete="RESTRICT"), nullable=False
    )
    as_of_date: Mapped[date] = mapped_column(Date, nullable=False)
    sensitivity_level: Mapped[str] = mapped_column(Text, nullable=False)
    input_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )


class CompanyProfileFieldModel(Base):
    """`company_profile_fields` table."""

    __tablename__ = "company_profile_fields"
    __table_args__ = (
        UniqueConstraint("profile_version_id", "field_path"),
        Index(
            "ix_cpf_profile_version_confirm_status",
            "profile_version_id",
            "confirmation_status",
        ),
        Index("ix_cpf_person_id", "person_id"),
        Index("ix_cpf_definition_id", "definition_id"),
        CheckConstraint(
            "value_source_tier IN ('DOCUMENT_EXTRACTED', 'RULE_DERIVED', 'ABSTAIN_NULL')",
            name="tier",
        ),
        CheckConstraint(
            "confidence_score >= 0 AND confidence_score <= 1",
            name="confidence",
        ),
        CheckConstraint(
            "alert_level IN ('GREEN', 'YELLOW', 'RED')",
            name="alert_level",
        ),
        CheckConstraint(
            "confirmation_status IN ('AUTO_CONFIRMED', 'HUMAN_CONFIRMED', "
            "'LOW_CONFIDENCE', 'CONFLICT', 'MISSING')",
            name="confirmation_status",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    profile_version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "company_profile_versions.id",
            name="fk_cpf_profile_version_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    definition_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("field_definitions.id", ondelete="RESTRICT"), nullable=False
    )
    field_path: Mapped[str] = mapped_column(Text, nullable=False)
    person_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("company_people.id", ondelete="RESTRICT"), nullable=True
    )
    raw_value: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    normalized_value: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    value_source_tier: Mapped[str] = mapped_column(Text, nullable=False)
    confidence_score: Mapped[Decimal] = mapped_column(Numeric(6, 5), nullable=False)
    alert_level: Mapped[str] = mapped_column(Text, nullable=False)
    confirmation_status: Mapped[str] = mapped_column(Text, nullable=False)
    provenance: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    conflicts: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class FieldEvidenceModel(Base):
    """`field_evidence` table."""

    __tablename__ = "field_evidence"
    __table_args__ = (
        Index("ix_field_evidence_profile_field_id", "profile_field_id"),
        Index("ix_field_evidence_doc_id_page", "doc_id", "page"),
        Index("ix_field_evidence_artifact_id", "artifact_id"),
        CheckConstraint("page >= 1", name="field_evidence_page_pos"),
        CheckConstraint(
            "match_method IN ('EXACT', 'NORMALIZED', 'FUZZY', 'BBOX')",
            name="field_evidence_match_method",
        ),
        CheckConstraint(
            "evidence_snippet IS NOT NULL OR bbox IS NOT NULL",
            name="field_evidence_snippet_or_bbox",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    profile_field_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("company_profile_fields.id", ondelete="RESTRICT"),
        nullable=False,
    )
    artifact_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("parse_artifacts.id", ondelete="RESTRICT"), nullable=False
    )
    doc_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("documents.id", ondelete="RESTRICT"), nullable=False
    )
    page: Mapped[int] = mapped_column(Integer, nullable=False)
    element_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    evidence_snippet: Mapped[str | None] = mapped_column(Text, nullable=True)
    bbox: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    match_method: Mapped[str] = mapped_column(Text, nullable=False)


# ---------------------------------------------------------------------------
# §3.5 Templates, Filling & Human Corrections (7 tables)
# ---------------------------------------------------------------------------


class FormTemplateModel(Base):
    """`form_templates` table."""

    __tablename__ = "form_templates"
    __table_args__ = (
        UniqueConstraint("template_key", "version_no"),
        Index("ix_form_templates_status_template_key", "status", "template_key"),
        Index("ix_form_templates_parent_id", "parent_id"),
        Index("ix_form_templates_object_id", "object_id"),
        Index("ix_form_templates_rule_version", "rule_version"),
        Index("ix_form_templates_created_by", "created_by"),
        CheckConstraint("version_no >= 1", name="form_templates_version_no_pos"),
        CheckConstraint(
            "mode IN ('ACROFORM', 'COORDINATE_OVERLAY')",
            name="form_templates_mode",
        ),
        CheckConstraint(
            "status IN ('DRAFT', 'PUBLISHED', 'RETIRED')",
            name="form_templates_status",
        ),
        CheckConstraint(
            "page_count IS NULL OR page_count >= 1",
            name="form_templates_page_count_pos",
        ),
        CheckConstraint("revision >= 0", name="form_templates_revision_nonneg"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    template_key: Mapped[str] = mapped_column(Text, nullable=False)
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("form_templates.id", ondelete="RESTRICT"), nullable=True
    )
    object_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("objects.id", ondelete="RESTRICT"), nullable=False
    )
    mode: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    page_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    schema_version: Mapped[str] = mapped_column(Text, nullable=False)
    rule_version: Mapped[str] = mapped_column(
        Text, ForeignKey("rule_sets.rule_version", ondelete="RESTRICT"), nullable=False
    )
    font_policy: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    mapping_hash: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    created_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")


class TemplateImportModel(Base):
    """`template_imports` table."""

    __tablename__ = "template_imports"
    __table_args__ = (UniqueConstraint("template_id"),)

    task_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="RESTRICT"), primary_key=True
    )
    created_at: Mapped[datetime] = _created_at()
    template_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("form_templates.id", ondelete="RESTRICT"), nullable=False
    )
    source_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)


class TemplateFieldModel(Base):
    """`template_fields` table."""

    __tablename__ = "template_fields"
    __table_args__ = (
        UniqueConstraint("template_id", "field_id"),
        Index("ix_template_fields_template_id_page", "template_id", "page"),
        CheckConstraint("page >= 1", name="template_fields_page_pos"),
        CheckConstraint(
            "mapping_status IN ('PROPOSED', 'APPROVED', 'UNMAPPED')",
            name="template_fields_mapping_status",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    template_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("form_templates.id", ondelete="RESTRICT"), nullable=False
    )
    field_id: Mapped[str] = mapped_column(Text, nullable=False)
    ft: Mapped[str | None] = mapped_column(Text, nullable=True)
    tu: Mapped[str | None] = mapped_column(Text, nullable=True)
    page: Mapped[int] = mapped_column(Integer, nullable=False)
    rect: Mapped[Any] = mapped_column(JSONB, nullable=False)
    widgets: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    required: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    constraints: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    default_rule: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    mapping_status: Mapped[str] = mapped_column(Text, nullable=False)


class TemplateMappingModel(Base):
    """`template_mappings` table."""

    __tablename__ = "template_mappings"
    __table_args__ = (
        UniqueConstraint("template_field_id", "position"),
        Index("ix_template_mappings_definition_id", "definition_id"),
        CheckConstraint("position >= 1", name="template_mappings_position_pos"),
        CheckConstraint(
            "confidence IS NULL OR (confidence >= 0 AND confidence <= 1)",
            name="template_mappings_confidence",
        ),
        CheckConstraint(
            "(definition_id IS NOT NULL) <> (parameters ? 'ad_hoc')",
            name="template_mappings_definition_xor_ad_hoc",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    template_field_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("template_fields.id", ondelete="RESTRICT"), nullable=False
    )
    definition_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("field_definitions.id", ondelete="RESTRICT"), nullable=True
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    transform_id: Mapped[str] = mapped_column(Text, nullable=False)
    parameters: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    mapping_source: Mapped[str] = mapped_column(Text, nullable=False)
    confidence: Mapped[Decimal | None] = mapped_column(Numeric(6, 5), nullable=True)


class FillTaskModel(Base):
    """`fill_tasks` table."""

    __tablename__ = "fill_tasks"
    __table_args__ = (
        Index("ix_fill_tasks_batch_id_template_id", "batch_id", "template_id"),
        Index("ix_fill_tasks_base_profile_version_id", "base_profile_version_id"),
        Index("ix_fill_tasks_source_task_id", "source_task_id"),
        Index("ix_fill_tasks_template_id", "template_id"),
        Index("ix_fill_tasks_pdf_object_id", "pdf_object_id"),
        Index("ix_fill_tasks_report_object_id", "report_object_id"),
        CheckConstraint(
            "sensitivity_level IN ('SENSITIVE', 'NON_SENSITIVE')",
            name="fill_tasks_sensitivity_level",
        ),
        CheckConstraint(
            "task_trust_score IS NULL OR (task_trust_score >= 0 AND task_trust_score <= 1)",
            name="fill_tasks_trust_score",
        ),
    )

    task_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="RESTRICT"), primary_key=True
    )
    created_at: Mapped[datetime] = _created_at()
    batch_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("upload_batches.id", ondelete="RESTRICT"), nullable=False
    )
    template_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("form_templates.id", ondelete="RESTRICT"), nullable=False
    )
    base_profile_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("company_profile_versions.id", ondelete="RESTRICT"),
        nullable=True,
    )
    as_of_date: Mapped[date] = mapped_column(Date, nullable=False)
    sensitivity_level: Mapped[str] = mapped_column(Text, nullable=False)
    task_context: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    source_task_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("fill_tasks.task_id", ondelete="RESTRICT"), nullable=True
    )
    defaults_applied: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    task_trust_score: Mapped[Decimal | None] = mapped_column(Numeric(6, 5), nullable=True)
    has_red_alerts: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    pdf_object_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("objects.id", ondelete="RESTRICT"), nullable=True
    )
    report_object_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("objects.id", ondelete="RESTRICT"), nullable=True
    )
    render_check: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)


class FillFieldResultModel(Base):
    """`fill_field_results` table."""

    __tablename__ = "fill_field_results"
    __table_args__ = (
        UniqueConstraint("fill_task_id", "template_field_id"),
        Index("ix_fill_field_results_fill_task_id_render_status", "fill_task_id", "render_status"),
        Index("ix_fill_field_results_template_field_id", "template_field_id"),
        CheckConstraint(
            "value_source_tier IN ('DOCUMENT_EXTRACTED', 'RULE_DERIVED', "
            "'TEMPLATE_DEFAULT', 'ABSTAIN_NULL')",
            name="fill_field_results_tier",
        ),
        CheckConstraint(
            "confidence_score >= 0 AND confidence_score <= 1",
            name="fill_field_results_confidence",
        ),
        CheckConstraint(
            "alert_level IN ('GREEN', 'YELLOW', 'RED')",
            name="fill_field_results_alert_level",
        ),
        CheckConstraint(
            "render_status IN ('VERIFIED', 'BLANK', 'FAILED')",
            name="fill_field_results_render_status",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    fill_task_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("fill_tasks.task_id", ondelete="RESTRICT"), nullable=False
    )
    template_field_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("template_fields.id", ondelete="RESTRICT"), nullable=False
    )
    value_source_tier: Mapped[str] = mapped_column(Text, nullable=False)
    output_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    confidence_score: Mapped[Decimal] = mapped_column(Numeric(6, 5), nullable=False)
    alert_level: Mapped[str] = mapped_column(Text, nullable=False)
    conflicts: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    provenance: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    render_status: Mapped[str] = mapped_column(Text, nullable=False)


class HumanCorrectionModel(Base):
    """`human_corrections` table."""

    __tablename__ = "human_corrections"
    __table_args__ = (
        Index("ix_human_corrections_profile_field_id_created_at", "profile_field_id", "created_at"),
        Index(
            "ix_human_corrections_template_field_id_created_at",
            "template_field_id",
            "created_at",
        ),
        Index("ix_human_corrections_review_status_created_at", "review_status", "created_at"),
        Index("ix_human_corrections_actor_id", "actor_id"),
        Index("ix_human_corrections_reviewed_by", "reviewed_by"),
        Index("ix_human_corrections_result_version_id", "result_version_id"),
        Index("ix_human_corrections_result_template_id", "result_template_id"),
        Index("ix_human_corrections_review_audit_id", "review_audit_id"),
        CheckConstraint(
            "review_status IN ('PENDING', 'APPROVED', 'REJECTED')",
            name="human_corrections_review_status",
        ),
        CheckConstraint(
            "(profile_field_id IS NOT NULL AND result_version_id IS NOT NULL "
            "AND template_field_id IS NULL AND result_template_id IS NULL) OR "
            "(template_field_id IS NOT NULL AND result_template_id IS NOT NULL "
            "AND profile_field_id IS NULL AND result_version_id IS NULL)",
            name="human_corrections_target_xor",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    actor_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    profile_field_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("company_profile_fields.id", ondelete="RESTRICT"),
        nullable=True,
    )
    template_field_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("template_fields.id", ondelete="RESTRICT"), nullable=True
    )
    old_value: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    new_value: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    evidence: Mapped[Any] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    result_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("company_profile_versions.id", ondelete="RESTRICT"),
        nullable=True,
    )
    result_template_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("form_templates.id", ondelete="RESTRICT"), nullable=True
    )
    review_status: Mapped[str] = mapped_column(Text, nullable=False, server_default="PENDING")
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    review_audit_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("audit_logs.id", ondelete="RESTRICT"), nullable=True
    )
    feedback: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )


# ---------------------------------------------------------------------------
# §3.7 Dual Evaluation (6 tables)
# ---------------------------------------------------------------------------


class EvalDatasetModel(Base):
    """`eval_datasets` table."""

    __tablename__ = "eval_datasets"
    __table_args__ = (
        UniqueConstraint("dataset_key", "version_no"),
        Index("ix_eval_datasets_created_by", "created_by"),
        Index("ix_eval_datasets_approved_by", "approved_by"),
        CheckConstraint("version_no >= 1", name="eval_datasets_version_no_pos"),
        CheckConstraint("kind IN ('TEST', 'GOLDEN', 'SHADOW')", name="eval_datasets_kind"),
        CheckConstraint("status IN ('DRAFT', 'FROZEN')", name="eval_datasets_status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    dataset_key: Mapped[str] = mapped_column(Text, nullable=False)
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    manifest_hash: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    created_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    approved_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    frozen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class EvalSampleModel(Base):
    """`eval_samples` table."""

    __tablename__ = "eval_samples"
    __table_args__ = (
        UniqueConstraint("dataset_id", "sample_ref"),
        Index("ix_eval_samples_dataset_id_split", "dataset_id", "split"),
        Index("ix_eval_samples_input_object_id", "input_object_id"),
        Index("ix_eval_samples_gold_object_id", "gold_object_id"),
        Index("ix_eval_samples_template_id", "template_id"),
        Index("ix_eval_samples_batch_id", "batch_id"),
        Index("ix_eval_samples_release_audit_id", "release_audit_id"),
        CheckConstraint(
            "sensitivity_level IN ('SENSITIVE', 'NON_SENSITIVE')",
            name="eval_samples_sensitivity_level",
        ),
        CheckConstraint(
            "split IN ('TRAIN', 'CALIBRATION', 'HOLDOUT', 'LIVE')",
            name="eval_samples_split",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("eval_datasets.id", ondelete="RESTRICT"), nullable=False
    )
    sample_ref: Mapped[str] = mapped_column(Text, nullable=False)
    sensitivity_level: Mapped[str] = mapped_column(Text, nullable=False)
    split: Mapped[str] = mapped_column(Text, nullable=False)
    input_object_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("objects.id", ondelete="RESTRICT"), nullable=False
    )
    gold_object_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("objects.id", ondelete="RESTRICT"), nullable=True
    )
    template_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("form_templates.id", ondelete="RESTRICT"), nullable=True
    )
    batch_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("upload_batches.id", ondelete="RESTRICT"), nullable=True
    )
    release_audit_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("audit_logs.id", ondelete="RESTRICT"), nullable=True
    )
    tags: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    sample_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)


class ParserEvalRunModel(Base):
    """`parser_eval_runs` table."""

    __tablename__ = "parser_eval_runs"
    __table_args__ = (
        Index("ix_parser_eval_runs_dataset_id_created_at", "dataset_id", "created_at"),
        Index("ix_parser_eval_runs_report_object_id", "report_object_id"),
        CheckConstraint("mode IN ('BENCHMARK', 'SHADOW')", name="parser_eval_runs_mode"),
    )

    task_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="RESTRICT"), primary_key=True
    )
    created_at: Mapped[datetime] = _created_at()
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("eval_datasets.id", ondelete="RESTRICT"), nullable=False
    )
    mode: Mapped[str] = mapped_column(Text, nullable=False)
    parser_versions: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    fixed_pipeline: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    budget: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    report_object_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("objects.id", ondelete="RESTRICT"), nullable=True
    )


class ParserEvalMetricModel(Base):
    """`parser_eval_metrics` table."""

    __tablename__ = "parser_eval_metrics"
    __table_args__ = (
        UniqueConstraint("run_id", "sample_id", "parser_version"),
        Index("ix_parser_eval_metrics_run_id_parser_version", "run_id", "parser_version"),
        Index("ix_parser_eval_metrics_sample_id", "sample_id"),
        Index("ix_parser_eval_metrics_ir_object_id", "ir_object_id"),
        CheckConstraint("page_count >= 0", name="parser_eval_metrics_page_count_nonneg"),
        CheckConstraint("duration_ms >= 0", name="parser_eval_metrics_duration_ms_nonneg"),
        CheckConstraint(
            "peak_rss_bytes IS NULL OR peak_rss_bytes >= 0",
            name="parser_eval_metrics_peak_rss_nonneg",
        ),
        CheckConstraint("cost IS NULL OR cost >= 0", name="parser_eval_metrics_cost_nonneg"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("parser_eval_runs.task_id", ondelete="RESTRICT"),
        nullable=False,
    )
    sample_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("eval_samples.id", ondelete="RESTRICT"), nullable=False
    )
    parser_version: Mapped[str] = mapped_column(Text, nullable=False)
    ir_object_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("objects.id", ondelete="RESTRICT"), nullable=True
    )
    metrics: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    page_count: Mapped[int] = mapped_column(Integer, nullable=False)
    duration_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    peak_rss_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    cost: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    error_code: Mapped[str | None] = mapped_column(Text, nullable=True)


class LlmEvalRunModel(Base):
    """`llm_eval_runs` table."""

    __tablename__ = "llm_eval_runs"
    __table_args__ = (
        Index("ix_llm_eval_runs_dataset_id_created_at", "dataset_id", "created_at"),
        Index("ix_llm_eval_runs_baseline_run_id", "baseline_run_id"),
        Index("ix_llm_eval_runs_report_object_id", "report_object_id"),
        CheckConstraint("mode IN ('REGRESSION', 'ONLINE')", name="llm_eval_runs_mode"),
        CheckConstraint(
            "gate_status IN ('PENDING', 'PASS', 'FAIL', 'INSUFFICIENT', 'NOT_APPLICABLE')",
            name="llm_eval_runs_gate_status",
        ),
        CheckConstraint(
            "total_score IS NULL OR (total_score >= 0 AND total_score <= 100)",
            name="llm_eval_runs_total_score",
        ),
    )

    task_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="RESTRICT"), primary_key=True
    )
    created_at: Mapped[datetime] = _created_at()
    dataset_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("eval_datasets.id", ondelete="RESTRICT"), nullable=True
    )
    mode: Mapped[str] = mapped_column(Text, nullable=False)
    baseline_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("llm_eval_runs.task_id", ondelete="RESTRICT"), nullable=True
    )
    matrix: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    gate_policy: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    gate_status: Mapped[str] = mapped_column(Text, nullable=False)
    total_score: Mapped[Decimal | None] = mapped_column(Numeric(6, 3), nullable=True)
    report_object_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("objects.id", ondelete="RESTRICT"), nullable=True
    )


class LlmEvalScoreModel(Base):
    """`llm_eval_scores` table."""

    __tablename__ = "llm_eval_scores"
    __table_args__ = (
        UniqueConstraint("run_id", "call_id"),
        Index(
            "ix_llm_eval_scores_run_id_combination_key_sample_id",
            "run_id",
            "combination_key",
            "sample_id",
        ),
        Index("ix_llm_eval_scores_sample_id", "sample_id"),
        Index("ix_llm_eval_scores_call_id", "call_id"),
        Index("ix_llm_eval_scores_judge_call_id", "judge_call_id"),
        CheckConstraint("rule_score >= 0 AND rule_score <= 1", name="llm_eval_scores_rule_score"),
        CheckConstraint(
            "golden_score IS NULL OR (golden_score >= 0 AND golden_score <= 1)",
            name="llm_eval_scores_golden_score",
        ),
        CheckConstraint(
            "judge_score IS NULL OR (judge_score >= 0 AND judge_score <= 1)",
            name="llm_eval_scores_judge_score",
        ),
        CheckConstraint(
            "total_score IS NULL OR (total_score >= 0 AND total_score <= 100)",
            name="llm_eval_scores_total_score",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("llm_eval_runs.task_id", ondelete="RESTRICT"),
        nullable=False,
    )
    sample_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("eval_samples.id", ondelete="RESTRICT"), nullable=True
    )
    call_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("model_calls.id", ondelete="RESTRICT"), nullable=False
    )
    judge_call_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("model_calls.id", ondelete="RESTRICT"), nullable=True
    )
    combination_key: Mapped[str] = mapped_column(Text, nullable=False)
    rule_score: Mapped[Decimal] = mapped_column(Numeric(6, 5), nullable=False)
    golden_score: Mapped[Decimal | None] = mapped_column(Numeric(6, 5), nullable=True)
    judge_score: Mapped[Decimal | None] = mapped_column(Numeric(6, 5), nullable=True)
    total_score: Mapped[Decimal | None] = mapped_column(Numeric(6, 3), nullable=True)
    details: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    error_code: Mapped[str | None] = mapped_column(Text, nullable=True)


ALL_TABLE_MODELS: tuple[type[Base], ...] = (
    UserModel,
    RoleModel,
    UserRoleModel,
    CompanyModel,
    CompanyPersonModel,
    ObjectModel,
    AuditLogModel,
    TaskModel,
    TaskEventModel,
    IdempotencyKeyModel,
    UploadBatchModel,
    DocumentModel,
    UploadPartModel,
    ParseJobModel,
    ParseArtifactModel,
    FieldDefinitionModel,
    CompanyProfileVersionModel,
    CompanyProfileFieldModel,
    FieldEvidenceModel,
    FormTemplateModel,
    TemplateImportModel,
    TemplateFieldModel,
    TemplateMappingModel,
    FillTaskModel,
    FillFieldResultModel,
    HumanCorrectionModel,
    PromptVersionModel,
    RuleSetModel,
    KnowledgeEntryModel,
    ModelCallModel,
    EvalDatasetModel,
    EvalSampleModel,
    ParserEvalRunModel,
    ParserEvalMetricModel,
    LlmEvalRunModel,
    LlmEvalScoreModel,
)
