"""Wave 2 API §4.1 tests: all 7 template routes, runner, If-Match, RBAC, and mapping rules."""

from __future__ import annotations

import hashlib
import io
import uuid
from typing import Any

import pymupdf
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from apd.auth.config import AuthSettings
from apd.auth.dependencies import AuthContainer
from apd.auth.envelope import register_exception_handlers
from apd.auth.identity import LocalIntranetIdentityStore
from apd.auth.router import auth_router
from apd.contracts import (
    ErrorCode,
    MappingStatus,
    RoleCode,
    TaskKind,
    TaskStatus,
    TemplateMode,
    TemplateStatus,
)
from apd.storage import (
    MinioObjectStore,
    OutboxDispatcher,
    PostgresTaskStore,
    RedisCoordinationStore,
    SeedRepository,
    StorageSettings,
    session_scope,
)
from apd.storage.models import (
    AuditLogModel,
    FormTemplateModel,
    HumanCorrectionModel,
    UserRoleModel,
)
from apd.tasks.router import tasks_router
from apd.tasks.service import TasksContainer
from apd.templates import TemplateImportRunner, TemplateService, create_templates_router


def _build_custom_acroform_pdf(
    fields: list[tuple[str, str, bool]],
    *,
    prefill_first: bool = False,
) -> bytes:
    doc = pymupdf.open()
    try:
        page = doc.new_page(width=612, height=792)
        for idx, (fname, tu, required) in enumerate(fields):
            w = pymupdf.Widget()
            w.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
            w.field_name = fname
            w.field_label = tu
            w.rect = pymupdf.Rect(50, 50 + idx * 35, 350, 72 + idx * 35)
            if required:
                w.field_flags = 2
            if prefill_first and idx == 0:
                w.field_value = "NOT_BLANK"
            page.add_widget(w)
        return bytes(doc.tobytes())
    finally:
        doc.close()


def _build_flat_pdf() -> bytes:
    doc = pymupdf.open()
    try:
        page = doc.new_page(width=612, height=792)
        page.insert_text((72, 72), "No AcroForm fields here", fontsize=12)
        return bytes(doc.tobytes())
    finally:
        doc.close()


@pytest.fixture
def templates_harness(
    pg_session_factory: sessionmaker[Session],
    minio_object_store: MinioObjectStore,
    redis_store: RedisCoordinationStore,
    storage_settings: StorageSettings,
) -> dict[str, Any]:
    dispatched: list[tuple[str, str]] = []
    suffix = uuid.uuid4().hex[:8]
    password = "Dev123456!"

    with session_scope(pg_session_factory) as session:
        seed = SeedRepository()
        roles = seed.ensure_default_roles(session)
        admin = seed.ensure_user(
            session, subject=f"tpl-adm-{suffix}@local.dev", display_name="Tpl Admin"
        )
        operator = seed.ensure_user(
            session, subject=f"tpl-op-{suffix}@local.dev", display_name="Tpl Op"
        )
        session.add(
            UserRoleModel(
                user_id=admin.id, role_id=roles[RoleCode.ADMIN].id, company_id=None, permissions=[]
            )
        )
        session.add(
            UserRoleModel(
                user_id=operator.id,
                role_id=roles[RoleCode.OPERATOR].id,
                company_id=None,
                permissions=[],
            )
        )
        session.flush()
        admin_subject = admin.subject
        op_subject = operator.subject
        admin_id = admin.id

    identity_store = LocalIntranetIdentityStore()
    identity_store.register(admin_subject, password)
    identity_store.register(op_subject, password)

    auth_settings = AuthSettings(
        jwt_secret=f"test-jwt-secret-{suffix}-0123456789abcdef",
        cookie_secure=False,
    )
    auth_container = AuthContainer.build(
        session_factory=pg_session_factory,
        auth_settings=auth_settings,
        storage_settings=storage_settings,
        identity_verifier=identity_store,
        redis_store=redis_store,
    )
    task_store = PostgresTaskStore(pg_session_factory, default_created_by=admin_id)
    tasks_container = TasksContainer.build(
        session_factory=pg_session_factory,
        auth_container=auth_container,
        redis_store=redis_store,
        task_store=task_store,
    )
    dispatcher = OutboxDispatcher(
        task_store, redis_store, lambda q, tid: dispatched.append((q, tid))
    )
    tpl_service = TemplateService(
        session_factory=pg_session_factory,
        object_store=minio_object_store,
        settings=storage_settings,
        task_store=task_store,
        outbox_dispatcher=dispatcher,
    )
    runner = TemplateImportRunner(
        session_factory=pg_session_factory,
        task_store=task_store,
        object_store=minio_object_store,
    )

    app = FastAPI()
    app.state.auth_container = auth_container
    app.state.tasks_container = tasks_container
    register_exception_handlers(app)
    app.include_router(auth_router, prefix="/api/v1")
    app.include_router(tasks_router, prefix="/api/v1")
    app.include_router(create_templates_router(lambda: tpl_service), prefix="/api/v1")

    client = TestClient(app)

    def _login(sub: str) -> dict[str, str]:
        resp = client.post("/api/v1/auth/login", json={"subject": sub, "password": password})
        assert resp.status_code == 200
        tok = resp.json()["data"]["access_token"]
        return {"Authorization": f"Bearer {tok}"}

    return {
        "client": client,
        "runner": runner,
        "dispatched": dispatched,
        "admin_headers": _login(admin_subject),
        "op_headers": _login(op_subject),
    }


def test_all_7_template_routes_upload_inspect_patch_publish_and_correction(
    templates_harness: dict[str, Any],
    blank_template_bytes: bytes,
    pg_session_factory: sessionmaker[Session],
) -> None:
    client: TestClient = templates_harness["client"]
    runner: TemplateImportRunner = templates_harness["runner"]
    admin_hdr: dict[str, str] = templates_harness["admin_headers"]
    op_hdr: dict[str, str] = templates_harness["op_headers"]

    # 1. Non-ADMIN cannot upload template (403)
    tpl_key = f"customs-bond-{uuid.uuid4().hex[:8]}"
    sha_hex = hashlib.sha256(blank_template_bytes).hexdigest()
    resp_forb = client.post(
        "/api/v1/templates",
        headers={**op_hdr, "Idempotency-Key": str(uuid.uuid4())},
        data={"template_key": tpl_key, "sha256": sha_hex},
        files={"file": ("blank.pdf", io.BytesIO(blank_template_bytes), "application/pdf")},
    )
    assert resp_forb.status_code == 403
    assert resp_forb.json()["code"] == ErrorCode.AUTH_FORBIDDEN.value

    # Checksum mismatch -> 422 UPLOAD_CHECKSUM
    resp_bad_sha = client.post(
        "/api/v1/templates",
        headers={**admin_hdr, "Idempotency-Key": str(uuid.uuid4())},
        data={"template_key": tpl_key, "sha256": "0" * 64},
        files={"file": ("blank.pdf", io.BytesIO(blank_template_bytes), "application/pdf")},
    )
    assert resp_bad_sha.status_code == 422
    assert resp_bad_sha.json()["code"] == ErrorCode.UPLOAD_CHECKSUM.value

    # 2. ADMIN uploads real 166-field blank template -> 202 + idempotency replay
    idem_upload = str(uuid.uuid4())
    resp_up = client.post(
        "/api/v1/templates",
        headers={**admin_hdr, "Idempotency-Key": idem_upload},
        data={"template_key": tpl_key, "sha256": sha_hex},
        files={"file": ("blank.pdf", io.BytesIO(blank_template_bytes), "application/pdf")},
    )
    assert resp_up.status_code == 202
    assert "Location" in resp_up.headers
    up_data = resp_up.json()["data"]
    tpl_id = up_data["template_id"]
    task_id = up_data["task_id"]
    assert up_data["status"] == TaskStatus.QUEUED.value

    # Replay returns identical template_id and task_id without duplicate enqueue
    resp_up_replay = client.post(
        "/api/v1/templates",
        headers={**admin_hdr, "Idempotency-Key": idem_upload},
        data={"template_key": tpl_key, "sha256": sha_hex},
        files={"file": ("blank.pdf", io.BytesIO(blank_template_bytes), "application/pdf")},
    )
    assert resp_up_replay.status_code == 202
    assert resp_up_replay.json()["data"]["template_id"] == tpl_id
    assert resp_up_replay.json()["data"]["task_id"] == task_id

    # Execute TEMPLATE_IMPORT task
    snap = runner.run_task(task_id)
    assert snap is not None
    assert snap.kind == TaskKind.TEMPLATE_IMPORT
    assert snap.status in (TaskStatus.SUCCEEDED, TaskStatus.PARTIAL_SUCCESS)
    assert snap.total_units == 166

    # 3. GET /templates (OPERATOR cannot filter DRAFT -> 403; cannot probe DRAFT detail -> 404)
    resp_op_drafts = client.get("/api/v1/templates?status=DRAFT", headers=op_hdr)
    assert resp_op_drafts.status_code == 403
    resp_op_detail = client.get(f"/api/v1/templates/{tpl_id}", headers=op_hdr)
    assert resp_op_detail.status_code == 404

    # ADMIN lists templates with sort whitelist & pagination
    resp_list = client.get(
        f"/api/v1/templates?template_key={tpl_key}&sort=-version_no&limit=10",
        headers=admin_hdr,
    )
    assert resp_list.status_code == 200
    assert len(resp_list.json()["data"]["items"]) == 1
    assert resp_list.json()["data"]["items"][0]["field_count"] == 166

    # Invalid sort key -> 400 REQ_INVALID
    resp_bad_sort = client.get("/api/v1/templates?sort=unknown_col", headers=admin_hdr)
    assert resp_bad_sort.status_code == 400
    assert resp_bad_sort.json()["code"] == ErrorCode.REQ_INVALID.value

    # 4. GET /templates/{template_id} returns strong ETag
    resp_det = client.get(f"/api/v1/templates/{tpl_id}", headers=admin_hdr)
    assert resp_det.status_code == 200
    etag_v1 = resp_det.headers["ETag"]
    assert resp_det.json()["data"]["mode"] == TemplateMode.ACROFORM.value
    assert resp_det.json()["data"]["status"] == TemplateStatus.DRAFT.value
    assert resp_det.json()["data"]["page_count"] == 11
    assert resp_det.json()["data"]["field_count"] == 166

    # 5. GET /templates/{template_id}/fields with cursor pagination & filter
    p1 = client.get(
        f"/api/v1/templates/{tpl_id}/fields?mapping_status=UNMAPPED&sort=field_id&limit=50",
        headers=admin_hdr,
    )
    assert p1.status_code == 200
    p1_body = p1.json()
    assert len(p1_body["data"]["items"]) == 50
    assert p1_body["meta"]["has_more"] is True
    p2 = client.get(
        f"/api/v1/templates/{tpl_id}/fields?mapping_status=UNMAPPED&sort=field_id&limit=50"
        f"&cursor={p1_body['meta']['next_cursor']}",
        headers=admin_hdr,
    )
    assert p2.status_code == 200
    assert len(p2.json()["data"]["items"]) == 35
    assert p2.json()["meta"]["has_more"] is False

    target_unmapped = p1_body["data"]["items"][0]
    tf_id = target_unmapped["template_field_id"]

    # 6. PATCH /templates/{id}/fields/{tf_id} — If-Match missing (428) / stale (412)
    patch_body = {
        "field_paths": [],
        "transform_id": "identity",
        "parameters": {
            "ad_hoc": {
                "field_path": "custom.internal_ref",
                "value_type": "string",
                "description": "Custom internal broker reference",
            }
        },
        "mapping_status": "APPROVED",
    }
    resp_no_if = client.patch(
        f"/api/v1/templates/{tpl_id}/fields/{tf_id}",
        headers={**admin_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json=patch_body,
    )
    assert resp_no_if.status_code == 428
    assert resp_no_if.json()["code"] == ErrorCode.REQ_PRECONDITION.value

    resp_stale_if = client.patch(
        f"/api/v1/templates/{tpl_id}/fields/{tf_id}",
        headers={**admin_hdr, "If-Match": '"999"', "Idempotency-Key": str(uuid.uuid4())},
        json=patch_body,
    )
    assert resp_stale_if.status_code == 412
    assert resp_stale_if.json()["code"] == ErrorCode.REQ_VERSION_CONFLICT.value

    # Reject unknown/cross-version path, scripts, and dynamic default
    for bad_payload in (
        {
            "field_paths": ["v2.company.unknown_field"],
            "transform_id": "identity",
            "mapping_status": "APPROVED",
        },
        {
            "field_paths": ["company.legal_name"],
            "transform_id": "identity",
            "parameters": {"expr": "eval('1+1')"},
            "mapping_status": "APPROVED",
        },
        {
            "field_paths": ["application.service_requested"],
            "transform_id": "identity",
            "mapping_status": "APPROVED",
            "default_rule": {
                "enabled": True,
                "rule_id": "bad.dyn",
                "rule_version": "defaults@1",
                "value": "New",
            },
        },
    ):
        r_bad = client.patch(
            f"/api/v1/templates/{tpl_id}/fields/{tf_id}",
            headers={**admin_hdr, "If-Match": etag_v1, "Idempotency-Key": str(uuid.uuid4())},
            json=bad_payload,
        )
        assert r_bad.status_code == 422
        assert r_bad.json()["code"] == ErrorCode.TEMPLATE_MAPPING_INVALID.value

    # Valid PATCH succeeds and updates ETag + supports idempotency replay
    idem_patch = str(uuid.uuid4())
    resp_patch = client.patch(
        f"/api/v1/templates/{tpl_id}/fields/{tf_id}",
        headers={**admin_hdr, "If-Match": etag_v1, "Idempotency-Key": idem_patch},
        json=patch_body,
    )
    assert resp_patch.status_code == 200
    etag_v2 = resp_patch.headers["ETag"]
    assert etag_v2 != etag_v1
    assert resp_patch.json()["data"]["mapping_status"] == MappingStatus.APPROVED.value

    resp_patch_replay = client.patch(
        f"/api/v1/templates/{tpl_id}/fields/{tf_id}",
        headers={**admin_hdr, "If-Match": etag_v1, "Idempotency-Key": idem_patch},
        json=patch_body,
    )
    assert resp_patch_replay.status_code == 200
    assert resp_patch_replay.json()["data"] == resp_patch.json()["data"]

    # 7. POST /templates/{id}/publish — stale ETag -> 412, valid ETag -> 200 PUBLISHED
    resp_pub_412 = client.post(
        f"/api/v1/templates/{tpl_id}/publish",
        headers={**admin_hdr, "If-Match": etag_v1, "Idempotency-Key": str(uuid.uuid4())},
        json={"rule_version": "rules@1"},
    )
    assert resp_pub_412.status_code == 412

    resp_pub = client.post(
        f"/api/v1/templates/{tpl_id}/publish",
        headers={**admin_hdr, "If-Match": etag_v2, "Idempotency-Key": str(uuid.uuid4())},
        json={"rule_version": "rules@1"},
    )
    assert resp_pub.status_code == 200
    etag_pub = resp_pub.headers["ETag"]
    pub_data = resp_pub.json()["data"]
    assert pub_data["status"] == TemplateStatus.PUBLISHED.value
    assert len(pub_data["mapping_hash"]) == 64

    # OPERATOR can now list and read PUBLISHED template
    resp_op_list = client.get(f"/api/v1/templates?template_key={tpl_key}", headers=op_hdr)
    assert resp_op_list.status_code == 200
    assert len(resp_op_list.json()["data"]["items"]) == 1
    assert client.get(f"/api/v1/templates/{tpl_id}", headers=op_hdr).status_code == 200

    # Editing PUBLISHED template directly is forbidden (409 TASK_STATE_CONFLICT)
    resp_edit_pub = client.patch(
        f"/api/v1/templates/{tpl_id}/fields/{tf_id}",
        headers={**admin_hdr, "If-Match": etag_pub, "Idempotency-Key": str(uuid.uuid4())},
        json=patch_body,
    )
    assert resp_edit_pub.status_code == 409
    assert resp_edit_pub.json()["code"] == ErrorCode.TASK_STATE_CONFLICT.value

    # 8. POST /templates/{id}/corrections derives new DRAFT v2 without altering PUBLISHED v1
    resp_corr_412 = client.post(
        f"/api/v1/templates/{tpl_id}/corrections",
        headers={**admin_hdr, "If-Match": etag_v2, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "template_field_id": tf_id,
            "field_paths": ["company.dba_name"],
            "transform_id": "identity",
            "reason": "REMAP_TO_DBA",
        },
    )
    assert resp_corr_412.status_code == 412

    resp_corr = client.post(
        f"/api/v1/templates/{tpl_id}/corrections",
        headers={**admin_hdr, "If-Match": etag_pub, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "template_field_id": tf_id,
            "field_paths": ["company.dba_name"],
            "transform_id": "identity",
            "reason": "REMAP_TO_DBA",
        },
    )
    assert resp_corr.status_code == 201
    corr_data = resp_corr.json()["data"]
    assert corr_data["status"] == TemplateStatus.DRAFT.value
    assert corr_data["version_no"] == 2
    assert corr_data["template_id"] != tpl_id

    with session_scope(pg_session_factory) as session:
        v1_row = session.get(FormTemplateModel, uuid.UUID(tpl_id))
        assert v1_row is not None and v1_row.status == TemplateStatus.PUBLISHED.value
        corr_row = session.get(HumanCorrectionModel, uuid.UUID(corr_data["correction_id"]))
        assert corr_row is not None and corr_row.review_status == "PENDING"
        audit_cnt = (
            session.query(AuditLogModel)
            .filter(
                AuditLogModel.resource_id == uuid.UUID(tpl_id),
                AuditLogModel.action == "TEMPLATE_PUBLISHED",
            )
            .count()
        )
        assert audit_cnt == 1


def test_template_import_rejects_non_blank_and_blocks_overlay_or_unmapped_required_publish(
    templates_harness: dict[str, Any],
) -> None:
    client: TestClient = templates_harness["client"]
    runner: TemplateImportRunner = templates_harness["runner"]
    admin_hdr: dict[str, str] = templates_harness["admin_headers"]

    # 1. Non-blank PDF fails TEMPLATE_IMPORT
    non_blank = _build_custom_acroform_pdf(
        [("f1", "Legal name", True)], prefill_first=True
    )
    r_nb = client.post(
        "/api/v1/templates",
        headers={**admin_hdr, "Idempotency-Key": str(uuid.uuid4())},
        data={
            "template_key": f"nonblank-{uuid.uuid4().hex[:6]}",
            "sha256": hashlib.sha256(non_blank).hexdigest(),
        },
        files={"file": ("nb.pdf", io.BytesIO(non_blank), "application/pdf")},
    )
    assert r_nb.status_code == 202
    snap_nb = runner.run_task(r_nb.json()["data"]["task_id"])
    assert snap_nb is not None
    assert snap_nb.status == TaskStatus.FAILED
    assert snap_nb.error_code == ErrorCode.TEMPLATE_UNSUPPORTED

    # 2. Coordinate overlay PDF -> PARTIAL_SUCCESS on import, 422 TEMPLATE_UNSUPPORTED on publish
    flat = _build_flat_pdf()
    r_flat = client.post(
        "/api/v1/templates",
        headers={**admin_hdr, "Idempotency-Key": str(uuid.uuid4())},
        data={
            "template_key": f"overlay-{uuid.uuid4().hex[:6]}",
            "sha256": hashlib.sha256(flat).hexdigest(),
        },
        files={"file": ("flat.pdf", io.BytesIO(flat), "application/pdf")},
    )
    assert r_flat.status_code == 202
    flat_tpl_id = r_flat.json()["data"]["template_id"]
    snap_flat = runner.run_task(r_flat.json()["data"]["task_id"])
    assert snap_flat is not None
    assert snap_flat.status == TaskStatus.PARTIAL_SUCCESS

    det_flat = client.get(f"/api/v1/templates/{flat_tpl_id}", headers=admin_hdr)
    assert det_flat.json()["data"]["mode"] == TemplateMode.COORDINATE_OVERLAY.value
    pub_flat = client.post(
        f"/api/v1/templates/{flat_tpl_id}/publish",
        headers={
            **admin_hdr,
            "If-Match": det_flat.headers["ETag"],
            "Idempotency-Key": str(uuid.uuid4()),
        },
        json={"rule_version": "rules@1"},
    )
    assert pub_flat.status_code == 422
    assert pub_flat.json()["code"] == ErrorCode.TEMPLATE_UNSUPPORTED.value

    # 3. Unmapped required field blocks publish with 422 TEMPLATE_MAPPING_INVALID
    unmapped_req = _build_custom_acroform_pdf(
        [("mystery_req", "Unrecognized Mandatory XYZ Code", True)]
    )
    r_req = client.post(
        "/api/v1/templates",
        headers={**admin_hdr, "Idempotency-Key": str(uuid.uuid4())},
        data={
            "template_key": f"req-unmapped-{uuid.uuid4().hex[:6]}",
            "sha256": hashlib.sha256(unmapped_req).hexdigest(),
        },
        files={"file": ("req.pdf", io.BytesIO(unmapped_req), "application/pdf")},
    )
    assert r_req.status_code == 202
    req_tpl_id = r_req.json()["data"]["template_id"]
    runner.run_task(r_req.json()["data"]["task_id"])
    det_req = client.get(f"/api/v1/templates/{req_tpl_id}", headers=admin_hdr)
    pub_req = client.post(
        f"/api/v1/templates/{req_tpl_id}/publish",
        headers={
            **admin_hdr,
            "If-Match": det_req.headers["ETag"],
            "Idempotency-Key": str(uuid.uuid4()),
        },
        json={"rule_version": "rules@1"},
    )
    assert pub_req.status_code == 422
    assert pub_req.json()["code"] == ErrorCode.TEMPLATE_MAPPING_INVALID.value
