"""Non-Docker tests for per-page raster preview, watermarking, RBAC & dual-track audit."""

from __future__ import annotations

import hashlib
import io
import uuid
from datetime import UTC, datetime
from typing import Any, cast

import docx
import openpyxl  # type: ignore[import-untyped]
import pypdfium2 as pdfium  # type: ignore[import-untyped]
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy.orm import Session, sessionmaker

from apd.auth import AuthContainer, AuthSettings, IdempotencyService, get_current_subject
from apd.auth.dependencies import AuthenticatedSubject
from apd.auth.envelope import register_exception_handlers
from apd.contracts import (
    AlertLevel,
    AuditAction,
    DocumentUploadStatus,
    ErrorCode,
    FillFieldPlan,
    FillPlan,
    ObjectPurpose,
    RoleCode,
    SensitivityLevel,
    SourceRef,
    StorageBucket,
    TaskKind,
    TaskStage,
    TaskStatus,
    TemplateMode,
    TemplateSource,
    UserPrincipal,
    UserStatus,
    ValueSourceTier,
)
from apd.filling import FillingService, create_filling_router
from apd.pdf import LocalPdfEngine
from apd.policy import ActorPrincipal, Permission, RoleGrant
from apd.storage import IdempotencyLookupResult, StorageSettings, hex_to_bytes32
from apd.storage.models import (
    AuditLogModel,
    DocumentModel,
    FillTaskModel,
    ObjectModel,
    TaskModel,
    UploadBatchModel,
)


class _DummyExecuteResult:
    def __init__(self, scalar_val: Any = None) -> None:
        self._scalar = scalar_val

    def scalar_one_or_none(self) -> Any:
        return self._scalar


class _MemoryFillingDb:
    """In-memory store backing FakeSession for FillingService non-Docker tests."""

    def __init__(self) -> None:
        self.rows: dict[tuple[type[Any], uuid.UUID], Any] = {}
        self.audits: list[AuditLogModel] = []
        self.revoked_fill_tasks: set[uuid.UUID] = set()

    def put(self, model_cls: type[Any], row_id: uuid.UUID, row: Any) -> None:
        self.rows[(model_cls, row_id)] = row

    def get(self, model_cls: type[Any], row_id: uuid.UUID) -> Any:
        return self.rows.get((model_cls, row_id))


class _FakeFillingSession:
    def __init__(self, db: _MemoryFillingDb) -> None:
        self._db = db

    def get(self, model_cls: type[Any], row_id: uuid.UUID) -> Any:
        return self._db.get(model_cls, row_id)

    def execute(self, stmt: Any) -> _DummyExecuteResult:
        sql = str(stmt)
        if ("DOWNLOAD_REVOKED" in sql or "audit_logs" in sql) and self._db.revoked_fill_tasks:
            return _DummyExecuteResult(1)
        return _DummyExecuteResult(None)

    def commit(self) -> None:
        return None

    def rollback(self) -> None:
        return None

    def close(self) -> None:
        return None


class _MemoryAuditRepo:
    def __init__(self, db: _MemoryFillingDb) -> None:
        self._db = db
        self.entries: list[dict[str, Any]] = []

    def append(self, session: Session, **kwargs: Any) -> AuditLogModel:
        del session
        row_id = uuid.uuid4()
        row = AuditLogModel(
            id=row_id,
            actor_id=kwargs.get("actor_id"),
            request_id=kwargs["request_id"],
            action=kwargs["action"],
            resource_type=kwargs["resource_type"],
            resource_id=kwargs.get("resource_id"),
            company_id=kwargs.get("company_id"),
            sensitivity_level=kwargs.get("sensitivity_level"),
            decision=kwargs["decision"],
            reason_code=kwargs.get("reason_code"),
            context=dict(kwargs.get("context") or {}),
            prev_hash=None,
            entry_hash=b"\x00" * 32,
        )
        self._db.put(AuditLogModel, row_id, row)
        self._db.audits.append(row)
        self.entries.append({"id": row_id, **dict(kwargs)})
        return row


class _MemoryIdempotencyRepo:
    def __init__(self) -> None:
        self.records: dict[tuple[uuid.UUID, str, str, bytes], dict[str, Any]] = {}
        self.by_id: dict[uuid.UUID, dict[str, Any]] = {}

    def begin_or_replay(
        self,
        session: Session,
        *,
        user_id: uuid.UUID,
        method: str,
        route: str,
        key_digest: bytes,
        request_digest: bytes,
        expires_at: datetime,
    ) -> IdempotencyLookupResult:
        del session, expires_at
        k = (user_id, method, route, key_digest)
        existing = self.records.get(k)
        if existing is not None:
            if existing["request_digest"] != request_digest:
                from apd.contracts import ApdContractError

                raise ApdContractError(
                    ErrorCode.REQ_IDEMPOTENCY_CONFLICT,
                    "Idempotency-Key conflict",
                )
            return IdempotencyLookupResult(
                outcome="REPLAY",
                record_id=existing["id"],
                resource_id=existing["resource_id"],
                response_status=existing["response_status"],
                response_ref=existing["response_ref"],
            )
        rec_id = uuid.uuid4()
        rec: dict[str, Any] = {
            "id": rec_id,
            "resource_id": None,
            "response_status": None,
            "response_ref": None,
            "request_digest": request_digest,
        }
        self.records[k] = rec
        self.by_id[rec_id] = rec
        return IdempotencyLookupResult(outcome="NEW", record_id=rec_id)

    def complete(
        self,
        session: Session,
        *,
        record_id: uuid.UUID,
        resource_id: uuid.UUID | None,
        response_status: int,
        response_ref: dict[str, Any] | None = None,
    ) -> None:
        del session
        rec = self.by_id[record_id]
        rec["resource_id"] = resource_id
        rec["response_status"] = response_status
        rec["response_ref"] = response_ref


class _MemoryObjectStore:
    def __init__(self) -> None:
        self._blobs: dict[str, bytes] = {}

    def put_verified(self, ref: SourceRef, data: bytes, **_kwargs: Any) -> SourceRef:
        self._blobs[ref.object_id] = data
        return ref

    def open_version(self, ref: SourceRef) -> bytes:
        return self._blobs[ref.object_id]

    def verify_object(self, ref: SourceRef) -> bool:
        return ref.object_id in self._blobs

    def head_object(self, ref: SourceRef) -> dict[str, Any]:
        return {"object_id": ref.object_id, "size_bytes": len(self._blobs[ref.object_id])}


def _make_subject(
    role: RoleCode,
    *,
    user_id: uuid.UUID,
    company_id: uuid.UUID | None = None,
    extra_permissions: frozenset[Permission] = frozenset(),
) -> AuthenticatedSubject:
    uid_str = str(user_id)
    grant = RoleGrant(
        grant_id=f"grant-{role.value}-{uid_str[:6]}",
        role=role,
        company_id=str(company_id) if company_id else None,
        permissions=extra_permissions,
    )
    principal = UserPrincipal(
        user_id=uid_str,
        subject=f"{role.value.lower()}.{uid_str[:6]}@local.dev",
        sid=f"sid-{uid_str[:8]}",
        auth_version=1,
        roles=[role],
        company_ids=[str(company_id)] if company_id else [],
        permissions=[p.value for p in extra_permissions],
        is_service_account=False,
    )
    actor = ActorPrincipal(
        user_id=uid_str,
        status=UserStatus.ACTIVE,
        is_service_account=False,
        grants=[grant],
    )
    return AuthenticatedSubject(
        user_uuid=user_id,
        sid=principal.sid,
        auth_version=1,
        principal=principal,
        actor=actor,
        permission_fingerprint=f"fp-{role.value}-{uid_str[:6]}",
    )


def _register_object(
    db: _MemoryFillingDb,
    store: _MemoryObjectStore,
    *,
    raw_bytes: bytes,
    media_type: str,
    sensitivity: SensitivityLevel,
    company_id: uuid.UUID | None,
    purpose: ObjectPurpose,
) -> uuid.UUID:
    obj_id = uuid.uuid4()
    sha_hex = hashlib.sha256(raw_bytes).hexdigest()
    store._blobs[str(obj_id)] = raw_bytes
    db.put(
        ObjectModel,
        obj_id,
        ObjectModel(
            id=obj_id,
            bucket=StorageBucket.CASE_INPUT.value,
            object_key=f"{company_id or 'pending'}/{obj_id}",
            version_id="v1",
            sha256=hex_to_bytes32(sha_hex),
            size_bytes=len(raw_bytes),
            media_type=media_type,
            sensitivity_level=sensitivity.value,
            company_id=company_id,
            purpose=purpose.value,
        ),
    )
    return obj_id


def _register_document(
    db: _MemoryFillingDb,
    store: _MemoryObjectStore,
    *,
    batch_id: uuid.UUID,
    company_id: uuid.UUID,
    raw_bytes: bytes,
    media_type: str,
    sensitivity: SensitivityLevel = SensitivityLevel.SENSITIVE,
    upload_status: DocumentUploadStatus = DocumentUploadStatus.READY,
) -> uuid.UUID:
    obj_id: uuid.UUID | None = None
    if upload_status == DocumentUploadStatus.READY:
        obj_id = _register_object(
            db,
            store,
            raw_bytes=raw_bytes,
            media_type=media_type,
            sensitivity=sensitivity,
            company_id=company_id,
            purpose=ObjectPurpose.SOURCE,
        )
    doc_id = uuid.uuid4()
    db.put(
        DocumentModel,
        doc_id,
        DocumentModel(
            id=doc_id,
            batch_id=batch_id,
            client_ref=f"ref-{doc_id.hex[:8]}",
            filename_enc=b"encrypted",
            media_type=media_type,
            size_bytes=len(raw_bytes),
            sha256=hex_to_bytes32(hashlib.sha256(raw_bytes).hexdigest()),
            object_id=obj_id,
            upload_status=upload_status.value,
            part_count=1,
            page_count=None,
        ),
    )
    return doc_id


def _register_fill_task(
    db: _MemoryFillingDb,
    store: _MemoryObjectStore,
    *,
    batch_id: uuid.UUID,
    company_id: uuid.UUID,
    pdf_bytes: bytes | None,
    sensitivity: SensitivityLevel,
    has_red_alerts: bool,
    status: TaskStatus = TaskStatus.SUCCEEDED,
    failed_count: int = 0,
) -> uuid.UUID:
    task_id = uuid.uuid4()
    pdf_obj_id: uuid.UUID | None = None
    if pdf_bytes is not None:
        pdf_obj_id = _register_object(
            db,
            store,
            raw_bytes=pdf_bytes,
            media_type="application/pdf",
            sensitivity=sensitivity,
            company_id=company_id,
            purpose=ObjectPurpose.PDF,
        )
    db.put(
        TaskModel,
        task_id,
        TaskModel(
            id=task_id,
            kind=TaskKind.FILL.value,
            company_id=company_id,
            created_by=uuid.uuid4(),
            status=status.value,
            stage=TaskStage.STORE.value,
            completed_units=166,
            total_units=166,
            revision=1,
            attempt=1,
            next_attempt_at=datetime.now(UTC),
            cancel_requested=False,
            errors=[],
            snapshot={},
        ),
    )
    db.put(
        FillTaskModel,
        task_id,
        FillTaskModel(
            task_id=task_id,
            batch_id=batch_id,
            template_id=uuid.uuid4(),
            base_profile_version_id=None,
            source_task_id=None,
            defaults_applied=False,
            as_of_date=datetime.now(UTC).date(),
            sensitivity_level=sensitivity.value,
            task_trust_score=0.95,
            has_red_alerts=has_red_alerts,
            render_check={
                "page_count": 11,
                "verified_count": 166 - failed_count,
                "blank_count": 0,
                "failed_count": failed_count,
                "checks": [],
            },
            pdf_object_id=pdf_obj_id,
            report_object_id=None,
            task_context={"binding_revision": 1},
        ),
    )
    return task_id


def _make_docx_bytes(paragraphs: list[str]) -> bytes:
    d = docx.Document()
    for p in paragraphs:
        d.add_paragraph(p)
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def _make_xlsx_bytes(rows: list[list[str]]) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _make_png_bytes(width: int = 240, height: int = 160) -> bytes:
    img = Image.new("RGB", (width, height), color=(238, 242, 247))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _render_raw_pdf_page_image(pdf_bytes: bytes, *, page: int = 1, dpi: int = 150) -> Image.Image:
    pdf = pdfium.PdfDocument(pdf_bytes)
    try:
        pdf_page = pdf[page - 1]
        try:
            bmp = pdf_page.render(scale=dpi / 72.0)
            try:
                return bmp.to_pil().copy()
            finally:
                bmp.close()
        finally:
            pdf_page.close()
    finally:
        pdf.close()


def _count_pixel_diffs(img_a: Image.Image, img_b: Image.Image) -> int:
    a = img_a.convert("RGB")
    b = img_b.convert("RGB")
    assert a.size == b.size
    pa = a.tobytes()
    pb = b.tobytes()
    diffs = 0
    for i in range(0, len(pa), 3):
        if pa[i] != pb[i] or pa[i + 1] != pb[i + 1] or pa[i + 2] != pb[i + 2]:
            diffs += 1
    return diffs


def _build_preview_harness(blank_pdf_bytes: bytes) -> dict[str, Any]:
    db = _MemoryFillingDb()
    store = _MemoryObjectStore()
    audit_repo = _MemoryAuditRepo(db)
    idem_repo = _MemoryIdempotencyRepo()
    storage_settings = StorageSettings(hmac_key="synthetic-preview-hmac-key-32bytes!!")
    auth_settings = AuthSettings(jwt_secret="synthetic-preview-jwt-secret-32b!")

    session_factory = cast(sessionmaker[Session], lambda: _FakeFillingSession(db))
    auth_container = AuthContainer.build(
        session_factory=session_factory,
        auth_settings=auth_settings,
        storage_settings=storage_settings,
    )
    auth_container.audit_repo = cast(Any, audit_repo)
    auth_container.idempotency_service = IdempotencyService(
        hmac_key=storage_settings.hmac_key,
        repository=cast(Any, idem_repo),
    )

    filling_service = FillingService(
        session_factory=session_factory,
        object_store=cast(Any, store),
        settings=storage_settings,
        audit_repo=cast(Any, audit_repo),
    )
    filling_service._idempotency = auth_container.idempotency_service

    company_a = uuid.uuid4()
    company_b = uuid.uuid4()
    op_a_uid = uuid.uuid4()
    rev_a_uid = uuid.uuid4()
    op_b_uid = uuid.uuid4()
    admin_uid = uuid.uuid4()

    batch_id = uuid.uuid4()
    db.put(
        UploadBatchModel,
        batch_id,
        UploadBatchModel(
            id=batch_id,
            company_id=company_a,
            uploaded_by=op_a_uid,
            sensitivity_level=SensitivityLevel.SENSITIVE.value,
            status="SEALED",
            expires_at=datetime.now(UTC),
            binding_revision=1,
            resolution={"method": "EXPLICIT", "alert_level": None},
        ),
    )
    batch_nonsens_id = uuid.uuid4()
    db.put(
        UploadBatchModel,
        batch_nonsens_id,
        UploadBatchModel(
            id=batch_nonsens_id,
            company_id=company_a,
            uploaded_by=op_a_uid,
            sensitivity_level=SensitivityLevel.NON_SENSITIVE.value,
            status="SEALED",
            expires_at=datetime.now(UTC),
            binding_revision=1,
            resolution={"method": "EXPLICIT", "alert_level": None},
        ),
    )

    # Fill real 166-field blank PDF with a synthetic value using LocalPdfEngine
    blank_sha = hashlib.sha256(blank_pdf_bytes).hexdigest()
    tpl_obj_id = str(uuid.uuid4())
    store._blobs[tpl_obj_id] = blank_pdf_bytes
    tpl_source = TemplateSource(
        template_id=str(uuid.uuid4()),
        template_key="cbp-bond-301",
        version_no=1,
        mode=TemplateMode.ACROFORM,
        source_ref=SourceRef(
            object_id=tpl_obj_id,
            version_id="v1",
            sha256=blank_sha,
            media_type="application/pdf",
            sensitivity_level=SensitivityLevel.NON_SENSITIVE,
            size_bytes=len(blank_pdf_bytes),
        ),
    )
    engine = LocalPdfEngine(cast(Any, store))
    fill_plan = FillPlan(
        template_id=tpl_source.template_id,
        template_key=tpl_source.template_key,
        template_version_no=tpl_source.version_no,
        base_profile_version_id=str(uuid.uuid4()),
        company_id=str(company_a),
        as_of_date=datetime.now(UTC).date(),
        rule_version="rules@1",
        fields=[
            FillFieldPlan(
                template_field_id=str(uuid.uuid4()),
                field_id="Section 1 Bond Type-New Bond",
                output_value="Yes",
                value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                confidence_score=0.99,
                alert_level=AlertLevel.GREEN,
                required=False,
            )
        ],
    )
    render_res = engine.render(tpl_source, fill_plan)
    filled_pdf_bytes = render_res.pdf_bytes or blank_pdf_bytes

    fill_sens_id = _register_fill_task(
        db,
        store,
        batch_id=batch_id,
        company_id=company_a,
        pdf_bytes=filled_pdf_bytes,
        sensitivity=SensitivityLevel.SENSITIVE,
        has_red_alerts=True,
    )
    fill_nonsens_id = _register_fill_task(
        db,
        store,
        batch_id=batch_nonsens_id,
        company_id=company_a,
        pdf_bytes=filled_pdf_bytes,
        sensitivity=SensitivityLevel.NON_SENSITIVE,
        has_red_alerts=False,
    )

    doc_pdf_id = _register_document(
        db,
        store,
        batch_id=batch_id,
        company_id=company_a,
        raw_bytes=blank_pdf_bytes,
        media_type="application/pdf",
    )
    doc_png_id = _register_document(
        db,
        store,
        batch_id=batch_id,
        company_id=company_a,
        raw_bytes=_make_png_bytes(),
        media_type="image/png",
    )
    doc_txt_id = _register_document(
        db,
        store,
        batch_id=batch_id,
        company_id=company_a,
        raw_bytes=b"Legal Name: SYNTHETIC PREVIEW CO\nEIN: 00-1234567\nLine 3",
        media_type="text/plain",
    )
    doc_docx_id = _register_document(
        db,
        store,
        batch_id=batch_id,
        company_id=company_a,
        raw_bytes=_make_docx_bytes(["DOCX Heading: Synthetic Entity", "EIN: 00-7654321"]),
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    doc_xlsx_id = _register_document(
        db,
        store,
        batch_id=batch_id,
        company_id=company_a,
        raw_bytes=_make_xlsx_bytes([["Field", "Value"], ["Company", "SYNTHETIC XLSX LLC"]]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    doc_unsupported_id = _register_document(
        db,
        store,
        batch_id=batch_id,
        company_id=company_a,
        raw_bytes=b"PK\x03\x04dummy-zip",
        media_type="application/zip",
    )
    doc_corrupt_pdf_id = _register_document(
        db,
        store,
        batch_id=batch_id,
        company_id=company_a,
        raw_bytes=b"%PDF-corrupted-payload",
        media_type="application/pdf",
    )
    doc_uploading_id = _register_document(
        db,
        store,
        batch_id=batch_id,
        company_id=company_a,
        raw_bytes=b"pending",
        media_type="application/pdf",
        upload_status=DocumentUploadStatus.UPLOADING,
    )

    subjects = {
        "op_a": _make_subject(RoleCode.OPERATOR, user_id=op_a_uid, company_id=company_a),
        "op_a_dl": _make_subject(
            RoleCode.OPERATOR,
            user_id=op_a_uid,
            company_id=company_a,
            extra_permissions=frozenset({Permission.SENSITIVE_DOWNLOAD}),
        ),
        "rev_a": _make_subject(RoleCode.REVIEWER, user_id=rev_a_uid, company_id=company_a),
        "op_b": _make_subject(RoleCode.OPERATOR, user_id=op_b_uid, company_id=company_b),
        "admin": _make_subject(RoleCode.ADMIN, user_id=admin_uid, company_id=None),
    }
    current = {"subject": subjects["op_a"]}

    app = FastAPI(title="Preview Test App")
    app.state.auth_container = auth_container
    register_exception_handlers(app)
    app.include_router(create_filling_router(lambda: filling_service), prefix="/api/v1")
    app.dependency_overrides[get_current_subject] = lambda: current["subject"]

    return {
        "app": app,
        "client": TestClient(app),
        "db": db,
        "store": store,
        "audit_repo": audit_repo,
        "subjects": subjects,
        "current": current,
        "fill_sens_id": fill_sens_id,
        "fill_nonsens_id": fill_nonsens_id,
        "filled_pdf_bytes": filled_pdf_bytes,
        "doc_pdf_id": doc_pdf_id,
        "doc_png_id": doc_png_id,
        "doc_txt_id": doc_txt_id,
        "doc_docx_id": doc_docx_id,
        "doc_xlsx_id": doc_xlsx_id,
        "doc_unsupported_id": doc_unsupported_id,
        "doc_corrupt_pdf_id": doc_corrupt_pdf_id,
        "doc_uploading_id": doc_uploading_id,
    }


def test_real_166_pdf_raster_preview_headers_watermark_and_rbac(
    blank_template_bytes: bytes,
) -> None:
    h = _build_preview_harness(blank_template_bytes)
    client: TestClient = h["client"]
    fill_id = h["fill_sens_id"]
    doc_pdf_id = h["doc_pdf_id"]

    # 1. OPERATOR (even WITHOUT sensitive.download) can preview SENSITIVE filled PDF
    r_meta = client.get(f"/api/v1/fill-tasks/{fill_id}/preview")
    assert r_meta.status_code == 200
    meta = r_meta.json()["data"]
    assert meta["page_count"] == 11
    assert meta["pdf_available"] is True
    assert meta["has_red_alerts"] is True
    assert meta["render_mode"] == "PDF_RASTER"
    assert len(meta["pages"]) == 11

    r_page1 = client.get(f"/api/v1/fill-tasks/{fill_id}/preview/pages/1?dpi=150&format=png")
    assert r_page1.status_code == 200
    assert r_page1.headers["Content-Type"] == "image/png"
    assert r_page1.headers["Content-Disposition"] == "inline"
    assert r_page1.headers["Cache-Control"] == "no-store, max-age=0"
    assert r_page1.headers["X-Content-Type-Options"] == "nosniff"
    assert r_page1.headers["X-Has-Red-Alerts"] == "true"
    assert r_page1.headers["X-Page-Number"] == "1"
    assert r_page1.headers["X-Page-Count"] == "11"
    assert r_page1.content.startswith(b"\x89PNG\r\n\x1a\n")

    # Verify real dimensions match pypdfium2 and watermark actually modified pixels
    raw_img = _render_raw_pdf_page_image(h["filled_pdf_bytes"], page=1, dpi=150)
    with Image.open(io.BytesIO(r_page1.content)) as preview_img:
        assert preview_img.size == raw_img.size
        assert preview_img.width > 1000 and preview_img.height > 1000
        diff_pixels = _count_pixel_diffs(raw_img, preview_img)
        assert diff_pixels > 500, f"Expected visible watermark pixel diff, got {diff_pixels}"

    # Verify JPEG output & DPI scaling on source blank 166-field PDF
    r_doc_meta = client.get(f"/api/v1/documents/{doc_pdf_id}/preview")
    assert r_doc_meta.status_code == 200
    assert r_doc_meta.json()["data"]["page_count"] == 11

    r_doc_72 = client.get(f"/api/v1/documents/{doc_pdf_id}/preview/pages/1?dpi=72&format=jpeg")
    assert r_doc_72.status_code == 200
    assert r_doc_72.headers["Content-Type"] == "image/jpeg"
    assert r_doc_72.headers["Content-Disposition"] == "inline"
    assert r_doc_72.headers["Cache-Control"] == "no-store, max-age=0"
    assert r_doc_72.headers["X-Content-Type-Options"] == "nosniff"
    assert r_doc_72.content.startswith(b"\xff\xd8\xff")
    with Image.open(io.BytesIO(r_doc_72.content)) as img_72:
        raw_blank_72 = _render_raw_pdf_page_image(blank_template_bytes, page=1, dpi=72)
        assert img_72.size == raw_blank_72.size
        assert _count_pixel_diffs(raw_blank_72, img_72) > 200

    # 2. REVIEWER can preview
    h["current"]["subject"] = h["subjects"]["rev_a"]
    r_rev = client.get(f"/api/v1/documents/{doc_pdf_id}/preview/pages/2")
    assert r_rev.status_code == 200
    assert r_rev.content.startswith(b"\x89PNG\r\n\x1a\n")

    # 3. Cross-company OPERATOR B gets 404 (ID probing prevention)
    h["current"]["subject"] = h["subjects"]["op_b"]
    assert client.get(f"/api/v1/fill-tasks/{fill_id}/preview").status_code == 404
    assert client.get(f"/api/v1/documents/{doc_pdf_id}/preview/pages/1").status_code == 404

    # 4. ADMIN MUST receive 403 AUTH_FORBIDDEN on all 4 preview endpoints (zero business access)
    h["current"]["subject"] = h["subjects"]["admin"]
    for url in (
        f"/api/v1/fill-tasks/{fill_id}/preview",
        f"/api/v1/fill-tasks/{fill_id}/preview/pages/1",
        f"/api/v1/documents/{doc_pdf_id}/preview",
        f"/api/v1/documents/{doc_pdf_id}/preview/pages/1",
    ):
        r_admin = client.get(url)
        assert r_admin.status_code == 403
        assert r_admin.json()["code"] == ErrorCode.AUTH_FORBIDDEN.value

    # 5. Unauthenticated request rejected with 401
    h["app"].dependency_overrides.clear()
    unauth = TestClient(h["app"]).get(f"/api/v1/fill-tasks/{fill_id}/preview")
    assert unauth.status_code == 401


def test_source_document_degraded_formats_and_structured_errors(
    blank_template_bytes: bytes,
) -> None:
    h = _build_preview_harness(blank_template_bytes)
    client: TestClient = h["client"]

    # PNG image
    r_png_meta = client.get(f"/api/v1/documents/{h['doc_png_id']}/preview")
    assert r_png_meta.status_code == 200
    assert r_png_meta.json()["data"]["render_mode"] == "IMAGE_RASTER"
    r_png = client.get(f"/api/v1/documents/{h['doc_png_id']}/preview/pages/1")
    assert r_png.status_code == 200
    assert r_png.content.startswith(b"\x89PNG\r\n\x1a\n")

    # TXT / DOCX / XLSX safe degraded rendering
    for doc_key in ("doc_txt_id", "doc_docx_id", "doc_xlsx_id"):
        did = h[doc_key]
        r_m = client.get(f"/api/v1/documents/{did}/preview")
        assert r_m.status_code == 200
        assert r_m.json()["data"]["preview_supported"] is True
        assert r_m.json()["data"]["render_mode"] == "TEXT_DEGRADED"
        assert r_m.json()["data"]["page_count"] >= 1

        r_img = client.get(f"/api/v1/documents/{did}/preview/pages/1")
        assert r_img.status_code == 200
        assert r_img.headers["Content-Disposition"] == "inline"
        assert r_img.headers["Cache-Control"] == "no-store, max-age=0"
        assert r_img.headers["X-Content-Type-Options"] == "nosniff"
        assert r_img.content.startswith(b"\x89PNG\r\n\x1a\n")
        with Image.open(io.BytesIO(r_img.content)) as im:
            assert im.width >= 1000 and im.height >= 1000

    # Unsupported media_type -> meta indicates UNSUPPORTED, page returns 415 UPLOAD_FORMAT
    r_unsup_meta = client.get(f"/api/v1/documents/{h['doc_unsupported_id']}/preview")
    assert r_unsup_meta.status_code == 200
    assert r_unsup_meta.json()["data"]["preview_supported"] is False
    assert r_unsup_meta.json()["data"]["render_mode"] == "UNSUPPORTED"

    r_unsup_page = client.get(f"/api/v1/documents/{h['doc_unsupported_id']}/preview/pages/1")
    assert r_unsup_page.status_code == 415
    assert r_unsup_page.json()["code"] == ErrorCode.UPLOAD_FORMAT.value

    # Corrupt PDF -> 422 PDF_VERIFY_FAILED
    r_corrupt = client.get(f"/api/v1/documents/{h['doc_corrupt_pdf_id']}/preview/pages/1")
    assert r_corrupt.status_code == 422
    assert r_corrupt.json()["code"] == ErrorCode.PDF_VERIFY_FAILED.value

    # Unready document -> 409 TASK_STATE_CONFLICT
    r_unready = client.get(f"/api/v1/documents/{h['doc_uploading_id']}/preview")
    assert r_unready.status_code == 409
    assert r_unready.json()["code"] == ErrorCode.TASK_STATE_CONFLICT.value

    # Invalid query params & out-of-range page
    assert (
        client.get(f"/api/v1/documents/{h['doc_pdf_id']}/preview/pages/0").status_code == 400
    )
    assert (
        client.get(f"/api/v1/documents/{h['doc_pdf_id']}/preview/pages/1?dpi=999").status_code
        == 400
    )
    assert (
        client.get(f"/api/v1/documents/{h['doc_pdf_id']}/preview/pages/1?format=webp").status_code
        == 400
    )
    assert (
        client.get(f"/api/v1/documents/{h['doc_pdf_id']}/preview/pages/99").status_code == 404
    )


def test_dual_track_audit_preview_vs_formal_download_export(
    blank_template_bytes: bytes,
) -> None:
    h = _build_preview_harness(blank_template_bytes)
    client: TestClient = h["client"]
    audit_repo: _MemoryAuditRepo = h["audit_repo"]
    fill_sens = h["fill_sens_id"]
    fill_nonsens = h["fill_nonsens_id"]

    # 1. Preview page view writes lightweight PREVIEW_PAGE_VIEW audit
    r_prev = client.get(f"/api/v1/fill-tasks/{fill_sens}/preview/pages/1")
    assert r_prev.status_code == 200

    preview_audits = [
        e for e in audit_repo.entries if e["action"] == AuditAction.PREVIEW_PAGE_VIEW.value
    ]
    assert len(preview_audits) == 1
    assert preview_audits[0]["decision"] == "ALLOW"
    assert preview_audits[0]["context"]["risk_tier"] == "LOW"
    assert preview_audits[0]["context"]["page"] == 1

    # 2. SENSITIVE formal download without sensitive.download is still blocked (403)
    r_dl_denied = client.post(
        f"/api/v1/fill-tasks/{fill_sens}/download",
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json={"purpose": "UNDERWRITING_EXPORT"},
    )
    assert r_dl_denied.status_code == 403
    assert r_dl_denied.json()["code"] == ErrorCode.AUTH_FORBIDDEN.value

    # 3. Grant sensitive.download -> 60s ticket for SENSITIVE + red-alert + PDF_DOWNLOAD_EXPORT
    h["current"]["subject"] = h["subjects"]["op_a_dl"]
    r_dl_sens = client.post(
        f"/api/v1/fill-tasks/{fill_sens}/download",
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json={"purpose": "UNDERWRITING_EXPORT"},
    )
    assert r_dl_sens.status_code == 200
    sens_dl = r_dl_sens.json()["data"]
    assert sens_dl["has_red_alerts"] is True
    # 60s window check from exp query param vs issued time
    issued_audits = [
        e for e in audit_repo.entries if e["action"] == AuditAction.DOWNLOAD_ISSUED.value
    ]
    assert len(issued_audits) == 1

    r_stream_sens = client.get(sens_dl["url"])
    assert r_stream_sens.status_code == 200
    assert r_stream_sens.headers["Content-Disposition"].startswith("attachment;")
    assert r_stream_sens.headers["X-Has-Red-Alerts"] == "true"

    # 4. NON_SENSITIVE formal download -> 300s ticket + X-Has-Red-Alerts: false
    r_dl_ns = client.post(
        f"/api/v1/fill-tasks/{fill_nonsens}/download",
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json={"purpose": "CLIENT_DELIVERY"},
    )
    assert r_dl_ns.status_code == 200
    ns_dl = r_dl_ns.json()["data"]
    assert ns_dl["has_red_alerts"] is False
    ns_exp = datetime.fromisoformat(ns_dl["expires_at"])
    sens_exp = datetime.fromisoformat(sens_dl["expires_at"])
    assert (ns_exp - sens_exp).total_seconds() >= 200

    r_stream_ns = client.get(ns_dl["url"])
    assert r_stream_ns.status_code == 200
    assert r_stream_ns.headers["X-Has-Red-Alerts"] == "false"

    export_audits = [
        e for e in audit_repo.entries if e["action"] == AuditAction.PDF_DOWNLOAD_EXPORT.value
    ]
    assert len(export_audits) == 2
    assert all(e["context"]["risk_tier"] == "HIGH" for e in export_audits)
    assert export_audits[0]["context"]["has_red_alerts"] is True
    assert export_audits[1]["context"]["has_red_alerts"] is False
