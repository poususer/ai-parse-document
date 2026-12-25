"""Worker-side FILL task runner, DB BaseProfile loader/persister, and TaskContext encryption."""

from __future__ import annotations

import contextlib
import json
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pymupdf
import sqlalchemy as sa
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from apd.contracts import (
    DYNAMIC_FIELD_PREFIXES,
    AlertLevel,
    ApdContractError,
    BaseProfile,
    CompanyResolution,
    ConfirmationStatus,
    ConflictRecord,
    DocumentCategory,
    DocumentRef,
    ErrorCode,
    ErrorEventData,
    ErrorItem,
    ErrorScope,
    EvidenceRef,
    FieldExtractedEventData,
    FieldProvenance,
    IRRef,
    MatchMethod,
    ModelGateway,
    ObjectPurpose,
    ObjectStore,
    ParseIR,
    ParseRoute,
    PdfReadyEventData,
    ProfileField,
    ProfileRequest,
    RenderFieldResult,
    RenderResult,
    RenderStatus,
    ResolutionMethod,
    RoleCode,
    RuleSnapshot,
    SensitivityLevel,
    SourceRef,
    SseEventType,
    StageChangedEventData,
    StorageBucket,
    TaskContext,
    TaskContextEntry,
    TaskEvent,
    TaskKind,
    TaskQuality,
    TaskSnapshot,
    TaskStage,
    TaskStatus,
    TemplateSource,
    TemplateStatus,
    ValueSourceTier,
)
from apd.evaluation import LocalEvaluationService, max_alert
from apd.ingest.validation import load_actor_principal
from apd.parsing.redaction import detect_credentials
from apd.pdf import LocalPdfEngine
from apd.policy import AccessContext, Permission, authorize
from apd.profiles import (
    AdHocFieldExtractor,
    ConfidenceCalibrator,
    DefaultProfileService,
    PostgresCompanyDirectory,
    collect_ad_hoc_specs,
    normalize_ein,
    normalize_legal_name_for_match,
    normalize_state,
)
from apd.storage import (
    AuditLogRepository,
    MinioObjectStore,
    PostgresAdvisoryLockManager,
    PostgresTaskStore,
    SeedRepository,
    StorageSettings,
    build_case_artifact_key,
    bytes32_to_hex,
    decrypt_json,
    encrypt_json,
    hex_to_bytes32,
    hmac_digest,
    session_scope,
    sha256_bytes,
    sha256_hex,
)
from apd.storage.models import (
    CompanyModel,
    CompanyPersonModel,
    CompanyProfileFieldModel,
    CompanyProfileVersionModel,
    DocumentModel,
    FieldEvidenceModel,
    FillFieldResultModel,
    FillTaskModel,
    ObjectModel,
    ParseArtifactModel,
    ParseJobModel,
    RoleModel,
    RuleSetModel,
    TaskModel,
    UploadBatchModel,
    UserRoleModel,
)
from apd.tasks import LeaseHeartbeat, TaskLeaseLostError, assert_task_lease_in_session
from apd.templates import (
    LocalTemplateRegistry,
    ensure_field_definition,
    load_template_schema_from_db,
)


def _pdf_contains_credentials(pdf_bytes: bytes) -> bool:
    """Inspect rendered PDF text and widget field values for residual credentials."""
    try:
        open_pdf: Any = pymupdf.open
        doc: Any = open_pdf(stream=pdf_bytes, filetype="pdf")
    except Exception:
        return detect_credentials(pdf_bytes.decode("utf-8", errors="ignore")) > 0
    try:
        for page in doc:
            page_text = page.get_text("text") or ""
            if page_text and detect_credentials(page_text) > 0:
                return True
            for widget in page.widgets() or ():
                val = getattr(widget, "field_value", None)
                if val is not None and detect_credentials(str(val)) > 0:
                    return True
        return False
    finally:
        doc.close()


class PostgresObjectIRLoader:
    """IRLoader reading verified ParseIR JSON blobs from PostgreSQL + ObjectStore."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        object_store: ObjectStore,
    ) -> None:
        self._session_factory = session_factory
        self._object_store = object_store

    def load_ir(self, ir_ref: IRRef) -> ParseIR:
        """Load and verify ParseIR for an IRRef."""
        try:
            obj_uuid = uuid.UUID(ir_ref.ir_object_id)
        except ValueError as exc:
            raise ApdContractError(
                ErrorCode.RESOURCE_NOT_FOUND,
                f"Invalid IR object_id {ir_ref.ir_object_id!r}",
            ) from exc

        with session_scope(self._session_factory) as session:
            obj = session.get(ObjectModel, obj_uuid)
            if obj is None:
                art = session.get(ParseArtifactModel, obj_uuid)
                if art is None and ir_ref.artifact_id:
                    try:
                        art = session.get(ParseArtifactModel, uuid.UUID(ir_ref.artifact_id))
                    except ValueError:
                        art = None
                if art is not None:
                    obj = session.get(ObjectModel, art.ir_object_id)
            if obj is None:
                raise ApdContractError(
                    ErrorCode.RESOURCE_NOT_FOUND,
                    f"IR object {ir_ref.ir_object_id} not found",
                )
            source_ref = SourceRef(
                object_id=str(obj.id),
                version_id=obj.version_id,
                sha256=bytes32_to_hex(obj.sha256),
                media_type=obj.media_type,
                sensitivity_level=SensitivityLevel(obj.sensitivity_level),
                doc_id=ir_ref.doc_id,
                size_bytes=obj.size_bytes,
            )

        raw_bytes = self._object_store.open_version(source_ref)
        return ParseIR.model_validate_json(raw_bytes.decode("utf-8"))


def encrypt_task_context_payload(
    encryption_key: str,
    *,
    application: dict[str, Any],
    ad_hoc: dict[str, Any],
) -> str:
    """Encrypt dynamic application/ad_hoc task_context values using Fernet."""
    token = encrypt_json(
        encryption_key,
        {"application": application, "ad_hoc": ad_hoc},
    )
    return token.decode("ascii")


def decrypt_task_context_payload(
    encryption_key: str,
    raw_ctx: dict[str, Any],
) -> tuple[dict[str, TaskContextEntry], dict[str, TaskContextEntry]]:
    """Decrypt application and ad_hoc TaskContextEntry maps from FillTaskModel.task_context."""
    token_str = raw_ctx.get("encrypted_payload")
    if isinstance(token_str, str) and token_str:
        decrypted = decrypt_json(encryption_key, token_str.encode("ascii"))
        raw_app = decrypted.get("application") or {}
        raw_adhoc = decrypted.get("ad_hoc") or {}
    else:
        raw_app = raw_ctx.get("application") or {}
        raw_adhoc = raw_ctx.get("ad_hoc") or {}

    app_map = {
        k: TaskContextEntry.model_validate(v)
        for k, v in raw_app.items()
        if isinstance(v, dict)
    }
    adhoc_map = {
        k: TaskContextEntry.model_validate(v)
        for k, v in raw_adhoc.items()
        if isinstance(v, dict)
    }
    return app_map, adhoc_map


def _is_profile_version_isolated(
    session: Session,
    ver: CompanyProfileVersionModel,
) -> bool:
    """Return True if a profile version was isolated by REBIND or MERGE."""
    batch = session.get(UploadBatchModel, ver.batch_id)
    if batch is None or batch.company_id != ver.company_id:
        return True
    doc_ids: list[uuid.UUID] = []
    for ref in ver.document_refs or []:
        if isinstance(ref, dict) and ref.get("doc_id"):
            try:
                doc_ids.append(uuid.UUID(str(ref["doc_id"])))
            except ValueError:
                continue
    if doc_ids:
        mismatched = session.execute(
            sa.select(sa.literal(1))
            .select_from(DocumentModel)
            .join(UploadBatchModel, DocumentModel.batch_id == UploadBatchModel.id)
            .where(
                DocumentModel.id.in_(doc_ids),
                sa.or_(
                    UploadBatchModel.company_id.is_(None),
                    UploadBatchModel.company_id != ver.company_id,
                ),
            )
            .limit(1)
        ).scalar_one_or_none()
        if mismatched is not None:
            return True
    return False


def load_base_profile_from_db(
    session: Session,
    profile_version_uuid: uuid.UUID,
) -> BaseProfile:
    """Load an immutable BaseProfile snapshot from PostgreSQL."""
    ver = session.get(CompanyProfileVersionModel, profile_version_uuid)
    if ver is None:
        raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Base profile version not found")
    if _is_profile_version_isolated(session, ver):
        raise ApdContractError(
            ErrorCode.TASK_STATE_CONFLICT,
            "Base profile version has been isolated due to company rebind or merge",
        )

    batch = session.get(UploadBatchModel, ver.batch_id)
    raw_res = (batch.resolution if batch and isinstance(batch.resolution, dict) else None) or {
        "method": ResolutionMethod.EXPLICIT.value,
        "alert_level": None,
    }
    resolution = CompanyResolution.model_validate(raw_res)

    field_rows = session.execute(
        sa.select(CompanyProfileFieldModel)
        .where(CompanyProfileFieldModel.profile_version_id == ver.id)
        .order_by(CompanyProfileFieldModel.field_path.asc())
    ).scalars().all()
    pf_ids = [r.id for r in field_rows]
    ev_by_pf: dict[uuid.UUID, list[EvidenceRef]] = {}
    if pf_ids:
        for ev in session.execute(
            sa.select(FieldEvidenceModel)
            .where(FieldEvidenceModel.profile_field_id.in_(pf_ids))
            .order_by(FieldEvidenceModel.created_at.asc())
        ).scalars().all():
            bbox_tuple: tuple[float, float, float, float] | None = None
            if isinstance(ev.bbox, list) and len(ev.bbox) == 4:
                bbox_tuple = (
                    float(ev.bbox[0]),
                    float(ev.bbox[1]),
                    float(ev.bbox[2]),
                    float(ev.bbox[3]),
                )
            ev_by_pf.setdefault(ev.profile_field_id, []).append(
                EvidenceRef(
                    artifact_id=str(ev.artifact_id),
                    doc_id=str(ev.doc_id),
                    page=ev.page,
                    element_id=ev.element_id,
                    evidence_snippet=ev.evidence_snippet,
                    bbox=bbox_tuple,
                    match_method=MatchMethod(ev.match_method),
                )
            )

    fields: list[ProfileField] = []
    top_conflicts: list[ConflictRecord] = []
    seen_conflict_keys: set[tuple[str, str, str | None]] = set()
    for fr in field_rows:
        confs = [ConflictRecord.model_validate(c) for c in (fr.conflicts or [])]
        for c in confs:
            ck = (c.field_path, c.decision.value, c.selected_value)
            if ck not in seen_conflict_keys:
                seen_conflict_keys.add(ck)
                top_conflicts.append(c)
        fields.append(
            ProfileField(
                profile_field_id=str(fr.id),
                field_path=fr.field_path,
                person_id=str(fr.person_id) if fr.person_id else None,
                raw_value=fr.raw_value,
                normalized_value=fr.normalized_value,
                value_source_tier=ValueSourceTier(fr.value_source_tier),
                confidence_score=float(fr.confidence_score),
                alert_level=AlertLevel(fr.alert_level),
                confirmation_status=ConfirmationStatus(fr.confirmation_status),
                evidence=ev_by_pf.get(fr.id, []),
                provenance=FieldProvenance.model_validate(fr.provenance or {}),
                conflicts=confs,
                reason=fr.reason,
            )
        )

    doc_refs = [DocumentRef.model_validate(d) for d in (ver.document_refs or [])]
    return BaseProfile(
        company_id=str(ver.company_id),
        resolution=resolution,
        profile_version_id=str(ver.id),
        version_no=ver.version_no,
        parent_id=str(ver.parent_id) if ver.parent_id else None,
        batch_id=str(ver.batch_id),
        document_refs=doc_refs,
        schema_version=ver.schema_version,
        rule_version=ver.rule_version,
        as_of_date=ver.as_of_date,
        sensitivity_level=SensitivityLevel(ver.sensitivity_level),
        input_hash=bytes32_to_hex(ver.input_hash),
        fields=fields,
        conflicts=top_conflicts,
    )


def persist_new_profile_version(
    session: Session,
    *,
    company_uuid: uuid.UUID,
    batch_uuid: uuid.UUID,
    actor_uuid: uuid.UUID,
    parent_uuid: uuid.UUID | None,
    profile: BaseProfile,
) -> tuple[CompanyProfileVersionModel, BaseProfile, bool]:
    """Persist a static BaseProfile version or reuse an identical existing version (no dupes)."""
    input_hash_hex = profile.input_hash or sha256_hex(
        json.dumps(
            {
                "company_id": str(company_uuid),
                "batch_id": str(batch_uuid),
                "as_of_date": profile.as_of_date.isoformat(),
                "rule_version": profile.rule_version,
            },
            sort_keys=True,
        ).encode("utf-8")
    )
    input_hash_bytes = hex_to_bytes32(input_hash_hex)

    existing_ver = session.execute(
        sa.select(CompanyProfileVersionModel)
        .where(
            CompanyProfileVersionModel.company_id == company_uuid,
            CompanyProfileVersionModel.batch_id == batch_uuid,
            CompanyProfileVersionModel.input_hash == input_hash_bytes,
        )
        .order_by(CompanyProfileVersionModel.version_no.desc())
        .limit(1)
    ).scalar_one_or_none()
    if existing_ver is not None and not _is_profile_version_isolated(session, existing_ver):
        loaded = load_base_profile_from_db(session, existing_ver.id)
        return existing_ver, loaded, False

    max_ver = session.execute(
        sa.select(sa.func.coalesce(sa.func.max(CompanyProfileVersionModel.version_no), 0)).where(
            CompanyProfileVersionModel.company_id == company_uuid
        )
    ).scalar_one()
    next_ver_no = int(max_ver) + 1

    new_ver = CompanyProfileVersionModel(
        company_id=company_uuid,
        version_no=next_ver_no,
        parent_id=parent_uuid,
        batch_id=batch_uuid,
        document_refs=[d.model_dump(mode="json") for d in profile.document_refs],
        schema_version=profile.schema_version,
        rule_version=profile.rule_version,
        as_of_date=profile.as_of_date,
        sensitivity_level=profile.sensitivity_level.value,
        input_hash=input_hash_bytes,
        created_by=actor_uuid,
    )
    session.add(new_ver)
    session.flush()

    # Map person_key (e.g. people.<key>.*) to CompanyPersonModel
    person_rows_by_key: dict[str, uuid.UUID] = {}
    persisted_fields: list[ProfileField] = []

    for pf in profile.fields:
        if pf.field_path.startswith(DYNAMIC_FIELD_PREFIXES):
            continue
        if pf.value_source_tier == ValueSourceTier.TEMPLATE_DEFAULT:
            continue

        person_uuid: uuid.UUID | None = None
        if pf.field_path.startswith("people."):
            parts = pf.field_path.split(".", 2)
            if len(parts) >= 2:
                pkey = parts[1]
                if pkey not in person_rows_by_key:
                    p_row = CompanyPersonModel(
                        company_id=company_uuid,
                        identity_digest=sha256_bytes(f"{company_uuid}:{pkey}".encode()),
                        created_by=actor_uuid,
                    )
                    session.add(p_row)
                    session.flush()
                    person_rows_by_key[pkey] = p_row.id
                person_uuid = person_rows_by_key[pkey]

        defn = ensure_field_definition(
            session,
            schema_version=profile.schema_version,
            field_path=pf.field_path,
        )
        field_row = CompanyProfileFieldModel(
            profile_version_id=new_ver.id,
            definition_id=defn.id,
            field_path=pf.field_path,
            person_id=person_uuid,
            raw_value=pf.raw_value,
            normalized_value=pf.normalized_value,
            value_source_tier=pf.value_source_tier.value,
            confidence_score=Decimal(str(round(pf.confidence_score, 5))),
            alert_level=pf.alert_level.value,
            confirmation_status=pf.confirmation_status.value,
            provenance=pf.provenance.model_dump(mode="json"),
            conflicts=[c.model_dump(mode="json") for c in pf.conflicts],
            reason=pf.reason,
        )
        session.add(field_row)
        session.flush()

        for ev in pf.evidence:
            if ev.artifact_id is None:
                continue
            try:
                art_uuid = uuid.UUID(ev.artifact_id)
                doc_uuid = uuid.UUID(ev.doc_id)
            except ValueError:
                continue
            if session.get(ParseArtifactModel, art_uuid) is None:
                continue
            session.add(
                FieldEvidenceModel(
                    profile_field_id=field_row.id,
                    artifact_id=art_uuid,
                    doc_id=doc_uuid,
                    page=ev.page,
                    element_id=ev.element_id,
                    evidence_snippet=ev.evidence_snippet,
                    bbox=list(ev.bbox) if ev.bbox else None,
                    match_method=(ev.match_method or MatchMethod.EXACT).value,
                )
            )

        persisted_fields.append(
            pf.model_copy(
                update={
                    "profile_field_id": str(field_row.id),
                    "person_id": str(person_uuid) if person_uuid else None,
                }
            )
        )

    persisted_profile = profile.model_copy(
        update={
            "profile_version_id": str(new_ver.id),
            "version_no": new_ver.version_no,
            "parent_id": str(parent_uuid) if parent_uuid else None,
            "fields": persisted_fields,
        }
    )
    return new_ver, persisted_profile, True


def load_batch_latest_ir_refs(session: Session, batch_uuid: uuid.UUID) -> list[IRRef]:
    """Collect the latest ParseArtifact IRRef for each document in a sealed batch."""
    batch = session.get(UploadBatchModel, batch_uuid)
    if batch is None:
        raise ApdContractError(ErrorCode.RESOURCE_NOT_FOUND, "Batch not found")

    docs = session.execute(
        sa.select(DocumentModel)
        .where(DocumentModel.batch_id == batch_uuid)
        .order_by(DocumentModel.created_at.asc(), DocumentModel.id.asc())
    ).scalars().all()
    if not docs:
        raise ApdContractError(ErrorCode.TASK_STATE_CONFLICT, "Batch contains no documents")

    ir_refs: list[IRRef] = []
    for doc in docs:
        latest_job = session.execute(
            sa.select(ParseJobModel, TaskModel)
            .join(TaskModel, TaskModel.id == ParseJobModel.task_id)
            .where(ParseJobModel.doc_id == doc.id)
            .order_by(ParseJobModel.created_at.desc())
            .limit(1)
        ).first()
        if latest_job is None:
            raise ApdContractError(
                ErrorCode.TASK_STATE_CONFLICT,
                f"Document {doc.id} has no parse job",
            )
        job_row, task_row = latest_job
        if task_row.status in (TaskStatus.QUEUED.value, TaskStatus.RUNNING.value):
            raise ApdContractError(
                ErrorCode.TASK_STATE_CONFLICT,
                f"Parse task {task_row.id} for document {doc.id} is not terminal",
            )
        art = session.execute(
            sa.select(ParseArtifactModel).where(
                ParseArtifactModel.parse_task_id == job_row.task_id
            )
        ).scalar_one_or_none()
        if art is not None:
            failed_page_nums = tuple(
                int(fp["page"])
                for fp in (art.failed_pages or [])
                if isinstance(fp, dict) and "page" in fp
            )
            ir_refs.append(
                IRRef(
                    doc_id=str(doc.id),
                    parse_task_id=str(job_row.task_id),
                    artifact_id=str(art.id),
                    ir_object_id=str(art.ir_object_id),
                    ir_hash=bytes32_to_hex(art.ir_hash),
                    schema_version=art.schema_version,
                    parser_version=art.parser_version,
                    route=ParseRoute(art.route),
                    sensitivity_level=SensitivityLevel(batch.sensitivity_level),
                    failed_pages=failed_page_nums,
                )
            )

    if not ir_refs:
        raise ApdContractError(
            ErrorCode.TASK_STATE_CONFLICT,
            "Batch has no extractable ParseIR artifacts",
        )
    return ir_refs


def load_rule_snapshot(session: Session, rule_version: str) -> RuleSnapshot:
    """Load a RuleSnapshot from rule_sets (auto-ensuring rules@1 baseline if needed)."""
    row = session.execute(
        sa.select(RuleSetModel).where(RuleSetModel.rule_version == rule_version)
    ).scalar_one_or_none()
    if row is None:
        if rule_version == "rules@1":
            row = SeedRepository().ensure_rule_set(
                session,
                rule_version="rules@1",
                definitions={"cbp_importer_suffix": "00"},
                published_at=datetime.now(UTC),
            )
        else:
            raise ApdContractError(
                ErrorCode.RESOURCE_NOT_FOUND,
                f"Rule set {rule_version!r} not found",
            )
    defs = dict(row.definitions or {})
    return RuleSnapshot(
        rule_version=row.rule_version,
        definitions=defs,
        digest=bytes32_to_hex(row.digest),
        default_rules_enabled=bool(defs.get("default_rules_enabled", False)),
    )


class FillTaskRunner:
    """Executes queued `FILL` tasks from VALIDATE through STORE."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        task_store: PostgresTaskStore,
        object_store: ObjectStore,
        settings: StorageSettings | None = None,
        model_gateway: ModelGateway | None = None,
        calibrator: ConfidenceCalibrator | None = None,
        engine: Engine | None = None,
        lock_manager: PostgresAdvisoryLockManager | None = None,
        audit_repo: AuditLogRepository | None = None,
        lease_owner: str = "worker-fill",
        lease_seconds: int = 120,
        renew_interval_seconds: float | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._task_store = task_store
        self._object_store = object_store
        self._settings = settings or StorageSettings()
        self._model_gateway = model_gateway
        self._calibrator = calibrator
        self._engine = engine
        self._lock_manager = lock_manager or PostgresAdvisoryLockManager()
        self._audit_repo = audit_repo or AuditLogRepository()
        self._lease_owner = lease_owner
        self._lease_seconds = lease_seconds
        self._renew_interval_seconds = renew_interval_seconds
        self._ir_loader = PostgresObjectIRLoader(
            session_factory=session_factory,
            object_store=object_store,
        )

    def _renew_lease_or_abort(self, task_id: str, revision: int) -> None:
        lease_until = datetime.now(UTC) + timedelta(seconds=self._lease_seconds)
        if not self._task_store.renew(task_id, self._lease_owner, revision, lease_until):
            raise TaskLeaseLostError(
                task_id,
                "FILL task lease expired or fenced before stage commit",
            )

    def _cleanup_unpublished_objects(self, refs: list[SourceRef]) -> None:
        if not refs:
            return
        with contextlib.suppress(Exception):
            if isinstance(self._object_store, MinioObjectStore):
                self._object_store.delete_unreferenced(refs, min_age_hours=0)
            else:
                self._object_store.delete_unreferenced(refs)

    def run_task(self, task_id: str) -> TaskSnapshot | None:
        """Claim and execute a queued FILL task; return None if not claimable."""
        lease_until = datetime.now(UTC) + timedelta(seconds=self._lease_seconds)
        claimed = self._task_store.claim(task_id, self._lease_owner, lease_until)
        if claimed is None:
            return None

        seq = int(claimed.last_event_id)
        rev = claimed.revision
        task_uuid = uuid.UUID(task_id)

        with session_scope(self._session_factory) as session:
            task_row = session.get(TaskModel, task_uuid)
            fill_row = session.get(FillTaskModel, task_uuid)
            if task_row is None or fill_row is None:
                return self._fail_task(
                    claimed,
                    seq=seq,
                    stage=TaskStage.VALIDATE,
                    code=ErrorCode.RESOURCE_NOT_FOUND,
                    ref_id=task_id,
                )
            batch = session.get(UploadBatchModel, fill_row.batch_id)
            tpl_row, obj_row, schema = load_template_schema_from_db(
                session, fill_row.template_id
            )
            if batch is None:
                return self._fail_task(
                    claimed,
                    seq=seq,
                    stage=TaskStage.VALIDATE,
                    code=ErrorCode.RESOURCE_NOT_FOUND,
                    ref_id=str(fill_row.batch_id),
                )
            if tpl_row.status != TemplateStatus.PUBLISHED.value:
                return self._fail_task(
                    claimed,
                    seq=seq,
                    stage=TaskStage.VALIDATE,
                    code=ErrorCode.TASK_STATE_CONFLICT,
                    ref_id=str(tpl_row.id),
                )

            raw_ctx = dict(fill_row.task_context or {})
            raw_ir_refs = (task_row.snapshot or {}).get("ir_refs") or raw_ctx.get("ir_refs") or []
            if raw_ir_refs:
                ir_refs = [IRRef.model_validate(item) for item in raw_ir_refs]
            else:
                try:
                    ir_refs = load_batch_latest_ir_refs(session, batch.id)
                except ApdContractError as exc:
                    return self._fail_task(
                        claimed,
                        seq=seq,
                        stage=TaskStage.VALIDATE,
                        code=exc.code,
                        ref_id=str(batch.id),
                    )

            app_entries, adhoc_entries = decrypt_task_context_payload(
                self._settings.encryption_key, raw_ctx
            )
            rules = load_rule_snapshot(session, tpl_row.rule_version)
            tpl_source = TemplateSource(
                template_id=str(tpl_row.id),
                template_key=tpl_row.template_key,
                version_no=tpl_row.version_no,
                mode=schema.mode,
                source_ref=SourceRef(
                    object_id=str(obj_row.id),
                    version_id=obj_row.version_id,
                    sha256=bytes32_to_hex(obj_row.sha256),
                    media_type=obj_row.media_type,
                    sensitivity_level=SensitivityLevel(obj_row.sensitivity_level),
                    size_bytes=obj_row.size_bytes,
                ),
            )
            font_policy = dict(tpl_row.font_policy or {})
            batch_id_uuid = batch.id
            batch_company_uuid = batch.company_id
            creator_uuid = task_row.created_by
            base_profile_ver_uuid = fill_row.base_profile_version_id
            source_task_uuid = fill_row.source_task_id
            defaults_applied = fill_row.defaults_applied
            as_of_date = fill_row.as_of_date
            sensitivity = SensitivityLevel(fill_row.sensitivity_level)
            total_units = len(schema.fields)

        # Load all frozen ParseIRs once (used for checklist, ad_hoc, and verify)
        ir_by_doc_id: dict[str, ParseIR] = {}
        checklist_cats: list[DocumentCategory] = []
        seen_cats: set[DocumentCategory] = set()
        for ref in ir_refs:
            self._renew_lease_or_abort(task_id, rev)
            ir = self._ir_loader.load_ir(ref)
            ir_by_doc_id[ref.doc_id] = ir
            for cls_item in ir.classifications:
                if cls_item.category is not None and cls_item.category not in seen_cats:
                    seen_cats.add(cls_item.category)
                    checklist_cats.append(cls_item.category)

        # --------------------------------------------------------------
        # Case A: Reuse existing BaseProfile (base_profile_version_id set)
        # --------------------------------------------------------------
        snap = claimed
        if base_profile_ver_uuid is not None:
            try:
                with session_scope(self._session_factory) as session:
                    base_profile = load_base_profile_from_db(session, base_profile_ver_uuid)
                    batch_now = session.get(UploadBatchModel, batch_id_uuid)
                    if batch_now is None or str(batch_now.company_id) != base_profile.company_id:
                        raise ApdContractError(
                            ErrorCode.TASK_STATE_CONFLICT,
                            "Batch binding no longer matches base_profile_version_id",
                        )
                    resolution = CompanyResolution.model_validate(batch_now.resolution)
                    base_profile = base_profile.model_copy(update={"resolution": resolution})
            except TaskLeaseLostError:
                raise
            except ApdContractError as exc:
                return self._fail_task(
                    snap,
                    seq=seq,
                    stage=TaskStage.VALIDATE,
                    code=exc.code,
                    ref_id=str(base_profile_ver_uuid),
                )
        else:
            # --------------------------------------------------------------
            # Case B: Initial batch fill -> EXTRACT -> FUSE -> persist BASE
            # --------------------------------------------------------------
            self._renew_lease_or_abort(task_id, rev)
            snap, seq = self._commit_stage(
                snap,
                seq=seq,
                stage=TaskStage.EXTRACT,
                completed_units=0,
                total_units=total_units,
            )
            rev = snap.revision

            self._renew_lease_or_abort(task_id, rev)
            snap, seq = self._commit_stage(
                snap,
                seq=seq,
                stage=TaskStage.FUSE,
                completed_units=0,
                total_units=total_units,
            )
            rev = snap.revision

            try:
                base_profile, created_new_ver = self._materialize_and_persist_profile(
                    task_id=task_id,
                    task_uuid=task_uuid,
                    batch_uuid=batch_id_uuid,
                    explicit_company_uuid=batch_company_uuid,
                    creator_uuid=creator_uuid,
                    ir_refs=ir_refs,
                    rules=rules,
                    as_of_date=as_of_date,
                    sensitivity=sensitivity,
                    expected_revision=rev,
                )
            except TaskLeaseLostError:
                raise
            except ApdContractError as exc:
                return self._fail_task(
                    snap,
                    seq=seq,
                    stage=TaskStage.FUSE,
                    code=exc.code,
                    ref_id=str(batch_id_uuid),
                )

            if created_new_ver:
                # Emit field_extracted events (zero raw values or snippets)
                ext_events: list[TaskEvent] = []
                for pf in base_profile.fields:
                    seq += 1
                    ext_events.append(
                        TaskEvent(
                            task_id=task_id,
                            id=seq,
                            event=SseEventType.FIELD_EXTRACTED,
                            data=FieldExtractedEventData(
                                task_id=task_id,
                                revision=rev + 1,
                                profile_version_id=base_profile.profile_version_id,
                                field_path=pf.field_path,
                                confirmation_status=pf.confirmation_status,
                                value_source_tier=pf.value_source_tier,
                            ),
                        )
                    )
                if ext_events:
                    snap = self._task_store.commit(
                        TaskSnapshot(
                            task_id=task_id,
                            kind=TaskKind.FILL,
                            status=TaskStatus.RUNNING,
                            stage=TaskStage.FUSE,
                            completed_units=0,
                            total_units=total_units,
                            revision=rev,
                            last_event_id=str(seq),
                        ),
                        ext_events,
                        expected_revision=rev,
                        lease_owner=self._lease_owner,
                    )
                    rev = snap.revision

        # --------------------------------------------------------------
        # MAP stage: Ad-hoc extraction (unless apply-defaults) + FillPlan
        # --------------------------------------------------------------
        self._renew_lease_or_abort(task_id, rev)
        snap, seq = self._commit_stage(
            snap,
            seq=seq,
            stage=TaskStage.MAP,
            completed_units=0,
            total_units=total_units,
        )
        rev = snap.revision

        if source_task_uuid is None and collect_ad_hoc_specs(schema):
            extractor = AdHocFieldExtractor(
                ir_loader=self._ir_loader,
                model_gateway=self._model_gateway,
            )
            with LeaseHeartbeat(
                task_store=self._task_store,
                task_id=task_id,
                lease_owner=self._lease_owner,
                revision=rev,
                lease_seconds=self._lease_seconds,
                interval_seconds=self._renew_interval_seconds,
            ) as hb:
                adhoc_entries = extractor.extract(
                    task_id=task_id,
                    schema=schema,
                    ir_refs=ir_refs,
                    as_of_date=as_of_date,
                    sensitivity_level=sensitivity,
                    allow_external_egress=(sensitivity == SensitivityLevel.NON_SENSITIVE),
                )
            hb.assert_active()
            with session_scope(self._session_factory) as session:
                assert_task_lease_in_session(
                    session,
                    task_uuid=task_uuid,
                    lease_owner=self._lease_owner,
                    expected_revision=rev,
                )
                f_row = session.get(FillTaskModel, task_uuid)
                if f_row is not None:
                    updated_ctx = dict(f_row.task_context or {})
                    updated_ctx["encrypted_payload"] = encrypt_task_context_payload(
                        self._settings.encryption_key,
                        application={k: v.model_dump(mode="json") for k, v in app_entries.items()},
                        ad_hoc={k: v.model_dump(mode="json") for k, v in adhoc_entries.items()},
                    )
                    f_row.task_context = updated_ctx

        with session_scope(self._session_factory) as session:
            batch_latest = session.get(UploadBatchModel, batch_id_uuid)
            binding_rev = batch_latest.binding_revision if batch_latest else 0

        task_context = TaskContext(
            binding_revision=binding_rev,
            resolution=base_profile.resolution,
            application=app_entries,
            ad_hoc=adhoc_entries,
            checklist_doc_categories=checklist_cats,
        )

        # If apply-defaults, ensure enabled_default_rules allows template's enabled default rules
        effective_rules = rules
        if defaults_applied:
            enabled_ids = set(rules.definitions.get("enabled_default_rules", []))
            for tf_spec in schema.fields:
                if tf_spec.default_rule is not None and tf_spec.default_rule.enabled:
                    enabled_ids.add(tf_spec.default_rule.rule_id)
            effective_rules = rules.model_copy(
                update={
                    "definitions": {
                        **rules.definitions,
                        "enabled_default_rules": sorted(enabled_ids),
                    }
                }
            )

        registry = LocalTemplateRegistry(self._object_store)
        try:
            self._renew_lease_or_abort(task_id, rev)
            fill_plan = registry.resolve(
                schema,
                base_profile,
                task_context,
                effective_rules,
                as_of_date,
                defaults_applied=defaults_applied,
            )
        except TaskLeaseLostError:
            raise
        except ApdContractError as exc:
            return self._fail_task(
                snap,
                seq=seq,
                stage=TaskStage.MAP,
                code=exc.code,
                ref_id=str(schema.template_id),
            )

        # --------------------------------------------------------------
        # RENDER stage
        # --------------------------------------------------------------
        self._renew_lease_or_abort(task_id, rev)
        snap, seq = self._commit_stage(
            snap,
            seq=seq,
            stage=TaskStage.RENDER,
            completed_units=0,
            total_units=total_units,
        )
        rev = snap.revision

        cjk_allowed_fields: set[str] = set(font_policy.get("cjk_allowed_fields") or [])
        for f_spec in schema.fields:
            if f_spec.constraints.get("allow_cjk"):
                cjk_allowed_fields.add(f_spec.field_id)
        allow_cjk = bool(font_policy.get("allow_cjk", False))

        pdf_engine = LocalPdfEngine(
            self._object_store,
            allow_cjk=allow_cjk,
            cjk_allowed_fields=cjk_allowed_fields,
        )
        try:
            with LeaseHeartbeat(
                task_store=self._task_store,
                task_id=task_id,
                lease_owner=self._lease_owner,
                revision=rev,
                lease_seconds=self._lease_seconds,
                interval_seconds=self._renew_interval_seconds,
            ) as hb:
                render_result = self._render_with_optional_permit(
                    pdf_engine, tpl_source, fill_plan
                )
            hb.assert_active()
        except TaskLeaseLostError:
            raise
        except ApdContractError as exc:
            return self._fail_task(
                snap,
                seq=seq,
                stage=TaskStage.RENDER,
                code=exc.code,
                ref_id=str(tpl_source.template_id),
            )

        # --------------------------------------------------------------
        # VERIFY stage (sync deterministic quality checks)
        # --------------------------------------------------------------
        self._renew_lease_or_abort(task_id, rev)
        snap, seq = self._commit_stage(
            snap,
            seq=seq,
            stage=TaskStage.VERIFY,
            completed_units=total_units,
            total_units=total_units,
        )
        rev = snap.revision

        eval_service = LocalEvaluationService(ir_by_doc_id=ir_by_doc_id)
        with LeaseHeartbeat(
            task_store=self._task_store,
            task_id=task_id,
            lease_owner=self._lease_owner,
            revision=rev,
            lease_seconds=self._lease_seconds,
            interval_seconds=self._renew_interval_seconds,
        ) as hb:
            task_quality = eval_service.verify(
                fill_plan, render_result, task_context, ir_refs
            )
        hb.assert_active()

        # --------------------------------------------------------------
        # STORE stage: persist results, PDF, Report, pdf_ready & stage_changed
        # --------------------------------------------------------------
        return self._store_results_and_complete(
            snap=snap,
            seq=seq,
            task_id=task_id,
            task_uuid=task_uuid,
            batch_id_uuid=batch_id_uuid,
            base_profile=base_profile,
            fill_plan=fill_plan,
            render_result=render_result,
            task_quality=task_quality,
            task_context=task_context,
            sensitivity=sensitivity,
            total_units=total_units,
        )

    def _find_matching_active_version(
        self,
        session: Session,
        *,
        company: CompanyModel,
        batch_uuid: uuid.UUID,
        rule_version: str,
        as_of_date: date,
        ir_refs: list[IRRef],
    ) -> tuple[CompanyProfileVersionModel, BaseProfile] | None:
        if company.active_profile_version_id is None:
            return None
        prev_ver = session.get(CompanyProfileVersionModel, company.active_profile_version_id)
        if prev_ver is None or prev_ver.batch_id != batch_uuid:
            return None
        if prev_ver.rule_version != rule_version or prev_ver.as_of_date != as_of_date:
            return None
        if _is_profile_version_isolated(session, prev_ver):
            return None
        ver_artifacts = sorted(
            str(d["artifact_id"])
            for d in (prev_ver.document_refs or [])
            if isinstance(d, dict) and d.get("artifact_id")
        )
        if ver_artifacts != sorted(r.artifact_id for r in ir_refs):
            return None
        return prev_ver, load_base_profile_from_db(session, prev_ver.id)

    def _materialize_and_persist_profile(
        self,
        *,
        task_id: str,
        task_uuid: uuid.UUID,
        batch_uuid: uuid.UUID,
        explicit_company_uuid: uuid.UUID | None,
        creator_uuid: uuid.UUID,
        ir_refs: list[IRRef],
        rules: RuleSnapshot,
        as_of_date: date,
        sensitivity: SensitivityLevel,
        expected_revision: int,
    ) -> tuple[BaseProfile, bool]:
        with session_scope(self._session_factory) as session:
            creator_actor = load_actor_principal(session, creator_uuid)
            existing_base: BaseProfile | None = None
            if explicit_company_uuid is not None:
                comp = session.get(CompanyModel, explicit_company_uuid)
                if comp is None:
                    raise ApdContractError(
                        ErrorCode.RESOURCE_NOT_FOUND, "Bound company not found"
                    )
                reusable = self._find_matching_active_version(
                    session,
                    company=comp,
                    batch_uuid=batch_uuid,
                    rule_version=rules.rule_version,
                    as_of_date=as_of_date,
                    ir_refs=ir_refs,
                )
                if reusable is not None:
                    assert_task_lease_in_session(
                        session,
                        task_uuid=task_uuid,
                        lease_owner=self._lease_owner,
                        expected_revision=expected_revision,
                    )
                    prev_ver, reusable_profile = reusable
                    batch = session.get(UploadBatchModel, batch_uuid)
                    task_row = session.get(TaskModel, task_uuid)
                    fill_row = session.get(FillTaskModel, task_uuid)
                    assert batch is not None and task_row is not None and fill_row is not None
                    task_row.company_id = explicit_company_uuid
                    fill_row.base_profile_version_id = prev_ver.id
                    ctx = dict(fill_row.task_context or {})
                    ctx["binding_revision"] = batch.binding_revision
                    ctx["resolution"] = dict(batch.resolution)
                    fill_row.task_context = ctx
                    refreshed = reusable_profile.model_copy(
                        update={"resolution": CompanyResolution.model_validate(batch.resolution)}
                    )
                    return refreshed, False
                if comp.active_profile_version_id is not None:
                    active_ver = session.get(
                        CompanyProfileVersionModel, comp.active_profile_version_id
                    )
                    if active_ver is not None and not _is_profile_version_isolated(
                        session, active_ver
                    ):
                        existing_base = load_base_profile_from_db(session, active_ver.id)

        directory = PostgresCompanyDirectory(
            self._session_factory, hmac_key=self._settings.hmac_key
        )
        profile_svc = DefaultProfileService(
            ir_loader=self._ir_loader,
            company_directory=directory,
            model_gateway=self._model_gateway,
            calibrator=self._calibrator,
        )

        with LeaseHeartbeat(
            task_store=self._task_store,
            task_id=task_id,
            lease_owner=self._lease_owner,
            revision=expected_revision,
            lease_seconds=self._lease_seconds,
            interval_seconds=self._renew_interval_seconds,
        ) as hb:
            materialized = profile_svc.materialize(
                ProfileRequest(
                    company_id=str(explicit_company_uuid) if explicit_company_uuid else None,
                    batch_id=str(batch_uuid),
                    ir_refs=ir_refs,
                    base_profile=existing_base,
                    rules=rules,
                    as_of_date=as_of_date,
                )
            )
        hb.assert_active()

        resolved_company_uuid = uuid.UUID(materialized.company_id)

        with session_scope(self._session_factory) as session:
            self._lock_manager.xact_lock(session, f"company_profile:{resolved_company_uuid}")
            task_row = assert_task_lease_in_session(
                session,
                task_uuid=task_uuid,
                lease_owner=self._lease_owner,
                expected_revision=expected_revision,
            )
            batch = session.execute(
                sa.select(UploadBatchModel)
                .where(UploadBatchModel.id == batch_uuid)
                .with_for_update()
            ).scalar_one()
            company = session.execute(
                sa.select(CompanyModel)
                .where(CompanyModel.id == resolved_company_uuid)
                .with_for_update(key_share=True)
            ).scalar_one()
            fill_row = session.get(FillTaskModel, task_uuid)
            assert fill_row is not None

            if batch.company_id is None:
                if materialized.resolution.method == ResolutionMethod.CREATED:
                    if not authorize(
                        creator_actor,
                        AccessContext(permission=Permission.COMPANY_CREATE),
                    ).allowed:
                        raise ApdContractError(
                            ErrorCode.AUTH_FORBIDDEN,
                            "Creator lacks permission to auto-create company",
                        )
                    op_role = session.execute(
                        sa.select(RoleModel).where(RoleModel.code == RoleCode.OPERATOR.value)
                    ).scalar_one_or_none()
                    if op_role is None:
                        op_role = RoleModel(code=RoleCode.OPERATOR.value, permissions=[])
                        session.add(op_role)
                        session.flush()
                    existing_grant = session.execute(
                        sa.select(UserRoleModel).where(
                            UserRoleModel.user_id == creator_uuid,
                            UserRoleModel.role_id == op_role.id,
                            UserRoleModel.company_id == resolved_company_uuid,
                        )
                    ).scalar_one_or_none()
                    if existing_grant is None:
                        session.add(
                            UserRoleModel(
                                user_id=creator_uuid,
                                role_id=op_role.id,
                                company_id=resolved_company_uuid,
                                permissions=[],
                            )
                        )
                else:
                    if not authorize(
                        creator_actor,
                        AccessContext(
                            permission=Permission.FILL_TRIGGER,
                            company_id=str(resolved_company_uuid),
                        ),
                    ).allowed:
                        raise ApdContractError(
                            ErrorCode.AUTH_FORBIDDEN,
                            "Creator is not authorized for resolved company",
                        )

                batch.company_id = resolved_company_uuid
                batch.binding_revision += 1
                batch.resolution = materialized.resolution.model_dump(mode="json")

                # Propagate resolved company_id to batch parse jobs and task_row
                doc_ids = [
                    d
                    for d in session.execute(
                        sa.select(DocumentModel.id).where(DocumentModel.batch_id == batch.id)
                    )
                    .scalars()
                    .all()
                ]
                if doc_ids:
                    parse_task_ids = [
                        pt
                        for pt in session.execute(
                            sa.select(ParseJobModel.task_id).where(
                                ParseJobModel.doc_id.in_(doc_ids)
                            )
                        )
                        .scalars()
                        .all()
                    ]
                    if parse_task_ids:
                        session.execute(
                            sa.update(TaskModel)
                            .where(TaskModel.id.in_(parse_task_ids))
                            .values(company_id=resolved_company_uuid)
                        )

            else:
                if batch.company_id != resolved_company_uuid:
                    raise ApdContractError(
                        ErrorCode.TASK_STATE_CONFLICT,
                        "Resolved company differs from bound batch company",
                    )

            # Update company HMAC identity digests only from verified/non-conflicted fields
            self._maybe_update_company_digests(session, company, materialized)

            reusable_locked = self._find_matching_active_version(
                session,
                company=company,
                batch_uuid=batch.id,
                rule_version=rules.rule_version,
                as_of_date=as_of_date,
                ir_refs=ir_refs,
            )
            if reusable_locked is not None:
                ver_row, persisted_profile = reusable_locked
                created_new = False
            else:
                parent_uuid = (
                    uuid.UUID(existing_base.profile_version_id)
                    if existing_base is not None
                    else company.active_profile_version_id
                )
                ver_row, persisted_profile, created_new = persist_new_profile_version(
                    session,
                    company_uuid=resolved_company_uuid,
                    batch_uuid=batch.id,
                    actor_uuid=creator_uuid,
                    parent_uuid=parent_uuid,
                    profile=materialized,
                )

                if created_new:
                    company.active_profile_version_id = ver_row.id
                    company.revision += 1

            task_row.company_id = resolved_company_uuid
            fill_row.base_profile_version_id = ver_row.id
            ctx = dict(fill_row.task_context or {})
            ctx["binding_revision"] = batch.binding_revision
            ctx["resolution"] = dict(batch.resolution)
            fill_row.task_context = ctx

            # Refresh persisted resolution on profile
            persisted_profile = persisted_profile.model_copy(
                update={"resolution": CompanyResolution.model_validate(batch.resolution)}
            )
            return persisted_profile, created_new

    def _maybe_update_company_digests(
        self,
        session: Session,
        company: CompanyModel,
        profile: BaseProfile,
    ) -> None:
        by_path = {f.field_path: f for f in profile.fields}
        ein_f = by_path.get("company.ein")
        if (
            ein_f is not None
            and ein_f.normalized_value is not None
            and not ein_f.conflicts
            and ein_f.confirmation_status
            in (ConfirmationStatus.AUTO_CONFIRMED, ConfirmationStatus.HUMAN_CONFIRMED)
        ):
            norm_ein = normalize_ein(str(ein_f.normalized_value)).normalized_value
            if norm_ein:
                dig = hmac_digest(self._settings.hmac_key, norm_ein)
                if company.ein_digest is None:
                    other = session.execute(
                        sa.select(CompanyModel.id).where(
                            CompanyModel.ein_digest == dig,
                            CompanyModel.id != company.id,
                        )
                    ).scalar_one_or_none()
                    if other is not None:
                        raise ApdContractError(
                            ErrorCode.TASK_STATE_CONFLICT,
                            "Extracted EIN already belongs to another company",
                        )
                    company.ein_digest = dig
                elif company.ein_digest != dig:
                    raise ApdContractError(
                        ErrorCode.TASK_STATE_CONFLICT,
                        "Extracted EIN contradicts company EIN",
                    )

        name_f = by_path.get("company.legal_name")
        state_f = by_path.get("company.registration_state")
        if (
            company.name_state_digest is None
            and name_f is not None
            and state_f is not None
            and name_f.normalized_value is not None
            and state_f.normalized_value is not None
            and not name_f.conflicts
            and name_f.confirmation_status
            in (ConfirmationStatus.AUTO_CONFIRMED, ConfirmationStatus.HUMAN_CONFIRMED)
        ):
            norm_name = normalize_legal_name_for_match(str(name_f.normalized_value))
            norm_state = normalize_state(str(state_f.normalized_value)).normalized_value
            if norm_name and norm_state:
                company.name_state_digest = hmac_digest(
                    self._settings.hmac_key, f"{norm_name}|{norm_state}"
                )

    def _store_results_and_complete(
        self,
        *,
        snap: TaskSnapshot,
        seq: int,
        task_id: str,
        task_uuid: uuid.UUID,
        batch_id_uuid: uuid.UUID,
        base_profile: BaseProfile,
        fill_plan: Any,
        render_result: RenderResult,
        task_quality: TaskQuality,
        task_context: TaskContext,
        sensitivity: SensitivityLevel,
        total_units: int,
    ) -> TaskSnapshot:
        quality_by_fid = {fq.field_id: fq for fq in task_quality.field_qualities}
        plan_by_fid = {fp.field_id: fp for fp in fill_plan.fields}
        render_failed = (
            render_result.render_check.failed_count > 0
            or render_result.pdf_bytes is None
            or any(
                chk.code == ErrorCode.PDF_VERIFY_FAILED and not chk.passed
                for fq in task_quality.field_qualities
                for chk in fq.checks
            )
        )

        # Build report JSON and perform ALL credential & render checks BEFORE any ObjectStore write.
        merged_results: list[tuple[RenderFieldResult, AlertLevel, str | None]] = []
        all_conflicts: list[ConflictRecord] = list(base_profile.conflicts)
        seen_c = {(c.field_path, c.decision.value, c.selected_value) for c in all_conflicts}
        report_items: list[dict[str, Any]] = []

        for rf in render_result.field_results:
            fq = quality_by_fid.get(rf.field_id)
            fp = plan_by_fid.get(rf.field_id)
            eff_alert = (
                max_alert(rf.alert_level, fq.alert_level) if fq is not None else rf.alert_level
            )
            eff_reason = rf.reason
            if fq is not None and fq.reasons:
                joined_fq = "; ".join(dict.fromkeys(fq.reasons))
                if not eff_reason:
                    eff_reason = joined_fq
            merged_results.append((rf, eff_alert, eff_reason))

            for c in rf.conflicts:
                ck = (c.field_path, c.decision.value, c.selected_value)
                if ck not in seen_c:
                    seen_c.add(ck)
                    all_conflicts.append(c)

            ev_list = [e.model_dump(mode="json") for e in (fp.evidence if fp else [])]
            pending_action: str | None = None
            if rf.render_status == RenderStatus.FAILED:
                pending_action = "FIX_RENDER_OR_TEMPLATE"
            elif rf.render_status == RenderStatus.BLANK and fp and fp.required:
                pending_action = "PROVIDE_REQUIRED_INPUT"
            elif eff_alert == AlertLevel.RED:
                pending_action = "REVIEW_RED_ALERT"
            elif eff_alert == AlertLevel.YELLOW:
                pending_action = "REVIEW_YELLOW_ALERT"

            report_items.append(
                {
                    "template_field_id": rf.template_field_id or "",
                    "field_id": rf.field_id,
                    "output_value": rf.output_value,
                    "value_source_tier": rf.value_source_tier.value,
                    "confidence_score": (
                        fq.confidence_score if fq is not None else rf.confidence_score
                    ),
                    "alert_level": eff_alert.value,
                    "conflicts": [c.model_dump(mode="json") for c in rf.conflicts],
                    "render_status": rf.render_status.value,
                    "reason": eff_reason,
                    "inputs": [inp.model_dump(mode="json") for inp in rf.inputs],
                    "evidence": ev_list,
                    "pending_action": pending_action,
                }
            )

        tier_counts: dict[str, int] = {}
        alert_counts: dict[str, int] = {}
        for _, eff_alert, _ in merged_results:
            alert_counts[eff_alert.value] = alert_counts.get(eff_alert.value, 0) + 1
        for rf, _, _ in merged_results:
            tier_counts[rf.value_source_tier.value] = (
                tier_counts.get(rf.value_source_tier.value, 0) + 1
            )

        report_payload: dict[str, Any] = {
            "task_id": task_id,
            "task_trust_score": task_quality.task_trust_score,
            "has_red_alerts": task_quality.has_red_alerts,
            "resolution": task_context.resolution.model_dump(mode="json"),
            "conflicts": [c.model_dump(mode="json") for c in all_conflicts],
            "summary": {
                "total_fields": len(merged_results),
                "verified_count": render_result.render_check.verified_count,
                "blank_count": render_result.render_check.blank_count,
                "failed_count": render_result.render_check.failed_count,
                "tier_counts": tier_counts,
                "alert_counts": alert_counts,
            },
            "missing_required": list(task_quality.missing_required),
            "uncovered_documents": list(task_quality.uncovered_documents),
            "checks": [c.model_dump(mode="json") for c in task_quality.checks],
            "items": report_items,
        }
        report_json = json.dumps(report_payload, ensure_ascii=False, separators=(",", ":"))

        has_credential_leak = (
            detect_credentials(report_json) > 0
            or any(err.code == ErrorCode.POLICY_EGRESS_DENIED for err in task_quality.errors)
            or any(
                chk.code == ErrorCode.POLICY_EGRESS_DENIED and not chk.passed
                for chk in task_quality.checks
            )
            or any(
                chk.code == ErrorCode.POLICY_EGRESS_DENIED and not chk.passed
                for fq in task_quality.field_qualities
                for chk in fq.checks
            )
            or any(
                rf.output_value is not None and detect_credentials(str(rf.output_value)) > 0
                for rf in render_result.field_results
            )
            or (
                render_result.pdf_bytes is not None
                and _pdf_contains_credentials(render_result.pdf_bytes)
            )
        )
        if has_credential_leak:
            return self._fail_task(
                snap,
                seq=seq,
                stage=TaskStage.VERIFY,
                code=ErrorCode.POLICY_EGRESS_DENIED,
                ref_id=task_id,
            )

        self._renew_lease_or_abort(task_id, snap.revision)

        uploaded_refs: list[SourceRef] = []
        pdf_obj_uuid: uuid.UUID | None = None
        try:
            if not render_failed and render_result.pdf_bytes is not None:
                pdf_bytes = render_result.pdf_bytes
                pdf_sha = sha256_hex(pdf_bytes)
                pdf_obj_uuid = uuid.uuid4()
                pdf_key = build_case_artifact_key(
                    company_id=base_profile.company_id,
                    batch_id=str(batch_id_uuid),
                    task_id=task_id,
                    kind="pdf",
                    sha256=pdf_sha,
                )
                pdf_ref = SourceRef(
                    object_id=str(pdf_obj_uuid),
                    version_id="pending",
                    sha256=pdf_sha,
                    media_type="application/pdf",
                    sensitivity_level=sensitivity,
                    batch_id=str(batch_id_uuid),
                    company_id=base_profile.company_id,
                    size_bytes=len(pdf_bytes),
                )
                put_kwargs: dict[str, Any] = {}
                if hasattr(self._object_store, "ensure_buckets"):
                    put_kwargs = {
                        "bucket": StorageBucket.CASE_ARTIFACTS,
                        "object_key": pdf_key,
                        "purpose": ObjectPurpose.PDF,
                    }
                stored_pdf = self._object_store.put_verified(
                    pdf_ref, pdf_bytes, expected_sha256=pdf_sha, **put_kwargs
                )
                uploaded_refs.append(stored_pdf)
                pdf_obj_uuid = uuid.UUID(stored_pdf.object_id)

            report_bytes = report_json.encode("utf-8")
            report_sha = sha256_hex(report_bytes)
            report_obj_uuid = uuid.uuid4()
            report_key = build_case_artifact_key(
                company_id=base_profile.company_id,
                batch_id=str(batch_id_uuid),
                task_id=task_id,
                kind="report",
                sha256=report_sha,
            )
            report_ref = SourceRef(
                object_id=str(report_obj_uuid),
                version_id="pending",
                sha256=report_sha,
                media_type="application/json",
                sensitivity_level=sensitivity,
                batch_id=str(batch_id_uuid),
                company_id=base_profile.company_id,
                size_bytes=len(report_bytes),
            )
            rep_kwargs: dict[str, Any] = {}
            if hasattr(self._object_store, "ensure_buckets"):
                rep_kwargs = {
                    "bucket": StorageBucket.CASE_ARTIFACTS,
                    "object_key": report_key,
                    "purpose": ObjectPurpose.REPORT,
                }
            stored_report = self._object_store.put_verified(
                report_ref, report_bytes, expected_sha256=report_sha, **rep_kwargs
            )
            uploaded_refs.append(stored_report)
            report_obj_uuid = uuid.UUID(stored_report.object_id)

            with session_scope(self._session_factory) as session:
                assert_task_lease_in_session(
                    session,
                    task_uuid=task_uuid,
                    lease_owner=self._lease_owner,
                    expected_revision=snap.revision,
                )
                fill_row = session.execute(
                    sa.select(FillTaskModel)
                    .where(FillTaskModel.task_id == task_uuid)
                    .with_for_update()
                ).scalar_one()
                fill_row.base_profile_version_id = uuid.UUID(base_profile.profile_version_id)
                fill_row.task_trust_score = Decimal(str(round(task_quality.task_trust_score, 5)))
                fill_row.has_red_alerts = task_quality.has_red_alerts
                fill_row.pdf_object_id = pdf_obj_uuid
                fill_row.report_object_id = report_obj_uuid
                fill_row.render_check = render_result.render_check.model_dump(mode="json")

                session.execute(
                    sa.delete(FillFieldResultModel).where(
                        FillFieldResultModel.fill_task_id == task_uuid
                    )
                )
                for rf, eff_alert, eff_reason in merged_results:
                    if not rf.template_field_id:
                        continue
                    fq = quality_by_fid.get(rf.field_id)
                    conf_val = fq.confidence_score if fq is not None else rf.confidence_score
                    prov_dict = rf.provenance.model_dump(mode="json")
                    if not prov_dict.get("inputs") and rf.inputs:
                        prov_dict["inputs"] = [i.model_dump(mode="json") for i in rf.inputs]
                    # Keep evidence refs accessible in provenance for report & orphan checks
                    fp = plan_by_fid.get(rf.field_id)
                    if fp and fp.evidence:
                        prov_dict["evidence"] = [e.model_dump(mode="json") for e in fp.evidence]

                    session.add(
                        FillFieldResultModel(
                            fill_task_id=task_uuid,
                            template_field_id=uuid.UUID(rf.template_field_id),
                            value_source_tier=rf.value_source_tier.value,
                            output_value=rf.output_value,
                            confidence_score=Decimal(str(round(conf_val, 5))),
                            alert_level=eff_alert.value,
                            conflicts=[c.model_dump(mode="json") for c in rf.conflicts],
                            provenance=prov_dict,
                            reason=eff_reason,
                            render_status=rf.render_status.value,
                        )
                    )

            # Combine errors without duplicating identical (scope, ref_id, code)
            combined_errors: list[ErrorItem] = []
            seen_err: set[tuple[str, str, str]] = set()
            for err in [*render_result.errors, *task_quality.errors]:
                ek = (err.scope.value, err.ref_id, err.code.value)
                if ek not in seen_err:
                    seen_err.add(ek)
                    combined_errors.append(err)

            if render_failed:
                final_status = TaskStatus.FAILED
                top_error_code: ErrorCode | None = ErrorCode.PDF_VERIFY_FAILED
            elif (
                task_quality.missing_required
                or task_quality.uncovered_documents
                or task_quality.has_red_alerts
                or combined_errors
            ):
                final_status = TaskStatus.PARTIAL_SUCCESS
                top_error_code = (
                    ErrorCode.FIELD_REQUIRED_MISSING if task_quality.missing_required else None
                )
            else:
                final_status = TaskStatus.SUCCEEDED
                top_error_code = None

            next_rev = snap.revision + 1
            events: list[TaskEvent] = []
            if not render_failed and pdf_obj_uuid is not None:
                seq += 1
                events.append(
                    TaskEvent(
                        task_id=task_id,
                        id=seq,
                        event=SseEventType.PDF_READY,
                        data=PdfReadyEventData(
                            task_id=task_id,
                            revision=next_rev,
                            base_profile_version_id=base_profile.profile_version_id,
                            pdf_available=True,
                            has_red_alerts=task_quality.has_red_alerts,
                        ),
                    )
                )
            for err in combined_errors:
                seq += 1
                events.append(
                    TaskEvent(
                        task_id=task_id,
                        id=seq,
                        event=SseEventType.ERROR,
                        data=ErrorEventData(
                            task_id=task_id,
                            revision=next_rev,
                            code=err.code,
                            scope=err.scope,
                            ref_id=err.ref_id,
                            retryable=err.retryable,
                        ),
                    )
                )
            seq += 1
            events.append(
                TaskEvent(
                    task_id=task_id,
                    id=seq,
                    event=SseEventType.STAGE_CHANGED,
                    data=StageChangedEventData(
                        task_id=task_id,
                        revision=next_rev,
                        status=final_status,
                        stage=TaskStage.STORE,
                        completed_units=total_units,
                        total_units=total_units,
                    ),
                )
            )

            return self._task_store.commit(
                TaskSnapshot(
                    task_id=task_id,
                    kind=TaskKind.FILL,
                    status=final_status,
                    stage=TaskStage.STORE,
                    completed_units=total_units,
                    total_units=total_units,
                    revision=snap.revision,
                    last_event_id=str(seq),
                    error_code=top_error_code,
                    errors=combined_errors,
                ),
                events,
                expected_revision=snap.revision,
                lease_owner=self._lease_owner,
            )
        except Exception:
            with contextlib.suppress(Exception), session_scope(self._session_factory) as session:
                f_row = session.get(FillTaskModel, task_uuid)
                if f_row is not None:
                    if pdf_obj_uuid is not None and f_row.pdf_object_id == pdf_obj_uuid:
                        f_row.pdf_object_id = None
                    if f_row.report_object_id == report_obj_uuid:
                        f_row.report_object_id = None
                session.execute(
                    sa.delete(FillFieldResultModel).where(
                        FillFieldResultModel.fill_task_id == task_uuid
                    )
                )
            self._cleanup_unpublished_objects(uploaded_refs)
            raise

    def _render_with_optional_permit(
        self,
        pdf_engine: LocalPdfEngine,
        tpl_source: TemplateSource,
        fill_plan: Any,
    ) -> RenderResult:
        if self._engine is not None:
            with self._lock_manager.heavy_compute_permit(
                self._engine, is_eval=False, blocking=True
            ):
                return pdf_engine.render(tpl_source, fill_plan)
        return pdf_engine.render(tpl_source, fill_plan)

    def _commit_stage(
        self,
        snap: TaskSnapshot,
        *,
        seq: int,
        stage: TaskStage,
        completed_units: int,
        total_units: int,
    ) -> tuple[TaskSnapshot, int]:
        next_seq = seq + 1
        updated = self._task_store.commit(
            TaskSnapshot(
                task_id=snap.task_id,
                kind=TaskKind.FILL,
                status=TaskStatus.RUNNING,
                stage=stage,
                completed_units=completed_units,
                total_units=total_units,
                revision=snap.revision,
                last_event_id=str(next_seq),
            ),
            [
                TaskEvent(
                    task_id=snap.task_id,
                    id=next_seq,
                    event=SseEventType.STAGE_CHANGED,
                    data=StageChangedEventData(
                        task_id=snap.task_id,
                        revision=snap.revision + 1,
                        status=TaskStatus.RUNNING,
                        stage=stage,
                        completed_units=completed_units,
                        total_units=total_units,
                    ),
                )
            ],
            expected_revision=snap.revision,
            lease_owner=self._lease_owner,
        )
        return updated, next_seq

    def _fail_task(
        self,
        snap: TaskSnapshot,
        *,
        seq: int,
        stage: TaskStage,
        code: ErrorCode,
        ref_id: str,
    ) -> TaskSnapshot:
        next_rev = snap.revision + 1
        err_item = ErrorItem(
            scope=ErrorScope.TASK,
            ref_id=ref_id,
            code=code,
            retryable=False,
        )
        ev1 = TaskEvent(
            task_id=snap.task_id,
            id=seq + 1,
            event=SseEventType.ERROR,
            data=ErrorEventData(
                task_id=snap.task_id,
                revision=next_rev,
                code=code,
                scope=ErrorScope.TASK,
                ref_id=ref_id,
                retryable=False,
            ),
        )
        ev2 = TaskEvent(
            task_id=snap.task_id,
            id=seq + 2,
            event=SseEventType.STAGE_CHANGED,
            data=StageChangedEventData(
                task_id=snap.task_id,
                revision=next_rev,
                status=TaskStatus.FAILED,
                stage=stage,
                completed_units=snap.completed_units,
                total_units=snap.total_units,
            ),
        )
        return self._task_store.commit(
            TaskSnapshot(
                task_id=snap.task_id,
                kind=TaskKind.FILL,
                status=TaskStatus.FAILED,
                stage=stage,
                completed_units=snap.completed_units,
                total_units=snap.total_units,
                revision=snap.revision,
                last_event_id=str(seq + 2),
                error_code=code,
                errors=[err_item],
            ),
            [ev1, ev2],
            expected_revision=snap.revision,
            lease_owner=self._lease_owner,
        )
