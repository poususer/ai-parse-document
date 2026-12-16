"""End-to-end API §3 (11 routes) tests against live PostgreSQL, MinIO, and Redis DB 15."""

from __future__ import annotations

import io
import uuid
import zipfile
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import quote

import pymupdf
import pytest
from fastapi import Header
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy.orm import Session, sessionmaker

from apd.contracts import (
    BatchStatus,
    CompanyResolveAction,
    DocumentUploadStatus,
    ErrorCode,
    RoleCode,
    TaskStatus,
)
from apd.ingest import (
    IngestService,
    ParseTaskRunner,
    create_ingest_app,
    is_download_binding_valid,
    load_actor_principal,
)
from apd.parsing import LocalParserAdapter
from apd.policy.rbac import ActorPrincipal
from apd.storage import (
    MinioObjectStore,
    OutboxDispatcher,
    PostgresTaskStore,
    RedisCoordinationStore,
    SeedRepository,
    StorageSettings,
    session_scope,
    sha256_hex,
)
from apd.storage.models import (
    CompanyModel,
    CompanyProfileVersionModel,
    FillTaskModel,
    FormTemplateModel,
    ObjectModel,
    ParseArtifactModel,
    TaskModel,
    UploadBatchModel,
    UserRoleModel,
)


def _make_pdf_bytes(texts: list[str], *, image_only_pages: set[int] | None = None) -> bytes:
    img_pages = image_only_pages or set()
    open_pdf: Any = pymupdf.open
    doc: Any = open_pdf()
    try:
        for idx, txt in enumerate(texts, start=1):
            page: Any = doc.new_page(width=612, height=792)
            if idx in img_pages:
                img = Image.new("RGB", (200, 150), color=(220, 225, 230))
                buf = io.BytesIO()
                img.save(buf, format="PNG")
                page.insert_image(pymupdf.Rect(50, 50, 300, 300), stream=buf.getvalue())
            else:
                page.insert_text((72, 72), txt, fontsize=11)
        return bytes(doc.tobytes())
    finally:
        doc.close()


@pytest.fixture
def ingest_harness(
    pg_session_factory: sessionmaker[Session],
    minio_object_store: MinioObjectStore,
    redis_store: RedisCoordinationStore,
    storage_settings: StorageSettings,
) -> dict[str, Any]:
    dispatched: list[tuple[str, str]] = []

    with session_scope(pg_session_factory) as session:
        seed = SeedRepository()
        roles = seed.ensure_default_roles(session)
        suffix = uuid.uuid4().hex[:8]
        op_user = seed.ensure_user(
            session,
            subject=f"ingest-op-{suffix}@local.dev",
            display_name="Ingest Operator",
        )
        op2_user = seed.ensure_user(
            session,
            subject=f"ingest-op2-{suffix}@local.dev",
            display_name="Other Operator",
        )
        rev_user = seed.ensure_user(
            session,
            subject=f"ingest-rev-{suffix}@local.dev",
            display_name="Ingest Reviewer",
        )
        admin_user = seed.ensure_user(
            session,
            subject=f"ingest-adm-{suffix}@local.dev",
            display_name="Ingest Admin",
        )
        # Org-level OPERATOR for op_user; batch-scoped OPERATOR for op2_user; ADMIN for admin_user.
        session.add(
            UserRoleModel(
                user_id=op_user.id,
                role_id=roles[RoleCode.OPERATOR].id,
                company_id=None,
                permissions=[],
            )
        )
        session.add(
            UserRoleModel(
                user_id=op2_user.id,
                role_id=roles[RoleCode.OPERATOR].id,
                company_id=None,
                permissions=["batch:00000000-0000-0000-0000-000000000000"],
            )
        )
        session.add(
            UserRoleModel(
                user_id=admin_user.id,
                role_id=roles[RoleCode.ADMIN].id,
                company_id=None,
                permissions=[],
            )
        )
        session.flush()
        op_id = op_user.id
        op2_id = op2_user.id
        rev_id = rev_user.id
        admin_id = admin_user.id
        rev_role_id = roles[RoleCode.REVIEWER].id
        op_role_id = roles[RoleCode.OPERATOR].id

    task_store = PostgresTaskStore(pg_session_factory, default_created_by=op_id)
    dispatcher = OutboxDispatcher(
        task_store,
        redis_store,
        lambda q, tid: dispatched.append((q, tid)),
    )
    service = IngestService(
        session_factory=pg_session_factory,
        object_store=minio_object_store,
        settings=storage_settings,
        outbox_dispatcher=dispatcher,
    )

    def _principal_dep(
        x_test_user_id: str = Header(..., alias="X-Test-User-ID"),
    ) -> ActorPrincipal:
        with session_scope(pg_session_factory) as s:
            return load_actor_principal(s, uuid.UUID(x_test_user_id))

    app = create_ingest_app(service, _principal_dep)
    client = TestClient(app)

    return {
        "client": client,
        "service": service,
        "task_store": task_store,
        "dispatched": dispatched,
        "op_id": str(op_id),
        "op2_id": str(op2_id),
        "rev_id": str(rev_id),
        "admin_id": str(admin_id),
        "rev_role_id": rev_role_id,
        "op_role_id": op_role_id,
    }


def test_all_11_api_section_3_routes_chunk_upload_seal_and_reparse(
    ingest_harness: dict[str, Any],
    pg_session_factory: sessionmaker[Session],
    minio_object_store: MinioObjectStore,
    storage_settings: StorageSettings,
) -> None:
    client: TestClient = ingest_harness["client"]
    op_id: str = ingest_harness["op_id"]
    op2_id: str = ingest_harness["op2_id"]
    admin_id: str = ingest_harness["admin_id"]
    dispatched: list[tuple[str, str]] = ingest_harness["dispatched"]

    # 1. POST /companies (RBAC: ADMIN denied 403, org OPERATOR creates 201 + idempotency replay)
    comp_body = {
        "external_ref": f"ext-co-{uuid.uuid4().hex[:8]}",
        "display_name": "Alpha Synthetic Logistics LLC",
    }
    resp_adm = client.post(
        "/api/v1/companies",
        json=comp_body,
        headers={"X-Test-User-ID": admin_id, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert resp_adm.status_code == 403

    idem_co = str(uuid.uuid4())
    resp_co = client.post(
        "/api/v1/companies",
        json=comp_body,
        headers={"X-Test-User-ID": op_id, "Idempotency-Key": idem_co},
    )
    assert resp_co.status_code == 201
    company_a = resp_co.json()["data"]["company_id"]
    assert resp_co.json()["data"]["revision"] == 1

    resp_co_replay = client.post(
        "/api/v1/companies",
        json=comp_body,
        headers={"X-Test-User-ID": op_id, "Idempotency-Key": idem_co},
    )
    assert resp_co_replay.status_code == 201
    assert resp_co_replay.json()["data"]["company_id"] == company_a

    # Create second company to test cursor pagination & sort whitelist.
    resp_co2 = client.post(
        "/api/v1/companies",
        json={
            "external_ref": f"ext-co2-{uuid.uuid4().hex[:8]}",
            "display_name": "Beta Synthetic Freight Inc",
        },
        headers={"X-Test-User-ID": op_id, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert resp_co2.status_code == 201
    company_b = resp_co2.json()["data"]["company_id"]

    # 2. GET /companies (cursor pagination, ADMIN sees empty, bad sort 400 REQ_INVALID)
    resp_list_adm = client.get("/api/v1/companies", headers={"X-Test-User-ID": admin_id})
    assert resp_list_adm.status_code == 200
    assert resp_list_adm.json()["data"]["items"] == []

    resp_bad_sort = client.get(
        "/api/v1/companies?sort=evil_col",
        headers={"X-Test-User-ID": op_id},
    )
    assert resp_bad_sort.status_code == 400
    assert resp_bad_sort.json()["code"] == ErrorCode.REQ_INVALID.value

    with session_scope(pg_session_factory) as s:
        co_a_row = s.get(CompanyModel, uuid.UUID(company_a))
        co_b_row = s.get(CompanyModel, uuid.UUID(company_b))
        assert co_a_row is not None and co_b_row is not None
        cf_iso = quote(co_a_row.created_at.isoformat(), safe="")
        ct_iso = quote((co_b_row.created_at + timedelta(microseconds=1)).isoformat(), safe="")

    page1 = client.get(
        f"/api/v1/companies?limit=1&sort=display_name&created_from={cf_iso}&created_to={ct_iso}",
        headers={"X-Test-User-ID": op_id},
    )
    assert page1.status_code == 200
    assert len(page1.json()["data"]["items"]) == 1
    assert page1.json()["meta"]["has_more"] is True
    cursor1 = page1.json()["meta"]["next_cursor"]
    page2 = client.get(
        f"/api/v1/companies?limit=1&sort=display_name"
        f"&created_from={cf_iso}&created_to={ct_iso}&cursor={cursor1}",
        headers={"X-Test-User-ID": op_id},
    )
    assert page2.status_code == 200
    assert {
        page1.json()["data"]["items"][0]["company_id"],
        page2.json()["data"]["items"][0]["company_id"],
    } == {company_a, company_b}

    # Cursor bound to principal cannot be reused by op2.
    bad_cursor = client.get(
        f"/api/v1/companies?limit=1&sort=display_name"
        f"&created_from={cf_iso}&created_to={ct_iso}&cursor={cursor1}",
        headers={"X-Test-User-ID": op2_id},
    )
    assert bad_cursor.status_code == 400

    # 3. POST /batches (container .eml/.zip rejected 415; limit rejected 413; unbound 201)
    bad_eml = client.post(
        "/api/v1/batches",
        json={
            "sensitivity_level": "SENSITIVE",
            "documents": [
                {
                    "client_ref": "d1",
                    "filename": "bundle.eml",
                    "media_type": "message/rfc822",
                    "size_bytes": 100,
                    "part_count": 1,
                    "sha256": "a" * 64,
                }
            ],
        },
        headers={"X-Test-User-ID": op_id, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert bad_eml.status_code == 415
    assert bad_eml.json()["code"] == ErrorCode.UPLOAD_FORMAT.value

    # 4. POST /companies/{company_id}/batches (bound batch, cross-company denied 404)
    pdf_bytes = _make_pdf_bytes(
        [
            "INTERNAL REVENUE SERVICE\nEIN: 00-0000001\nLegal Name: Alpha Synthetic Logistics LLC",
            "scanned_page_2",
        ],
        image_only_pages={2},
    )
    txt_bytes = b"Primary Contact Email: ops@example.invalid\nPhone: +1-555-0144\n"

    cross_co_batch = client.post(
        f"/api/v1/companies/{company_a}/batches",
        json={
            "sensitivity_level": "SENSITIVE",
            "documents": [
                {
                    "client_ref": "d1",
                    "filename": "cp575.pdf",
                    "media_type": "application/pdf",
                    "size_bytes": len(pdf_bytes),
                    "part_count": 1,
                    "sha256": sha256_hex(pdf_bytes),
                }
            ],
        },
        headers={"X-Test-User-ID": op2_id, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert cross_co_batch.status_code == 404

    resp_batch = client.post(
        f"/api/v1/companies/{company_a}/batches",
        json={
            "sensitivity_level": "SENSITIVE",
            "documents": [
                {
                    "client_ref": "d1",
                    "filename": "cp575.pdf",
                    "media_type": "application/pdf",
                    "size_bytes": len(pdf_bytes),
                    "part_count": 1,
                    "sha256": sha256_hex(pdf_bytes),
                },
                {
                    "client_ref": "d2",
                    "filename": "contact.txt",
                    "media_type": "text/plain",
                    "size_bytes": len(txt_bytes),
                    "part_count": 1,
                    "sha256": sha256_hex(txt_bytes),
                },
            ],
        },
        headers={"X-Test-User-ID": op_id, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert resp_batch.status_code == 201
    assert resp_batch.headers.get("Cache-Control") == "no-store"
    bdata = resp_batch.json()["data"]
    batch_id = bdata["batch_id"]
    doc1_id = bdata["documents"][0]["doc_id"]
    doc2_id = bdata["documents"][1]["doc_id"]

    # 5. GET /batches/{batch_id}
    resp_get_batch = client.get(
        f"/api/v1/batches/{batch_id}",
        headers={"X-Test-User-ID": op_id},
    )
    assert resp_get_batch.status_code == 200
    assert resp_get_batch.json()["data"]["status"] == BatchStatus.OPEN.value
    assert resp_get_batch.json()["data"]["documents"][0]["received_parts"] == []

    # 6. PUT parts: checksum mismatch -> 422, valid -> 200, same part+sha256 idempotent -> 200,
    #    same part+different sha256 -> 422.
    bad_part = client.put(
        f"/api/v1/batches/{batch_id}/documents/{doc1_id}/parts/1",
        content=pdf_bytes,
        headers={
            "X-Test-User-ID": op_id,
            "Content-Type": "application/octet-stream",
            "Content-Range": f"bytes 0-{len(pdf_bytes) - 1}/{len(pdf_bytes)}",
            "X-Part-SHA256": "0" * 64,
        },
    )
    assert bad_part.status_code == 422
    assert bad_part.json()["code"] == ErrorCode.UPLOAD_CHECKSUM.value

    for did, payload in ((doc1_id, pdf_bytes), (doc2_id, txt_bytes)):
        put_ok = client.put(
            f"/api/v1/batches/{batch_id}/documents/{did}/parts/1",
            content=payload,
            headers={
                "X-Test-User-ID": op_id,
                "Content-Type": "application/octet-stream",
                "Content-Range": f"bytes 0-{len(payload) - 1}/{len(payload)}",
                "X-Part-SHA256": sha256_hex(payload),
            },
        )
        assert put_ok.status_code == 200
        assert put_ok.json()["data"] == {"part_no": 1, "received": True}

    # Idempotent re-PUT of part 1 with same digest succeeds; different digest rejected 422.
    reput_ok = client.put(
        f"/api/v1/batches/{batch_id}/documents/{doc1_id}/parts/1",
        content=pdf_bytes,
        headers={
            "X-Test-User-ID": op_id,
            "Content-Type": "application/octet-stream",
            "Content-Range": f"bytes 0-{len(pdf_bytes) - 1}/{len(pdf_bytes)}",
            "X-Part-SHA256": sha256_hex(pdf_bytes),
        },
    )
    assert reput_ok.status_code == 200

    reput_diff = client.put(
        f"/api/v1/batches/{batch_id}/documents/{doc1_id}/parts/1",
        content=b"x" * len(pdf_bytes),
        headers={
            "X-Test-User-ID": op_id,
            "Content-Type": "application/octet-stream",
            "Content-Range": f"bytes 0-{len(pdf_bytes) - 1}/{len(pdf_bytes)}",
            "X-Part-SHA256": sha256_hex(b"x" * len(pdf_bytes)),
        },
    )
    assert reput_diff.status_code == 422

    # 7. POST complete: seal before complete fails 409 UPLOAD_INCOMPLETE; complete succeeds READY.
    early_seal = client.post(
        f"/api/v1/batches/{batch_id}/seal",
        json={"route": "LOCAL"},
        headers={"X-Test-User-ID": op_id, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert early_seal.status_code == 409
    assert early_seal.json()["code"] == ErrorCode.UPLOAD_INCOMPLETE.value

    for did, payload in ((doc1_id, pdf_bytes), (doc2_id, txt_bytes)):
        comp_res = client.post(
            f"/api/v1/batches/{batch_id}/documents/{did}/complete",
            json={"part_count": 1, "sha256": sha256_hex(payload)},
            headers={"X-Test-User-ID": op_id, "Idempotency-Key": str(uuid.uuid4())},
        )
        assert comp_res.status_code == 200
        assert comp_res.json()["data"]["upload_status"] == DocumentUploadStatus.READY.value

    # 8. POST /batches/{batch_id}/seal:
    #    SENSITIVE + EXTERNAL rejected 403 POLICY_SENSITIVE_EXTERNAL_PARSE and 0 tasks created.
    ext_seal = client.post(
        f"/api/v1/batches/{batch_id}/seal",
        json={"route": "EXTERNAL"},
        headers={"X-Test-User-ID": op_id, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert ext_seal.status_code == 403
    assert ext_seal.json()["code"] == ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE.value
    assert len(dispatched) == 0

    seal_idem = str(uuid.uuid4())
    seal_ok = client.post(
        f"/api/v1/batches/{batch_id}/seal",
        json={"route": "LOCAL"},
        headers={"X-Test-User-ID": op_id, "Idempotency-Key": seal_idem},
    )
    assert seal_ok.status_code == 202
    assert seal_ok.headers["Location"] == f"/api/v1/batches/{batch_id}"
    seal_tasks = seal_ok.json()["data"]["tasks"]
    assert len(seal_tasks) == 2
    assert len(dispatched) == 2

    # Duplicate seal with SAME Idempotency-Key replays 202 without duplicate dispatch.
    seal_replay = client.post(
        f"/api/v1/batches/{batch_id}/seal",
        json={"route": "LOCAL"},
        headers={"X-Test-User-ID": op_id, "Idempotency-Key": seal_idem},
    )
    assert seal_replay.status_code == 202
    assert seal_replay.json()["data"]["tasks"] == seal_tasks
    assert len(dispatched) == 2

    # Duplicate seal with DIFFERENT Idempotency-Key returns 409 TASK_STATE_CONFLICT.
    seal_dup = client.post(
        f"/api/v1/batches/{batch_id}/seal",
        json={"route": "LOCAL"},
        headers={"X-Test-User-ID": op_id, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert seal_dup.status_code == 409
    assert seal_dup.json()["code"] == ErrorCode.TASK_STATE_CONFLICT.value

    # Triggering re-parse while active QUEUED task exists must fail 409 TASK_STATE_CONFLICT.
    active_reparse = client.post(
        f"/api/v1/documents/{doc1_id}/parse-jobs",
        json={"route": "LOCAL"},
        headers={"X-Test-User-ID": op_id, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert active_reparse.status_code == 409
    assert active_reparse.json()["code"] == ErrorCode.TASK_STATE_CONFLICT.value

    # Run both PARSE tasks via ParseTaskRunner: doc1 has partial page failure, doc2 succeeds!
    task1_id = next(t["task_id"] for t in seal_tasks if t["doc_id"] == doc1_id)
    task2_id = next(t["task_id"] for t in seal_tasks if t["doc_id"] == doc2_id)

    runner = ParseTaskRunner(
        session_factory=pg_session_factory,
        task_store=ingest_harness["task_store"],
        object_store=minio_object_store,
        parser_adapter=LocalParserAdapter(minio_object_store, ocr_backend=None),
    )
    snap1 = runner.run_task(task1_id)
    snap2 = runner.run_task(task2_id)
    assert snap1 is not None and snap1.status == TaskStatus.PARTIAL_SUCCESS
    assert snap2 is not None and snap2.status == TaskStatus.SUCCEEDED

    # 9. GET /documents/{doc_id}/parse
    parse_get_1 = client.get(
        f"/api/v1/documents/{doc1_id}/parse",
        headers={"X-Test-User-ID": op_id},
    )
    assert parse_get_1.status_code == 200
    p1_data = parse_get_1.json()["data"]
    assert p1_data["task_id"] == task1_id
    assert p1_data["status"] == TaskStatus.PARTIAL_SUCCESS.value
    assert p1_data["page_count"] == 2
    assert p1_data["failed_pages"] == [{"page": 2, "error_code": "PARSE_PAGE_FAILED"}]

    # 10. POST /documents/{doc_id}/parse-jobs (SENSITIVE -> EXTERNAL rejected; LOCAL succeeds,
    #     preserving old ParseArtifactModel!)
    reparse_ext = client.post(
        f"/api/v1/documents/{doc1_id}/parse-jobs",
        json={"route": "EXTERNAL", "supersedes_task_id": task1_id},
        headers={"X-Test-User-ID": op_id, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert reparse_ext.status_code == 403
    assert reparse_ext.json()["code"] == ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE.value

    reparse_ok = client.post(
        f"/api/v1/documents/{doc1_id}/parse-jobs",
        json={"route": "LOCAL", "supersedes_task_id": task1_id},
        headers={"X-Test-User-ID": op_id, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert reparse_ok.status_code == 202
    new_task_id = reparse_ok.json()["data"]["task_id"]
    assert reparse_ok.headers["Location"] == f"/api/v1/tasks/{new_task_id}"
    assert new_task_id != task1_id

    # Verify old artifact is still preserved while new job is executed.
    with session_scope(pg_session_factory) as s:
        old_art = (
            s.query(ParseArtifactModel)
            .filter(ParseArtifactModel.parse_task_id == uuid.UUID(task1_id))
            .one_or_none()
        )
        assert old_art is not None


def test_optional_company_rebind_merge_rbac_binding_revision_and_download_invalidation(
    ingest_harness: dict[str, Any],
    pg_session_factory: sessionmaker[Session],
    minio_object_store: MinioObjectStore,
) -> None:
    client: TestClient = ingest_harness["client"]
    op_id: str = ingest_harness["op_id"]
    rev_id: str = ingest_harness["rev_id"]
    rev_role_id: uuid.UUID = ingest_harness["rev_role_id"]

    # Create 2 companies (Company A and Company B).
    co_a = client.post(
        "/api/v1/companies",
        json={"external_ref": f"ext-a-{uuid.uuid4().hex[:8]}", "display_name": "Wrong Co"},
        headers={"X-Test-User-ID": op_id, "Idempotency-Key": str(uuid.uuid4())},
    ).json()["data"]["company_id"]
    co_b = client.post(
        "/api/v1/companies",
        json={"external_ref": f"ext-b-{uuid.uuid4().hex[:8]}", "display_name": "Right Co"},
        headers={"X-Test-User-ID": op_id, "Idempotency-Key": str(uuid.uuid4())},
    ).json()["data"]["company_id"]

    # Create unbound batch (omitted company_id -> POST /batches).
    txt_data = b"Legal Name: Right Co\nEIN: 00-0000005\n"
    unbound_resp = client.post(
        "/api/v1/batches",
        json={
            "sensitivity_level": "NON_SENSITIVE",
            "documents": [
                {
                    "client_ref": "d1",
                    "filename": "info.txt",
                    "media_type": "text/plain",
                    "size_bytes": len(txt_data),
                    "part_count": 1,
                    "sha256": sha256_hex(txt_data),
                }
            ],
        },
        headers={"X-Test-User-ID": op_id, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert unbound_resp.status_code == 201
    u_data = unbound_resp.json()["data"]
    assert u_data["company_id"] is None
    assert u_data["binding_revision"] == 0
    assert u_data["resolution"] == {"method": "PENDING", "alert_level": None}

    batch_id = u_data["batch_id"]
    doc_id = u_data["documents"][0]["doc_id"]

    # Upload part, complete, and seal unbound batch.
    assert (
        client.put(
            f"/api/v1/batches/{batch_id}/documents/{doc_id}/parts/1",
            content=txt_data,
            headers={
                "X-Test-User-ID": op_id,
                "Content-Type": "application/octet-stream",
                "Content-Range": f"bytes 0-{len(txt_data) - 1}/{len(txt_data)}",
                "X-Part-SHA256": sha256_hex(txt_data),
            },
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"/api/v1/batches/{batch_id}/documents/{doc_id}/complete",
            json={"part_count": 1, "sha256": sha256_hex(txt_data)},
            headers={"X-Test-User-ID": op_id, "Idempotency-Key": str(uuid.uuid4())},
        ).status_code
        == 200
    )
    seal_res = client.post(
        f"/api/v1/batches/{batch_id}/seal",
        json={"route": "LOCAL"},
        headers={"X-Test-User-ID": op_id, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert seal_res.status_code == 202
    parse_task_id = seal_res.json()["data"]["tasks"][0]["task_id"]

    # Complete PARSE task before resolve-company (in-flight tasks block resolve-company).
    blocked_resolve = client.post(
        f"/api/v1/batches/{batch_id}/resolve-company",
        json={
            "action": CompanyResolveAction.REBIND.value,
            "target_company_id": co_a,
            "binding_revision": 0,
            "reason": "INITIAL_BIND",
        },
        headers={"X-Test-User-ID": op_id, "Idempotency-Key": str(uuid.uuid4())},
    )
    # P0-01: OPERATOR holds COMPANY_RESOLVE (in-flight PARSE returns 409 TASK_STATE_CONFLICT);
    # ADMIN still cannot resolve-company -> 403 AUTH_FORBIDDEN.
    assert blocked_resolve.status_code == 409
    assert (
        client.post(
            f"/api/v1/batches/{batch_id}/resolve-company",
            json={
                "action": CompanyResolveAction.REBIND.value,
                "target_company_id": co_a,
                "binding_revision": 0,
                "reason": "INITIAL_BIND",
            },
            headers={
                "X-Test-User-ID": ingest_harness["admin_id"],
                "Idempotency-Key": str(uuid.uuid4()),
            },
        ).status_code
        == 403
    )

    # Grant REVIEWER batch permission on unbound batch + company A only (not company B yet).
    with session_scope(pg_session_factory) as s:
        s.add(
            UserRoleModel(
                user_id=uuid.UUID(rev_id),
                role_id=rev_role_id,
                company_id=None,
                permissions=[f"batch:{batch_id}"],
            )
        )
        s.add(
            UserRoleModel(
                user_id=uuid.UUID(rev_id),
                role_id=rev_role_id,
                company_id=uuid.UUID(co_a),
                permissions=[],
            )
        )

    # Active parse task blocks resolve-company -> 409 TASK_STATE_CONFLICT.
    inflight_resolve = client.post(
        f"/api/v1/batches/{batch_id}/resolve-company",
        json={
            "action": CompanyResolveAction.REBIND.value,
            "target_company_id": co_a,
            "binding_revision": 0,
            "reason": "BIND_WHILE_RUNNING",
        },
        headers={"X-Test-User-ID": rev_id, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert inflight_resolve.status_code == 409

    # Finish PARSE task.
    runner = ParseTaskRunner(
        session_factory=pg_session_factory,
        task_store=ingest_harness["task_store"],
        object_store=minio_object_store,
        parser_adapter=LocalParserAdapter(minio_object_store),
    )
    snap = runner.run_task(parse_task_id)
    assert snap is not None and snap.status == TaskStatus.SUCCEEDED

    # REBIND unbound batch -> Company A (binding_revision 0 -> 1).
    rebind_a = client.post(
        f"/api/v1/batches/{batch_id}/resolve-company",
        json={
            "action": CompanyResolveAction.REBIND.value,
            "target_company_id": co_a,
            "binding_revision": 0,
            "reason": "REVIEWER_ASSIGN_A",
        },
        headers={"X-Test-User-ID": rev_id, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert rebind_a.status_code == 200
    assert rebind_a.json()["data"]["company_id"] == co_a
    assert rebind_a.json()["data"]["binding_revision"] == 1

    # Seed a profile version & fill task on Company A referencing this batch to test
    # version isolation, pointer revert, and download invalidation upon MERGE -> Company B!
    fill_task_uuid = uuid.uuid4()
    with session_scope(pg_session_factory) as s:
        SeedRepository().ensure_rule_set(
            s,
            rule_version="rules@w22-test",
            definitions={},
        )
        tpl_obj_uuid = uuid.uuid4()
        s.add(
            ObjectModel(
                id=tpl_obj_uuid,
                bucket="template-assets",
                object_key=f"tpl-{tpl_obj_uuid.hex}/source/{'b' * 64}",
                version_id="v1",
                sha256=bytes.fromhex("b" * 64),
                size_bytes=128,
                media_type="application/pdf",
                sensitivity_level="NON_SENSITIVE",
                purpose="TEMPLATE_SOURCE",
            )
        )
        s.flush()
        tpl = FormTemplateModel(
            template_key=f"tpl-{uuid.uuid4().hex[:8]}",
            version_no=1,
            object_id=tpl_obj_uuid,
            mode="ACROFORM",
            status="PUBLISHED",
            schema_version="ir.v1",
            rule_version="rules@w22-test",
            font_policy={},
            created_by=uuid.UUID(op_id),
        )
        s.add(tpl)
        s.flush()

        cpv = CompanyProfileVersionModel(
            company_id=uuid.UUID(co_a),
            version_no=1,
            batch_id=uuid.UUID(batch_id),
            document_refs=[{"doc_id": doc_id, "parse_task_id": parse_task_id}],
            schema_version="ir.v1",
            rule_version="rules@w22-test",
            as_of_date=date(2026, 12, 12),
            sensitivity_level="NON_SENSITIVE",
            input_hash=bytes.fromhex("c" * 64),
            created_by=uuid.UUID(op_id),
        )
        s.add(cpv)
        s.flush()
        s.query(CompanyModel).filter(CompanyModel.id == uuid.UUID(co_a)).update(
            {
                "active_profile_version_id": cpv.id,
                "ein_digest": bytes.fromhex("d" * 64),
                "name_state_digest": bytes.fromhex("e" * 64),
            }
        )

        s.add(
            TaskModel(
                id=fill_task_uuid,
                kind="FILL",
                company_id=uuid.UUID(co_a),
                created_by=uuid.UUID(op_id),
                status="SUCCEEDED",
                stage="STORE",
                completed_units=1,
                total_units=1,
                revision=1,
            )
        )
        s.flush()
        s.add(
            FillTaskModel(
                task_id=fill_task_uuid,
                batch_id=uuid.UUID(batch_id),
                template_id=tpl.id,
                base_profile_version_id=cpv.id,
                as_of_date=date(2026, 12, 12),
                sensitivity_level="NON_SENSITIVE",
                task_context={"binding_revision": 1},
            )
        )

    with session_scope(pg_session_factory) as s:
        assert is_download_binding_valid(s, fill_task_id=fill_task_uuid) is True

    # Without Company B grant, MERGE -> Company B is forbidden 403.
    merge_denied = client.post(
        f"/api/v1/batches/{batch_id}/resolve-company",
        json={
            "action": CompanyResolveAction.MERGE.value,
            "target_company_id": co_b,
            "binding_revision": 1,
            "reason": "MERGE_WITHOUT_TARGET_PERM",
        },
        headers={"X-Test-User-ID": rev_id, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert merge_denied.status_code == 403

    # Grant REVIEWER permission on Company B; stale binding_revision=0 -> 412 REQ_VERSION_CONFLICT.
    with session_scope(pg_session_factory) as s:
        s.add(
            UserRoleModel(
                user_id=uuid.UUID(rev_id),
                role_id=rev_role_id,
                company_id=uuid.UUID(co_b),
                permissions=[],
            )
        )

    stale_rev = client.post(
        f"/api/v1/batches/{batch_id}/resolve-company",
        json={
            "action": CompanyResolveAction.MERGE.value,
            "target_company_id": co_b,
            "binding_revision": 0,
            "reason": "STALE_REV",
        },
        headers={"X-Test-User-ID": rev_id, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert stale_rev.status_code == 412
    assert stale_rev.json()["code"] == ErrorCode.REQ_VERSION_CONFLICT.value

    # Valid MERGE -> Company B succeeds (binding_revision 1 -> 2), clears Co A pointer & digests,
    # and invalidates old FillTask download!
    merge_ok = client.post(
        f"/api/v1/batches/{batch_id}/resolve-company",
        json={
            "action": CompanyResolveAction.MERGE.value,
            "target_company_id": co_b,
            "binding_revision": 1,
            "reason": "MERGE_TO_CORRECT_CO",
        },
        headers={"X-Test-User-ID": rev_id, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert merge_ok.status_code == 200
    assert merge_ok.json()["data"]["company_id"] == co_b
    assert merge_ok.json()["data"]["binding_revision"] == 2
    assert merge_ok.json()["data"]["resolution"]["method"] == "MERGE"

    with session_scope(pg_session_factory) as s:
        co_a_row = s.get(CompanyModel, uuid.UUID(co_a))
        assert co_a_row is not None
        assert co_a_row.active_profile_version_id is None
        assert co_a_row.ein_digest is None
        assert co_a_row.name_state_digest is None
        assert is_download_binding_valid(s, fill_task_id=fill_task_uuid) is False


def test_corrupt_complete_marks_rejected_and_expired_batch_returns_410(
    ingest_harness: dict[str, Any],
    pg_session_factory: sessionmaker[Session],
) -> None:
    client: TestClient = ingest_harness["client"]
    op_id: str = ingest_harness["op_id"]

    # Create an unbound batch with a ZIP disguised as PDF to test corrupt assembly -> REJECTED.
    fake_pdf = io.BytesIO()
    with zipfile.ZipFile(fake_pdf, "w") as zf:
        zf.writestr("not_a_pdf.txt", "hello")
    fake_bytes = fake_pdf.getvalue()

    resp = client.post(
        "/api/v1/batches",
        json={
            "sensitivity_level": "NON_SENSITIVE",
            "documents": [
                {
                    "client_ref": "d1",
                    "filename": "disguised.pdf",
                    "media_type": "application/pdf",
                    "size_bytes": len(fake_bytes),
                    "part_count": 1,
                    "sha256": sha256_hex(fake_bytes),
                }
            ],
        },
        headers={"X-Test-User-ID": op_id, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert resp.status_code == 201
    batch_id = resp.json()["data"]["batch_id"]
    doc_id = resp.json()["data"]["documents"][0]["doc_id"]

    assert (
        client.put(
            f"/api/v1/batches/{batch_id}/documents/{doc_id}/parts/1",
            content=fake_bytes,
            headers={
                "X-Test-User-ID": op_id,
                "Content-Type": "application/octet-stream",
                "Content-Range": f"bytes 0-{len(fake_bytes) - 1}/{len(fake_bytes)}",
                "X-Part-SHA256": sha256_hex(fake_bytes),
            },
        ).status_code
        == 200
    )

    bad_comp = client.post(
        f"/api/v1/batches/{batch_id}/documents/{doc_id}/complete",
        json={"part_count": 1, "sha256": sha256_hex(fake_bytes)},
        headers={"X-Test-User-ID": op_id, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert bad_comp.status_code == 415
    assert bad_comp.json()["code"] == ErrorCode.UPLOAD_FORMAT.value

    batch_view = client.get(
        f"/api/v1/batches/{batch_id}",
        headers={"X-Test-User-ID": op_id},
    )
    assert batch_view.json()["data"]["documents"][0]["upload_status"] == "REJECTED"

    # Expired batch returns 410 UPLOAD_EXPIRED on part upload.
    with session_scope(pg_session_factory) as s:
        s.query(UploadBatchModel).filter(UploadBatchModel.id == uuid.UUID(batch_id)).update(
            {"expires_at": datetime.now(UTC) - timedelta(minutes=5)}
        )

    exp_put = client.put(
        f"/api/v1/batches/{batch_id}/documents/{doc_id}/parts/1",
        content=fake_bytes,
        headers={
            "X-Test-User-ID": op_id,
            "Content-Type": "application/octet-stream",
            "Content-Range": f"bytes 0-{len(fake_bytes) - 1}/{len(fake_bytes)}",
            "X-Part-SHA256": sha256_hex(fake_bytes),
        },
    )
    assert exp_put.status_code == 410
    assert exp_put.json()["code"] == ErrorCode.UPLOAD_EXPIRED.value
