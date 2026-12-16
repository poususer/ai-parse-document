"""Transactional Wave 2 Dual Evaluation API service covering all 16 routes of API §5."""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session, sessionmaker

from apd.auth.dependencies import AuthContainer, AuthenticatedSubject, authorize_and_audit
from apd.auth.envelope import decode_signed_cursor, encode_signed_cursor, parse_iso_datetime
from apd.contracts import (
    ApdContractError,
    AuditAction,
    CoverageStrategy,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    EvalCoverage,
    EvalDatasetKind,
    EvalDatasetStatus,
    EvalSplit,
    GateMode,
    GateStatus,
    LlmEvalMode,
    ModelPurpose,
    ObjectPurpose,
    ObjectStore,
    ParserEvalMode,
    SensitivityLevel,
    SourceRef,
    SseEventType,
    StageChangedEventData,
    StorageBucket,
    TaskKind,
    TaskStage,
    TaskStatus,
    TemplateMode,
    TemplateStatus,
    resolve_sort_spec,
)
from apd.evaluation.dataset import EvalSampleSpec, freeze_eval_dataset
from apd.evaluation.gold_pdf import extract_gold_pdf_field_values, pair_gold_pdf_with_template
from apd.evaluation.runners import load_template_schema_and_source
from apd.evaluation.schemas import (
    CreateEvalDatasetRequest,
    CreateLlmEvalRunRequest,
    CreateParserEvalRunRequest,
    DeleteEvalSampleData,
    EvalDatasetSummary,
    EvalGoldManifest,
    EvalReleaseQueueItem,
    EvalSampleCreatedData,
    EvalSampleListItem,
    EvalSampleMetadataRequest,
    FreezeDatasetRequest,
    LlmEvalReportData,
    LlmEvalRunCreatedData,
    LlmEvalRunDetailData,
    LlmEvalRunListItem,
    LlmEvalScoreItem,
    LlmReportItemView,
    ParserEvalMetricItem,
    ParserEvalReportData,
    ParserEvalRunCreatedData,
    ParserEvalRunDetailData,
    ParserEvalRunListItem,
    ParserReportItemView,
    PatchEvalSampleRequest,
    ReleaseSampleData,
    ReleaseSampleRequest,
)
from apd.evaluation.service import _is_external_parser
from apd.policy import AccessContext, Permission, authorize, enforce_eval_judge_egress
from apd.storage import (
    AuditLogRepository,
    OutboxDispatcher,
    PostgresAdvisoryLockManager,
    PostgresTaskStore,
    RedisCoordinationStore,
    StorageSettings,
    build_eval_asset_key,
    bytes32_to_hex,
    hex_to_bytes32,
    session_scope,
    sha256_hex,
)
from apd.storage.models import (
    DocumentModel,
    EvalDatasetModel,
    EvalSampleModel,
    FormTemplateModel,
    LlmEvalRunModel,
    LlmEvalScoreModel,
    ModelCallModel,
    ObjectModel,
    ParserEvalMetricModel,
    ParserEvalRunModel,
    TaskEventModel,
    TaskModel,
    UploadBatchModel,
)
from apd.templates import LocalTemplateRegistry


@dataclass
class EvaluationContainer:
    """Dependency container attached to `app.state.evaluation_container`."""

    session_factory: sessionmaker[Session]
    object_store: ObjectStore
    task_store: PostgresTaskStore
    auth_container: AuthContainer
    storage_settings: StorageSettings
    redis_store: RedisCoordinationStore | None = None
    outbox_dispatcher: OutboxDispatcher | None = None
    external_parser_versions: set[str] = field(default_factory=set)
    allow_external_judge: bool | None = None

    def is_external_judge_allowed(self) -> bool:
        """Return effective global APD_ALLOW_EXTERNAL_JUDGE setting."""
        if self.allow_external_judge is not None:
            return bool(self.allow_external_judge)
        from apd.runtime.config import RuntimeSettings

        return bool(RuntimeSettings().allow_external_judge)

    @classmethod
    def build(
        cls,
        *,
        session_factory: sessionmaker[Session],
        object_store: ObjectStore,
        auth_container: AuthContainer,
        redis_store: RedisCoordinationStore | None = None,
        task_store: PostgresTaskStore | None = None,
        outbox_dispatcher: OutboxDispatcher | None = None,
        external_parser_versions: set[str] | None = None,
        allow_external_judge: bool | None = None,
    ) -> EvaluationContainer:
        return cls(
            session_factory=session_factory,
            object_store=object_store,
            task_store=task_store or PostgresTaskStore(session_factory),
            auth_container=auth_container,
            storage_settings=auth_container.storage_settings,
            redis_store=redis_store,
            outbox_dispatcher=outbox_dispatcher,
            external_parser_versions=external_parser_versions or set(),
            allow_external_judge=allow_external_judge,
        )


def _parse_uuid(value: str, *, field_name: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            f"{field_name} must be a valid UUID",
            errors=[
                ErrorItem(
                    scope=ErrorScope.REQUEST,
                    ref_id=field_name,
                    code=ErrorCode.REQ_INVALID,
                    retryable=False,
                )
            ],
        ) from exc


def _validate_limit(limit: int) -> None:
    if limit < 1 or limit > 100:
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            "limit must be between 1 and 100",
        )


def _resolve_uploaded_input_media_type(
    data: bytes,
    filename: str | None,
    media_type: str | None,
) -> str:
    if not data:
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            "Uploaded input/redacted file must not be empty",
        )
    mt = (media_type or "").split(";", 1)[0].strip().lower()
    fname = (filename or "").lower()
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if mt in {"application/pdf", "image/png", "image/jpeg", "image/jpg"} or fname.endswith(
        (".pdf", ".png", ".jpg", ".jpeg")
    ):
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            "Uploaded binary file failed magic-header validation",
        )
    if mt == "application/json" or fname.endswith(".json"):
        try:
            json.loads(data.decode("utf-8"))
        except Exception as exc:
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                f"Uploaded JSON input is invalid: {exc}",
            ) from exc
        return "application/json"
    if mt in {"", "text/plain", "application/octet-stream"} or fname.endswith(".txt"):
        try:
            data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                "Unsupported binary input media type (expected PDF/PNG/JPEG/JSON/TXT)",
            ) from exc
        return "text/plain"
    raise ApdContractError(
        ErrorCode.REQ_INVALID,
        f"Unsupported uploaded input media type: {mt!r}",
    )


def _resolve_redacted_flag(
    *,
    explicit_flag: bool | None,
    tags: dict[str, Any],
    redacted_file_uploaded: bool,
) -> bool:
    if redacted_file_uploaded and explicit_flag is False:
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            "redacted_file upload conflicts with redacted_copy=false",
        )
    if explicit_flag is not None:
        return bool(explicit_flag)
    if "redacted_copy" in tags:
        return bool(tags.get("redacted_copy"))
    return redacted_file_uploaded


def _compute_sample_release_meta(
    tags: dict[str, Any] | None,
    release_audit_id: uuid.UUID | None,
) -> tuple[bool, bool, str | None, str]:
    raw_tags = tags or {}
    has_gold_pdf = bool(raw_tags.get("_has_gold_pdf"))
    redacted_copy = bool(raw_tags.get("redacted_copy"))
    raw_dec = raw_tags.get("release_decision")
    release_decision = str(raw_dec) if isinstance(raw_dec, str) else None
    if not redacted_copy:
        release_status = "NOT_REQUIRED"
    elif release_audit_id is not None and release_decision == "APPROVE":
        release_status = "APPROVED"
    elif release_decision == "REJECT":
        release_status = "REJECTED"
    else:
        release_status = "PENDING"
    return has_gold_pdf, redacted_copy, release_decision, release_status


def _public_sample_tags(tags: dict[str, Any] | None) -> dict[str, Any]:
    return {k: v for k, v in (tags or {}).items() if not k.startswith("_")}


def _compute_sample_hash_hex(
    *,
    sample_ref: str,
    split: EvalSplit,
    in_obj_sha: str,
    gold_sha: str,
    gold_pdf_sha: str | None,
    template_id: str | None,
) -> str:
    return hashlib.sha256(
        json.dumps(
            {
                "sample_ref": sample_ref,
                "split": split.value,
                "input_sha256": in_obj_sha,
                "gold_sha256": gold_sha,
                "gold_pdf_sha256": gold_pdf_sha,
                "template_id": template_id,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()


def _store_sample_asset(
    object_store: ObjectStore,
    *,
    dataset_id: str,
    sample_id: str,
    kind: str,
    data: bytes,
    media_type: str,
    sensitivity_level: SensitivityLevel,
    purpose: ObjectPurpose,
) -> SourceRef:
    obj_id = str(uuid.uuid4())
    digest = sha256_hex(data)
    ref = SourceRef(
        object_id=obj_id,
        version_id="v1",
        sha256=digest,
        media_type=media_type,
        sensitivity_level=sensitivity_level,
        size_bytes=len(data),
    )
    put_kwargs: dict[str, Any] = {}
    if hasattr(object_store, "ensure_buckets"):
        put_kwargs = {
            "bucket": StorageBucket.EVAL_ASSETS,
            "object_key": build_eval_asset_key(
                dataset_id=dataset_id,
                sample_id=sample_id,
                kind=kind,
                sha256=digest,
            ),
            "purpose": purpose,
        }
    return object_store.put_verified(ref, data, expected_sha256=digest, **put_kwargs)


def _paginate_memory_items[T](
    *,
    items: list[T],
    path: str,
    sort_param: str | None,
    cursor: str | None,
    limit: int,
    filters: dict[str, Any],
    hmac_key: str,
    subject: AuthenticatedSubject,
    key_extractor: Any,
) -> tuple[list[T], dict[str, Any]]:
    _validate_limit(limit)
    sort_field, descending = resolve_sort_spec(path, sort_param)

    cursor_tuple: list[Any] | None = None
    if cursor:
        cursor_tuple = decode_signed_cursor(
            cursor,
            secret=hmac_key,
            user_id=str(subject.user_uuid),
            permission_fingerprint=subject.permission_fingerprint,
            filters=filters,
            sort_field=sort_field,
            descending=descending,
        )

    def _sort_key(item: T) -> tuple[Any, ...]:
        primary, tie = key_extractor(item, sort_field)
        is_null = primary is None
        if descending and primary is not None:
            if isinstance(primary, (int, float)):
                primary_ord: Any = -primary
            else:
                primary_ord = tuple(-ord(c) for c in str(primary))
        else:
            primary_ord = primary if primary is not None else ""
        if descending:
            tie_ord: Any = tuple(-ord(c) for c in str(tie))
        else:
            tie_ord = str(tie)
        return (is_null, primary_ord, tie_ord)

    ordered = sorted(items, key=_sort_key)

    if cursor_tuple is not None:
        if len(cursor_tuple) != 2:
            raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid pagination cursor")
        last_primary, last_tie = cursor_tuple
        filtered_out: list[T] = []
        passed_cursor = False
        for item in ordered:
            cur_primary, cur_tie = key_extractor(item, sort_field)
            if passed_cursor:
                filtered_out.append(item)
                continue
            if cur_primary == last_primary and str(cur_tie) == str(last_tie):
                passed_cursor = True
        if not passed_cursor:
            # Fallback if cursor tuple not found: compare directly using sort order
            dummy_tuple = (
                last_primary is None,
                (
                    -last_primary
                    if descending and isinstance(last_primary, (int, float))
                    else (
                        tuple(-ord(c) for c in str(last_primary))
                        if descending and last_primary is not None
                        else (last_primary if last_primary is not None else "")
                    )
                ),
                tuple(-ord(c) for c in str(last_tie)) if descending else str(last_tie),
            )
            ordered = [it for it in ordered if _sort_key(it) > dummy_tuple]
        else:
            ordered = filtered_out

    page = ordered[:limit]
    has_more = len(ordered) > limit
    next_cursor: str | None = None
    if has_more and page:
        last_p, last_t = key_extractor(page[-1], sort_field)
        next_cursor = encode_signed_cursor(
            secret=hmac_key,
            user_id=str(subject.user_uuid),
            permission_fingerprint=subject.permission_fingerprint,
            filters=filters,
            sort_field=sort_field,
            descending=descending,
            last_values=[last_p, str(last_t)],
        )
    return page, {"next_cursor": next_cursor, "has_more": has_more, "limit": limit}


class EvaluationApiService:
    """Implements all 16 Wave 2 routes under `/api/v1/eval/*`."""

    def __init__(self, container: EvaluationContainer) -> None:
        self._container = container
        self._auth = container.auth_container
        self._lock = PostgresAdvisoryLockManager()
        self._audit = AuditLogRepository(self._lock)

    # ------------------------------------------------------------------
    # §5.1.1 POST /eval/datasets
    # ------------------------------------------------------------------

    def create_dataset(
        self,
        *,
        request_id: uuid.UUID,
        subject: AuthenticatedSubject,
        payload: CreateEvalDatasetRequest,
        idempotency_key: str | None,
        actual_path: str,
    ) -> EvalDatasetSummary:
        idem_key = self._auth.idempotency_service.require_key(idempotency_key)
        req_digest = self._auth.idempotency_service.compute_request_digest(
            payload=payload.model_dump(mode="json")
        )
        with session_scope(self._container.session_factory) as session:
            authorize_and_audit(
                session,
                container=self._auth,
                request_id=request_id,
                subject=subject,
                context=AccessContext(permission=Permission.EVAL_MANAGE),
                audit_action="EVAL_DATASET_CREATE",
                resource_type="EVAL_DATASET",
            )
            idem = self._auth.idempotency_service.begin_or_replay(
                session,
                user_id=subject.user_uuid,
                method="POST",
                actual_path=actual_path,
                idempotency_key=idem_key,
                request_digest=req_digest,
            )
            if idem.outcome == "REPLAY":
                ds_id = idem.resource_id
                row = session.get(EvalDatasetModel, ds_id) if ds_id else None
                if row is not None:
                    cnt = int(
                        session.execute(
                            sa.select(sa.func.count(EvalSampleModel.id)).where(
                                EvalSampleModel.dataset_id == row.id
                            )
                        ).scalar_one()
                    )
                    return EvalDatasetSummary(
                        dataset_id=str(row.id),
                        dataset_key=row.dataset_key,
                        version_no=row.version_no,
                        kind=EvalDatasetKind(row.kind),
                        status=EvalDatasetStatus(row.status),
                        sample_count=cnt,
                        manifest_hash=(
                            bytes32_to_hex(row.manifest_hash) if row.manifest_hash else None
                        ),
                        frozen_at=row.frozen_at,
                        created_at=row.created_at,
                    )
                return EvalDatasetSummary.model_validate(idem.response_ref)

            self._lock.xact_lock(session, f"eval_dataset:{payload.dataset_key}")
            max_ver = int(
                session.execute(
                    sa.select(sa.func.coalesce(sa.func.max(EvalDatasetModel.version_no), 0)).where(
                        EvalDatasetModel.dataset_key == payload.dataset_key
                    )
                ).scalar_one()
            )
            ds = EvalDatasetModel(
                dataset_key=payload.dataset_key,
                version_no=max_ver + 1,
                kind=payload.kind.value,
                status=EvalDatasetStatus.DRAFT.value,
                manifest_hash=None,
                created_by=subject.user_uuid,
            )
            session.add(ds)
            session.flush()

            summary = EvalDatasetSummary(
                dataset_id=str(ds.id),
                dataset_key=ds.dataset_key,
                version_no=ds.version_no,
                kind=EvalDatasetKind(ds.kind),
                status=EvalDatasetStatus(ds.status),
                sample_count=0,
                manifest_hash=None,
                frozen_at=None,
                created_at=ds.created_at,
            )
            self._audit.append(
                session,
                request_id=request_id,
                actor_id=subject.user_uuid,
                action="EVAL_DATASET_CREATED",
                resource_type="EVAL_DATASET",
                resource_id=ds.id,
                decision="ALLOW",
                context={"dataset_key": ds.dataset_key, "version_no": ds.version_no},
            )
            self._auth.idempotency_service.complete(
                session,
                record_id=idem.record_id,
                resource_id=ds.id,
                response_status=201,
                response_ref=summary.model_dump(mode="json"),
            )
            return summary

    # ------------------------------------------------------------------
    # §5.1.2 GET /eval/datasets
    # ------------------------------------------------------------------

    def list_datasets(
        self,
        *,
        request_id: uuid.UUID,
        subject: AuthenticatedSubject,
        kind: str | None = None,
        status: str | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
        sort: str | None = None,
        cursor: str | None = None,
        limit: int = 20,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        _validate_limit(limit)
        sort_field, descending = resolve_sort_spec("/eval/datasets", sort)
        dt_from = parse_iso_datetime(created_from, param_name="created_from")
        dt_to = parse_iso_datetime(created_to, param_name="created_to")
        if kind is not None:
            try:
                EvalDatasetKind(kind)
            except ValueError as exc:
                raise ApdContractError(ErrorCode.REQ_INVALID, f"Invalid kind {kind!r}") from exc
        if status is not None:
            try:
                EvalDatasetStatus(status)
            except ValueError as exc:
                raise ApdContractError(ErrorCode.REQ_INVALID, f"Invalid status {status!r}") from exc

        filters: dict[str, Any] = {
            "kind": kind,
            "status": status,
            "created_from": dt_from.isoformat() if dt_from else None,
            "created_to": dt_to.isoformat() if dt_to else None,
        }
        cursor_tuple: list[Any] | None = None
        if cursor:
            cursor_tuple = decode_signed_cursor(
                cursor,
                secret=self._container.storage_settings.hmac_key,
                user_id=str(subject.user_uuid),
                permission_fingerprint=subject.permission_fingerprint,
                filters=filters,
                sort_field=sort_field,
                descending=descending,
            )

        with session_scope(self._container.session_factory) as session:
            authorize_and_audit(
                session,
                container=self._auth,
                request_id=request_id,
                subject=subject,
                context=AccessContext(permission=Permission.EVAL_MANAGE),
                audit_action="EVAL_DATASET_LIST",
                resource_type="EVAL_DATASET",
            )
            stmt = sa.select(EvalDatasetModel)
            if kind is not None:
                stmt = stmt.where(EvalDatasetModel.kind == kind)
            if status is not None:
                stmt = stmt.where(EvalDatasetModel.status == status)
            if dt_from is not None:
                stmt = stmt.where(EvalDatasetModel.created_at >= dt_from)
            if dt_to is not None:
                stmt = stmt.where(EvalDatasetModel.created_at < dt_to)

            col_map: dict[str, Any] = {
                "created_at": EvalDatasetModel.created_at,
                "dataset_key": EvalDatasetModel.dataset_key,
                "version_no": EvalDatasetModel.version_no,
            }
            primary_col = col_map[sort_field]
            if cursor_tuple is not None:
                if len(cursor_tuple) != 2:
                    raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid cursor tuple")
                raw_p, raw_t = cursor_tuple
                last_p: Any = (
                    datetime.fromisoformat(str(raw_p))
                    if sort_field == "created_at"
                    else (int(raw_p) if sort_field == "version_no" else str(raw_p))
                )
                last_t = _parse_uuid(str(raw_t), field_name="cursor_id")
                if descending:
                    stmt = stmt.where(
                        sa.or_(
                            primary_col < last_p,
                            sa.and_(primary_col == last_p, EvalDatasetModel.id < last_t),
                        )
                    )
                else:
                    stmt = stmt.where(
                        sa.or_(
                            primary_col > last_p,
                            sa.and_(primary_col == last_p, EvalDatasetModel.id > last_t),
                        )
                    )

            stmt = stmt.order_by(
                primary_col.desc() if descending else primary_col.asc(),
                EvalDatasetModel.id.desc() if descending else EvalDatasetModel.id.asc(),
            ).limit(limit + 1)
            rows = list(session.execute(stmt).scalars().all())
            has_more = len(rows) > limit
            page_rows = rows[:limit]

            ds_ids = [r.id for r in page_rows]
            counts: dict[uuid.UUID, int] = {}
            if ds_ids:
                cnt_rows = session.execute(
                    sa.select(EvalSampleModel.dataset_id, sa.func.count(EvalSampleModel.id))
                    .where(EvalSampleModel.dataset_id.in_(ds_ids))
                    .group_by(EvalSampleModel.dataset_id)
                ).all()
                counts = {did: int(cnt) for did, cnt in cnt_rows}

            items = [
                EvalDatasetSummary(
                    dataset_id=str(r.id),
                    dataset_key=r.dataset_key,
                    version_no=r.version_no,
                    kind=EvalDatasetKind(r.kind),
                    status=EvalDatasetStatus(r.status),
                    sample_count=counts.get(r.id, 0),
                    manifest_hash=bytes32_to_hex(r.manifest_hash) if r.manifest_hash else None,
                    frozen_at=r.frozen_at,
                    created_at=r.created_at,
                ).model_dump(mode="json")
                for r in page_rows
            ]

            next_cursor: str | None = None
            if has_more and page_rows:
                last_row = page_rows[-1]
                last_val: Any = (
                    last_row.created_at.isoformat()
                    if sort_field == "created_at"
                    else (
                        last_row.version_no
                        if sort_field == "version_no"
                        else last_row.dataset_key
                    )
                )
                next_cursor = encode_signed_cursor(
                    secret=self._container.storage_settings.hmac_key,
                    user_id=str(subject.user_uuid),
                    permission_fingerprint=subject.permission_fingerprint,
                    filters=filters,
                    sort_field=sort_field,
                    descending=descending,
                    last_values=[last_val, str(last_row.id)],
                )
            return items, {"next_cursor": next_cursor, "has_more": has_more, "limit": limit}

    # ------------------------------------------------------------------
    # §5.1.3 POST /eval/datasets/{dataset_id}/samples (+ PUT / PATCH / DELETE / queue)
    # ------------------------------------------------------------------

    def _prepare_gold_assets(
        self,
        *,
        dataset_id: str,
        sample_id: str,
        effective_sens: SensitivityLevel,
        tpl_schema: Any,
        gold_bytes: bytes | None,
        gold_pdf_bytes: bytes | None,
        existing_gold_sha: str = "",
        existing_gold_pdf_sha: str | None = None,
    ) -> tuple[uuid.UUID | None, str, bool, str | None]:
        existing_gold: EvalGoldManifest | None = None
        if gold_bytes is not None:
            try:
                parsed_gold = json.loads(gold_bytes.decode("utf-8"))
                existing_gold = EvalGoldManifest.model_validate(parsed_gold)
            except Exception as exc:
                raise ApdContractError(
                    ErrorCode.EVAL_DATASET_INVALID,
                    f"Invalid gold JSON payload: {exc}",
                ) from exc

        gold_pdf_sha: str | None = existing_gold_pdf_sha
        gold_pdf_obj_id: str | None = None
        has_gold_pdf = False
        paired_manifest: EvalGoldManifest | None
        if gold_pdf_bytes is not None:
            pdf_fields = extract_gold_pdf_field_values(gold_pdf_bytes)
            stored_pdf = _store_sample_asset(
                self._container.object_store,
                dataset_id=dataset_id,
                sample_id=sample_id,
                kind="gold_pdf",
                data=gold_pdf_bytes,
                media_type="application/pdf",
                sensitivity_level=effective_sens,
                purpose=ObjectPurpose.EVAL_GOLD,
            )
            gold_pdf_obj_id = stored_pdf.object_id
            gold_pdf_sha = stored_pdf.sha256
            has_gold_pdf = True
            paired_manifest = pair_gold_pdf_with_template(pdf_fields, tpl_schema, existing_gold)
            paired_manifest = paired_manifest.model_copy(
                update={
                    "gold_pdf_object_id": gold_pdf_obj_id,
                    "gold_pdf_sha256": gold_pdf_sha,
                }
            )
        else:
            paired_manifest = existing_gold

        gold_obj_uuid: uuid.UUID | None = None
        gold_sha = existing_gold_sha
        if paired_manifest is not None:
            gold_manifest_bytes = paired_manifest.model_dump_json().encode("utf-8")
            stored_gold = _store_sample_asset(
                self._container.object_store,
                dataset_id=dataset_id,
                sample_id=sample_id,
                kind="gold",
                data=gold_manifest_bytes,
                media_type="application/json",
                sensitivity_level=effective_sens,
                purpose=ObjectPurpose.EVAL_GOLD,
            )
            gold_obj_uuid = uuid.UUID(stored_gold.object_id)
            gold_sha = stored_gold.sha256
        return gold_obj_uuid, gold_sha, has_gold_pdf, gold_pdf_sha

    def _validate_sample_inputs(
        self,
        session: Session,
        *,
        request_id: uuid.UUID,
        subject: AuthenticatedSubject,
        ds_kind: EvalDatasetKind,
        metadata: EvalSampleMetadataRequest,
        gold_bytes: bytes | None,
        gold_pdf_bytes: bytes | None,
        input_file_bytes: bytes | None,
        input_filename: str | None,
        input_media_type: str | None,
        redacted_file_uploaded: bool,
        require_gold_if_golden: bool = True,
    ) -> tuple[
        uuid.UUID | None,
        uuid.UUID | None,
        str,
        list[dict[str, Any]],
        SensitivityLevel,
        uuid.UUID | None,
        Any,
        bool,
        str | None,
    ]:
        if (
            metadata.batch_id is None
            and metadata.input_object_id is None
            and input_file_bytes is None
        ):
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                "Sample requires batch_id, input_object_id, or uploaded input/redacted file",
            )

        uploaded_mt: str | None = None
        if input_file_bytes is not None:
            uploaded_mt = _resolve_uploaded_input_media_type(
                input_file_bytes, input_filename, input_media_type
            )

        is_redacted = _resolve_redacted_flag(
            explicit_flag=metadata.redacted_copy,
            tags=metadata.tags,
            redacted_file_uploaded=redacted_file_uploaded,
        )

        batch_uuid: uuid.UUID | None = None
        batch_sens: SensitivityLevel | None = None
        input_obj_uuid: uuid.UUID | None = None
        batch_doc_manifest: list[dict[str, Any]] = []

        if metadata.batch_id is not None:
            batch_uuid = _parse_uuid(metadata.batch_id, field_name="batch_id")
            batch = session.get(UploadBatchModel, batch_uuid)
            if batch is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Batch not found")
            if batch.status != "SEALED":
                raise ApdContractError(
                    ErrorCode.EVAL_DATASET_INVALID,
                    "Source batch must be SEALED before adding to evaluation dataset",
                )
            batch_sens = SensitivityLevel(batch.sensitivity_level)
            if (
                batch_sens == SensitivityLevel.SENSITIVE
                and batch.company_id is not None
                and batch.uploaded_by != subject.user_uuid
            ):
                authorize_and_audit(
                    session,
                    container=self._auth,
                    request_id=request_id,
                    subject=subject,
                    context=AccessContext(
                        permission=Permission.COMPANY_DATA_READ,
                        company_id=str(batch.company_id),
                        batch_id=str(batch.id),
                        uploaded_by=str(batch.uploaded_by),
                        sensitivity_level=batch_sens,
                        resource_id=str(batch.id),
                    ),
                    audit_action="EVAL_SAMPLE_SOURCE_READ",
                    resource_type="UPLOAD_BATCH",
                    resource_uuid=batch.id,
                    company_uuid=batch.company_id,
                    sensitivity_level=batch_sens,
                )
            docs = session.execute(
                sa.select(DocumentModel, ObjectModel)
                .join(ObjectModel, DocumentModel.object_id == ObjectModel.id)
                .where(
                    DocumentModel.batch_id == batch.id,
                    DocumentModel.upload_status == "READY",
                )
                .order_by(DocumentModel.created_at.asc(), DocumentModel.id.asc())
            ).all()
            if not docs:
                raise ApdContractError(
                    ErrorCode.EVAL_DATASET_INVALID,
                    "Batch contains no READY documents",
                )
            for doc, obj in docs:
                batch_doc_manifest.append(
                    {
                        "doc_id": str(doc.id),
                        "object_id": str(obj.id),
                        "version_id": obj.version_id,
                        "sha256": bytes32_to_hex(obj.sha256),
                        "media_type": obj.media_type,
                        "sensitivity_level": obj.sensitivity_level,
                    }
                )
            if len(docs) == 1 and metadata.input_object_id is None and input_file_bytes is None:
                input_obj_uuid = docs[0][1].id

        in_obj_sha = ""
        in_obj_sens = SensitivityLevel.NON_SENSITIVE
        if input_file_bytes is not None:
            # Uploaded sample/redacted file sets NON_SENSITIVE unless marked SENSITIVE.
            declared_tag_sens = metadata.tags.get("sensitivity_level")
            if is_redacted and declared_tag_sens == SensitivityLevel.SENSITIVE.value:
                raise ApdContractError(
                    ErrorCode.EVAL_DATASET_INVALID,
                    "redacted_copy sample cannot carry sensitivity_level=SENSITIVE",
                )
            effective_sens = (
                SensitivityLevel.SENSITIVE
                if (not is_redacted and declared_tag_sens == SensitivityLevel.SENSITIVE.value)
                else SensitivityLevel.NON_SENSITIVE
            )
            in_obj_sha = sha256_hex(input_file_bytes)
        else:
            if metadata.input_object_id is not None:
                input_obj_uuid = _parse_uuid(
                    metadata.input_object_id, field_name="input_object_id"
                )
                in_obj = session.get(ObjectModel, input_obj_uuid)
                if in_obj is None:
                    raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Input object not found")
                in_obj_sens = SensitivityLevel(in_obj.sensitivity_level)
                in_obj_sha = bytes32_to_hex(in_obj.sha256)
            elif input_obj_uuid is not None:
                in_obj = session.get(ObjectModel, input_obj_uuid)
                assert in_obj is not None
                in_obj_sens = SensitivityLevel(in_obj.sensitivity_level)
                in_obj_sha = bytes32_to_hex(in_obj.sha256)
            else:
                in_obj_sens = (
                    SensitivityLevel.SENSITIVE
                    if any(
                        d["sensitivity_level"] == SensitivityLevel.SENSITIVE.value
                        for d in batch_doc_manifest
                    )
                    else SensitivityLevel.NON_SENSITIVE
                )

            effective_sens = (
                SensitivityLevel.SENSITIVE
                if (
                    batch_sens == SensitivityLevel.SENSITIVE
                    or in_obj_sens == SensitivityLevel.SENSITIVE
                    or any(
                        d["sensitivity_level"] == SensitivityLevel.SENSITIVE.value
                        for d in batch_doc_manifest
                    )
                )
                else SensitivityLevel.NON_SENSITIVE
            )
            declared_tag_sens = metadata.tags.get("sensitivity_level")
            if (
                declared_tag_sens == SensitivityLevel.NON_SENSITIVE.value
                and effective_sens == SensitivityLevel.SENSITIVE
            ):
                raise ApdContractError(
                    ErrorCode.EVAL_DATASET_INVALID,
                    "Sample cannot downgrade sensitivity below source batch/object",
                )
            if is_redacted and effective_sens == SensitivityLevel.SENSITIVE:
                raise ApdContractError(
                    ErrorCode.EVAL_DATASET_INVALID,
                    "Cannot mark a raw SENSITIVE source as redacted_copy "
                    "without uploading a redacted_file",
                )

        tpl_uuid: uuid.UUID | None = None
        tpl_schema = None
        if metadata.template_id is not None:
            tpl_uuid = _parse_uuid(metadata.template_id, field_name="template_id")
            tpl_schema, _ = load_template_schema_and_source(
                session,
                self._container.object_store,
                tpl_uuid,
                LocalTemplateRegistry(self._container.object_store),
            )

        if (
            require_gold_if_golden
            and ds_kind == EvalDatasetKind.GOLDEN
            and gold_bytes is None
            and gold_pdf_bytes is None
        ):
            raise ApdContractError(
                ErrorCode.EVAL_DATASET_INVALID,
                "GOLDEN dataset sample requires gold JSON or gold_pdf attachment",
            )

        return (
            batch_uuid,
            input_obj_uuid,
            in_obj_sha,
            batch_doc_manifest,
            effective_sens,
            tpl_uuid,
            tpl_schema,
            is_redacted,
            uploaded_mt,
        )

    def add_sample(
        self,
        *,
        request_id: uuid.UUID,
        subject: AuthenticatedSubject,
        dataset_id: str,
        metadata: EvalSampleMetadataRequest,
        gold_bytes: bytes | None,
        gold_pdf_bytes: bytes | None,
        idempotency_key: str | None,
        actual_path: str,
        input_file_bytes: bytes | None = None,
        input_filename: str | None = None,
        input_media_type: str | None = None,
        redacted_file_uploaded: bool = False,
    ) -> EvalSampleCreatedData:
        idem_key = self._auth.idempotency_service.require_key(idempotency_key)
        ds_uuid = _parse_uuid(dataset_id, field_name="dataset_id")
        req_digest = self._auth.idempotency_service.compute_request_digest(
            payload=metadata.model_dump(mode="json"),
            extra={
                "gold_sha256": sha256_hex(gold_bytes) if gold_bytes is not None else None,
                "gold_pdf_sha256": (
                    sha256_hex(gold_pdf_bytes) if gold_pdf_bytes is not None else None
                ),
                "input_file_sha256": (
                    sha256_hex(input_file_bytes) if input_file_bytes is not None else None
                ),
                "redacted_file_uploaded": redacted_file_uploaded,
            },
        )

        # Phase 1: Validate auth, idempotency, dataset state, batch, template, and sensitivity.
        with session_scope(self._container.session_factory) as session:
            authorize_and_audit(
                session,
                container=self._auth,
                request_id=request_id,
                subject=subject,
                context=AccessContext(permission=Permission.EVAL_MANAGE),
                audit_action="EVAL_SAMPLE_ADD",
                resource_type="EVAL_DATASET",
                resource_uuid=ds_uuid,
            )
            idem = self._auth.idempotency_service.begin_or_replay(
                session,
                user_id=subject.user_uuid,
                method="POST",
                actual_path=actual_path,
                idempotency_key=idem_key,
                request_digest=req_digest,
            )
            if idem.outcome == "REPLAY":
                return EvalSampleCreatedData.model_validate(idem.response_ref)

            ds = session.execute(
                sa.select(EvalDatasetModel)
                .where(EvalDatasetModel.id == ds_uuid)
                .with_for_update()
            ).scalar_one_or_none()
            if ds is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Dataset not found")
            if ds.status != EvalDatasetStatus.DRAFT.value:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Frozen dataset is immutable; cannot add samples",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.REQUEST,
                            ref_id=dataset_id,
                            code=ErrorCode.TASK_STATE_CONFLICT,
                            retryable=False,
                        )
                    ],
                )

            dup = session.execute(
                sa.select(EvalSampleModel.id).where(
                    EvalSampleModel.dataset_id == ds_uuid,
                    EvalSampleModel.sample_ref == metadata.sample_ref,
                )
            ).scalar_one_or_none()
            if dup is not None:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    f"Duplicate sample_ref {metadata.sample_ref!r} in dataset",
                )

            (
                batch_uuid,
                input_obj_uuid,
                in_obj_sha,
                batch_doc_manifest,
                effective_sens,
                tpl_uuid,
                tpl_schema,
                is_redacted,
                uploaded_mt,
            ) = self._validate_sample_inputs(
                session,
                request_id=request_id,
                subject=subject,
                ds_kind=EvalDatasetKind(ds.kind),
                metadata=metadata,
                gold_bytes=gold_bytes,
                gold_pdf_bytes=gold_pdf_bytes,
                input_file_bytes=input_file_bytes,
                input_filename=input_filename,
                input_media_type=input_media_type,
                redacted_file_uploaded=redacted_file_uploaded,
                require_gold_if_golden=True,
            )
            idem_record_id = idem.record_id

        # Phase 2: Store uploaded input/gold assets in MinIO outside DB transaction.
        sample_uuid = uuid.uuid4()
        sample_id_str = str(sample_uuid)

        if input_file_bytes is not None:
            assert uploaded_mt is not None
            stored_in = _store_sample_asset(
                self._container.object_store,
                dataset_id=dataset_id,
                sample_id=sample_id_str,
                kind="input",
                data=input_file_bytes,
                media_type=uploaded_mt,
                sensitivity_level=effective_sens,
                purpose=ObjectPurpose.EVAL_INPUT,
            )
            input_obj_uuid = uuid.UUID(stored_in.object_id)
            in_obj_sha = stored_in.sha256
        elif input_obj_uuid is None:
            manifest_bytes = json.dumps(
                {"documents": batch_doc_manifest},
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            stored_in = _store_sample_asset(
                self._container.object_store,
                dataset_id=dataset_id,
                sample_id=sample_id_str,
                kind="input",
                data=manifest_bytes,
                media_type="application/json",
                sensitivity_level=effective_sens,
                purpose=ObjectPurpose.EVAL_INPUT,
            )
            input_obj_uuid = uuid.UUID(stored_in.object_id)
            in_obj_sha = stored_in.sha256

        gold_obj_uuid, gold_sha, has_gold_pdf, gold_pdf_sha = self._prepare_gold_assets(
            dataset_id=dataset_id,
            sample_id=sample_id_str,
            effective_sens=effective_sens,
            tpl_schema=tpl_schema,
            gold_bytes=gold_bytes,
            gold_pdf_bytes=gold_pdf_bytes,
        )

        sample_hash_hex = _compute_sample_hash_hex(
            sample_ref=metadata.sample_ref,
            split=metadata.split,
            in_obj_sha=in_obj_sha,
            gold_sha=gold_sha,
            gold_pdf_sha=gold_pdf_sha,
            template_id=metadata.template_id,
        )

        tags_to_store = dict(metadata.tags)
        if is_redacted:
            tags_to_store["redacted_copy"] = True
        tags_to_store["_author_id"] = str(subject.user_uuid)
        if has_gold_pdf:
            tags_to_store["_has_gold_pdf"] = True

        # Phase 3: Persist EvalSampleModel and complete idempotency.
        with session_scope(self._container.session_factory) as session:
            ds_locked = session.execute(
                sa.select(EvalDatasetModel)
                .where(EvalDatasetModel.id == ds_uuid)
                .with_for_update()
            ).scalar_one()
            if ds_locked.status != EvalDatasetStatus.DRAFT.value:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Dataset was frozen concurrently",
                )

            sample_row = EvalSampleModel(
                id=sample_uuid,
                dataset_id=ds_uuid,
                sample_ref=metadata.sample_ref,
                sensitivity_level=effective_sens.value,
                split=metadata.split.value,
                input_object_id=input_obj_uuid,
                gold_object_id=gold_obj_uuid,
                template_id=tpl_uuid,
                batch_id=batch_uuid,
                release_audit_id=None,
                tags=tags_to_store,
                sample_hash=hex_to_bytes32(sample_hash_hex),
            )
            session.add(sample_row)
            session.flush()

            _, _, _, release_status = _compute_sample_release_meta(tags_to_store, None)
            created = EvalSampleCreatedData(
                sample_id=str(sample_row.id),
                sample_ref=sample_row.sample_ref,
                sample_hash=sample_hash_hex,
                sensitivity_level=effective_sens,
                has_gold=gold_obj_uuid is not None,
                has_gold_pdf=has_gold_pdf,
                redacted_copy=is_redacted,
                release_status=release_status,
            )
            self._audit.append(
                session,
                request_id=request_id,
                actor_id=subject.user_uuid,
                action="EVAL_SAMPLE_ADDED",
                resource_type="EVAL_SAMPLE",
                resource_id=sample_row.id,
                sensitivity_level=effective_sens.value,
                decision="ALLOW",
                context={
                    "dataset_id": dataset_id,
                    "split": metadata.split.value,
                    "has_gold": created.has_gold,
                    "has_gold_pdf": created.has_gold_pdf,
                    "redacted_copy": is_redacted,
                },
            )
            self._auth.idempotency_service.complete(
                session,
                record_id=idem_record_id,
                resource_id=sample_row.id,
                response_status=201,
                response_ref=created.model_dump(mode="json"),
            )
            return created

    def update_sample(
        self,
        *,
        request_id: uuid.UUID,
        subject: AuthenticatedSubject,
        dataset_id: str,
        sample_id: str,
        patch: PatchEvalSampleRequest,
        gold_bytes: bytes | None = None,
        gold_pdf_bytes: bytes | None = None,
        input_file_bytes: bytes | None = None,
        input_filename: str | None = None,
        input_media_type: str | None = None,
        redacted_file_uploaded: bool = False,
        idempotency_key: str | None = None,
        actual_path: str = "",
    ) -> EvalSampleCreatedData:
        """Update a DRAFT eval sample, optionally uploading redacted_file or tagging redacted."""
        idem_key = self._auth.idempotency_service.require_key(idempotency_key)
        ds_uuid = _parse_uuid(dataset_id, field_name="dataset_id")
        sample_uuid = _parse_uuid(sample_id, field_name="sample_id")
        req_digest = self._auth.idempotency_service.compute_request_digest(
            payload=patch.model_dump(mode="json"),
            extra={
                "sample_id": str(sample_uuid),
                "gold_sha256": sha256_hex(gold_bytes) if gold_bytes is not None else None,
                "gold_pdf_sha256": (
                    sha256_hex(gold_pdf_bytes) if gold_pdf_bytes is not None else None
                ),
                "input_file_sha256": (
                    sha256_hex(input_file_bytes) if input_file_bytes is not None else None
                ),
                "redacted_file_uploaded": redacted_file_uploaded,
            },
        )

        uploaded_mt: str | None = None
        if input_file_bytes is not None:
            uploaded_mt = _resolve_uploaded_input_media_type(
                input_file_bytes, input_filename, input_media_type
            )

        with session_scope(self._container.session_factory) as session:
            authorize_and_audit(
                session,
                container=self._auth,
                request_id=request_id,
                subject=subject,
                context=AccessContext(permission=Permission.EVAL_MANAGE),
                audit_action="EVAL_SAMPLE_UPDATE",
                resource_type="EVAL_SAMPLE",
                resource_uuid=sample_uuid,
            )
            idem = self._auth.idempotency_service.begin_or_replay(
                session,
                user_id=subject.user_uuid,
                method="PATCH",
                actual_path=actual_path,
                idempotency_key=idem_key,
                request_digest=req_digest,
            )
            if idem.outcome == "REPLAY":
                return EvalSampleCreatedData.model_validate(idem.response_ref)

            ds = session.execute(
                sa.select(EvalDatasetModel)
                .where(EvalDatasetModel.id == ds_uuid)
                .with_for_update()
            ).scalar_one_or_none()
            if ds is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Dataset not found")
            if ds.status != EvalDatasetStatus.DRAFT.value:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Frozen dataset is immutable; cannot modify samples",
                )

            sample = session.execute(
                sa.select(EvalSampleModel)
                .where(
                    EvalSampleModel.id == sample_uuid,
                    EvalSampleModel.dataset_id == ds_uuid,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if sample is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Sample not found")

            new_sample_ref = patch.sample_ref if patch.sample_ref is not None else sample.sample_ref
            if new_sample_ref != sample.sample_ref:
                dup = session.execute(
                    sa.select(EvalSampleModel.id).where(
                        EvalSampleModel.dataset_id == ds_uuid,
                        EvalSampleModel.sample_ref == new_sample_ref,
                        EvalSampleModel.id != sample.id,
                    )
                ).scalar_one_or_none()
                if dup is not None:
                    raise ApdContractError(
                        ErrorCode.TASK_STATE_CONFLICT,
                        f"Duplicate sample_ref {new_sample_ref!r} in dataset",
                    )

            merged_tags = dict(sample.tags or {})
            if patch.tags is not None:
                for k, v in patch.tags.items():
                    if not k.startswith("_"):
                        merged_tags[k] = v

            is_redacted = _resolve_redacted_flag(
                explicit_flag=patch.redacted_copy,
                tags=merged_tags,
                redacted_file_uploaded=redacted_file_uploaded,
            )

            existing_sens = SensitivityLevel(sample.sensitivity_level)
            if input_file_bytes is not None:
                declared_tag_sens = merged_tags.get("sensitivity_level")
                if is_redacted and declared_tag_sens == SensitivityLevel.SENSITIVE.value:
                    raise ApdContractError(
                        ErrorCode.EVAL_DATASET_INVALID,
                        "redacted_copy sample cannot carry sensitivity_level=SENSITIVE",
                    )
                effective_sens = (
                    SensitivityLevel.SENSITIVE
                    if (
                        not is_redacted
                        and declared_tag_sens == SensitivityLevel.SENSITIVE.value
                    )
                    else SensitivityLevel.NON_SENSITIVE
                )
            else:
                effective_sens = existing_sens
                if is_redacted and effective_sens == SensitivityLevel.SENSITIVE:
                    raise ApdContractError(
                        ErrorCode.EVAL_DATASET_INVALID,
                        "Cannot mark a SENSITIVE sample as redacted_copy "
                        "without uploading a redacted_file",
                    )

            new_tpl_uuid = sample.template_id
            tpl_schema = None
            if patch.template_id is not None:
                new_tpl_uuid = _parse_uuid(patch.template_id, field_name="template_id")
            if new_tpl_uuid is not None:
                tpl_schema, _ = load_template_schema_and_source(
                    session,
                    self._container.object_store,
                    new_tpl_uuid,
                    LocalTemplateRegistry(self._container.object_store),
                )

            existing_in_obj = session.get(ObjectModel, sample.input_object_id)
            in_obj_sha = bytes32_to_hex(existing_in_obj.sha256) if existing_in_obj else ""
            existing_gold_obj = (
                session.get(ObjectModel, sample.gold_object_id)
                if sample.gold_object_id is not None
                else None
            )
            existing_gold_sha = (
                bytes32_to_hex(existing_gold_obj.sha256) if existing_gold_obj else ""
            )
            idem_record_id = idem.record_id
            existing_has_gold_pdf = bool(merged_tags.get("_has_gold_pdf"))
            new_split = patch.split if patch.split is not None else EvalSplit(sample.split)

        new_input_obj_uuid: uuid.UUID | None = None
        if input_file_bytes is not None:
            assert uploaded_mt is not None
            stored_in = _store_sample_asset(
                self._container.object_store,
                dataset_id=dataset_id,
                sample_id=sample_id,
                kind="input",
                data=input_file_bytes,
                media_type=uploaded_mt,
                sensitivity_level=effective_sens,
                purpose=ObjectPurpose.EVAL_INPUT,
            )
            new_input_obj_uuid = uuid.UUID(stored_in.object_id)
            in_obj_sha = stored_in.sha256

        new_gold_obj_uuid, gold_sha, uploaded_gold_pdf, gold_pdf_sha = self._prepare_gold_assets(
            dataset_id=dataset_id,
            sample_id=sample_id,
            effective_sens=effective_sens,
            tpl_schema=tpl_schema,
            gold_bytes=gold_bytes,
            gold_pdf_bytes=gold_pdf_bytes,
            existing_gold_sha=existing_gold_sha,
        )
        has_gold_pdf = uploaded_gold_pdf or existing_has_gold_pdf

        if is_redacted:
            merged_tags["redacted_copy"] = True
        else:
            merged_tags.pop("redacted_copy", None)
        merged_tags.pop("release_decision", None)
        merged_tags["_author_id"] = str(subject.user_uuid)
        if has_gold_pdf:
            merged_tags["_has_gold_pdf"] = True

        with session_scope(self._container.session_factory) as session:
            ds_locked = session.execute(
                sa.select(EvalDatasetModel)
                .where(EvalDatasetModel.id == ds_uuid)
                .with_for_update()
            ).scalar_one()
            if ds_locked.status != EvalDatasetStatus.DRAFT.value:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Dataset was frozen concurrently",
                )
            sample = session.execute(
                sa.select(EvalSampleModel)
                .where(
                    EvalSampleModel.id == sample_uuid,
                    EvalSampleModel.dataset_id == ds_uuid,
                )
                .with_for_update()
            ).scalar_one()

            sample.sample_ref = new_sample_ref
            sample.split = new_split.value
            sample.template_id = new_tpl_uuid
            sample.sensitivity_level = effective_sens.value
            if new_input_obj_uuid is not None:
                sample.input_object_id = new_input_obj_uuid
            if new_gold_obj_uuid is not None:
                sample.gold_object_id = new_gold_obj_uuid
            sample.release_audit_id = None
            sample.tags = merged_tags
            new_hash_hex = _compute_sample_hash_hex(
                sample_ref=sample.sample_ref,
                split=new_split,
                in_obj_sha=in_obj_sha,
                gold_sha=gold_sha,
                gold_pdf_sha=gold_pdf_sha,
                template_id=str(new_tpl_uuid) if new_tpl_uuid else None,
            )
            sample.sample_hash = hex_to_bytes32(new_hash_hex)
            session.flush()

            _, _, _, release_status = _compute_sample_release_meta(merged_tags, None)
            updated = EvalSampleCreatedData(
                sample_id=str(sample.id),
                sample_ref=sample.sample_ref,
                sample_hash=new_hash_hex,
                sensitivity_level=effective_sens,
                has_gold=sample.gold_object_id is not None,
                has_gold_pdf=has_gold_pdf,
                redacted_copy=is_redacted,
                release_status=release_status,
            )
            self._audit.append(
                session,
                request_id=request_id,
                actor_id=subject.user_uuid,
                action="EVAL_SAMPLE_UPDATED",
                resource_type="EVAL_SAMPLE",
                resource_id=sample.id,
                sensitivity_level=effective_sens.value,
                decision="ALLOW",
                context={
                    "dataset_id": dataset_id,
                    "redacted_copy": is_redacted,
                    "has_gold_pdf": has_gold_pdf,
                },
            )
            self._auth.idempotency_service.complete(
                session,
                record_id=idem_record_id,
                resource_id=sample.id,
                response_status=200,
                response_ref=updated.model_dump(mode="json"),
            )
            return updated

    def replace_sample(
        self,
        *,
        request_id: uuid.UUID,
        subject: AuthenticatedSubject,
        dataset_id: str,
        sample_id: str,
        metadata: EvalSampleMetadataRequest,
        gold_bytes: bytes | None,
        gold_pdf_bytes: bytes | None,
        input_file_bytes: bytes | None = None,
        input_filename: str | None = None,
        input_media_type: str | None = None,
        redacted_file_uploaded: bool = False,
        idempotency_key: str | None = None,
        actual_path: str = "",
    ) -> EvalSampleCreatedData:
        """Replace a DRAFT sample (including REJECTed samples) with new payload/redacted file."""
        idem_key = self._auth.idempotency_service.require_key(idempotency_key)
        ds_uuid = _parse_uuid(dataset_id, field_name="dataset_id")
        sample_uuid = _parse_uuid(sample_id, field_name="sample_id")
        req_digest = self._auth.idempotency_service.compute_request_digest(
            payload=metadata.model_dump(mode="json"),
            extra={
                "sample_id": str(sample_uuid),
                "gold_sha256": sha256_hex(gold_bytes) if gold_bytes is not None else None,
                "gold_pdf_sha256": (
                    sha256_hex(gold_pdf_bytes) if gold_pdf_bytes is not None else None
                ),
                "input_file_sha256": (
                    sha256_hex(input_file_bytes) if input_file_bytes is not None else None
                ),
                "redacted_file_uploaded": redacted_file_uploaded,
            },
        )

        with session_scope(self._container.session_factory) as session:
            authorize_and_audit(
                session,
                container=self._auth,
                request_id=request_id,
                subject=subject,
                context=AccessContext(permission=Permission.EVAL_MANAGE),
                audit_action="EVAL_SAMPLE_REPLACE",
                resource_type="EVAL_SAMPLE",
                resource_uuid=sample_uuid,
            )
            idem = self._auth.idempotency_service.begin_or_replay(
                session,
                user_id=subject.user_uuid,
                method="PUT",
                actual_path=actual_path,
                idempotency_key=idem_key,
                request_digest=req_digest,
            )
            if idem.outcome == "REPLAY":
                return EvalSampleCreatedData.model_validate(idem.response_ref)

            ds = session.execute(
                sa.select(EvalDatasetModel)
                .where(EvalDatasetModel.id == ds_uuid)
                .with_for_update()
            ).scalar_one_or_none()
            if ds is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Dataset not found")
            if ds.status != EvalDatasetStatus.DRAFT.value:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Frozen dataset is immutable; cannot replace samples",
                )

            sample = session.execute(
                sa.select(EvalSampleModel)
                .where(
                    EvalSampleModel.id == sample_uuid,
                    EvalSampleModel.dataset_id == ds_uuid,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if sample is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Sample not found")

            dup = session.execute(
                sa.select(EvalSampleModel.id).where(
                    EvalSampleModel.dataset_id == ds_uuid,
                    EvalSampleModel.sample_ref == metadata.sample_ref,
                    EvalSampleModel.id != sample.id,
                )
            ).scalar_one_or_none()
            if dup is not None:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    f"Duplicate sample_ref {metadata.sample_ref!r} in dataset",
                )

            effective_metadata = metadata
            if (
                metadata.batch_id is None
                and metadata.input_object_id is None
                and input_file_bytes is None
            ):
                effective_metadata = metadata.model_copy(
                    update={"input_object_id": str(sample.input_object_id)}
                )

            (
                batch_uuid,
                input_obj_uuid,
                in_obj_sha,
                batch_doc_manifest,
                effective_sens,
                tpl_uuid,
                tpl_schema,
                is_redacted,
                uploaded_mt,
            ) = self._validate_sample_inputs(
                session,
                request_id=request_id,
                subject=subject,
                ds_kind=EvalDatasetKind(ds.kind),
                metadata=effective_metadata,
                gold_bytes=gold_bytes,
                gold_pdf_bytes=gold_pdf_bytes,
                input_file_bytes=input_file_bytes,
                input_filename=input_filename,
                input_media_type=input_media_type,
                redacted_file_uploaded=redacted_file_uploaded,
                require_gold_if_golden=False,
            )
            if (
                EvalDatasetKind(ds.kind) == EvalDatasetKind.GOLDEN
                and gold_bytes is None
                and gold_pdf_bytes is None
                and sample.gold_object_id is None
            ):
                raise ApdContractError(
                    ErrorCode.EVAL_DATASET_INVALID,
                    "GOLDEN dataset sample requires gold JSON or gold_pdf attachment",
                )

            existing_gold_sha = ""
            if gold_bytes is None and gold_pdf_bytes is None and sample.gold_object_id is not None:
                existing_gold_obj = session.get(ObjectModel, sample.gold_object_id)
                if existing_gold_obj is not None:
                    existing_gold_sha = bytes32_to_hex(existing_gold_obj.sha256)
            existing_has_gold_pdf = bool((sample.tags or {}).get("_has_gold_pdf"))
            idem_record_id = idem.record_id

        if input_file_bytes is not None:
            assert uploaded_mt is not None
            stored_in = _store_sample_asset(
                self._container.object_store,
                dataset_id=dataset_id,
                sample_id=sample_id,
                kind="input",
                data=input_file_bytes,
                media_type=uploaded_mt,
                sensitivity_level=effective_sens,
                purpose=ObjectPurpose.EVAL_INPUT,
            )
            input_obj_uuid = uuid.UUID(stored_in.object_id)
            in_obj_sha = stored_in.sha256
        elif input_obj_uuid is None:
            manifest_bytes = json.dumps(
                {"documents": batch_doc_manifest},
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            stored_in = _store_sample_asset(
                self._container.object_store,
                dataset_id=dataset_id,
                sample_id=sample_id,
                kind="input",
                data=manifest_bytes,
                media_type="application/json",
                sensitivity_level=effective_sens,
                purpose=ObjectPurpose.EVAL_INPUT,
            )
            input_obj_uuid = uuid.UUID(stored_in.object_id)
            in_obj_sha = stored_in.sha256

        gold_obj_uuid, gold_sha, uploaded_gold_pdf, gold_pdf_sha = self._prepare_gold_assets(
            dataset_id=dataset_id,
            sample_id=sample_id,
            effective_sens=effective_sens,
            tpl_schema=tpl_schema,
            gold_bytes=gold_bytes,
            gold_pdf_bytes=gold_pdf_bytes,
            existing_gold_sha=existing_gold_sha,
        )
        has_gold_pdf = (
            uploaded_gold_pdf
            if (gold_bytes is not None or gold_pdf_bytes is not None)
            else existing_has_gold_pdf
        )

        tags_to_store = {k: v for k, v in metadata.tags.items() if not k.startswith("_")}
        tags_to_store.pop("release_decision", None)
        if is_redacted:
            tags_to_store["redacted_copy"] = True
        tags_to_store["_author_id"] = str(subject.user_uuid)
        if has_gold_pdf:
            tags_to_store["_has_gold_pdf"] = True

        sample_hash_hex = _compute_sample_hash_hex(
            sample_ref=metadata.sample_ref,
            split=metadata.split,
            in_obj_sha=in_obj_sha,
            gold_sha=gold_sha,
            gold_pdf_sha=gold_pdf_sha,
            template_id=metadata.template_id,
        )

        with session_scope(self._container.session_factory) as session:
            ds_locked = session.execute(
                sa.select(EvalDatasetModel)
                .where(EvalDatasetModel.id == ds_uuid)
                .with_for_update()
            ).scalar_one()
            if ds_locked.status != EvalDatasetStatus.DRAFT.value:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Dataset was frozen concurrently",
                )
            sample = session.execute(
                sa.select(EvalSampleModel)
                .where(
                    EvalSampleModel.id == sample_uuid,
                    EvalSampleModel.dataset_id == ds_uuid,
                )
                .with_for_update()
            ).scalar_one()
            assert input_obj_uuid is not None
            sample.sample_ref = metadata.sample_ref
            sample.sensitivity_level = effective_sens.value
            sample.split = metadata.split.value
            sample.input_object_id = input_obj_uuid
            if gold_obj_uuid is not None:
                sample.gold_object_id = gold_obj_uuid
            sample.template_id = tpl_uuid
            sample.batch_id = batch_uuid
            sample.release_audit_id = None
            sample.tags = tags_to_store
            sample.sample_hash = hex_to_bytes32(sample_hash_hex)
            session.flush()

            _, _, _, release_status = _compute_sample_release_meta(tags_to_store, None)
            replaced = EvalSampleCreatedData(
                sample_id=str(sample.id),
                sample_ref=sample.sample_ref,
                sample_hash=sample_hash_hex,
                sensitivity_level=effective_sens,
                has_gold=sample.gold_object_id is not None,
                has_gold_pdf=has_gold_pdf,
                redacted_copy=is_redacted,
                release_status=release_status,
            )
            self._audit.append(
                session,
                request_id=request_id,
                actor_id=subject.user_uuid,
                action="EVAL_SAMPLE_REPLACED",
                resource_type="EVAL_SAMPLE",
                resource_id=sample.id,
                sensitivity_level=effective_sens.value,
                decision="ALLOW",
                context={
                    "dataset_id": dataset_id,
                    "split": metadata.split.value,
                    "has_gold": replaced.has_gold,
                    "has_gold_pdf": replaced.has_gold_pdf,
                    "redacted_copy": is_redacted,
                },
            )
            self._auth.idempotency_service.complete(
                session,
                record_id=idem_record_id,
                resource_id=sample.id,
                response_status=200,
                response_ref=replaced.model_dump(mode="json"),
            )
            return replaced

    def delete_sample(
        self,
        *,
        request_id: uuid.UUID,
        subject: AuthenticatedSubject,
        dataset_id: str,
        sample_id: str,
        idempotency_key: str | None,
        actual_path: str,
    ) -> DeleteEvalSampleData:
        """Delete a sample (including REJECTed samples) from a DRAFT evaluation dataset."""
        idem_key = self._auth.idempotency_service.require_key(idempotency_key)
        ds_uuid = _parse_uuid(dataset_id, field_name="dataset_id")
        sample_uuid = _parse_uuid(sample_id, field_name="sample_id")
        req_digest = self._auth.idempotency_service.compute_request_digest(
            payload={"dataset_id": str(ds_uuid), "sample_id": str(sample_uuid)}
        )

        with session_scope(self._container.session_factory) as session:
            authorize_and_audit(
                session,
                container=self._auth,
                request_id=request_id,
                subject=subject,
                context=AccessContext(permission=Permission.EVAL_MANAGE),
                audit_action="EVAL_SAMPLE_DELETE",
                resource_type="EVAL_SAMPLE",
                resource_uuid=sample_uuid,
            )
            idem = self._auth.idempotency_service.begin_or_replay(
                session,
                user_id=subject.user_uuid,
                method="DELETE",
                actual_path=actual_path,
                idempotency_key=idem_key,
                request_digest=req_digest,
            )
            if idem.outcome == "REPLAY":
                return DeleteEvalSampleData.model_validate(idem.response_ref)

            ds = session.execute(
                sa.select(EvalDatasetModel)
                .where(EvalDatasetModel.id == ds_uuid)
                .with_for_update()
            ).scalar_one_or_none()
            if ds is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Dataset not found")
            if ds.status != EvalDatasetStatus.DRAFT.value:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Frozen dataset is immutable; cannot delete samples",
                )

            sample = session.execute(
                sa.select(EvalSampleModel)
                .where(
                    EvalSampleModel.id == sample_uuid,
                    EvalSampleModel.dataset_id == ds_uuid,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if sample is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Sample not found")

            prev_decision = (sample.tags or {}).get("release_decision")
            prev_decision_str = str(prev_decision) if isinstance(prev_decision, str) else None
            sens = sample.sensitivity_level
            sample_ref = sample.sample_ref
            session.delete(sample)
            session.flush()

            out = DeleteEvalSampleData(
                deleted=True,
                sample_id=str(sample_uuid),
                dataset_id=str(ds_uuid),
                previous_release_decision=prev_decision_str,
            )
            self._audit.append(
                session,
                request_id=request_id,
                actor_id=subject.user_uuid,
                action="EVAL_SAMPLE_REMOVED",
                resource_type="EVAL_SAMPLE",
                resource_id=sample_uuid,
                sensitivity_level=sens,
                decision="ALLOW",
                context={
                    "dataset_id": dataset_id,
                    "sample_ref": sample_ref,
                    "previous_release_decision": prev_decision_str,
                },
            )
            self._auth.idempotency_service.complete(
                session,
                record_id=idem.record_id,
                resource_id=sample_uuid,
                response_status=200,
                response_ref=out.model_dump(mode="json"),
            )
            return out

    # ------------------------------------------------------------------
    # §5.1.4 GET /eval/datasets/{dataset_id}/samples
    # ------------------------------------------------------------------

    def list_samples(
        self,
        *,
        request_id: uuid.UUID,
        subject: AuthenticatedSubject,
        dataset_id: str,
        split: str | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
        sort: str | None = None,
        cursor: str | None = None,
        limit: int = 20,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        _validate_limit(limit)
        ds_uuid = _parse_uuid(dataset_id, field_name="dataset_id")
        sort_field, descending = resolve_sort_spec("/eval/datasets/{dataset_id}/samples", sort)
        dt_from = parse_iso_datetime(created_from, param_name="created_from")
        dt_to = parse_iso_datetime(created_to, param_name="created_to")
        if split is not None:
            try:
                EvalSplit(split)
            except ValueError as exc:
                raise ApdContractError(ErrorCode.REQ_INVALID, f"Invalid split {split!r}") from exc

        filters: dict[str, Any] = {
            "dataset_id": str(ds_uuid),
            "split": split,
            "created_from": dt_from.isoformat() if dt_from else None,
            "created_to": dt_to.isoformat() if dt_to else None,
        }
        cursor_tuple: list[Any] | None = None
        if cursor:
            cursor_tuple = decode_signed_cursor(
                cursor,
                secret=self._container.storage_settings.hmac_key,
                user_id=str(subject.user_uuid),
                permission_fingerprint=subject.permission_fingerprint,
                filters=filters,
                sort_field=sort_field,
                descending=descending,
            )

        with session_scope(self._container.session_factory) as session:
            authorize_and_audit(
                session,
                container=self._auth,
                request_id=request_id,
                subject=subject,
                context=AccessContext(permission=Permission.EVAL_MANAGE),
                audit_action="EVAL_SAMPLE_LIST",
                resource_type="EVAL_DATASET",
                resource_uuid=ds_uuid,
            )
            if session.get(EvalDatasetModel, ds_uuid) is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Dataset not found")

            stmt = sa.select(EvalSampleModel).where(EvalSampleModel.dataset_id == ds_uuid)
            if split is not None:
                stmt = stmt.where(EvalSampleModel.split == split)
            if dt_from is not None:
                stmt = stmt.where(EvalSampleModel.created_at >= dt_from)
            if dt_to is not None:
                stmt = stmt.where(EvalSampleModel.created_at < dt_to)

            col_map: dict[str, Any] = {
                "created_at": EvalSampleModel.created_at,
                "sample_ref": EvalSampleModel.sample_ref,
                "split": EvalSampleModel.split,
            }
            primary_col = col_map[sort_field]
            if cursor_tuple is not None:
                if len(cursor_tuple) != 2:
                    raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid cursor tuple")
                raw_p, raw_t = cursor_tuple
                last_p: Any = (
                    datetime.fromisoformat(str(raw_p)) if sort_field == "created_at" else str(raw_p)
                )
                last_t = _parse_uuid(str(raw_t), field_name="cursor_id")
                if descending:
                    stmt = stmt.where(
                        sa.or_(
                            primary_col < last_p,
                            sa.and_(primary_col == last_p, EvalSampleModel.id < last_t),
                        )
                    )
                else:
                    stmt = stmt.where(
                        sa.or_(
                            primary_col > last_p,
                            sa.and_(primary_col == last_p, EvalSampleModel.id > last_t),
                        )
                    )

            stmt = stmt.order_by(
                primary_col.desc() if descending else primary_col.asc(),
                EvalSampleModel.id.desc() if descending else EvalSampleModel.id.asc(),
            ).limit(limit + 1)
            rows = list(session.execute(stmt).scalars().all())
            has_more = len(rows) > limit
            page_rows = rows[:limit]

            # Never expose gold answers in sample listings.
            items: list[dict[str, Any]] = []
            for r in page_rows:
                has_gold_pdf, redacted_copy, rel_dec, rel_status = _compute_sample_release_meta(
                    r.tags, r.release_audit_id
                )
                items.append(
                    EvalSampleListItem(
                        sample_id=str(r.id),
                        sample_ref=r.sample_ref,
                        sensitivity_level=SensitivityLevel(r.sensitivity_level),
                        split=EvalSplit(r.split),
                        template_id=str(r.template_id) if r.template_id else None,
                        batch_id=str(r.batch_id) if r.batch_id else None,
                        release_audit_id=str(r.release_audit_id) if r.release_audit_id else None,
                        tags=_public_sample_tags(r.tags),
                        has_gold=r.gold_object_id is not None,
                        has_gold_pdf=has_gold_pdf,
                        redacted_copy=redacted_copy,
                        release_decision=rel_dec,
                        release_status=rel_status,
                        sample_hash=bytes32_to_hex(r.sample_hash),
                        created_at=r.created_at,
                    ).model_dump(mode="json")
                )

            next_cursor: str | None = None
            if has_more and page_rows:
                last_row = page_rows[-1]
                last_val = (
                    last_row.created_at.isoformat()
                    if sort_field == "created_at"
                    else (last_row.sample_ref if sort_field == "sample_ref" else last_row.split)
                )
                next_cursor = encode_signed_cursor(
                    secret=self._container.storage_settings.hmac_key,
                    user_id=str(subject.user_uuid),
                    permission_fingerprint=subject.permission_fingerprint,
                    filters=filters,
                    sort_field=sort_field,
                    descending=descending,
                    last_values=[last_val, str(last_row.id)],
                )
            return items, {"next_cursor": next_cursor, "has_more": has_more, "limit": limit}

    # ------------------------------------------------------------------
    # §5.1.4b GET /eval/release-queue
    # ------------------------------------------------------------------

    def list_release_queue(
        self,
        *,
        request_id: uuid.UUID,
        subject: AuthenticatedSubject,
        dataset_id: str | None = None,
        status: str | None = None,
        sort: str | None = None,
        cursor: str | None = None,
        limit: int = 20,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """List redacted_copy samples requiring or having release review decisions for REVIEWER."""
        ds_uuid: uuid.UUID | None = None
        if dataset_id is not None:
            ds_uuid = _parse_uuid(dataset_id, field_name="dataset_id")
        norm_status: str | None = None
        if status is not None:
            norm_status = status.strip().upper()
            if norm_status not in {"PENDING", "APPROVED", "REJECTED", "ALL"}:
                raise ApdContractError(
                    ErrorCode.REQ_INVALID,
                    f"Invalid release queue status {status!r}",
                )
            if norm_status == "ALL":
                norm_status = None

        with session_scope(self._container.session_factory) as session:
            authorize_and_audit(
                session,
                container=self._auth,
                request_id=request_id,
                subject=subject,
                context=AccessContext(permission=Permission.REDACTED_COPY_REVIEW),
                audit_action="EVAL_RELEASE_QUEUE_LIST",
                resource_type="EVAL_DATASET",
                resource_uuid=ds_uuid,
            )
            if ds_uuid is not None and session.get(EvalDatasetModel, ds_uuid) is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Dataset not found")

            stmt = sa.select(EvalSampleModel, EvalDatasetModel).join(
                EvalDatasetModel, EvalSampleModel.dataset_id == EvalDatasetModel.id
            )
            if ds_uuid is not None:
                stmt = stmt.where(EvalSampleModel.dataset_id == ds_uuid)

            rows = list(session.execute(stmt).all())
            queue_items: list[dict[str, Any]] = []
            for s_row, d_row in rows:
                tags = dict(s_row.tags or {})
                has_gold_pdf, redacted_copy, rel_dec, rel_status = _compute_sample_release_meta(
                    tags, s_row.release_audit_id
                )
                if not redacted_copy:
                    continue
                if norm_status is not None and rel_status != norm_status:
                    continue

                author_id: str | None = tags.get("_author_id")
                if author_id is None and s_row.batch_id is not None:
                    batch = session.get(UploadBatchModel, s_row.batch_id)
                    if batch is not None:
                        author_id = str(batch.uploaded_by)
                if author_id is None:
                    author_id = str(d_row.created_by)

                can_review = (
                    d_row.status == EvalDatasetStatus.DRAFT.value
                    and authorize(
                        subject.actor,
                        AccessContext(
                            permission=Permission.REDACTED_COPY_REVIEW,
                            resource_author_id=author_id,
                            resource_id=str(s_row.id),
                        ),
                    ).allowed
                )
                queue_items.append(
                    EvalReleaseQueueItem(
                        dataset_id=str(d_row.id),
                        dataset_key=d_row.dataset_key,
                        dataset_version_no=d_row.version_no,
                        dataset_status=EvalDatasetStatus(d_row.status),
                        sample_id=str(s_row.id),
                        sample_ref=s_row.sample_ref,
                        sensitivity_level=SensitivityLevel(s_row.sensitivity_level),
                        split=EvalSplit(s_row.split),
                        template_id=str(s_row.template_id) if s_row.template_id else None,
                        batch_id=str(s_row.batch_id) if s_row.batch_id else None,
                        release_audit_id=(
                            str(s_row.release_audit_id) if s_row.release_audit_id else None
                        ),
                        tags=_public_sample_tags(tags),
                        has_gold=s_row.gold_object_id is not None,
                        has_gold_pdf=has_gold_pdf,
                        redacted_copy=True,
                        release_decision=rel_dec,
                        release_status=rel_status,
                        can_review=can_review,
                        sample_hash=bytes32_to_hex(s_row.sample_hash),
                        created_at=s_row.created_at,
                    ).model_dump(mode="json")
                )

            def _extract_queue_key(item: dict[str, Any], field: str) -> tuple[Any, Any]:
                return item.get(field), item.get("sample_id")

            return _paginate_memory_items(
                items=queue_items,
                path="/eval/release-queue",
                sort_param=sort,
                cursor=cursor,
                limit=limit,
                filters={
                    "dataset_id": str(ds_uuid) if ds_uuid else None,
                    "status": norm_status,
                },
                hmac_key=self._container.storage_settings.hmac_key,
                subject=subject,
                key_extractor=_extract_queue_key,
            )

    # ------------------------------------------------------------------
    # §5.1.5 POST /eval/datasets/{dataset_id}/samples/{sample_id}/release
    # ------------------------------------------------------------------

    def release_sample(
        self,
        *,
        request_id: uuid.UUID,
        subject: AuthenticatedSubject,
        dataset_id: str,
        sample_id: str,
        payload: ReleaseSampleRequest,
        idempotency_key: str | None,
        actual_path: str,
    ) -> ReleaseSampleData:
        idem_key = self._auth.idempotency_service.require_key(idempotency_key)
        ds_uuid = _parse_uuid(dataset_id, field_name="dataset_id")
        sample_uuid = _parse_uuid(sample_id, field_name="sample_id")
        req_digest = self._auth.idempotency_service.compute_request_digest(
            payload=payload.model_dump(mode="json")
        )

        with session_scope(self._container.session_factory) as session:
            ds = session.get(EvalDatasetModel, ds_uuid)
            if ds is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Dataset not found")
            sample = session.execute(
                sa.select(EvalSampleModel)
                .where(
                    EvalSampleModel.id == sample_uuid,
                    EvalSampleModel.dataset_id == ds_uuid,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if sample is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Sample not found")

            # Determine author for independent non-self-review guard.
            author_id: str | None = (sample.tags or {}).get("_author_id")
            if author_id is None and sample.batch_id is not None:
                batch = session.get(UploadBatchModel, sample.batch_id)
                if batch is not None:
                    author_id = str(batch.uploaded_by)
            if author_id is None:
                author_id = str(ds.created_by)

            authorize_and_audit(
                session,
                container=self._auth,
                request_id=request_id,
                subject=subject,
                context=AccessContext(
                    permission=Permission.REDACTED_COPY_REVIEW,
                    resource_author_id=author_id,
                    resource_id=str(sample.id),
                ),
                audit_action="EVAL_SAMPLE_RELEASE_REVIEW",
                resource_type="EVAL_SAMPLE",
                resource_uuid=sample.id,
            )

            idem = self._auth.idempotency_service.begin_or_replay(
                session,
                user_id=subject.user_uuid,
                method="POST",
                actual_path=actual_path,
                idempotency_key=idem_key,
                request_digest=req_digest,
            )
            if idem.outcome == "REPLAY":
                return ReleaseSampleData.model_validate(idem.response_ref)

            if ds.status != EvalDatasetStatus.DRAFT.value:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Cannot review release on a FROZEN dataset",
                )
            if not (sample.tags or {}).get("redacted_copy"):
                raise ApdContractError(
                    ErrorCode.REQ_INVALID,
                    "Release review applies only to redacted_copy samples",
                )

            audit_row = self._audit.append(
                session,
                request_id=request_id,
                actor_id=subject.user_uuid,
                action=AuditAction.FEEDBACK_REVIEWED.value,
                resource_type="EVAL_SAMPLE",
                resource_id=sample.id,
                sensitivity_level=sample.sensitivity_level,
                decision="ALLOW" if payload.decision == "APPROVE" else "DENY",
                reason_code=payload.reason,
                context={"dataset_id": dataset_id, "decision": payload.decision},
            )
            updated_tags = dict(sample.tags or {})
            updated_tags["release_decision"] = payload.decision
            sample.tags = updated_tags
            sample.release_audit_id = audit_row.id if payload.decision == "APPROVE" else None
            session.flush()

            res = ReleaseSampleData(
                sample_id=str(sample.id),
                decision=payload.decision,
                release_audit_id=str(audit_row.id),
            )
            self._auth.idempotency_service.complete(
                session,
                record_id=idem.record_id,
                resource_id=sample.id,
                response_status=200,
                response_ref=res.model_dump(mode="json"),
            )
            return res

    # ------------------------------------------------------------------
    # §5.1.6 POST /eval/datasets/{dataset_id}/freeze
    # ------------------------------------------------------------------

    def freeze_dataset(
        self,
        *,
        request_id: uuid.UUID,
        subject: AuthenticatedSubject,
        dataset_id: str,
        payload: FreezeDatasetRequest,
        idempotency_key: str | None,
        actual_path: str,
    ) -> EvalDatasetSummary:
        idem_key = self._auth.idempotency_service.require_key(idempotency_key)
        ds_uuid = _parse_uuid(dataset_id, field_name="dataset_id")
        req_digest = self._auth.idempotency_service.compute_request_digest(
            payload=payload.model_dump(mode="json")
        )

        with session_scope(self._container.session_factory) as session:
            authorize_and_audit(
                session,
                container=self._auth,
                request_id=request_id,
                subject=subject,
                context=AccessContext(permission=Permission.EVAL_MANAGE),
                audit_action="EVAL_DATASET_FREEZE",
                resource_type="EVAL_DATASET",
                resource_uuid=ds_uuid,
            )
            idem = self._auth.idempotency_service.begin_or_replay(
                session,
                user_id=subject.user_uuid,
                method="POST",
                actual_path=actual_path,
                idempotency_key=idem_key,
                request_digest=req_digest,
            )
            if idem.outcome == "REPLAY":
                return EvalDatasetSummary.model_validate(idem.response_ref)

            ds = session.execute(
                sa.select(EvalDatasetModel)
                .where(EvalDatasetModel.id == ds_uuid)
                .with_for_update()
            ).scalar_one_or_none()
            if ds is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Dataset not found")
            if ds.status == EvalDatasetStatus.FROZEN.value:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Dataset is already FROZEN",
                )

            sample_rows = list(
                session.execute(
                    sa.select(EvalSampleModel)
                    .where(EvalSampleModel.dataset_id == ds_uuid)
                    .order_by(EvalSampleModel.created_at.asc(), EvalSampleModel.id.asc())
                )
                .scalars()
                .all()
            )
            specs: list[EvalSampleSpec] = []
            for s_row in sample_rows:
                tags = dict(s_row.tags or {})
                if tags.get("release_decision") == "REJECT":
                    raise ApdContractError(
                        ErrorCode.EVAL_DATASET_INVALID,
                        f"Sample {s_row.sample_ref} release was REJECTED",
                    )
                in_obj = session.get(ObjectModel, s_row.input_object_id)
                if in_obj is None:
                    raise ApdContractError(
                        ErrorCode.EVAL_DATASET_INVALID,
                        f"Sample {s_row.sample_ref} input object missing",
                    )
                src_company_id: str | None = None
                if s_row.batch_id is not None:
                    batch = session.get(UploadBatchModel, s_row.batch_id)
                    if batch is not None and batch.company_id is not None:
                        src_company_id = str(batch.company_id)
                if src_company_id is None and isinstance(tags.get("source_company_id"), str):
                    src_company_id = str(tags["source_company_id"])

                gold_ref: SourceRef | None = None
                if s_row.gold_object_id is not None:
                    g_obj = session.get(ObjectModel, s_row.gold_object_id)
                    if g_obj is not None:
                        gold_ref = SourceRef(
                            object_id=str(g_obj.id),
                            version_id=g_obj.version_id,
                            sha256=bytes32_to_hex(g_obj.sha256),
                            media_type=g_obj.media_type,
                            sensitivity_level=SensitivityLevel(g_obj.sensitivity_level),
                            size_bytes=g_obj.size_bytes,
                        )
                in_ref = SourceRef(
                    object_id=str(in_obj.id),
                    version_id=in_obj.version_id,
                    sha256=bytes32_to_hex(in_obj.sha256),
                    media_type=in_obj.media_type,
                    sensitivity_level=SensitivityLevel(in_obj.sensitivity_level),
                    size_bytes=in_obj.size_bytes,
                )
                specs.append(
                    EvalSampleSpec(
                        sample_id=str(s_row.id),
                        sample_ref=s_row.sample_ref,
                        sensitivity_level=SensitivityLevel(s_row.sensitivity_level),
                        split=EvalSplit(s_row.split),
                        input_ref=in_ref,
                        gold_ref=gold_ref,
                        template_id=str(s_row.template_id) if s_row.template_id else None,
                        batch_id=str(s_row.batch_id) if s_row.batch_id else None,
                        release_audit_id=(
                            str(s_row.release_audit_id) if s_row.release_audit_id else None
                        ),
                        source_company_id=src_company_id,
                        tags=tags,
                        sample_hash=bytes32_to_hex(s_row.sample_hash),
                    )
                )

            frozen = freeze_eval_dataset(
                dataset_id=str(ds.id),
                dataset_key=ds.dataset_key,
                version_no=ds.version_no,
                kind=EvalDatasetKind(ds.kind),
                samples=specs,
                expected_sample_count=payload.expected_sample_count,
            )

            now_utc = datetime.now(UTC)
            ds.status = EvalDatasetStatus.FROZEN.value
            ds.manifest_hash = hex_to_bytes32(frozen.manifest_hash)
            ds.approved_by = subject.user_uuid
            ds.frozen_at = now_utc
            session.flush()

            summary = EvalDatasetSummary(
                dataset_id=str(ds.id),
                dataset_key=ds.dataset_key,
                version_no=ds.version_no,
                kind=EvalDatasetKind(ds.kind),
                status=EvalDatasetStatus.FROZEN,
                sample_count=len(specs),
                sensitivity_level=frozen.sensitivity_level,
                manifest_hash=frozen.manifest_hash,
                frozen_at=now_utc,
                created_at=ds.created_at,
            )
            self._audit.append(
                session,
                request_id=request_id,
                actor_id=subject.user_uuid,
                action=AuditAction.EVAL_FROZEN.value,
                resource_type="EVAL_DATASET",
                resource_id=ds.id,
                sensitivity_level=frozen.sensitivity_level.value,
                decision="ALLOW",
                context={
                    "dataset_key": ds.dataset_key,
                    "version_no": ds.version_no,
                    "sample_count": len(specs),
                },
            )
            self._auth.idempotency_service.complete(
                session,
                record_id=idem.record_id,
                resource_id=ds.id,
                response_status=200,
                response_ref=summary.model_dump(mode="json"),
            )
            return summary

    # ------------------------------------------------------------------
    # §5.2.1 POST /eval/parser-runs
    # ------------------------------------------------------------------

    def create_parser_run(
        self,
        *,
        request_id: uuid.UUID,
        subject: AuthenticatedSubject,
        payload: CreateParserEvalRunRequest,
        idempotency_key: str | None,
        actual_path: str,
    ) -> ParserEvalRunCreatedData:
        idem_key = self._auth.idempotency_service.require_key(idempotency_key)
        if payload.mode == ParserEvalMode.SHADOW:
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                "SHADOW parser evaluation is not enabled in Wave 2; use BENCHMARK",
            )
        if len(set(payload.parser_versions)) != len(payload.parser_versions):
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                "Duplicate parser_versions are not allowed",
            )

        ds_uuid = _parse_uuid(payload.dataset_id, field_name="dataset_id")
        tpl_uuid = _parse_uuid(payload.fixed_pipeline.template_id, field_name="template_id")
        req_digest = self._auth.idempotency_service.compute_request_digest(
            payload=payload.model_dump(mode="json")
        )

        task_uuid = uuid.uuid4()
        should_dispatch = False

        with session_scope(self._container.session_factory) as session:
            authorize_and_audit(
                session,
                container=self._auth,
                request_id=request_id,
                subject=subject,
                context=AccessContext(permission=Permission.EVAL_MANAGE),
                audit_action="PARSER_EVAL_CREATE",
                resource_type="PARSER_EVAL_RUN",
            )
            idem = self._auth.idempotency_service.begin_or_replay(
                session,
                user_id=subject.user_uuid,
                method="POST",
                actual_path=actual_path,
                idempotency_key=idem_key,
                request_digest=req_digest,
            )
            if idem.outcome == "REPLAY":
                return ParserEvalRunCreatedData.model_validate(idem.response_ref)

            ds = session.get(EvalDatasetModel, ds_uuid)
            if ds is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Dataset not found")
            if ds.status != EvalDatasetStatus.FROZEN.value:
                raise ApdContractError(
                    ErrorCode.EVAL_DATASET_INVALID,
                    "Parser evaluation requires a FROZEN dataset",
                )
            samples = list(
                session.execute(
                    sa.select(EvalSampleModel).where(EvalSampleModel.dataset_id == ds_uuid)
                )
                .scalars()
                .all()
            )
            if not samples:
                raise ApdContractError(
                    ErrorCode.EVAL_DATASET_INVALID,
                    "Dataset has no samples",
                )
            any_sensitive = any(
                s.sensitivity_level == SensitivityLevel.SENSITIVE.value for s in samples
            )
            if any_sensitive and any(
                _is_external_parser(pv, self._container.external_parser_versions)
                for pv in payload.parser_versions
            ):
                self._audit.append(
                    session,
                    request_id=request_id,
                    actor_id=subject.user_uuid,
                    action=AuditAction.ROUTE_DENIED.value,
                    resource_type="EVAL_DATASET",
                    resource_id=ds_uuid,
                    sensitivity_level=SensitivityLevel.SENSITIVE.value,
                    decision="DENY",
                    reason_code=ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE.value,
                )
                session.commit()
                raise ApdContractError(
                    ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE,
                    "SENSITIVE dataset cannot be evaluated with external parsers",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.PROVIDER,
                            ref_id=payload.dataset_id,
                            code=ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE,
                            retryable=False,
                        )
                    ],
                )
            if any_sensitive:
                raise ApdContractError(
                    ErrorCode.EVAL_DATASET_INVALID,
                    "BENCHMARK parser evaluation requires a NON_SENSITIVE dataset",
                )

            tpl = session.get(FormTemplateModel, tpl_uuid)
            if tpl is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Template not found")
            if (
                tpl.mode != TemplateMode.ACROFORM.value
                or tpl.status != TemplateStatus.PUBLISHED.value
            ):
                raise ApdContractError(
                    ErrorCode.TEMPLATE_UNSUPPORTED,
                    "Parser benchmark requires a PUBLISHED ACROFORM template",
                )

            now_utc = datetime.now(UTC)
            total_units = len(payload.parser_versions) * len(samples)
            task_row = TaskModel(
                id=task_uuid,
                kind=TaskKind.PARSER_EVAL.value,
                company_id=None,
                created_by=subject.user_uuid,
                status=TaskStatus.QUEUED.value,
                stage=TaskStage.VALIDATE.value,
                completed_units=0,
                total_units=total_units,
                revision=0,
                attempt=0,
                next_attempt_at=now_utc,
                cancel_requested=False,
                errors=[],
                snapshot={
                    "dataset_id": payload.dataset_id,
                    "mode": payload.mode.value,
                    "parser_versions": list(payload.parser_versions),
                },
            )
            session.add(task_row)
            session.flush()

            session.add(
                ParserEvalRunModel(
                    task_id=task_uuid,
                    dataset_id=ds_uuid,
                    mode=payload.mode.value,
                    parser_versions=list(payload.parser_versions),
                    fixed_pipeline=payload.fixed_pipeline.model_dump(mode="json"),
                    budget=payload.budget.model_dump(mode="json"),
                    report_object_id=None,
                )
            )
            evt = StageChangedEventData(
                task_id=str(task_uuid),
                revision=0,
                status=TaskStatus.QUEUED,
                stage=TaskStage.VALIDATE,
                completed_units=0,
                total_units=total_units,
            )
            session.add(
                TaskEventModel(
                    task_id=task_uuid,
                    seq=1,
                    event_type=SseEventType.STAGE_CHANGED.value,
                    payload=evt.model_dump(mode="json"),
                )
            )
            created = ParserEvalRunCreatedData(
                task_id=str(task_uuid),
                status=TaskStatus.QUEUED,
                mode=payload.mode,
            )
            self._audit.append(
                session,
                request_id=request_id,
                actor_id=subject.user_uuid,
                action=AuditAction.EVAL_EXECUTED.value,
                resource_type="PARSER_EVAL_RUN",
                resource_id=task_uuid,
                sensitivity_level=SensitivityLevel.NON_SENSITIVE.value,
                decision="ALLOW",
                reason_code="ENQUEUED",
                context={"dataset_id": payload.dataset_id, "mode": payload.mode.value},
            )
            self._auth.idempotency_service.complete(
                session,
                record_id=idem.record_id,
                resource_id=task_uuid,
                response_status=202,
                response_ref=created.model_dump(mode="json"),
            )
            should_dispatch = True

        if should_dispatch and self._container.outbox_dispatcher is not None:
            self._container.outbox_dispatcher.dispatch_task(
                str(task_uuid),
                0,
                queue="eval",
            )

        return created

    # ------------------------------------------------------------------
    # §5.2.2 GET /eval/parser-runs
    # ------------------------------------------------------------------

    def list_parser_runs(
        self,
        *,
        request_id: uuid.UUID,
        subject: AuthenticatedSubject,
        mode: str | None = None,
        dataset_id: str | None = None,
        status: str | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
        sort: str | None = None,
        cursor: str | None = None,
        limit: int = 20,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        _validate_limit(limit)
        sort_field, descending = resolve_sort_spec("/eval/parser-runs", sort)
        dt_from = parse_iso_datetime(created_from, param_name="created_from")
        dt_to = parse_iso_datetime(created_to, param_name="created_to")
        ds_uuid = _parse_uuid(dataset_id, field_name="dataset_id") if dataset_id else None
        if mode is not None:
            try:
                ParserEvalMode(mode)
            except ValueError as exc:
                raise ApdContractError(ErrorCode.REQ_INVALID, f"Invalid mode {mode!r}") from exc
        if status is not None:
            try:
                TaskStatus(status)
            except ValueError as exc:
                raise ApdContractError(ErrorCode.REQ_INVALID, f"Invalid status {status!r}") from exc

        filters: dict[str, Any] = {
            "mode": mode,
            "dataset_id": str(ds_uuid) if ds_uuid else None,
            "status": status,
            "created_from": dt_from.isoformat() if dt_from else None,
            "created_to": dt_to.isoformat() if dt_to else None,
        }
        cursor_tuple: list[Any] | None = None
        if cursor:
            cursor_tuple = decode_signed_cursor(
                cursor,
                secret=self._container.storage_settings.hmac_key,
                user_id=str(subject.user_uuid),
                permission_fingerprint=subject.permission_fingerprint,
                filters=filters,
                sort_field=sort_field,
                descending=descending,
            )

        with session_scope(self._container.session_factory) as session:
            authorize_and_audit(
                session,
                container=self._auth,
                request_id=request_id,
                subject=subject,
                context=AccessContext(permission=Permission.EVAL_MANAGE),
                audit_action="PARSER_EVAL_LIST",
                resource_type="PARSER_EVAL_RUN",
            )
            stmt = sa.select(ParserEvalRunModel, TaskModel).join(
                TaskModel, ParserEvalRunModel.task_id == TaskModel.id
            )
            if mode is not None:
                stmt = stmt.where(ParserEvalRunModel.mode == mode)
            if ds_uuid is not None:
                stmt = stmt.where(ParserEvalRunModel.dataset_id == ds_uuid)
            if status is not None:
                stmt = stmt.where(TaskModel.status == status)
            if dt_from is not None:
                stmt = stmt.where(ParserEvalRunModel.created_at >= dt_from)
            if dt_to is not None:
                stmt = stmt.where(ParserEvalRunModel.created_at < dt_to)

            col_map: dict[str, Any] = {
                "created_at": ParserEvalRunModel.created_at,
                "mode": ParserEvalRunModel.mode,
                "status": TaskModel.status,
            }
            primary_col = col_map[sort_field]
            if cursor_tuple is not None:
                if len(cursor_tuple) != 2:
                    raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid cursor tuple")
                raw_p, raw_t = cursor_tuple
                last_p: Any = (
                    datetime.fromisoformat(str(raw_p)) if sort_field == "created_at" else str(raw_p)
                )
                last_t = _parse_uuid(str(raw_t), field_name="cursor_id")
                if descending:
                    stmt = stmt.where(
                        sa.or_(
                            primary_col < last_p,
                            sa.and_(primary_col == last_p, ParserEvalRunModel.task_id < last_t),
                        )
                    )
                else:
                    stmt = stmt.where(
                        sa.or_(
                            primary_col > last_p,
                            sa.and_(primary_col == last_p, ParserEvalRunModel.task_id > last_t),
                        )
                    )

            stmt = stmt.order_by(
                primary_col.desc() if descending else primary_col.asc(),
                ParserEvalRunModel.task_id.desc()
                if descending
                else ParserEvalRunModel.task_id.asc(),
            ).limit(limit + 1)
            rows = session.execute(stmt).all()
            has_more = len(rows) > limit
            page_rows = rows[:limit]

            items = [
                ParserEvalRunListItem(
                    task_id=str(run.task_id),
                    mode=ParserEvalMode(run.mode),
                    dataset_id=str(run.dataset_id),
                    status=TaskStatus(task.status),
                    parser_versions=list(run.parser_versions),
                    created_at=run.created_at,
                ).model_dump(mode="json")
                for run, task in page_rows
            ]
            next_cursor: str | None = None
            if has_more and page_rows:
                last_run, last_task = page_rows[-1]
                last_val = (
                    last_run.created_at.isoformat()
                    if sort_field == "created_at"
                    else (last_run.mode if sort_field == "mode" else last_task.status)
                )
                next_cursor = encode_signed_cursor(
                    secret=self._container.storage_settings.hmac_key,
                    user_id=str(subject.user_uuid),
                    permission_fingerprint=subject.permission_fingerprint,
                    filters=filters,
                    sort_field=sort_field,
                    descending=descending,
                    last_values=[last_val, str(last_run.task_id)],
                )
            return items, {"next_cursor": next_cursor, "has_more": has_more, "limit": limit}

    # ------------------------------------------------------------------
    # §5.2.3 GET /eval/parser-runs/{task_id}
    # ------------------------------------------------------------------

    def get_parser_run(
        self,
        *,
        request_id: uuid.UUID,
        subject: AuthenticatedSubject,
        task_id: str,
    ) -> ParserEvalRunDetailData:
        task_uuid = _parse_uuid(task_id, field_name="task_id")
        with session_scope(self._container.session_factory) as session:
            authorize_and_audit(
                session,
                container=self._auth,
                request_id=request_id,
                subject=subject,
                context=AccessContext(permission=Permission.EVAL_MANAGE),
                audit_action="PARSER_EVAL_READ",
                resource_type="PARSER_EVAL_RUN",
                resource_uuid=task_uuid,
            )
            run = session.get(ParserEvalRunModel, task_uuid)
            task = session.get(TaskModel, task_uuid)
            if run is None or task is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Parser eval run not found")
            return ParserEvalRunDetailData(
                task_id=str(run.task_id),
                status=TaskStatus(task.status),
                stage=TaskStage(task.stage),
                mode=ParserEvalMode(run.mode),
                dataset_id=str(run.dataset_id),
                parser_versions=list(run.parser_versions),
                fixed_pipeline=dict(run.fixed_pipeline),
                budget=dict(run.budget or {}),
                completed_units=task.completed_units,
                total_units=task.total_units,
                errors=[ErrorItem.model_validate(e) for e in (task.errors or [])],
            )

    # ------------------------------------------------------------------
    # §5.2.4 GET /eval/parser-runs/{task_id}/report
    # ------------------------------------------------------------------

    def get_parser_report(
        self,
        *,
        request_id: uuid.UUID,
        subject: AuthenticatedSubject,
        task_id: str,
        parser_version: str | None = None,
        tag: str | None = None,
        sort: str | None = None,
        cursor: str | None = None,
        limit: int = 20,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        task_uuid = _parse_uuid(task_id, field_name="task_id")
        with session_scope(self._container.session_factory) as session:
            authorize_and_audit(
                session,
                container=self._auth,
                request_id=request_id,
                subject=subject,
                context=AccessContext(permission=Permission.EVAL_MANAGE),
                audit_action="PARSER_EVAL_REPORT",
                resource_type="PARSER_EVAL_RUN",
                resource_uuid=task_uuid,
            )
            run = session.get(ParserEvalRunModel, task_uuid)
            task = session.get(TaskModel, task_uuid)
            if run is None or task is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Parser eval run not found")
            if run.report_object_id is None:
                report = ParserEvalReportData(
                    task_id=str(run.task_id),
                    mode=ParserEvalMode(run.mode),
                    status=TaskStatus(task.status),
                    gate_mode=GateMode.REPORT_ONLY,
                    gate_status=GateStatus.NOT_APPLICABLE,
                    coverage=EvalCoverage(attempted=0, paired=0, failed=0),
                    items=[],
                    reasons=["REPORT_NOT_READY"],
                )
            else:
                obj = session.get(ObjectModel, run.report_object_id)
                if obj is None:
                    raise ApdContractError(
                        ErrorCode.RESOURCE_NOT_FOUND, "Parser eval report object missing"
                    )
                ref = SourceRef(
                    object_id=str(obj.id),
                    version_id=obj.version_id,
                    sha256=bytes32_to_hex(obj.sha256),
                    media_type=obj.media_type,
                    sensitivity_level=SensitivityLevel(obj.sensitivity_level),
                    size_bytes=obj.size_bytes,
                )
                raw = self._container.object_store.open_version(ref)
                report = ParserEvalReportData.model_validate(json.loads(raw.decode("utf-8")))

            allowed_sample_ids: set[uuid.UUID] | None = None
            if tag is not None:
                samples = session.execute(
                    sa.select(EvalSampleModel).where(
                        EvalSampleModel.dataset_id == run.dataset_id
                    )
                ).scalars().all()
                if ":" in tag:
                    t_key, t_val = tag.split(":", 1)
                    allowed_sample_ids = {
                        s.id
                        for s in samples
                        if str((s.tags or {}).get(t_key, "")).lower() == t_val.lower()
                    }
                else:
                    allowed_sample_ids = {
                        s.id for s in samples if tag in (s.tags or {})
                    }

            items = list(report.items)
            if parser_version is not None:
                items = [it for it in items if it.parser_version == parser_version]
            if allowed_sample_ids is not None:
                # Re-filter coverage based on matching metric rows for tag filter
                m_rows = session.execute(
                    sa.select(ParserEvalMetricModel).where(
                        ParserEvalMetricModel.run_id == task_uuid,
                        ParserEvalMetricModel.sample_id.in_(allowed_sample_ids)
                        if allowed_sample_ids
                        else sa.false(),
                    )
                ).scalars().all()
                present_pvs = {m.parser_version for m in m_rows}
                items = [it for it in items if it.parser_version in present_pvs]

        def _key_fn(it: ParserReportItemView, field: str) -> tuple[Any, str]:
            if field == "field_f1":
                return (it.field_f1, it.parser_version)
            if field == "fill_accuracy":
                return (it.fill_accuracy, it.parser_version)
            return (it.parser_version, it.parser_version)

        paged_items, meta = _paginate_memory_items(
            items=items,
            path="/eval/parser-runs/{task_id}/report",
            sort_param=sort,
            cursor=cursor,
            limit=limit,
            filters={"task_id": task_id, "parser_version": parser_version, "tag": tag},
            hmac_key=self._container.storage_settings.hmac_key,
            subject=subject,
            key_extractor=_key_fn,
        )
        data = report.model_dump(mode="json")
        data["items"] = [it.model_dump(mode="json") for it in paged_items]
        return data, meta

    # ------------------------------------------------------------------
    # §5.2.5 GET /eval/parser-runs/{task_id}/metrics
    # ------------------------------------------------------------------

    def list_parser_metrics(
        self,
        *,
        request_id: uuid.UUID,
        subject: AuthenticatedSubject,
        task_id: str,
        sample_id: str | None = None,
        parser_version: str | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
        sort: str | None = None,
        cursor: str | None = None,
        limit: int = 20,
        include_traces: bool = False,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        _validate_limit(limit)
        task_uuid = _parse_uuid(task_id, field_name="task_id")
        sample_uuid = _parse_uuid(sample_id, field_name="sample_id") if sample_id else None
        sort_field, descending = resolve_sort_spec(
            "/eval/parser-runs/{task_id}/metrics", sort
        )
        dt_from = parse_iso_datetime(created_from, param_name="created_from")
        dt_to = parse_iso_datetime(created_to, param_name="created_to")

        filters: dict[str, Any] = {
            "task_id": str(task_uuid),
            "sample_id": str(sample_uuid) if sample_uuid else None,
            "parser_version": parser_version,
            "created_from": dt_from.isoformat() if dt_from else None,
            "created_to": dt_to.isoformat() if dt_to else None,
            "include_traces": include_traces,
        }
        cursor_tuple: list[Any] | None = None
        if cursor:
            cursor_tuple = decode_signed_cursor(
                cursor,
                secret=self._container.storage_settings.hmac_key,
                user_id=str(subject.user_uuid),
                permission_fingerprint=subject.permission_fingerprint,
                filters=filters,
                sort_field=sort_field,
                descending=descending,
            )

        with session_scope(self._container.session_factory) as session:
            authorize_and_audit(
                session,
                container=self._auth,
                request_id=request_id,
                subject=subject,
                context=AccessContext(permission=Permission.EVAL_MANAGE),
                audit_action="PARSER_EVAL_METRICS",
                resource_type="PARSER_EVAL_RUN",
                resource_uuid=task_uuid,
            )
            run = session.get(ParserEvalRunModel, task_uuid)
            if run is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Parser eval run not found")

            if include_traces:
                src_companies = self._collect_dataset_source_companies(session, run.dataset_id)
                authorize_and_audit(
                    session,
                    container=self._auth,
                    request_id=request_id,
                    subject=subject,
                    context=AccessContext(
                        permission=Permission.EVAL_TRACE_READ,
                        source_company_ids=src_companies,
                        resource_id=str(task_uuid),
                    ),
                    audit_action="EVAL_TRACE_ACCESS",
                    resource_type="PARSER_EVAL_RUN",
                    resource_uuid=task_uuid,
                    audit_on_allow=True,
                )

            stmt = sa.select(ParserEvalMetricModel).where(
                ParserEvalMetricModel.run_id == task_uuid
            )
            if sample_uuid is not None:
                stmt = stmt.where(ParserEvalMetricModel.sample_id == sample_uuid)
            if parser_version is not None:
                stmt = stmt.where(ParserEvalMetricModel.parser_version == parser_version)
            if dt_from is not None:
                stmt = stmt.where(ParserEvalMetricModel.created_at >= dt_from)
            if dt_to is not None:
                stmt = stmt.where(ParserEvalMetricModel.created_at < dt_to)

            col_map: dict[str, Any] = {
                "created_at": ParserEvalMetricModel.created_at,
                "parser_version": ParserEvalMetricModel.parser_version,
                "duration_ms": ParserEvalMetricModel.duration_ms,
            }
            primary_col = col_map[sort_field]
            if cursor_tuple is not None:
                if len(cursor_tuple) != 2:
                    raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid cursor tuple")
                raw_p, raw_t = cursor_tuple
                last_p: Any = (
                    datetime.fromisoformat(str(raw_p))
                    if sort_field == "created_at"
                    else (int(raw_p) if sort_field == "duration_ms" else str(raw_p))
                )
                last_t = _parse_uuid(str(raw_t), field_name="cursor_id")
                if descending:
                    stmt = stmt.where(
                        sa.or_(
                            primary_col < last_p,
                            sa.and_(primary_col == last_p, ParserEvalMetricModel.id < last_t),
                        )
                    )
                else:
                    stmt = stmt.where(
                        sa.or_(
                            primary_col > last_p,
                            sa.and_(primary_col == last_p, ParserEvalMetricModel.id > last_t),
                        )
                    )

            stmt = stmt.order_by(
                primary_col.desc() if descending else primary_col.asc(),
                ParserEvalMetricModel.id.desc()
                if descending
                else ParserEvalMetricModel.id.asc(),
            ).limit(limit + 1)
            rows = list(session.execute(stmt).scalars().all())
            has_more = len(rows) > limit
            page_rows = rows[:limit]

            items = [
                ParserEvalMetricItem(
                    metric_id=str(r.id),
                    sample_id=str(r.sample_id),
                    parser_version=r.parser_version,
                    ir_object_id=(
                        str(r.ir_object_id) if (include_traces and r.ir_object_id) else None
                    ),
                    metrics=dict(r.metrics or {}),
                    page_count=r.page_count,
                    duration_ms=r.duration_ms,
                    peak_rss_bytes=r.peak_rss_bytes,
                    cost=r.cost,
                    currency=r.currency,
                    error_code=ErrorCode(r.error_code) if r.error_code else None,
                    created_at=r.created_at,
                ).model_dump(mode="json")
                for r in page_rows
            ]

            next_cursor: str | None = None
            if has_more and page_rows:
                last_row = page_rows[-1]
                last_val: Any = (
                    last_row.created_at.isoformat()
                    if sort_field == "created_at"
                    else (
                        last_row.duration_ms
                        if sort_field == "duration_ms"
                        else last_row.parser_version
                    )
                )
                next_cursor = encode_signed_cursor(
                    secret=self._container.storage_settings.hmac_key,
                    user_id=str(subject.user_uuid),
                    permission_fingerprint=subject.permission_fingerprint,
                    filters=filters,
                    sort_field=sort_field,
                    descending=descending,
                    last_values=[last_val, str(last_row.id)],
                )
            return items, {"next_cursor": next_cursor, "has_more": has_more, "limit": limit}

    # ------------------------------------------------------------------
    # §5.3.1 POST /eval/llm-runs
    # ------------------------------------------------------------------

    def create_llm_run(
        self,
        *,
        request_id: uuid.UUID,
        subject: AuthenticatedSubject,
        payload: CreateLlmEvalRunRequest,
        idempotency_key: str | None,
        actual_path: str,
    ) -> LlmEvalRunCreatedData:
        idem_key = self._auth.idempotency_service.require_key(idempotency_key)
        if payload.mode != LlmEvalMode.REGRESSION:
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                "Only REGRESSION mode can be created manually; ONLINE runs are system-generated",
            )
        if not payload.dataset_id:
            raise ApdContractError(
                ErrorCode.EVAL_DATASET_INVALID,
                "REGRESSION requires dataset_id",
            )
        purposes = {item.purpose for item in payload.matrix}
        if len(purposes) != 1:
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                "LLM evaluation matrix must contain a single ModelPurpose",
            )
        combo_keys = [
            f"{m.parser_version}|{m.prompt_version}|{m.model_name}|{m.purpose.value}"
            for m in payload.matrix
        ]
        if len(set(combo_keys)) != len(combo_keys):
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                "Duplicate matrix combinations are not allowed",
            )

        ds_uuid = _parse_uuid(payload.dataset_id, field_name="dataset_id")
        base_uuid = (
            _parse_uuid(payload.baseline_run_id, field_name="baseline_run_id")
            if payload.baseline_run_id
            else None
        )
        req_digest = self._auth.idempotency_service.compute_request_digest(
            payload=payload.model_dump(mode="json")
        )

        task_uuid = uuid.uuid4()
        should_dispatch = False

        with session_scope(self._container.session_factory) as session:
            authorize_and_audit(
                session,
                container=self._auth,
                request_id=request_id,
                subject=subject,
                context=AccessContext(permission=Permission.EVAL_MANAGE),
                audit_action="LLM_EVAL_CREATE",
                resource_type="LLM_EVAL_RUN",
            )
            idem = self._auth.idempotency_service.begin_or_replay(
                session,
                user_id=subject.user_uuid,
                method="POST",
                actual_path=actual_path,
                idempotency_key=idem_key,
                request_digest=req_digest,
            )
            if idem.outcome == "REPLAY":
                return LlmEvalRunCreatedData.model_validate(idem.response_ref)

            ds = session.get(EvalDatasetModel, ds_uuid)
            if ds is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Dataset not found")
            if ds.status != EvalDatasetStatus.FROZEN.value:
                raise ApdContractError(
                    ErrorCode.EVAL_DATASET_INVALID,
                    "LLM regression requires a FROZEN dataset",
                )
            samples = list(
                session.execute(
                    sa.select(EvalSampleModel).where(EvalSampleModel.dataset_id == ds_uuid)
                )
                .scalars()
                .all()
            )
            if not samples:
                raise ApdContractError(
                    ErrorCode.EVAL_DATASET_INVALID,
                    "Dataset has no samples",
                )
            any_sensitive = any(
                s.sensitivity_level == SensitivityLevel.SENSITIVE.value for s in samples
            )
            max_sens = (
                SensitivityLevel.SENSITIVE if any_sensitive else SensitivityLevel.NON_SENSITIVE
            )
            try:
                enforce_eval_judge_egress(
                    max_sens,
                    allow_external_judge=payload.allow_external_judge,
                    ref_id=str(task_uuid),
                )
            except ApdContractError:
                self._audit.append(
                    session,
                    request_id=request_id,
                    actor_id=subject.user_uuid,
                    action=AuditAction.POLICY_EGRESS_DENIED.value,
                    resource_type="LLM_EVAL_RUN",
                    resource_id=task_uuid,
                    sensitivity_level=max_sens.value,
                    decision="DENY",
                    reason_code=ErrorCode.POLICY_EGRESS_DENIED.value,
                )
                session.commit()
                raise

            if any_sensitive and any(
                _is_external_parser(m.parser_version, self._container.external_parser_versions)
                for m in payload.matrix
            ):
                self._audit.append(
                    session,
                    request_id=request_id,
                    actor_id=subject.user_uuid,
                    action=AuditAction.ROUTE_DENIED.value,
                    resource_type="EVAL_DATASET",
                    resource_id=ds_uuid,
                    sensitivity_level=SensitivityLevel.SENSITIVE.value,
                    decision="DENY",
                    reason_code=ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE.value,
                )
                session.commit()
                raise ApdContractError(
                    ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE,
                    "SENSITIVE dataset cannot use external parser in LLM regression",
                )

            if base_uuid is not None and (
                base_uuid == task_uuid or session.get(LlmEvalRunModel, base_uuid) is None
            ):
                raise ApdContractError(
                    ErrorCode.RESOURCE_NOT_FOUND,
                    "Baseline LLM eval run not found",
                )

            # Resolve server-approved gate policy from persistent layer (never trust client mode).
            from apd.quality.persistence import resolve_gate_policy_in_session

            resolved_policy = resolve_gate_policy_in_session(session, payload.gate_policy)
            expanded_policy = resolved_policy.model_dump(mode="json")
            effective_allow_judge = (
                self._container.is_external_judge_allowed()
                and bool(payload.allow_external_judge)
                and resolved_policy.coverage_strategy == CoverageStrategy.FULL_THREE_LAYER
            )

            now_utc = datetime.now(UTC)
            total_units = len(payload.matrix) * len(samples)
            task_row = TaskModel(
                id=task_uuid,
                kind=TaskKind.LLM_EVAL.value,
                company_id=None,
                created_by=subject.user_uuid,
                status=TaskStatus.QUEUED.value,
                stage=TaskStage.VALIDATE.value,
                completed_units=0,
                total_units=total_units,
                revision=0,
                attempt=0,
                next_attempt_at=now_utc,
                cancel_requested=False,
                errors=[],
                snapshot={
                    "dataset_id": payload.dataset_id,
                    "mode": payload.mode.value,
                    "budget": payload.budget.model_dump(mode="json"),
                    "allow_external_judge": effective_allow_judge,
                },
            )
            session.add(task_row)
            session.flush()

            session.add(
                LlmEvalRunModel(
                    task_id=task_uuid,
                    dataset_id=ds_uuid,
                    mode=payload.mode.value,
                    baseline_run_id=base_uuid,
                    matrix=[m.model_dump(mode="json") for m in payload.matrix],
                    gate_policy=expanded_policy,
                    gate_status=GateStatus.PENDING.value,
                    total_score=None,
                    report_object_id=None,
                )
            )
            evt = StageChangedEventData(
                task_id=str(task_uuid),
                revision=0,
                status=TaskStatus.QUEUED,
                stage=TaskStage.VALIDATE,
                completed_units=0,
                total_units=total_units,
            )
            session.add(
                TaskEventModel(
                    task_id=task_uuid,
                    seq=1,
                    event_type=SseEventType.STAGE_CHANGED.value,
                    payload=evt.model_dump(mode="json"),
                )
            )
            created = LlmEvalRunCreatedData(
                task_id=str(task_uuid),
                status=TaskStatus.QUEUED,
                gate_status=GateStatus.PENDING,
            )
            self._audit.append(
                session,
                request_id=request_id,
                actor_id=subject.user_uuid,
                action=AuditAction.EVAL_EXECUTED.value,
                resource_type="LLM_EVAL_RUN",
                resource_id=task_uuid,
                sensitivity_level=max_sens.value,
                decision="ALLOW",
                reason_code="ENQUEUED",
                context={
                    "dataset_id": payload.dataset_id,
                    "gate_policy": resolved_policy.policy_version,
                    "gate_mode": resolved_policy.mode.value,
                },
            )
            self._auth.idempotency_service.complete(
                session,
                record_id=idem.record_id,
                resource_id=task_uuid,
                response_status=202,
                response_ref=created.model_dump(mode="json"),
            )
            should_dispatch = True

        if should_dispatch and self._container.outbox_dispatcher is not None:
            self._container.outbox_dispatcher.dispatch_task(
                str(task_uuid),
                0,
                queue="eval",
            )

        return created

    # ------------------------------------------------------------------
    # §5.3.2 GET /eval/llm-runs
    # ------------------------------------------------------------------

    def list_llm_runs(
        self,
        *,
        request_id: uuid.UUID,
        subject: AuthenticatedSubject,
        mode: str | None = None,
        gate_status: str | None = None,
        dataset_id: str | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
        sort: str | None = None,
        cursor: str | None = None,
        limit: int = 20,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        _validate_limit(limit)
        sort_field, descending = resolve_sort_spec("/eval/llm-runs", sort)
        dt_from = parse_iso_datetime(created_from, param_name="created_from")
        dt_to = parse_iso_datetime(created_to, param_name="created_to")
        ds_uuid = _parse_uuid(dataset_id, field_name="dataset_id") if dataset_id else None
        if mode is not None:
            try:
                LlmEvalMode(mode)
            except ValueError as exc:
                raise ApdContractError(ErrorCode.REQ_INVALID, f"Invalid mode {mode!r}") from exc
        if gate_status is not None:
            try:
                GateStatus(gate_status)
            except ValueError as exc:
                raise ApdContractError(
                    ErrorCode.REQ_INVALID, f"Invalid gate_status {gate_status!r}"
                ) from exc

        filters: dict[str, Any] = {
            "mode": mode,
            "gate_status": gate_status,
            "dataset_id": str(ds_uuid) if ds_uuid else None,
            "created_from": dt_from.isoformat() if dt_from else None,
            "created_to": dt_to.isoformat() if dt_to else None,
        }
        cursor_tuple: list[Any] | None = None
        if cursor:
            cursor_tuple = decode_signed_cursor(
                cursor,
                secret=self._container.storage_settings.hmac_key,
                user_id=str(subject.user_uuid),
                permission_fingerprint=subject.permission_fingerprint,
                filters=filters,
                sort_field=sort_field,
                descending=descending,
            )

        with session_scope(self._container.session_factory) as session:
            authorize_and_audit(
                session,
                container=self._auth,
                request_id=request_id,
                subject=subject,
                context=AccessContext(permission=Permission.EVAL_MANAGE),
                audit_action="LLM_EVAL_LIST",
                resource_type="LLM_EVAL_RUN",
            )
            stmt = sa.select(LlmEvalRunModel, TaskModel).join(
                TaskModel, LlmEvalRunModel.task_id == TaskModel.id
            )
            if mode is not None:
                stmt = stmt.where(LlmEvalRunModel.mode == mode)
            if gate_status is not None:
                stmt = stmt.where(LlmEvalRunModel.gate_status == gate_status)
            if ds_uuid is not None:
                stmt = stmt.where(LlmEvalRunModel.dataset_id == ds_uuid)
            if dt_from is not None:
                stmt = stmt.where(LlmEvalRunModel.created_at >= dt_from)
            if dt_to is not None:
                stmt = stmt.where(LlmEvalRunModel.created_at < dt_to)

            col_map: dict[str, Any] = {
                "created_at": LlmEvalRunModel.created_at,
                "gate_status": LlmEvalRunModel.gate_status,
                "total_score": LlmEvalRunModel.total_score,
            }
            primary_col = col_map[sort_field]
            if cursor_tuple is not None:
                if len(cursor_tuple) != 2:
                    raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid cursor tuple")
                raw_p, raw_t = cursor_tuple
                last_t = _parse_uuid(str(raw_t), field_name="cursor_id")
                if raw_p is None:
                    stmt = stmt.where(
                        primary_col.is_(None),
                        LlmEvalRunModel.task_id < last_t
                        if descending
                        else LlmEvalRunModel.task_id > last_t,
                    )
                else:
                    last_p: Any = (
                        datetime.fromisoformat(str(raw_p))
                        if sort_field == "created_at"
                        else (float(raw_p) if sort_field == "total_score" else str(raw_p))
                    )
                    if descending:
                        stmt = stmt.where(
                            sa.or_(
                                primary_col < last_p,
                                primary_col.is_(None),
                                sa.and_(primary_col == last_p, LlmEvalRunModel.task_id < last_t),
                            )
                        )
                    else:
                        stmt = stmt.where(
                            sa.or_(
                                primary_col > last_p,
                                primary_col.is_(None),
                                sa.and_(primary_col == last_p, LlmEvalRunModel.task_id > last_t),
                            )
                        )

            stmt = stmt.order_by(
                (primary_col.desc() if descending else primary_col.asc()).nulls_last(),
                LlmEvalRunModel.task_id.desc() if descending else LlmEvalRunModel.task_id.asc(),
            ).limit(limit + 1)
            rows = session.execute(stmt).all()
            has_more = len(rows) > limit
            page_rows = rows[:limit]

            items = [
                LlmEvalRunListItem(
                    task_id=str(run.task_id),
                    mode=LlmEvalMode(run.mode),
                    dataset_id=str(run.dataset_id) if run.dataset_id else None,
                    baseline_run_id=str(run.baseline_run_id) if run.baseline_run_id else None,
                    status=TaskStatus(task.status),
                    total_score=float(run.total_score) if run.total_score is not None else None,
                    gate_status=GateStatus(run.gate_status),
                    gate_mode=GateMode((run.gate_policy or {}).get("mode", "REPORT_ONLY")),
                    created_at=run.created_at,
                ).model_dump(mode="json")
                for run, task in page_rows
            ]

            next_cursor: str | None = None
            if has_more and page_rows:
                last_run, _ = page_rows[-1]
                last_val: Any = (
                    last_run.created_at.isoformat()
                    if sort_field == "created_at"
                    else (
                        float(last_run.total_score)
                        if sort_field == "total_score" and last_run.total_score is not None
                        else (None if sort_field == "total_score" else last_run.gate_status)
                    )
                )
                next_cursor = encode_signed_cursor(
                    secret=self._container.storage_settings.hmac_key,
                    user_id=str(subject.user_uuid),
                    permission_fingerprint=subject.permission_fingerprint,
                    filters=filters,
                    sort_field=sort_field,
                    descending=descending,
                    last_values=[last_val, str(last_run.task_id)],
                )
            return items, {"next_cursor": next_cursor, "has_more": has_more, "limit": limit}

    # ------------------------------------------------------------------
    # §5.3.3 GET /eval/llm-runs/{task_id}
    # ------------------------------------------------------------------

    def get_llm_run(
        self,
        *,
        request_id: uuid.UUID,
        subject: AuthenticatedSubject,
        task_id: str,
    ) -> LlmEvalRunDetailData:
        task_uuid = _parse_uuid(task_id, field_name="task_id")
        with session_scope(self._container.session_factory) as session:
            authorize_and_audit(
                session,
                container=self._auth,
                request_id=request_id,
                subject=subject,
                context=AccessContext(permission=Permission.EVAL_MANAGE),
                audit_action="LLM_EVAL_READ",
                resource_type="LLM_EVAL_RUN",
                resource_uuid=task_uuid,
            )
            run = session.get(LlmEvalRunModel, task_uuid)
            task = session.get(TaskModel, task_uuid)
            if run is None or task is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "LLM eval run not found")
            return LlmEvalRunDetailData(
                task_id=str(run.task_id),
                status=TaskStatus(task.status),
                stage=TaskStage(task.stage),
                mode=LlmEvalMode(run.mode),
                dataset_id=str(run.dataset_id) if run.dataset_id else None,
                baseline_run_id=str(run.baseline_run_id) if run.baseline_run_id else None,
                matrix=list(run.matrix or []),
                gate_policy=dict(run.gate_policy or {}),
                gate_mode=GateMode((run.gate_policy or {}).get("mode", "REPORT_ONLY")),
                gate_status=GateStatus(run.gate_status),
                total_score=float(run.total_score) if run.total_score is not None else None,
                completed_units=task.completed_units,
                total_units=task.total_units,
                errors=[ErrorItem.model_validate(e) for e in (task.errors or [])],
            )

    # ------------------------------------------------------------------
    # §5.3.4 GET /eval/llm-runs/{task_id}/report
    # ------------------------------------------------------------------

    def get_llm_report(
        self,
        *,
        request_id: uuid.UUID,
        subject: AuthenticatedSubject,
        task_id: str,
        combination_key: str | None = None,
        sort: str | None = None,
        cursor: str | None = None,
        limit: int = 20,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        task_uuid = _parse_uuid(task_id, field_name="task_id")
        with session_scope(self._container.session_factory) as session:
            authorize_and_audit(
                session,
                container=self._auth,
                request_id=request_id,
                subject=subject,
                context=AccessContext(permission=Permission.EVAL_MANAGE),
                audit_action="LLM_EVAL_REPORT",
                resource_type="LLM_EVAL_RUN",
                resource_uuid=task_uuid,
            )
            run = session.get(LlmEvalRunModel, task_uuid)
            task = session.get(TaskModel, task_uuid)
            if run is None or task is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "LLM eval run not found")
            if run.report_object_id is None:
                # Build online/in-progress summary from score rows
                scores = session.execute(
                    sa.select(LlmEvalScoreModel).where(LlmEvalScoreModel.run_id == task_uuid)
                ).scalars().all()
                report = LlmEvalReportData(
                    task_id=str(run.task_id),
                    mode=LlmEvalMode(run.mode),
                    status=TaskStatus(task.status),
                    gate_mode=GateMode((run.gate_policy or {}).get("mode", "REPORT_ONLY")),
                    gate_status=GateStatus(run.gate_status),
                    gate_policy=dict(run.gate_policy or {}),
                    total_score=float(run.total_score) if run.total_score is not None else None,
                    baseline_run_id=str(run.baseline_run_id) if run.baseline_run_id else None,
                    coverage=EvalCoverage(
                        attempted=len(scores),
                        paired=sum(1 for s in scores if s.error_code is None),
                        failed=sum(1 for s in scores if s.error_code is not None),
                    ),
                    items=[],
                    reasons=(
                        ["ONLINE_DETERMINISTIC_RULES"]
                        if run.mode == LlmEvalMode.ONLINE.value
                        else ["REPORT_NOT_READY"]
                    ),
                )
            else:
                obj = session.get(ObjectModel, run.report_object_id)
                if obj is None:
                    raise ApdContractError(
                        ErrorCode.RESOURCE_NOT_FOUND, "LLM eval report object missing"
                    )
                ref = SourceRef(
                    object_id=str(obj.id),
                    version_id=obj.version_id,
                    sha256=bytes32_to_hex(obj.sha256),
                    media_type=obj.media_type,
                    sensitivity_level=SensitivityLevel(obj.sensitivity_level),
                    size_bytes=obj.size_bytes,
                )
                raw = self._container.object_store.open_version(ref)
                report = LlmEvalReportData.model_validate(json.loads(raw.decode("utf-8")))

        items = list(report.items)
        if combination_key is not None:
            items = [it for it in items if it.combination_key == combination_key]

        def _key_fn(it: LlmReportItemView, field: str) -> tuple[Any, str]:
            if field == "total_score":
                return (it.total_score, it.combination_key)
            return (it.combination_key, it.combination_key)

        paged_items, meta = _paginate_memory_items(
            items=items,
            path="/eval/llm-runs/{task_id}/report",
            sort_param=sort,
            cursor=cursor,
            limit=limit,
            filters={"task_id": task_id, "combination_key": combination_key},
            hmac_key=self._container.storage_settings.hmac_key,
            subject=subject,
            key_extractor=_key_fn,
        )
        data = report.model_dump(mode="json")
        data["items"] = [it.model_dump(mode="json") for it in paged_items]
        return data, meta

    # ------------------------------------------------------------------
    # §5.3.5 GET /eval/llm-runs/{task_id}/scores
    # ------------------------------------------------------------------

    def list_llm_scores(
        self,
        *,
        request_id: uuid.UUID,
        subject: AuthenticatedSubject,
        task_id: str,
        sample_id: str | None = None,
        combination_key: str | None = None,
        purpose: str | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
        sort: str | None = None,
        cursor: str | None = None,
        limit: int = 20,
        include_traces: bool = False,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        _validate_limit(limit)
        task_uuid = _parse_uuid(task_id, field_name="task_id")
        sample_uuid = _parse_uuid(sample_id, field_name="sample_id") if sample_id else None
        sort_field, descending = resolve_sort_spec("/eval/llm-runs/{task_id}/scores", sort)
        dt_from = parse_iso_datetime(created_from, param_name="created_from")
        dt_to = parse_iso_datetime(created_to, param_name="created_to")
        if purpose is not None:
            try:
                ModelPurpose(purpose)
            except ValueError as exc:
                raise ApdContractError(
                    ErrorCode.REQ_INVALID, f"Invalid purpose {purpose!r}"
                ) from exc

        filters: dict[str, Any] = {
            "task_id": str(task_uuid),
            "sample_id": str(sample_uuid) if sample_uuid else None,
            "combination_key": combination_key,
            "purpose": purpose,
            "created_from": dt_from.isoformat() if dt_from else None,
            "created_to": dt_to.isoformat() if dt_to else None,
            "include_traces": include_traces,
        }
        cursor_tuple: list[Any] | None = None
        if cursor:
            cursor_tuple = decode_signed_cursor(
                cursor,
                secret=self._container.storage_settings.hmac_key,
                user_id=str(subject.user_uuid),
                permission_fingerprint=subject.permission_fingerprint,
                filters=filters,
                sort_field=sort_field,
                descending=descending,
            )

        with session_scope(self._container.session_factory) as session:
            authorize_and_audit(
                session,
                container=self._auth,
                request_id=request_id,
                subject=subject,
                context=AccessContext(permission=Permission.EVAL_MANAGE),
                audit_action="LLM_EVAL_SCORES",
                resource_type="LLM_EVAL_RUN",
                resource_uuid=task_uuid,
            )
            run = session.get(LlmEvalRunModel, task_uuid)
            if run is None:
                raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "LLM eval run not found")

            if include_traces:
                src_companies = self._collect_dataset_source_companies(session, run.dataset_id)
                authorize_and_audit(
                    session,
                    container=self._auth,
                    request_id=request_id,
                    subject=subject,
                    context=AccessContext(
                        permission=Permission.EVAL_TRACE_READ,
                        source_company_ids=src_companies,
                        resource_id=str(task_uuid),
                    ),
                    audit_action="EVAL_TRACE_ACCESS",
                    resource_type="LLM_EVAL_RUN",
                    resource_uuid=task_uuid,
                    audit_on_allow=True,
                )

            stmt = (
                sa.select(LlmEvalScoreModel, ModelCallModel)
                .join(ModelCallModel, LlmEvalScoreModel.call_id == ModelCallModel.id)
                .where(LlmEvalScoreModel.run_id == task_uuid)
            )
            if sample_uuid is not None:
                stmt = stmt.where(LlmEvalScoreModel.sample_id == sample_uuid)
            if combination_key is not None:
                stmt = stmt.where(LlmEvalScoreModel.combination_key == combination_key)
            if purpose is not None:
                stmt = stmt.where(ModelCallModel.purpose == purpose)
            if dt_from is not None:
                stmt = stmt.where(LlmEvalScoreModel.created_at >= dt_from)
            if dt_to is not None:
                stmt = stmt.where(LlmEvalScoreModel.created_at < dt_to)

            col_map: dict[str, Any] = {
                "created_at": LlmEvalScoreModel.created_at,
                "combination_key": LlmEvalScoreModel.combination_key,
                "total_score": LlmEvalScoreModel.total_score,
            }
            primary_col = col_map[sort_field]
            if cursor_tuple is not None:
                if len(cursor_tuple) != 2:
                    raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid cursor tuple")
                raw_p, raw_t = cursor_tuple
                last_t = _parse_uuid(str(raw_t), field_name="cursor_id")
                if raw_p is None:
                    stmt = stmt.where(
                        primary_col.is_(None),
                        LlmEvalScoreModel.id < last_t
                        if descending
                        else LlmEvalScoreModel.id > last_t,
                    )
                else:
                    last_p: Any = (
                        datetime.fromisoformat(str(raw_p))
                        if sort_field == "created_at"
                        else (float(raw_p) if sort_field == "total_score" else str(raw_p))
                    )
                    if descending:
                        stmt = stmt.where(
                            sa.or_(
                                primary_col < last_p,
                                primary_col.is_(None),
                                sa.and_(primary_col == last_p, LlmEvalScoreModel.id < last_t),
                            )
                        )
                    else:
                        stmt = stmt.where(
                            sa.or_(
                                primary_col > last_p,
                                primary_col.is_(None),
                                sa.and_(primary_col == last_p, LlmEvalScoreModel.id > last_t),
                            )
                        )

            stmt = stmt.order_by(
                (primary_col.desc() if descending else primary_col.asc()).nulls_last(),
                LlmEvalScoreModel.id.desc() if descending else LlmEvalScoreModel.id.asc(),
            ).limit(limit + 1)
            rows = session.execute(stmt).all()
            has_more = len(rows) > limit
            page_rows = rows[:limit]

            items = []
            for score, call in page_rows:
                details = dict(score.details or {})
                if include_traces:
                    details["trace_refs"] = {
                        "input_object_id": str(call.input_object_id),
                        "output_object_id": (
                            str(call.output_object_id) if call.output_object_id else None
                        ),
                    }
                items.append(
                    LlmEvalScoreItem(
                        score_id=str(score.id),
                        sample_id=str(score.sample_id) if score.sample_id else None,
                        call_id=str(score.call_id),
                        judge_call_id=str(score.judge_call_id) if score.judge_call_id else None,
                        combination_key=score.combination_key,
                        purpose=ModelPurpose(call.purpose),
                        rule_score=float(score.rule_score),
                        golden_score=(
                            float(score.golden_score) if score.golden_score is not None else None
                        ),
                        judge_score=(
                            float(score.judge_score) if score.judge_score is not None else None
                        ),
                        total_score=(
                            float(score.total_score) if score.total_score is not None else None
                        ),
                        details=details,
                        error_code=ErrorCode(score.error_code) if score.error_code else None,
                        created_at=score.created_at,
                    ).model_dump(mode="json")
                )

            next_cursor: str | None = None
            if has_more and page_rows:
                last_score, _ = page_rows[-1]
                last_val: Any = (
                    last_score.created_at.isoformat()
                    if sort_field == "created_at"
                    else (
                        float(last_score.total_score)
                        if sort_field == "total_score" and last_score.total_score is not None
                        else (None if sort_field == "total_score" else last_score.combination_key)
                    )
                )
                next_cursor = encode_signed_cursor(
                    secret=self._container.storage_settings.hmac_key,
                    user_id=str(subject.user_uuid),
                    permission_fingerprint=subject.permission_fingerprint,
                    filters=filters,
                    sort_field=sort_field,
                    descending=descending,
                    last_values=[last_val, str(last_score.id)],
                )
            return items, {"next_cursor": next_cursor, "has_more": has_more, "limit": limit}

    @staticmethod
    def _collect_dataset_source_companies(
        session: Session,
        dataset_id: uuid.UUID | None,
    ) -> list[str]:
        if dataset_id is None:
            return []
        samples = session.execute(
            sa.select(EvalSampleModel).where(EvalSampleModel.dataset_id == dataset_id)
        ).scalars().all()
        company_ids: list[str] = []
        seen: set[str] = set()
        for s in samples:
            cid: str | None = None
            if s.batch_id is not None:
                batch = session.get(UploadBatchModel, s.batch_id)
                if batch is not None and batch.company_id is not None:
                    cid = str(batch.company_id)
            if cid is None and isinstance((s.tags or {}).get("source_company_id"), str):
                cid = str((s.tags or {})["source_company_id"])
            if cid is not None and cid not in seen:
                seen.add(cid)
                company_ids.append(cid)
        return company_ids


__all__ = ["EvaluationApiService", "EvaluationContainer"]
