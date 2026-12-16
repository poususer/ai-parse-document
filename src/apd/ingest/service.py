"""Transactional ingest service implementing all 11 routes of API §3."""

from __future__ import annotations

import hashlib
import json
import math
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from apd.contracts import (
    ApdContractError,
    AuditAction,
    BatchStatus,
    CompanyResolveAction,
    DocumentClassification,
    DocumentUploadStatus,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    IRFailedPage,
    ObjectPurpose,
    ObjectStore,
    PaginationMeta,
    ParseRoute,
    ResolutionMethod,
    RoleCode,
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
    resolve_sort_spec,
)
from apd.ingest.schemas import (
    BatchCreatedData,
    BatchCreatedDocItem,
    BatchDetailData,
    BatchDocumentDetailItem,
    BatchListItem,
    BatchResolutionView,
    CompanyCreatedData,
    CompanyListItem,
    CompleteDocumentData,
    CompleteDocumentRequest,
    CreateBatchRequest,
    CreateCompanyRequest,
    DocumentParseDetailData,
    PartUploadData,
    ResolveCompanyData,
    ResolveCompanyRequest,
    SealBatchData,
    SealBatchRequest,
    SealBatchTaskItem,
    TriggerParseJobData,
    TriggerParseJobRequest,
    canonical_digest_payload,
    default_parser_version_for_route,
)
from apd.ingest.validation import (
    normalize_media_type_and_validate_filename,
    parse_content_range_header,
    sign_pagination_cursor,
    validate_assembled_document_bytes,
    verify_pagination_cursor,
)
from apd.policy.rbac import AccessContext, ActorPrincipal, Permission, require_authorized
from apd.storage import (
    AuditLogRepository,
    IdempotencyRepository,
    OutboxDispatcher,
    PostgresAdvisoryLockManager,
    StorageSettings,
    build_case_input_part_key,
    build_case_input_source_key,
    bytes32_to_hex,
    decrypt_bytes,
    encrypt_bytes,
    hex_to_bytes32,
    session_scope,
    sha256_bytes,
    sha256_hex,
)
from apd.storage.models import (
    CompanyModel,
    CompanyProfileVersionModel,
    DocumentModel,
    FillTaskModel,
    ObjectModel,
    ParseArtifactModel,
    ParseJobModel,
    RoleModel,
    TaskEventModel,
    TaskModel,
    UploadBatchModel,
    UploadPartModel,
    UserRoleModel,
)


def _parse_uuid(
    value: str, *, scope: ErrorScope = ErrorScope.REQUEST, field: str = "id"
) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            f"Invalid UUID for {field}",
            errors=[
                ErrorItem(
                    scope=scope,
                    ref_id=value or field,
                    code=ErrorCode.REQ_INVALID,
                    retryable=False,
                )
            ],
        ) from exc


def _check_batch_not_expired(session: Session, batch: UploadBatchModel, now: datetime) -> None:
    expires = batch.expires_at
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    if batch.status == BatchStatus.EXPIRED.value or (
        batch.status == BatchStatus.OPEN.value and now > expires
    ):
        if batch.status == BatchStatus.OPEN.value:
            batch.status = BatchStatus.EXPIRED.value
            session.flush()
        raise ApdContractError(
            ErrorCode.UPLOAD_EXPIRED,
            "Upload batch has expired",
            errors=[
                ErrorItem(
                    scope=ErrorScope.BATCH,
                    ref_id=str(batch.id),
                    code=ErrorCode.UPLOAD_EXPIRED,
                    retryable=False,
                )
            ],
        )


def _has_org_business_access(actor: ActorPrincipal, now: datetime) -> bool:
    """Return True when actor holds an active org-level OPERATOR/REVIEWER grant."""
    for grant in actor.grants:
        if grant.expires_at is not None:
            exp = grant.expires_at
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=UTC)
            if exp <= now:
                continue
        if (
            grant.role in {RoleCode.OPERATOR, RoleCode.REVIEWER}
            and grant.company_id is None
            and not grant.batch_ids
        ):
            return True
    return False


def _has_org_reviewer_access(actor: ActorPrincipal, now: datetime) -> bool:
    """Return True when actor holds an active org-level REVIEWER grant."""
    for grant in actor.grants:
        if grant.expires_at is not None:
            exp = grant.expires_at
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=UTC)
            if exp <= now:
                continue
        if grant.role == RoleCode.REVIEWER and grant.company_id is None and not grant.batch_ids:
            return True
    return False


def _has_active_role(actor: ActorPrincipal, role: RoleCode, now: datetime) -> bool:
    for grant in actor.grants:
        if grant.expires_at is not None:
            exp = grant.expires_at
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=UTC)
            if exp <= now:
                continue
        if grant.role == role:
            return True
    return False


def _authorized_batch_ids_for_read(actor: ActorPrincipal, now: datetime) -> list[uuid.UUID]:
    ids: list[uuid.UUID] = []
    seen: set[str] = set()
    for grant in actor.grants:
        if grant.expires_at is not None:
            exp = grant.expires_at
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=UTC)
            if exp <= now:
                continue
        for raw_bid in grant.batch_ids:
            if raw_bid in seen:
                continue
            try:
                ids.append(uuid.UUID(raw_bid))
                seen.add(raw_bid)
            except ValueError:
                continue
    return sorted(ids, key=str)


def _decode_filename(encryption_key: str | bytes, encrypted_blob: bytes) -> str | None:
    try:
        return decrypt_bytes(encryption_key, encrypted_blob).decode("utf-8")
    except Exception:
        return None


def _authorized_company_ids_for_read(actor: ActorPrincipal, now: datetime) -> list[uuid.UUID]:
    ids: list[uuid.UUID] = []
    seen: set[str] = set()
    for grant in actor.grants:
        if grant.expires_at is not None:
            exp = grant.expires_at
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=UTC)
            if exp <= now:
                continue
        if grant.company_id is None or grant.company_id in seen:
            continue
        if grant.role in {RoleCode.OPERATOR, RoleCode.REVIEWER}:
            try:
                ids.append(uuid.UUID(grant.company_id))
                seen.add(grant.company_id)
            except ValueError:
                continue
    return sorted(ids, key=str)


@dataclass(frozen=True)
class ServiceResult[T]:
    """Service output carrying response data and whether response is sensitive."""

    data: T
    sensitive: bool = False
    location: str | None = None


class IngestService:
    """Core Wave 2 ingest service covering API §3 (companies, batches, parts, seal, parse jobs)."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        object_store: ObjectStore,
        settings: StorageSettings | None = None,
        outbox_dispatcher: OutboxDispatcher | None = None,
        audit_repo: AuditLogRepository | None = None,
        idempotency_repo: IdempotencyRepository | None = None,
        lock_manager: PostgresAdvisoryLockManager | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._object_store = object_store
        self._settings = settings or StorageSettings()
        self._outbox_dispatcher = outbox_dispatcher
        self._audit_repo = audit_repo or AuditLogRepository()
        self._idempotency_repo = idempotency_repo or IdempotencyRepository()
        self._lock_manager = lock_manager or PostgresAdvisoryLockManager()

    def _begin_idempotency(
        self,
        session: Session,
        *,
        actor: ActorPrincipal,
        method: str,
        route: str,
        idempotency_key: str,
        payload_for_digest: dict[str, Any],
        now: datetime,
    ) -> tuple[uuid.UUID, dict[str, Any] | None]:
        if not idempotency_key or not idempotency_key.strip():
            raise ApdContractError(ErrorCode.REQ_INVALID, "Missing Idempotency-Key header")
        key_digest = sha256_bytes(idempotency_key.strip().encode("utf-8"))
        req_digest = sha256_bytes(canonical_digest_payload(payload_for_digest))
        lookup = self._idempotency_repo.begin_or_replay(
            session,
            user_id=_parse_uuid(actor.user_id, field="user_id"),
            method=method,
            route=route,
            key_digest=key_digest,
            request_digest=req_digest,
            expires_at=now + timedelta(hours=24),
        )
        if lookup.outcome == "REPLAY":
            return lookup.record_id, lookup.response_ref or {}
        return lookup.record_id, None

    # ------------------------------------------------------------------
    # 1. POST /companies
    # ------------------------------------------------------------------

    def create_company(
        self,
        actor: ActorPrincipal,
        req: CreateCompanyRequest,
        *,
        idempotency_key: str,
        request_id: str,
    ) -> ServiceResult[CompanyCreatedData]:
        """Create a company (org-level OPERATOR only) and grant creator company OPERATOR."""
        require_authorized(actor, AccessContext(permission=Permission.COMPANY_CREATE))
        now = datetime.now(UTC)
        actor_uuid = _parse_uuid(actor.user_id, field="user_id")
        req_uuid = _parse_uuid(request_id, field="request_id")

        with session_scope(self._session_factory) as session:
            idem_id, replay = self._begin_idempotency(
                session,
                actor=actor,
                method="POST",
                route="/api/v1/companies",
                idempotency_key=idempotency_key,
                payload_for_digest=req.model_dump(mode="json"),
                now=now,
            )
            if replay is not None:
                return ServiceResult(data=CompanyCreatedData.model_validate(replay))

            existing = session.execute(
                sa.select(CompanyModel).where(CompanyModel.external_ref == req.external_ref)
            ).scalar_one_or_none()
            if existing is not None:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Company with this external_ref already exists",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.REQUEST,
                            ref_id=req.external_ref,
                            code=ErrorCode.TASK_STATE_CONFLICT,
                            retryable=False,
                        )
                    ],
                )

            company = CompanyModel(
                external_ref=req.external_ref,
                display_name=req.display_name,
                revision=1,
            )
            session.add(company)
            try:
                session.flush()
            except IntegrityError as exc:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Company conflict on external_ref",
                ) from exc

            op_role = session.execute(
                sa.select(RoleModel).where(RoleModel.code == RoleCode.OPERATOR.value)
            ).scalar_one_or_none()
            if op_role is None:
                op_role = RoleModel(code=RoleCode.OPERATOR.value, permissions=[])
                session.add(op_role)
                session.flush()

            session.add(
                UserRoleModel(
                    user_id=actor_uuid,
                    role_id=op_role.id,
                    company_id=company.id,
                    permissions=[],
                )
            )
            self._audit_repo.append(
                session,
                request_id=req_uuid,
                actor_id=actor_uuid,
                action="COMPANY_CREATED",
                resource_type="COMPANY",
                resource_id=company.id,
                company_id=company.id,
                decision="ALLOWED",
                context={"company_id": str(company.id)},
            )
            data = CompanyCreatedData(company_id=str(company.id), revision=company.revision)
            self._idempotency_repo.complete(
                session,
                record_id=idem_id,
                resource_id=company.id,
                response_status=201,
                response_ref=data.model_dump(mode="json"),
            )
            return ServiceResult(data=data)

    # ------------------------------------------------------------------
    # 2. GET /companies
    # ------------------------------------------------------------------

    def list_companies(
        self,
        actor: ActorPrincipal,
        *,
        limit: int = 20,
        cursor: str | None = None,
        sort: str | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
    ) -> tuple[list[CompanyListItem], PaginationMeta]:
        """List companies the actor is explicitly authorized to read."""
        if limit < 1 or limit > 100:
            raise ApdContractError(ErrorCode.REQ_INVALID, "limit must be between 1 and 100")

        sort_field, descending = resolve_sort_spec("/companies", sort)
        now = datetime.now(UTC)
        has_org_access = _has_org_business_access(actor, now)
        authorized_ids = _authorized_company_ids_for_read(actor, now)
        auth_digest = (
            "org"
            if has_org_access
            else sha256_hex(",".join(str(cid) for cid in authorized_ids).encode("utf-8"))
        )
        binding = {
            "sub": actor.user_id,
            "auth": auth_digest,
            "sort": f"{'-' if descending else ''}{sort_field}",
            "cf": created_from.isoformat() if created_from else None,
            "ct": created_to.isoformat() if created_to else None,
        }

        cursor_tuple: tuple[Any, str] | None = None
        if cursor is not None:
            decoded = verify_pagination_cursor(
                self._settings.hmac_key,
                cursor,
                expected_binding=binding,
            )
            last_val_raw = decoded.get("lv")
            last_id_raw = str(decoded.get("lid") or "")
            if sort_field == "created_at":
                last_val: Any = datetime.fromisoformat(str(last_val_raw))
            else:
                last_val = str(last_val_raw)
            cursor_tuple = (last_val, last_id_raw)

        if not has_org_access and not authorized_ids:
            return [], PaginationMeta(next_cursor=None, has_more=False, limit=limit)

        with session_scope(self._session_factory) as session:
            stmt = sa.select(CompanyModel)
            if not has_org_access:
                stmt = stmt.where(CompanyModel.id.in_(authorized_ids))
            if created_from is not None:
                stmt = stmt.where(CompanyModel.created_at >= created_from)
            if created_to is not None:
                stmt = stmt.where(CompanyModel.created_at < created_to)

            sort_col = (
                CompanyModel.created_at
                if sort_field == "created_at"
                else CompanyModel.display_name
            )
            if cursor_tuple is not None:
                last_val, last_id_str = cursor_tuple
                last_uuid = _parse_uuid(last_id_str, field="cursor")
                if descending:
                    stmt = stmt.where(
                        sa.or_(
                            sort_col < last_val,
                            sa.and_(sort_col == last_val, CompanyModel.id < last_uuid),
                        )
                    )
                else:
                    stmt = stmt.where(
                        sa.or_(
                            sort_col > last_val,
                            sa.and_(sort_col == last_val, CompanyModel.id > last_uuid),
                        )
                    )

            order_cols = (
                (sort_col.desc(), CompanyModel.id.desc())
                if descending
                else (sort_col.asc(), CompanyModel.id.asc())
            )
            rows = session.execute(stmt.order_by(*order_cols).limit(limit + 1)).scalars().all()

        has_more = len(rows) > limit
        page_rows = rows[:limit]
        items = [
            CompanyListItem(
                company_id=str(row.id),
                display_name=row.display_name,
                active_profile_version_id=(
                    str(row.active_profile_version_id) if row.active_profile_version_id else None
                ),
            )
            for row in page_rows
        ]

        next_cursor: str | None = None
        if has_more and page_rows:
            last_row = page_rows[-1]
            lv = (
                last_row.created_at.isoformat()
                if sort_field == "created_at"
                else last_row.display_name
            )
            next_cursor = sign_pagination_cursor(
                self._settings.hmac_key,
                {**binding, "lv": lv, "lid": str(last_row.id)},
            )

        return items, PaginationMeta(next_cursor=next_cursor, has_more=has_more, limit=limit)

    # ------------------------------------------------------------------
    # 3 & 4. POST /batches & POST /companies/{company_id}/batches
    # ------------------------------------------------------------------

    def create_batch(
        self,
        actor: ActorPrincipal,
        req: CreateBatchRequest,
        *,
        route_path: str,
        idempotency_key: str,
        request_id: str,
    ) -> ServiceResult[BatchCreatedData]:
        """Create an upload batch (optionally bound to a company) and document manifest."""
        company_uuid: uuid.UUID | None = None
        if req.company_id is not None:
            company_uuid = _parse_uuid(req.company_id, scope=ErrorScope.BATCH, field="company_id")
            require_authorized(
                actor,
                AccessContext(permission=Permission.BATCH_UPLOAD, company_id=req.company_id),
            )
        else:
            # Unbound batch creation restricted to org-level OPERATOR (API §3).
            require_authorized(actor, AccessContext(permission=Permission.COMPANY_CREATE))

        if len(req.documents) > self._settings.max_batch_files:
            raise ApdContractError(
                ErrorCode.UPLOAD_LIMIT,
                f"Batch file count exceeds limit ({self._settings.max_batch_files})",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.BATCH,
                        ref_id=req.company_id or "new-batch",
                        code=ErrorCode.UPLOAD_LIMIT,
                        retryable=False,
                    )
                ],
            )

        total_bytes = sum(doc.size_bytes for doc in req.documents)
        if total_bytes > self._settings.max_batch_bytes:
            raise ApdContractError(
                ErrorCode.UPLOAD_LIMIT,
                f"Batch total byte size exceeds limit ({self._settings.max_batch_bytes})",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.BATCH,
                        ref_id=req.company_id or "new-batch",
                        code=ErrorCode.UPLOAD_LIMIT,
                        retryable=False,
                    )
                ],
            )

        part_size = self._settings.upload_part_bytes
        seen_refs: set[str] = set()
        normalized_docs: list[tuple[str, str, str, int, int, str]] = []

        for doc in req.documents:
            if doc.client_ref in seen_refs:
                raise ApdContractError(
                    ErrorCode.REQ_INVALID,
                    f"Duplicate client_ref in batch manifest: {doc.client_ref!r}",
                )
            seen_refs.add(doc.client_ref)

            if doc.size_bytes > self._settings.max_file_bytes:
                raise ApdContractError(
                    ErrorCode.UPLOAD_LIMIT,
                    f"Document {doc.client_ref} exceeds max file bytes",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.DOCUMENT,
                            ref_id=doc.client_ref,
                            code=ErrorCode.UPLOAD_LIMIT,
                            retryable=False,
                        )
                    ],
                )
            expected_parts = max(1, math.ceil(doc.size_bytes / part_size))
            if doc.part_count != expected_parts:
                raise ApdContractError(
                    ErrorCode.REQ_INVALID,
                    f"Document {doc.client_ref} part_count mismatch (expected {expected_parts})",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.DOCUMENT,
                            ref_id=doc.client_ref,
                            code=ErrorCode.REQ_INVALID,
                            retryable=False,
                        )
                    ],
                )
            norm_mt = normalize_media_type_and_validate_filename(
                doc.media_type,
                doc.filename,
                doc.client_ref,
            )
            normalized_docs.append(
                (
                    doc.client_ref,
                    doc.filename,
                    norm_mt,
                    doc.size_bytes,
                    doc.part_count,
                    doc.sha256,
                )
            )

        now = datetime.now(UTC)
        actor_uuid = _parse_uuid(actor.user_id, field="user_id")
        req_uuid = _parse_uuid(request_id, field="request_id")
        is_sensitive = req.sensitivity_level == SensitivityLevel.SENSITIVE

        with session_scope(self._session_factory) as session:
            idem_id, replay = self._begin_idempotency(
                session,
                actor=actor,
                method="POST",
                route=route_path,
                idempotency_key=idempotency_key,
                payload_for_digest=req.model_dump(mode="json"),
                now=now,
            )
            if replay is not None:
                return ServiceResult(
                    data=BatchCreatedData.model_validate(replay),
                    sensitive=is_sensitive,
                )

            if company_uuid is not None:
                comp = session.get(CompanyModel, company_uuid)
                if comp is None:
                    raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Company not found")

            resolution = (
                {"method": ResolutionMethod.EXPLICIT.value, "alert_level": None}
                if company_uuid is not None
                else {"method": ResolutionMethod.PENDING.value, "alert_level": None}
            )
            binding_rev = 1 if company_uuid is not None else 0
            expires_at = now + timedelta(hours=24)

            batch = UploadBatchModel(
                company_id=company_uuid,
                uploaded_by=actor_uuid,
                sensitivity_level=req.sensitivity_level.value,
                status=BatchStatus.OPEN.value,
                expires_at=expires_at,
                binding_revision=binding_rev,
                resolution=resolution,
            )
            session.add(batch)
            session.flush()

            created_docs: list[BatchCreatedDocItem] = []
            for client_ref, filename, norm_mt, size_bytes, part_count, sha_hex in normalized_docs:
                doc_row = DocumentModel(
                    batch_id=batch.id,
                    client_ref=client_ref,
                    filename_enc=encrypt_bytes(
                        self._settings.encryption_key, filename.encode("utf-8")
                    ),
                    media_type=norm_mt,
                    size_bytes=size_bytes,
                    sha256=hex_to_bytes32(sha_hex),
                    object_id=None,
                    upload_status=DocumentUploadStatus.UPLOADING.value,
                    part_count=part_count,
                    page_count=None,
                )
                session.add(doc_row)
                session.flush()
                created_docs.append(
                    BatchCreatedDocItem(client_ref=client_ref, doc_id=str(doc_row.id))
                )

            self._audit_repo.append(
                session,
                request_id=req_uuid,
                actor_id=actor_uuid,
                action=AuditAction.BATCH_CREATED.value,
                resource_type="UPLOAD_BATCH",
                resource_id=batch.id,
                company_id=company_uuid,
                sensitivity_level=req.sensitivity_level.value,
                decision="ALLOWED",
                context={
                    "batch_id": str(batch.id),
                    "document_count": len(created_docs),
                    "total_bytes": total_bytes,
                },
            )

            data = BatchCreatedData(
                batch_id=str(batch.id),
                company_id=str(company_uuid) if company_uuid else None,
                binding_revision=binding_rev,
                resolution=BatchResolutionView.model_validate(resolution),
                status=BatchStatus.OPEN,
                sensitivity_level=req.sensitivity_level,
                part_size_bytes=part_size,
                expires_at=expires_at,
                documents=created_docs,
            )
            self._idempotency_repo.complete(
                session,
                record_id=idem_id,
                resource_id=batch.id,
                response_status=201,
                response_ref=data.model_dump(mode="json"),
            )
            return ServiceResult(data=data, sensitive=is_sensitive)

    # ------------------------------------------------------------------
    # 2b. GET /batches
    # ------------------------------------------------------------------

    def _build_batch_doc_items(
        self, session: Session, batch_id: uuid.UUID
    ) -> list[BatchDocumentDetailItem]:
        docs = session.execute(
            sa.select(DocumentModel)
            .where(DocumentModel.batch_id == batch_id)
            .order_by(DocumentModel.created_at.asc(), DocumentModel.id.asc())
        ).scalars().all()
        doc_items: list[BatchDocumentDetailItem] = []
        for doc in docs:
            parts = session.execute(
                sa.select(UploadPartModel.part_no)
                .where(UploadPartModel.doc_id == doc.id)
                .order_by(UploadPartModel.part_no.asc())
            ).scalars().all()
            latest_job = session.execute(
                sa.select(ParseJobModel.task_id)
                .where(ParseJobModel.doc_id == doc.id)
                .order_by(ParseJobModel.created_at.desc())
                .limit(1)
            ).scalar_one_or_none()
            doc_items.append(
                BatchDocumentDetailItem(
                    doc_id=str(doc.id),
                    client_ref=doc.client_ref,
                    filename=_decode_filename(self._settings.encryption_key, doc.filename_enc),
                    media_type=doc.media_type,
                    size_bytes=doc.size_bytes,
                    part_count=doc.part_count,
                    upload_status=DocumentUploadStatus(doc.upload_status),
                    received_parts=[int(p) for p in parts],
                    task_id=str(latest_job) if latest_job else None,
                )
            )
        return doc_items

    def list_batches(
        self,
        actor: ActorPrincipal,
        *,
        company_id: str | None = None,
        status: BatchStatus | None = None,
        sensitivity_level: SensitivityLevel | None = None,
        limit: int = 20,
        cursor: str | None = None,
        sort: str | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
    ) -> tuple[list[BatchListItem], PaginationMeta]:
        """List upload batches visible to the actor with resumable document progress."""
        if limit < 1 or limit > 100:
            raise ApdContractError(ErrorCode.REQ_INVALID, "limit must be between 1 and 100")

        sort_field, descending = resolve_sort_spec("/batches", sort)
        now = datetime.now(UTC)
        actor_uuid = _parse_uuid(actor.user_id, field="user_id")

        company_uuid: uuid.UUID | None = None
        if company_id is not None:
            company_uuid = _parse_uuid(company_id, scope=ErrorScope.REQUEST, field="company_id")
            require_authorized(
                actor,
                AccessContext(
                    permission=Permission.COMPANY_DATA_READ,
                    company_id=str(company_uuid),
                    resource_id=str(company_uuid),
                ),
            )

        has_org_company_access = _has_org_business_access(actor, now)
        has_org_reviewer = _has_org_reviewer_access(actor, now)
        has_op_role = _has_active_role(actor, RoleCode.OPERATOR, now)
        authorized_company_ids = _authorized_company_ids_for_read(actor, now)
        authorized_batch_ids = _authorized_batch_ids_for_read(actor, now)

        if (
            company_uuid is None
            and not has_org_company_access
            and not authorized_company_ids
            and not authorized_batch_ids
        ):
            if _has_active_role(actor, RoleCode.ADMIN, now):
                raise ApdContractError(
                    ErrorCode.AUTH_FORBIDDEN, "ADMIN cannot read customer upload batches"
                )
            return [], PaginationMeta(next_cursor=None, has_more=False, limit=limit)

        auth_parts = [
            "org"
            if has_org_company_access
            else ",".join(str(cid) for cid in authorized_company_ids),
            "org_rev" if has_org_reviewer else "",
            "op" if has_op_role else "",
            ",".join(str(bid) for bid in authorized_batch_ids),
        ]
        auth_digest = sha256_hex("|".join(auth_parts).encode("utf-8"))
        binding = {
            "sub": actor.user_id,
            "auth": auth_digest,
            "cid": str(company_uuid) if company_uuid else None,
            "st": status.value if status else None,
            "sens": sensitivity_level.value if sensitivity_level else None,
            "sort": f"{'-' if descending else ''}{sort_field}",
            "cf": created_from.isoformat() if created_from else None,
            "ct": created_to.isoformat() if created_to else None,
        }

        cursor_tuple: tuple[Any, str] | None = None
        if cursor is not None:
            decoded = verify_pagination_cursor(
                self._settings.hmac_key,
                cursor,
                expected_binding=binding,
            )
            last_val_raw = decoded.get("lv")
            last_id_raw = str(decoded.get("lid") or "")
            if last_val_raw is None or not last_id_raw:
                raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid cursor payload")
            last_val: Any
            if sort_field == "created_at":
                try:
                    last_val = datetime.fromisoformat(str(last_val_raw))
                except ValueError as exc:
                    raise ApdContractError(
                        ErrorCode.REQ_INVALID, "Invalid cursor timestamp"
                    ) from exc
            else:
                last_val = str(last_val_raw)
            cursor_tuple = (last_val, last_id_raw)

        auth_clauses: list[sa.ColumnElement[bool]] = []
        if has_org_company_access:
            auth_clauses.append(UploadBatchModel.company_id.is_not(None))
        elif authorized_company_ids:
            auth_clauses.append(UploadBatchModel.company_id.in_(authorized_company_ids))
        if has_org_reviewer:
            auth_clauses.append(UploadBatchModel.company_id.is_(None))
        elif has_op_role:
            auth_clauses.append(
                sa.and_(
                    UploadBatchModel.company_id.is_(None),
                    UploadBatchModel.uploaded_by == actor_uuid,
                )
            )
        if authorized_batch_ids:
            auth_clauses.append(UploadBatchModel.id.in_(authorized_batch_ids))

        if not auth_clauses:
            return [], PaginationMeta(next_cursor=None, has_more=False, limit=limit)

        with session_scope(self._session_factory) as session:
            stmt = sa.select(UploadBatchModel).where(sa.or_(*auth_clauses))
            if company_uuid is not None:
                stmt = stmt.where(UploadBatchModel.company_id == company_uuid)
            if status is not None:
                stmt = stmt.where(UploadBatchModel.status == status.value)
            if sensitivity_level is not None:
                stmt = stmt.where(UploadBatchModel.sensitivity_level == sensitivity_level.value)
            if created_from is not None:
                stmt = stmt.where(UploadBatchModel.created_at >= created_from)
            if created_to is not None:
                stmt = stmt.where(UploadBatchModel.created_at < created_to)

            sort_col: Any = (
                UploadBatchModel.created_at
                if sort_field == "created_at"
                else UploadBatchModel.status
            )
            if cursor_tuple is not None:
                last_val, last_id_str = cursor_tuple
                last_uuid = _parse_uuid(last_id_str, field="cursor")
                if descending:
                    stmt = stmt.where(
                        sa.or_(
                            sort_col < last_val,
                            sa.and_(sort_col == last_val, UploadBatchModel.id < last_uuid),
                        )
                    )
                else:
                    stmt = stmt.where(
                        sa.or_(
                            sort_col > last_val,
                            sa.and_(sort_col == last_val, UploadBatchModel.id > last_uuid),
                        )
                    )

            order_cols = (
                (sort_col.desc(), UploadBatchModel.id.desc())
                if descending
                else (sort_col.asc(), UploadBatchModel.id.asc())
            )
            rows = session.execute(stmt.order_by(*order_cols).limit(limit + 1)).scalars().all()
            has_more = len(rows) > limit
            page_rows = rows[:limit]

            items: list[BatchListItem] = []
            for batch in page_rows:
                doc_items = self._build_batch_doc_items(session, batch.id)
                ready_count = sum(
                    1 for d in doc_items if d.upload_status == DocumentUploadStatus.READY
                )
                uploaded_parts = sum(len(d.received_parts) for d in doc_items)
                total_parts = sum(d.part_count for d in doc_items)
                items.append(
                    BatchListItem(
                        batch_id=str(batch.id),
                        company_id=str(batch.company_id) if batch.company_id else None,
                        uploaded_by=str(batch.uploaded_by),
                        part_size_bytes=self._settings.upload_part_bytes,
                        binding_revision=batch.binding_revision,
                        resolution=BatchResolutionView.model_validate(batch.resolution),
                        sensitivity_level=SensitivityLevel(batch.sensitivity_level),
                        status=BatchStatus(batch.status),
                        document_count=len(doc_items),
                        ready_document_count=ready_count,
                        uploaded_parts_count=uploaded_parts,
                        total_parts_count=total_parts,
                        created_at=batch.created_at,
                        sealed_at=batch.sealed_at,
                        expires_at=batch.expires_at,
                        documents=doc_items,
                    )
                )

            next_cursor: str | None = None
            if has_more and page_rows:
                last_row = page_rows[-1]
                lv = (
                    last_row.created_at.isoformat()
                    if sort_field == "created_at"
                    else last_row.status
                )
                next_cursor = sign_pagination_cursor(
                    self._settings.hmac_key,
                    {**binding, "lv": lv, "lid": str(last_row.id)},
                )
            return items, PaginationMeta(next_cursor=next_cursor, has_more=has_more, limit=limit)

    # ------------------------------------------------------------------
    # 5. GET /batches/{batch_id}
    # ------------------------------------------------------------------

    def get_batch(
        self,
        actor: ActorPrincipal,
        batch_id: str,
    ) -> ServiceResult[BatchDetailData]:
        """Retrieve batch status, binding revision, resolution, and doc/task info."""
        batch_uuid = _parse_uuid(batch_id, scope=ErrorScope.BATCH, field="batch_id")
        with session_scope(self._session_factory) as session:
            batch = session.get(UploadBatchModel, batch_uuid)
            if batch is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Batch not found")

            require_authorized(
                actor,
                AccessContext(
                    permission=Permission.COMPANY_DATA_READ,
                    company_id=str(batch.company_id) if batch.company_id else None,
                    batch_id=str(batch.id),
                    uploaded_by=str(batch.uploaded_by),
                    sensitivity_level=SensitivityLevel(batch.sensitivity_level),
                    resource_id=str(batch.id),
                ),
            )

            doc_items = self._build_batch_doc_items(session, batch.id)

            data = BatchDetailData(
                batch_id=str(batch.id),
                company_id=str(batch.company_id) if batch.company_id else None,
                uploaded_by=str(batch.uploaded_by),
                part_size_bytes=self._settings.upload_part_bytes,
                binding_revision=batch.binding_revision,
                resolution=BatchResolutionView.model_validate(batch.resolution),
                sensitivity_level=SensitivityLevel(batch.sensitivity_level),
                status=BatchStatus(batch.status),
                created_at=batch.created_at,
                sealed_at=batch.sealed_at,
                expires_at=batch.expires_at,
                documents=doc_items,
            )
            return ServiceResult(
                data=data,
                sensitive=batch.sensitivity_level == SensitivityLevel.SENSITIVE.value,
            )

    # ------------------------------------------------------------------
    # 6. POST /batches/{batch_id}/resolve-company
    # ------------------------------------------------------------------

    def resolve_company(
        self,
        actor: ActorPrincipal,
        batch_id: str,
        req: ResolveCompanyRequest,
        *,
        idempotency_key: str,
        request_id: str,
    ) -> ServiceResult[ResolveCompanyData]:
        """REVIEWER REBIND/MERGE of a sealed batch with binding_revision & download invalidation."""
        batch_uuid = _parse_uuid(batch_id, scope=ErrorScope.BATCH, field="batch_id")
        target_uuid = _parse_uuid(
            req.target_company_id, scope=ErrorScope.BATCH, field="target_company_id"
        )
        actor_uuid = _parse_uuid(actor.user_id, field="user_id")
        req_uuid = _parse_uuid(request_id, field="request_id")
        now = datetime.now(UTC)

        with session_scope(self._session_factory) as session:
            batch = session.execute(
                sa.select(UploadBatchModel)
                .where(UploadBatchModel.id == batch_uuid)
                .with_for_update()
            ).scalar_one_or_none()
            if batch is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Batch not found")

            old_company_id_str = str(batch.company_id) if batch.company_id else None
            if batch.company_id is not None:
                require_authorized(
                    actor,
                    AccessContext(
                        permission=Permission.COMPANY_RESOLVE,
                        company_id=old_company_id_str,
                        source_company_ids=[req.target_company_id],
                        batch_id=str(batch.id),
                        resource_id=str(batch.id),
                        mask_unauthorized_as_not_found=False,
                    ),
                )
            else:
                # Unbound batch: reviewer must have batch grant AND target company grant.
                require_authorized(
                    actor,
                    AccessContext(
                        permission=Permission.COMPANY_RESOLVE,
                        company_id=None,
                        batch_id=str(batch.id),
                        uploaded_by=str(batch.uploaded_by),
                        resource_id=str(batch.id),
                        mask_unauthorized_as_not_found=False,
                    ),
                )
                require_authorized(
                    actor,
                    AccessContext(
                        permission=Permission.COMPANY_RESOLVE,
                        company_id=req.target_company_id,
                        resource_id=req.target_company_id,
                        mask_unauthorized_as_not_found=False,
                    ),
                )

            idem_id, replay = self._begin_idempotency(
                session,
                actor=actor,
                method="POST",
                route=f"/api/v1/batches/{batch_id}/resolve-company",
                idempotency_key=idempotency_key,
                payload_for_digest=req.model_dump(mode="json"),
                now=now,
            )
            if replay is not None:
                return ServiceResult(
                    data=ResolveCompanyData.model_validate(replay),
                    sensitive=batch.sensitivity_level == SensitivityLevel.SENSITIVE.value,
                )

            if batch.status != BatchStatus.SEALED.value:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Batch must be SEALED before resolving company binding",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.BATCH,
                            ref_id=str(batch.id),
                            code=ErrorCode.TASK_STATE_CONFLICT,
                            retryable=False,
                        )
                    ],
                )

            if batch.company_id == target_uuid:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Batch is already bound to target_company_id",
                )

            if batch.binding_revision != req.binding_revision:
                raise ApdContractError(
                    ErrorCode.REQ_VERSION_CONFLICT,
                    "Batch binding_revision conflict",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.BATCH,
                            ref_id=str(batch.id),
                            code=ErrorCode.REQ_VERSION_CONFLICT,
                            retryable=False,
                        )
                    ],
                )

            # Lock target (and old if present) companies in deterministic UUID order.
            lock_uuids = sorted(
                {u for u in (batch.company_id, target_uuid) if u is not None},
                key=str,
            )
            locked_companies = {
                row.id: row
                for row in session.execute(
                    sa.select(CompanyModel)
                    .where(CompanyModel.id.in_(lock_uuids))
                    .order_by(CompanyModel.id.asc())
                    .with_for_update(key_share=True)
                )
                .scalars()
                .all()
            }
            target_company = locked_companies.get(target_uuid)
            if target_company is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Target company not found")
            if (
                req.action == CompanyResolveAction.MERGE
                and target_company.active_profile_version_id is None
            ):
                # Allow MERGE when target company exists; record note if no prior profile yet.
                pass

            # Check if any in-flight PARSE or FILL task is currently QUEUED or RUNNING for batch.
            doc_ids = [
                row
                for row in session.execute(
                    sa.select(DocumentModel.id).where(DocumentModel.batch_id == batch.id)
                )
                .scalars()
                .all()
            ]
            active_parse_count = 0
            if doc_ids:
                active_parse_count = int(
                    session.execute(
                        sa.select(sa.func.count(ParseJobModel.task_id))
                        .join(TaskModel, TaskModel.id == ParseJobModel.task_id)
                        .where(
                            ParseJobModel.doc_id.in_(doc_ids),
                            TaskModel.status.in_(
                                [TaskStatus.QUEUED.value, TaskStatus.RUNNING.value]
                            ),
                        )
                    ).scalar_one()
                )
            active_fill_count = int(
                session.execute(
                    sa.select(sa.func.count(FillTaskModel.task_id))
                    .join(TaskModel, TaskModel.id == FillTaskModel.task_id)
                    .where(
                        FillTaskModel.batch_id == batch.id,
                        TaskModel.status.in_(
                            [TaskStatus.QUEUED.value, TaskStatus.RUNNING.value]
                        ),
                    )
                ).scalar_one()
            )
            if active_parse_count > 0 or active_fill_count > 0:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Cannot resolve company while batch tasks are in progress",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.BATCH,
                            ref_id=str(batch.id),
                            code=ErrorCode.TASK_STATE_CONFLICT,
                            retryable=True,
                        )
                    ],
                )

            old_company_uuid = batch.company_id
            old_binding_rev = batch.binding_revision

            # Isolate affected profile versions on old company & revert active pointer.
            isolated_profile_ids: list[str] = []
            if old_company_uuid is not None:
                old_company = locked_companies[old_company_uuid]
                versions = session.execute(
                    sa.select(CompanyProfileVersionModel)
                    .where(CompanyProfileVersionModel.company_id == old_company_uuid)
                    .order_by(CompanyProfileVersionModel.version_no.desc())
                ).scalars().all()

                doc_id_strs = {str(d) for d in doc_ids}
                affected_ids: set[uuid.UUID] = set()
                # Walk oldest->newest so transitive parent_id descendants are also isolated.
                for ver in reversed(versions):
                    refs_match = any(
                        isinstance(ref, dict) and ref.get("doc_id") in doc_id_strs
                        for ref in (ver.document_refs or [])
                    )
                    if (
                        ver.batch_id == batch.id
                        or refs_match
                        or (ver.parent_id is not None and ver.parent_id in affected_ids)
                    ):
                        affected_ids.add(ver.id)
                        isolated_profile_ids.append(str(ver.id))

                latest_safe = next(
                    (ver for ver in versions if ver.id not in affected_ids),
                    None,
                )
                old_company.active_profile_version_id = latest_safe.id if latest_safe else None
                old_company.revision += 1
                if latest_safe is None:
                    old_company.ein_digest = None
                    old_company.name_state_digest = None

            # Find fill tasks tied to this batch or isolated profile versions and revoke downloads.
            fill_predicates = [FillTaskModel.batch_id == batch.id]
            if isolated_profile_ids:
                isolated_uuids = [uuid.UUID(pid) for pid in isolated_profile_ids]
                fill_predicates.append(FillTaskModel.base_profile_version_id.in_(isolated_uuids))
            invalidated_fill_ids = [
                str(tid)
                for tid in session.execute(
                    sa.select(FillTaskModel.task_id).where(sa.or_(*fill_predicates))
                )
                .scalars()
                .all()
            ]
            for fill_tid in invalidated_fill_ids:
                self._audit_repo.append(
                    session,
                    request_id=req_uuid,
                    actor_id=actor_uuid,
                    action="DOWNLOAD_REVOKED",
                    resource_type="FILL_TASK",
                    resource_id=uuid.UUID(fill_tid),
                    company_id=old_company_uuid,
                    sensitivity_level=batch.sensitivity_level,
                    decision="REVOKED",
                    reason_code=req.reason,
                    context={"batch_id": str(batch.id), "binding_revision": old_binding_rev},
                )

            # Update batch binding and task/object company associations (keys remain immutable).
            new_resolution = {
                "method": (
                    ResolutionMethod.REBIND.value
                    if req.action == CompanyResolveAction.REBIND
                    else ResolutionMethod.MERGE.value
                ),
                "alert_level": None,
            }
            batch.company_id = target_uuid
            batch.binding_revision += 1
            batch.resolution = new_resolution

            if doc_ids:
                parse_task_ids = [
                    row
                    for row in session.execute(
                        sa.select(ParseJobModel.task_id).where(ParseJobModel.doc_id.in_(doc_ids))
                    )
                    .scalars()
                    .all()
                ]
                if parse_task_ids:
                    session.execute(
                        sa.update(TaskModel)
                        .where(TaskModel.id.in_(parse_task_ids))
                        .values(company_id=target_uuid)
                    )
                obj_ids = [
                    row
                    for row in session.execute(
                        sa.select(DocumentModel.object_id).where(
                            DocumentModel.id.in_(doc_ids),
                            DocumentModel.object_id.is_not(None),
                        )
                    )
                    .scalars()
                    .all()
                ]
                part_obj_ids = [
                    row
                    for row in session.execute(
                        sa.select(UploadPartModel.object_id).where(
                            UploadPartModel.doc_id.in_(doc_ids)
                        )
                    )
                    .scalars()
                    .all()
                ]
                ir_obj_ids = (
                    [
                        row
                        for row in session.execute(
                            sa.select(ParseArtifactModel.ir_object_id).where(
                                ParseArtifactModel.parse_task_id.in_(parse_task_ids)
                            )
                        )
                        .scalars()
                        .all()
                    ]
                    if parse_task_ids
                    else []
                )
                all_obj_ids = list({*obj_ids, *part_obj_ids, *ir_obj_ids})
                if all_obj_ids:
                    session.execute(
                        sa.update(ObjectModel)
                        .where(ObjectModel.id.in_(all_obj_ids))
                        .values(company_id=target_uuid)
                    )

            self._audit_repo.append(
                session,
                request_id=req_uuid,
                actor_id=actor_uuid,
                action=AuditAction.COMPANY_RESOLVED.value,
                resource_type="UPLOAD_BATCH",
                resource_id=batch.id,
                company_id=target_uuid,
                sensitivity_level=batch.sensitivity_level,
                decision="ALLOWED",
                reason_code=req.reason,
                context={
                    "action": req.action.value,
                    "old_company_id": str(old_company_uuid) if old_company_uuid else None,
                    "target_company_id": str(target_uuid),
                    "old_binding_revision": old_binding_rev,
                    "new_binding_revision": batch.binding_revision,
                    "isolated_profile_version_ids": isolated_profile_ids,
                    "invalidated_fill_task_ids": invalidated_fill_ids,
                },
            )

            data = ResolveCompanyData(
                batch_id=str(batch.id),
                company_id=str(target_uuid),
                binding_revision=batch.binding_revision,
                resolution=BatchResolutionView.model_validate(new_resolution),
            )
            self._idempotency_repo.complete(
                session,
                record_id=idem_id,
                resource_id=batch.id,
                response_status=200,
                response_ref=data.model_dump(mode="json"),
            )
            return ServiceResult(
                data=data,
                sensitive=batch.sensitivity_level == SensitivityLevel.SENSITIVE.value,
            )

    # ------------------------------------------------------------------
    # 7. PUT /batches/{batch_id}/documents/{doc_id}/parts/{part_no}
    # ------------------------------------------------------------------

    def upload_part(
        self,
        actor: ActorPrincipal,
        *,
        batch_id: str,
        doc_id: str,
        part_no: int,
        data: bytes,
        content_range: str | None,
        part_sha256: str | None,
    ) -> ServiceResult[PartUploadData]:
        """Store an idempotent binary chunk part in MinIO with Content-Range & SHA-256 check."""
        batch_uuid = _parse_uuid(batch_id, scope=ErrorScope.BATCH, field="batch_id")
        doc_uuid = _parse_uuid(doc_id, scope=ErrorScope.DOCUMENT, field="doc_id")
        now = datetime.now(UTC)

        if not part_sha256 or not part_sha256.strip():
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                "Missing X-Part-SHA256 header",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.DOCUMENT,
                        ref_id=doc_id,
                        code=ErrorCode.REQ_INVALID,
                        retryable=False,
                    )
                ],
            )
        declared_sha = part_sha256.strip().lower()
        if len(declared_sha) != 64 or any(c not in "0123456789abcdef" for c in declared_sha):
            raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid X-Part-SHA256 digest format")

        with session_scope(self._session_factory) as session:
            batch = session.get(UploadBatchModel, batch_uuid)
            if batch is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Batch not found")

            require_authorized(
                actor,
                AccessContext(
                    permission=Permission.BATCH_UPLOAD,
                    company_id=str(batch.company_id) if batch.company_id else None,
                    batch_id=str(batch.id),
                    uploaded_by=str(batch.uploaded_by),
                    sensitivity_level=SensitivityLevel(batch.sensitivity_level),
                    resource_id=str(batch.id),
                ),
            )
            _check_batch_not_expired(session, batch, now)

            if batch.status != BatchStatus.OPEN.value:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Batch is not OPEN for part upload",
                )

            doc = session.execute(
                sa.select(DocumentModel).where(
                    DocumentModel.id == doc_uuid,
                    DocumentModel.batch_id == batch.id,
                )
            ).scalar_one_or_none()
            if doc is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Document not found in batch")

            if doc.upload_status != DocumentUploadStatus.UPLOADING.value:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    f"Document upload_status is {doc.upload_status}, cannot accept parts",
                )

            if part_no < 1 or part_no > doc.part_count:
                raise ApdContractError(
                    ErrorCode.REQ_INVALID,
                    f"part_no {part_no} out of range 1..{doc.part_count}",
                )

            parse_content_range_header(
                content_range,
                part_no=part_no,
                total_size=doc.size_bytes,
                part_size_bytes=self._settings.upload_part_bytes,
                actual_body_len=len(data),
                doc_id=str(doc.id),
            )

            actual_sha = sha256_hex(data)
            if actual_sha != declared_sha:
                raise ApdContractError(
                    ErrorCode.UPLOAD_CHECKSUM,
                    "Part SHA-256 does not match X-Part-SHA256 header",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.DOCUMENT,
                            ref_id=str(doc.id),
                            code=ErrorCode.UPLOAD_CHECKSUM,
                            retryable=False,
                        )
                    ],
                )

            existing_part = session.execute(
                sa.select(UploadPartModel).where(
                    UploadPartModel.doc_id == doc.id,
                    UploadPartModel.part_no == part_no,
                )
            ).scalar_one_or_none()
            if existing_part is not None:
                if (
                    bytes32_to_hex(existing_part.sha256) == actual_sha
                    and existing_part.size_bytes == len(data)
                ):
                    return ServiceResult(
                        data=PartUploadData(part_no=part_no, received=True),
                        sensitive=batch.sensitivity_level == SensitivityLevel.SENSITIVE.value,
                    )
                raise ApdContractError(
                    ErrorCode.UPLOAD_CHECKSUM,
                    "Part number already uploaded with a different checksum",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.DOCUMENT,
                            ref_id=str(doc.id),
                            code=ErrorCode.UPLOAD_CHECKSUM,
                            retryable=False,
                        )
                    ],
                )

            batch_company_str = str(batch.company_id) if batch.company_id else None
            sensitivity = SensitivityLevel(batch.sensitivity_level)
            is_sensitive = sensitivity == SensitivityLevel.SENSITIVE

        part_object_uuid = uuid.uuid4()
        part_key = build_case_input_part_key(
            company_id=batch_company_str,
            batch_id=str(batch_uuid),
            doc_id=str(doc_uuid),
            part_no=part_no,
            sha256=actual_sha,
        )
        part_ref = SourceRef(
            object_id=str(part_object_uuid),
            version_id="pending",
            sha256=actual_sha,
            media_type="application/octet-stream",
            sensitivity_level=sensitivity,
            doc_id=str(doc_uuid),
            batch_id=str(batch_uuid),
            company_id=batch_company_str,
            size_bytes=len(data),
        )
        put_kwargs: dict[str, Any] = {}
        if hasattr(self._object_store, "ensure_buckets"):
            put_kwargs = {
                "bucket": StorageBucket.CASE_INPUT,
                "object_key": part_key,
                "purpose": ObjectPurpose.UPLOAD_PART,
            }
        stored_ref = self._object_store.put_verified(
            part_ref,
            data,
            expected_sha256=actual_sha,
            **put_kwargs,
        )

        with session_scope(self._session_factory) as session:
            self._lock_manager.xact_lock(session, f"upload_part:{doc_uuid}:{part_no}")
            again = session.execute(
                sa.select(UploadPartModel).where(
                    UploadPartModel.doc_id == doc_uuid,
                    UploadPartModel.part_no == part_no,
                )
            ).scalar_one_or_none()
            if again is not None:
                if (
                    bytes32_to_hex(again.sha256) == actual_sha
                    and again.size_bytes == len(data)
                ):
                    return ServiceResult(
                        data=PartUploadData(part_no=part_no, received=True),
                        sensitive=is_sensitive,
                    )
                raise ApdContractError(
                    ErrorCode.UPLOAD_CHECKSUM,
                    "Part number conflict with different checksum",
                )

            session.add(
                UploadPartModel(
                    doc_id=doc_uuid,
                    part_no=part_no,
                    size_bytes=len(data),
                    sha256=hex_to_bytes32(actual_sha),
                    object_id=uuid.UUID(stored_ref.object_id),
                )
            )

        return ServiceResult(
            data=PartUploadData(part_no=part_no, received=True),
            sensitive=is_sensitive,
        )

    # ------------------------------------------------------------------
    # 8. POST /batches/{batch_id}/documents/{doc_id}/complete
    # ------------------------------------------------------------------

    def complete_document(
        self,
        actor: ActorPrincipal,
        *,
        batch_id: str,
        doc_id: str,
        req: CompleteDocumentRequest,
        idempotency_key: str,
    ) -> ServiceResult[CompleteDocumentData]:
        """Verify all parts, assemble full document, check SHA-256 & signature, mark READY."""
        batch_uuid = _parse_uuid(batch_id, scope=ErrorScope.BATCH, field="batch_id")
        doc_uuid = _parse_uuid(doc_id, scope=ErrorScope.DOCUMENT, field="doc_id")
        now = datetime.now(UTC)

        # Phase 1: Verify authorization, batch/doc state, idempotency, and load parts list.
        with session_scope(self._session_factory) as session:
            batch = session.get(UploadBatchModel, batch_uuid)
            if batch is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Batch not found")

            require_authorized(
                actor,
                AccessContext(
                    permission=Permission.BATCH_UPLOAD,
                    company_id=str(batch.company_id) if batch.company_id else None,
                    batch_id=str(batch.id),
                    uploaded_by=str(batch.uploaded_by),
                    sensitivity_level=SensitivityLevel(batch.sensitivity_level),
                    resource_id=str(batch.id),
                ),
            )

            is_sensitive = batch.sensitivity_level == SensitivityLevel.SENSITIVE.value
            idem_id, replay = self._begin_idempotency(
                session,
                actor=actor,
                method="POST",
                route=f"/api/v1/batches/{batch_id}/documents/{doc_id}/complete",
                idempotency_key=idempotency_key,
                payload_for_digest=req.model_dump(mode="json"),
                now=now,
            )
            if replay is not None:
                return ServiceResult(
                    data=CompleteDocumentData.model_validate(replay),
                    sensitive=is_sensitive,
                )

            _check_batch_not_expired(session, batch, now)
            if batch.status != BatchStatus.OPEN.value:
                raise ApdContractError(ErrorCode.TASK_STATE_CONFLICT, "Batch is not OPEN")

            doc = session.execute(
                sa.select(DocumentModel)
                .where(DocumentModel.id == doc_uuid, DocumentModel.batch_id == batch.id)
                .with_for_update()
            ).scalar_one_or_none()
            if doc is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Document not found in batch")

            if doc.upload_status == DocumentUploadStatus.READY.value:
                data = CompleteDocumentData(
                    doc_id=str(doc.id),
                    upload_status=DocumentUploadStatus.READY,
                )
                self._idempotency_repo.complete(
                    session,
                    record_id=idem_id,
                    resource_id=doc.id,
                    response_status=200,
                    response_ref=data.model_dump(mode="json"),
                )
                return ServiceResult(data=data, sensitive=is_sensitive)

            if doc.upload_status == DocumentUploadStatus.REJECTED.value:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Document was already REJECTED due to integrity failure",
                )

            if req.part_count != doc.part_count:
                raise ApdContractError(
                    ErrorCode.UPLOAD_INCOMPLETE,
                    f"Expected part_count {doc.part_count}, got {req.part_count}",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.DOCUMENT,
                            ref_id=str(doc.id),
                            code=ErrorCode.UPLOAD_INCOMPLETE,
                            retryable=False,
                        )
                    ],
                )

            parts_rows = session.execute(
                sa.select(UploadPartModel, ObjectModel)
                .join(ObjectModel, UploadPartModel.object_id == ObjectModel.id)
                .where(UploadPartModel.doc_id == doc.id)
                .order_by(UploadPartModel.part_no.asc())
            ).all()

            present_nos = {int(part.part_no) for part, _ in parts_rows}
            expected_nos = set(range(1, doc.part_count + 1))
            if present_nos != expected_nos:
                missing = sorted(expected_nos - present_nos)
                raise ApdContractError(
                    ErrorCode.UPLOAD_INCOMPLETE,
                    f"Missing document parts: {missing[:10]}",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.DOCUMENT,
                            ref_id=str(doc.id),
                            code=ErrorCode.UPLOAD_INCOMPLETE,
                            retryable=True,
                        )
                    ],
                )

            part_refs: list[SourceRef] = []
            for _part, obj in parts_rows:
                part_refs.append(
                    SourceRef(
                        object_id=str(obj.id),
                        version_id=obj.version_id,
                        sha256=bytes32_to_hex(obj.sha256),
                        media_type=obj.media_type,
                        sensitivity_level=SensitivityLevel(batch.sensitivity_level),
                        doc_id=str(doc.id),
                        batch_id=str(batch.id),
                        company_id=str(batch.company_id) if batch.company_id else None,
                        size_bytes=obj.size_bytes,
                    )
                )

            expected_doc_sha = bytes32_to_hex(doc.sha256)
            expected_doc_size = doc.size_bytes
            doc_media_type = doc.media_type
            batch_company_str = str(batch.company_id) if batch.company_id else None
            sensitivity = SensitivityLevel(batch.sensitivity_level)

        # Phase 2: Assemble parts outside DB lock and verify whole-document digest & format.
        chunks = [self._object_store.open_version(ref) for ref in part_refs]
        assembled = b"".join(chunks)
        actual_sha = sha256_hex(assembled)

        if (
            actual_sha != expected_doc_sha
            or actual_sha != req.sha256.lower()
            or len(assembled) != expected_doc_size
        ):
            with session_scope(self._session_factory) as session:
                session.execute(
                    sa.update(DocumentModel)
                    .where(DocumentModel.id == doc_uuid)
                    .values(upload_status=DocumentUploadStatus.REJECTED.value)
                )
            raise ApdContractError(
                ErrorCode.UPLOAD_CHECKSUM,
                "Assembled document failed length or SHA-256 verification",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.DOCUMENT,
                        ref_id=doc_id,
                        code=ErrorCode.UPLOAD_CHECKSUM,
                        retryable=False,
                    )
                ],
            )

        try:
            validate_assembled_document_bytes(
                assembled,
                media_type=doc_media_type,
                doc_id=doc_id,
            )
        except ApdContractError:
            with session_scope(self._session_factory) as session:
                session.execute(
                    sa.update(DocumentModel)
                    .where(DocumentModel.id == doc_uuid)
                    .values(upload_status=DocumentUploadStatus.REJECTED.value)
                )
            raise

        source_obj_uuid = uuid.uuid4()
        source_key = build_case_input_source_key(
            company_id=batch_company_str,
            batch_id=str(batch_uuid),
            doc_id=str(doc_uuid),
            sha256=actual_sha,
        )
        source_ref = SourceRef(
            object_id=str(source_obj_uuid),
            version_id="pending",
            sha256=actual_sha,
            media_type=doc_media_type,
            sensitivity_level=sensitivity,
            doc_id=str(doc_uuid),
            batch_id=str(batch_uuid),
            company_id=batch_company_str,
            size_bytes=len(assembled),
        )
        put_kwargs: dict[str, Any] = {}
        if hasattr(self._object_store, "ensure_buckets"):
            put_kwargs = {
                "bucket": StorageBucket.CASE_INPUT,
                "object_key": source_key,
                "purpose": ObjectPurpose.SOURCE,
            }
        stored_source = self._object_store.put_verified(
            source_ref,
            assembled,
            expected_sha256=actual_sha,
            **put_kwargs,
        )

        # Phase 3: Attach assembled source object to document and complete idempotency.
        with session_scope(self._session_factory) as session:
            doc_row = session.execute(
                sa.select(DocumentModel)
                .where(DocumentModel.id == doc_uuid)
                .with_for_update()
            ).scalar_one()
            doc_row.object_id = uuid.UUID(stored_source.object_id)
            doc_row.upload_status = DocumentUploadStatus.READY.value
            data = CompleteDocumentData(
                doc_id=str(doc_row.id),
                upload_status=DocumentUploadStatus.READY,
            )
            self._idempotency_repo.complete(
                session,
                record_id=idem_id,
                resource_id=doc_row.id,
                response_status=200,
                response_ref=data.model_dump(mode="json"),
            )
            return ServiceResult(data=data, sensitive=is_sensitive)

    # ------------------------------------------------------------------
    # 9. POST /batches/{batch_id}/seal
    # ------------------------------------------------------------------

    def seal_batch(
        self,
        actor: ActorPrincipal,
        batch_id: str,
        req: SealBatchRequest,
        *,
        idempotency_key: str,
        request_id: str,
    ) -> ServiceResult[SealBatchData]:
        """Freeze manifest and enqueue one PARSE task per doc (SENSITIVE->EXTERNAL denied)."""
        batch_uuid = _parse_uuid(batch_id, scope=ErrorScope.BATCH, field="batch_id")
        actor_uuid = _parse_uuid(actor.user_id, field="user_id")
        req_uuid = _parse_uuid(request_id, field="request_id")
        now = datetime.now(UTC)

        dispatched_items: list[tuple[TaskSnapshot, list[TaskEvent]]] = []

        with session_scope(self._session_factory) as session:
            batch = session.execute(
                sa.select(UploadBatchModel)
                .where(UploadBatchModel.id == batch_uuid)
                .with_for_update()
            ).scalar_one_or_none()
            if batch is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Batch not found")

            require_authorized(
                actor,
                AccessContext(
                    permission=Permission.BATCH_SEAL,
                    company_id=str(batch.company_id) if batch.company_id else None,
                    batch_id=str(batch.id),
                    uploaded_by=str(batch.uploaded_by),
                    sensitivity_level=SensitivityLevel(batch.sensitivity_level),
                    resource_id=str(batch.id),
                ),
            )
            is_sensitive = batch.sensitivity_level == SensitivityLevel.SENSITIVE.value

            idem_id, replay = self._begin_idempotency(
                session,
                actor=actor,
                method="POST",
                route=f"/api/v1/batches/{batch_id}/seal",
                idempotency_key=idempotency_key,
                payload_for_digest=req.model_dump(mode="json"),
                now=now,
            )
            if replay is not None:
                # Re-read live task statuses on idempotent replay; never re-dispatch.
                replayed = SealBatchData.model_validate(replay)
                refreshed_tasks: list[SealBatchTaskItem] = []
                for t in replayed.tasks:
                    row = session.get(TaskModel, uuid.UUID(t.task_id))
                    refreshed_tasks.append(
                        SealBatchTaskItem(
                            doc_id=t.doc_id,
                            task_id=t.task_id,
                            status=TaskStatus(row.status) if row else t.status,
                        )
                    )
                return ServiceResult(
                    data=SealBatchData(
                        batch_id=replayed.batch_id,
                        status=BatchStatus(batch.status),
                        tasks=refreshed_tasks,
                    ),
                    sensitive=is_sensitive,
                    location=f"/api/v1/batches/{batch_id}",
                )

            _check_batch_not_expired(session, batch, now)

            if batch.status != BatchStatus.OPEN.value:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    f"Batch status {batch.status} cannot be sealed",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.BATCH,
                            ref_id=str(batch.id),
                            code=ErrorCode.TASK_STATE_CONFLICT,
                            retryable=False,
                        )
                    ],
                )

            # Hard sensitivity block before creating any tasks.
            if (
                batch.sensitivity_level == SensitivityLevel.SENSITIVE.value
                and req.route == ParseRoute.EXTERNAL
            ):
                self._audit_repo.append(
                    session,
                    request_id=req_uuid,
                    actor_id=actor_uuid,
                    action=AuditAction.ROUTE_DENIED.value,
                    resource_type="UPLOAD_BATCH",
                    resource_id=batch.id,
                    company_id=batch.company_id,
                    sensitivity_level=batch.sensitivity_level,
                    decision="DENIED",
                    reason_code=ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE.value,
                    context={"batch_id": str(batch.id), "route": req.route.value},
                )
                raise ApdContractError(
                    ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE,
                    "SENSITIVE batch cannot use EXTERNAL parse route",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.BATCH,
                            ref_id=str(batch.id),
                            code=ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE,
                            retryable=False,
                        )
                    ],
                )

            docs = session.execute(
                sa.select(DocumentModel)
                .where(DocumentModel.batch_id == batch.id)
                .order_by(DocumentModel.created_at.asc(), DocumentModel.id.asc())
            ).scalars().all()
            if not docs:
                raise ApdContractError(ErrorCode.UPLOAD_INCOMPLETE, "Batch contains no documents")

            manifest_entries: list[dict[str, Any]] = []
            for doc in docs:
                if doc.upload_status != DocumentUploadStatus.READY.value or doc.object_id is None:
                    raise ApdContractError(
                        ErrorCode.UPLOAD_INCOMPLETE,
                        f"Document {doc.client_ref} is not READY",
                        errors=[
                            ErrorItem(
                                scope=ErrorScope.DOCUMENT,
                                ref_id=str(doc.id),
                                code=ErrorCode.UPLOAD_INCOMPLETE,
                                retryable=True,
                            )
                        ],
                    )
                obj = session.get(ObjectModel, doc.object_id)
                if obj is None or obj.sha256 != doc.sha256 or obj.size_bytes != doc.size_bytes:
                    raise ApdContractError(
                        ErrorCode.UPLOAD_INCOMPLETE,
                        f"Document {doc.client_ref} object verification failed",
                    )
                manifest_entries.append(
                    {
                        "client_ref": doc.client_ref,
                        "doc_id": str(doc.id),
                        "sha256": bytes32_to_hex(doc.sha256),
                        "media_type": doc.media_type,
                        "size_bytes": doc.size_bytes,
                        "sensitivity_level": batch.sensitivity_level,
                    }
                )

            manifest_canonical = json.dumps(
                manifest_entries,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            batch.manifest_hash = hashlib.sha256(manifest_canonical).digest()
            batch.status = BatchStatus.SEALED.value
            batch.sealed_at = now

            parser_version = req.parser_version or default_parser_version_for_route(req.route)
            task_items: list[SealBatchTaskItem] = []

            for doc in docs:
                task_uuid = uuid.uuid4()
                task_id_str = str(task_uuid)
                snapshot_params = {
                    "doc_id": str(doc.id),
                    "batch_id": str(batch.id),
                    "route": req.route.value,
                    "parser_version": parser_version,
                    "source_hash": bytes32_to_hex(doc.sha256),
                    "object_id": str(doc.object_id),
                    "sensitivity_level": batch.sensitivity_level,
                }
                task_row = TaskModel(
                    id=task_uuid,
                    kind=TaskKind.PARSE.value,
                    company_id=batch.company_id,
                    created_by=actor_uuid,
                    status=TaskStatus.QUEUED.value,
                    stage=TaskStage.VALIDATE.value,
                    completed_units=0,
                    total_units=0,
                    revision=0,
                    attempt=0,
                    next_attempt_at=now,
                    cancel_requested=False,
                    errors=[],
                    snapshot=snapshot_params,
                )
                session.add(task_row)
                session.flush()

                init_evt = TaskEvent(
                    task_id=task_id_str,
                    id=1,
                    event=SseEventType.STAGE_CHANGED,
                    data=StageChangedEventData(
                        task_id=task_id_str,
                        revision=0,
                        status=TaskStatus.QUEUED,
                        stage=TaskStage.VALIDATE,
                        completed_units=0,
                        total_units=0,
                    ),
                )
                session.add(
                    TaskEventModel(
                        task_id=task_uuid,
                        seq=1,
                        event_type=init_evt.event.value,
                        payload=init_evt.data.model_dump(mode="json"),
                    )
                )
                session.add(
                    ParseJobModel(
                        task_id=task_uuid,
                        doc_id=doc.id,
                        route=req.route.value,
                        parser_version=parser_version,
                        source_hash=doc.sha256,
                    )
                )

                snap = TaskSnapshot(
                    task_id=task_id_str,
                    kind=TaskKind.PARSE,
                    status=TaskStatus.QUEUED,
                    stage=TaskStage.VALIDATE,
                    completed_units=0,
                    total_units=0,
                    revision=0,
                    last_event_id="1",
                )
                dispatched_items.append((snap, [init_evt]))
                task_items.append(
                    SealBatchTaskItem(
                        doc_id=str(doc.id),
                        task_id=task_id_str,
                        status=TaskStatus.QUEUED,
                    )
                )

            self._audit_repo.append(
                session,
                request_id=req_uuid,
                actor_id=actor_uuid,
                action=AuditAction.BATCH_SEALED.value,
                resource_type="UPLOAD_BATCH",
                resource_id=batch.id,
                company_id=batch.company_id,
                sensitivity_level=batch.sensitivity_level,
                decision="ALLOWED",
                context={
                    "batch_id": str(batch.id),
                    "route": req.route.value,
                    "parser_version": parser_version,
                    "task_count": len(task_items),
                },
            )

            data = SealBatchData(
                batch_id=str(batch.id),
                status=BatchStatus.SEALED,
                tasks=task_items,
            )
            self._idempotency_repo.complete(
                session,
                record_id=idem_id,
                resource_id=batch.id,
                response_status=202,
                response_ref=data.model_dump(mode="json"),
            )

        if self._outbox_dispatcher is not None:
            for snap, evts in dispatched_items:
                self._outbox_dispatcher.notify_committed(snap, evts)
                self._outbox_dispatcher.dispatch_task(snap.task_id, 0, queue="online")

        return ServiceResult(
            data=data,
            sensitive=is_sensitive,
            location=f"/api/v1/batches/{batch_id}",
        )

    # ------------------------------------------------------------------
    # 10. GET /documents/{doc_id}/parse
    # ------------------------------------------------------------------

    def get_document_parse(
        self,
        actor: ActorPrincipal,
        doc_id: str,
        *,
        task_id: str | None = None,
    ) -> ServiceResult[DocumentParseDetailData]:
        """Return parse task status, actual route (from artifact when present), and summary."""
        doc_uuid = _parse_uuid(doc_id, scope=ErrorScope.DOCUMENT, field="doc_id")
        target_task_uuid = (
            _parse_uuid(task_id, scope=ErrorScope.TASK, field="task_id") if task_id else None
        )

        with session_scope(self._session_factory) as session:
            doc = session.get(DocumentModel, doc_uuid)
            if doc is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Document not found")

            batch = session.get(UploadBatchModel, doc.batch_id)
            if batch is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Batch not found")

            require_authorized(
                actor,
                AccessContext(
                    permission=Permission.COMPANY_DATA_READ,
                    company_id=str(batch.company_id) if batch.company_id else None,
                    batch_id=str(batch.id),
                    uploaded_by=str(batch.uploaded_by),
                    sensitivity_level=SensitivityLevel(batch.sensitivity_level),
                    resource_id=str(doc.id),
                ),
            )

            job_stmt = sa.select(ParseJobModel).where(ParseJobModel.doc_id == doc.id)
            if target_task_uuid is not None:
                job_stmt = job_stmt.where(ParseJobModel.task_id == target_task_uuid)
            else:
                job_stmt = job_stmt.order_by(ParseJobModel.created_at.desc()).limit(1)

            job = session.execute(job_stmt).scalar_one_or_none()
            if job is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Parse job not found")

            task_row = session.get(TaskModel, job.task_id)
            if task_row is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Task not found")

            artifact = session.execute(
                sa.select(ParseArtifactModel).where(ParseArtifactModel.parse_task_id == job.task_id)
            ).scalar_one_or_none()

            if artifact is not None:
                effective_route = ParseRoute(artifact.route)
                effective_version = artifact.parser_version
                page_count: int | None = artifact.page_count
                failed_pages = [IRFailedPage.model_validate(fp) for fp in artifact.failed_pages]
                classifications = [
                    DocumentClassification.model_validate(cls_item)
                    for cls_item in artifact.classifications
                ]
            else:
                effective_route = ParseRoute(job.route)
                effective_version = job.parser_version
                page_count = doc.page_count
                failed_pages = []
                classifications = []

            return ServiceResult(
                data=DocumentParseDetailData(
                    task_id=str(job.task_id),
                    status=TaskStatus(task_row.status),
                    route=effective_route,
                    parser_version=effective_version,
                    page_count=page_count,
                    failed_pages=failed_pages,
                    classifications=classifications,
                ),
                sensitive=batch.sensitivity_level == SensitivityLevel.SENSITIVE.value,
            )

    # ------------------------------------------------------------------
    # 11. POST /documents/{doc_id}/parse-jobs
    # ------------------------------------------------------------------

    def trigger_parse_job(
        self,
        actor: ActorPrincipal,
        doc_id: str,
        req: TriggerParseJobRequest,
        *,
        idempotency_key: str,
        request_id: str,
    ) -> ServiceResult[TriggerParseJobData]:
        """Trigger a re-parse job on a sealed READY document after prior job reached terminal."""
        doc_uuid = _parse_uuid(doc_id, scope=ErrorScope.DOCUMENT, field="doc_id")
        actor_uuid = _parse_uuid(actor.user_id, field="user_id")
        req_uuid = _parse_uuid(request_id, field="request_id")
        now = datetime.now(UTC)

        dispatched: tuple[TaskSnapshot, list[TaskEvent]] | None = None

        with session_scope(self._session_factory) as session:
            doc = session.execute(
                sa.select(DocumentModel)
                .where(DocumentModel.id == doc_uuid)
                .with_for_update()
            ).scalar_one_or_none()
            if doc is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Document not found")

            batch = session.get(UploadBatchModel, doc.batch_id)
            if batch is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Batch not found")

            require_authorized(
                actor,
                AccessContext(
                    permission=Permission.PARSE_TRIGGER,
                    company_id=str(batch.company_id) if batch.company_id else None,
                    batch_id=str(batch.id),
                    uploaded_by=str(batch.uploaded_by),
                    sensitivity_level=SensitivityLevel(batch.sensitivity_level),
                    resource_id=str(doc.id),
                ),
            )
            is_sensitive = batch.sensitivity_level == SensitivityLevel.SENSITIVE.value

            idem_id, replay = self._begin_idempotency(
                session,
                actor=actor,
                method="POST",
                route=f"/api/v1/documents/{doc_id}/parse-jobs",
                idempotency_key=idempotency_key,
                payload_for_digest=req.model_dump(mode="json"),
                now=now,
            )
            if replay is not None:
                replayed = TriggerParseJobData.model_validate(replay)
                t_row = session.get(TaskModel, uuid.UUID(replayed.task_id))
                return ServiceResult(
                    data=TriggerParseJobData(
                        task_id=replayed.task_id,
                        status=TaskStatus(t_row.status) if t_row else replayed.status,
                    ),
                    sensitive=is_sensitive,
                    location=f"/api/v1/tasks/{replayed.task_id}",
                )

            if batch.status != BatchStatus.SEALED.value:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Batch must be SEALED before triggering parse jobs",
                )
            if doc.upload_status != DocumentUploadStatus.READY.value or doc.object_id is None:
                raise ApdContractError(
                    ErrorCode.UPLOAD_INCOMPLETE,
                    "Document is not READY for parsing",
                )

            if (
                batch.sensitivity_level == SensitivityLevel.SENSITIVE.value
                and req.route == ParseRoute.EXTERNAL
            ):
                self._audit_repo.append(
                    session,
                    request_id=req_uuid,
                    actor_id=actor_uuid,
                    action=AuditAction.ROUTE_DENIED.value,
                    resource_type="DOCUMENT",
                    resource_id=doc.id,
                    company_id=batch.company_id,
                    sensitivity_level=batch.sensitivity_level,
                    decision="DENIED",
                    reason_code=ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE.value,
                    context={"doc_id": str(doc.id), "route": req.route.value},
                )
                raise ApdContractError(
                    ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE,
                    "SENSITIVE document cannot use EXTERNAL parse route",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.DOCUMENT,
                            ref_id=str(doc.id),
                            code=ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE,
                            retryable=False,
                        )
                    ],
                )

            # Enforce single active business parse job per document.
            active_job = session.execute(
                sa.select(ParseJobModel)
                .join(TaskModel, TaskModel.id == ParseJobModel.task_id)
                .where(
                    ParseJobModel.doc_id == doc.id,
                    TaskModel.status.in_([TaskStatus.QUEUED.value, TaskStatus.RUNNING.value]),
                )
            ).scalar_one_or_none()
            if active_job is not None:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Document already has an active parse job",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.DOCUMENT,
                            ref_id=str(doc.id),
                            code=ErrorCode.TASK_STATE_CONFLICT,
                            retryable=True,
                        )
                    ],
                )

            supersedes_uuid: uuid.UUID | None = None
            if req.supersedes_task_id is not None:
                supersedes_uuid = _parse_uuid(
                    req.supersedes_task_id, scope=ErrorScope.TASK, field="supersedes_task_id"
                )
                prev_job = session.execute(
                    sa.select(ParseJobModel).where(
                        ParseJobModel.task_id == supersedes_uuid,
                        ParseJobModel.doc_id == doc.id,
                    )
                ).scalar_one_or_none()
                if prev_job is None:
                    raise ApdContractError(
                        ErrorCode.REQ_INVALID,
                        "supersedes_task_id does not belong to this document",
                    )

            parser_version = req.parser_version or default_parser_version_for_route(req.route)
            task_uuid = uuid.uuid4()
            task_id_str = str(task_uuid)

            task_row = TaskModel(
                id=task_uuid,
                kind=TaskKind.PARSE.value,
                company_id=batch.company_id,
                created_by=actor_uuid,
                status=TaskStatus.QUEUED.value,
                stage=TaskStage.VALIDATE.value,
                completed_units=0,
                total_units=0,
                revision=0,
                attempt=0,
                next_attempt_at=now,
                cancel_requested=False,
                errors=[],
                snapshot={
                    "doc_id": str(doc.id),
                    "batch_id": str(batch.id),
                    "route": req.route.value,
                    "parser_version": parser_version,
                    "source_hash": bytes32_to_hex(doc.sha256),
                    "object_id": str(doc.object_id),
                    "sensitivity_level": batch.sensitivity_level,
                    "supersedes_task_id": str(supersedes_uuid) if supersedes_uuid else None,
                },
            )
            session.add(task_row)
            session.flush()

            init_evt = TaskEvent(
                task_id=task_id_str,
                id=1,
                event=SseEventType.STAGE_CHANGED,
                data=StageChangedEventData(
                    task_id=task_id_str,
                    revision=0,
                    status=TaskStatus.QUEUED,
                    stage=TaskStage.VALIDATE,
                    completed_units=0,
                    total_units=0,
                ),
            )
            session.add(
                TaskEventModel(
                    task_id=task_uuid,
                    seq=1,
                    event_type=init_evt.event.value,
                    payload=init_evt.data.model_dump(mode="json"),
                )
            )
            session.add(
                ParseJobModel(
                    task_id=task_uuid,
                    doc_id=doc.id,
                    route=req.route.value,
                    parser_version=parser_version,
                    source_hash=doc.sha256,
                    supersedes_task_id=supersedes_uuid,
                )
            )

            snap = TaskSnapshot(
                task_id=task_id_str,
                kind=TaskKind.PARSE,
                status=TaskStatus.QUEUED,
                stage=TaskStage.VALIDATE,
                completed_units=0,
                total_units=0,
                revision=0,
                last_event_id="1",
            )
            dispatched = (snap, [init_evt])
            data = TriggerParseJobData(task_id=task_id_str, status=TaskStatus.QUEUED)
            self._idempotency_repo.complete(
                session,
                record_id=idem_id,
                resource_id=task_uuid,
                response_status=202,
                response_ref=data.model_dump(mode="json"),
            )

        if dispatched is not None and self._outbox_dispatcher is not None:
            self._outbox_dispatcher.notify_committed(dispatched[0], dispatched[1])
            self._outbox_dispatcher.dispatch_task(dispatched[0].task_id, 0, queue="online")

        return ServiceResult(
            data=data,
            sensitive=is_sensitive,
            location=f"/api/v1/tasks/{data.task_id}",
        )
