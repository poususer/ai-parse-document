"""End-to-end API §4.2 & §4.3 (12 routes) tests against live PG, MinIO, and Redis DB 15."""

from __future__ import annotations

import hashlib
import io
import uuid
from typing import Any

import pymupdf
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from apd.auth.config import AuthSettings
from apd.auth.dependencies import AuthContainer, AuthenticatedSubject, get_current_subject
from apd.auth.envelope import register_exception_handlers
from apd.auth.identity import LocalIntranetIdentityStore
from apd.auth.router import auth_router
from apd.contracts import (
    AlertLevel,
    ConfirmationStatus,
    DefaultRuleSpec,
    ErrorCode,
    MappingStatus,
    RoleCode,
    SseEventType,
    TaskStatus,
    ValueSourceTier,
)
from apd.evaluation import compute_mrz_check_digit
from apd.filling import FillingService, FillTaskRunner, create_filling_router
from apd.ingest import IngestService, ParseTaskRunner, create_ingest_router
from apd.parsing import LocalParserAdapter
from apd.policy import ActorPrincipal, Permission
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
    CompanyModel,
    CompanyProfileFieldModel,
    CompanyProfileVersionModel,
    FormTemplateModel,
    HumanCorrectionModel,
    UserRoleModel,
)
from apd.tasks.router import tasks_router
from apd.tasks.service import TasksContainer
from apd.templates import TemplateImportRunner, TemplateService, create_templates_router


def _build_text_pdf(lines: list[str]) -> bytes:
    doc = pymupdf.open()
    try:
        page = doc.new_page(width=612, height=792)
        joined = "\n".join(lines)
        fontname = "china-s" if any(ord(ch) > 127 for ch in joined) else "helv"
        page.insert_text((54, 72), joined, fontsize=10, fontname=fontname)
        return bytes(doc.tobytes())
    finally:
        doc.close()


def _build_valid_td3_mrz(
    *, surname: str, given: str, dob_yymmdd: str, exp_yymmdd: str
) -> tuple[str, str]:
    line1_body = f"{surname}<<{given}".upper().ljust(39, "<")[:39]
    line1 = f"P<USA{line1_body}"
    doc_num = "502013534"
    c1 = compute_mrz_check_digit(doc_num)
    c2 = compute_mrz_check_digit(dob_yymmdd)
    c3 = compute_mrz_check_digit(exp_yymmdd)
    personal = "<<<<<<<<<<<<<<"
    c4 = compute_mrz_check_digit(personal)
    composite_src = f"{doc_num}{c1}{dob_yymmdd}{c2}{exp_yymmdd}{c3}{personal}{c4}"
    c5 = compute_mrz_check_digit(composite_src)
    line2 = f"{doc_num}{c1}USA{dob_yymmdd}{c2}M{exp_yymmdd}{c3}{personal}{c4}{c5}"
    return line1, line2


def _build_cjk_template_pdf() -> bytes:
    doc = pymupdf.open()
    try:
        page = doc.new_page(width=612, height=792)
        for idx, (fname, tu, req) in enumerate(
            [
                ("f_legal", "Exact legal entity / 完整法律公司名称", True),
                ("f_state", "State of Formation / 注册州", False),
                ("f_service", "Service requested / 申请服务", False),
                ("f_cjk", "Chinese Note / 中文备注", False),
            ]
        ):
            w = pymupdf.Widget()
            w.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
            w.field_name = fname
            w.field_label = tu
            w.rect = pymupdf.Rect(50, 60 + idx * 45, 380, 88 + idx * 45)
            if req:
                w.field_flags = 2
            page.add_widget(w)
        return bytes(doc.tobytes())
    finally:
        doc.close()


@pytest.fixture
def filling_harness(
    pg_session_factory: sessionmaker[Session],
    minio_object_store: MinioObjectStore,
    redis_store: RedisCoordinationStore,
    storage_settings: StorageSettings,
) -> dict[str, Any]:
    suffix = uuid.uuid4().hex[:8]
    password = "Dev123456!"
    dispatched: list[tuple[str, str]] = []

    with session_scope(pg_session_factory) as session:
        seed = SeedRepository()
        roles = seed.ensure_default_roles(session)
        admin = seed.ensure_user(
            session, subject=f"fill-adm-{suffix}@local.dev", display_name="Fill Admin"
        )
        op = seed.ensure_user(
            session, subject=f"fill-op-{suffix}@local.dev", display_name="Fill Operator"
        )
        rev = seed.ensure_user(
            session, subject=f"fill-rev-{suffix}@local.dev", display_name="Fill Reviewer"
        )
        session.add(
            UserRoleModel(
                user_id=admin.id, role_id=roles[RoleCode.ADMIN].id, company_id=None, permissions=[]
            )
        )
        session.add(
            UserRoleModel(
                user_id=op.id, role_id=roles[RoleCode.OPERATOR].id, company_id=None, permissions=[]
            )
        )
        session.flush()
        admin_sub, op_sub, rev_sub = admin.subject, op.subject, rev.subject
        op_id, rev_id = op.id, rev.id
        op_role_id = roles[RoleCode.OPERATOR].id
        rev_role_id = roles[RoleCode.REVIEWER].id

    identity_store = LocalIntranetIdentityStore()
    identity_store.register(admin_sub, password)
    identity_store.register(op_sub, password)
    identity_store.register(rev_sub, password)

    auth_settings = AuthSettings(
        jwt_secret=f"fill-jwt-secret-{suffix}-0123456789abcdef",
        cookie_secure=False,
    )
    auth_container = AuthContainer.build(
        session_factory=pg_session_factory,
        auth_settings=auth_settings,
        storage_settings=storage_settings,
        identity_verifier=identity_store,
        redis_store=redis_store,
    )
    task_store = PostgresTaskStore(pg_session_factory, default_created_by=op_id)
    tasks_container = TasksContainer.build(
        session_factory=pg_session_factory,
        auth_container=auth_container,
        redis_store=redis_store,
        task_store=task_store,
    )
    dispatcher = OutboxDispatcher(
        task_store, redis_store, lambda q, tid: dispatched.append((q, tid))
    )

    ingest_svc = IngestService(
        session_factory=pg_session_factory,
        object_store=minio_object_store,
        settings=storage_settings,
        outbox_dispatcher=dispatcher,
    )
    tpl_svc = TemplateService(
        session_factory=pg_session_factory,
        object_store=minio_object_store,
        settings=storage_settings,
        task_store=task_store,
        outbox_dispatcher=dispatcher,
    )
    fill_svc = FillingService(
        session_factory=pg_session_factory,
        object_store=minio_object_store,
        settings=storage_settings,
        task_store=task_store,
        outbox_dispatcher=dispatcher,
    )

    parse_runner = ParseTaskRunner(
        session_factory=pg_session_factory,
        task_store=task_store,
        object_store=minio_object_store,
        parser_adapter=LocalParserAdapter(minio_object_store),
    )
    tpl_runner = TemplateImportRunner(
        session_factory=pg_session_factory,
        task_store=task_store,
        object_store=minio_object_store,
    )
    fill_runner = FillTaskRunner(
        session_factory=pg_session_factory,
        task_store=task_store,
        object_store=minio_object_store,
        settings=storage_settings,
    )

    def _actor_from_jwt(request: Any) -> ActorPrincipal:
        auth_hdr = request.headers.get("Authorization")
        subj: AuthenticatedSubject = get_current_subject(request, auth_container, auth_hdr)
        return subj.actor

    _subject_dep = Depends(get_current_subject)

    def _actor_dep(subj: AuthenticatedSubject = _subject_dep) -> ActorPrincipal:
        return subj.actor

    _ = _actor_from_jwt
    app = FastAPI()
    app.state.auth_container = auth_container
    app.state.tasks_container = tasks_container
    register_exception_handlers(app)
    app.include_router(auth_router, prefix="/api/v1")
    app.include_router(tasks_router, prefix="/api/v1")
    app.include_router(create_ingest_router(lambda: ingest_svc, _actor_dep))
    app.include_router(create_templates_router(lambda: tpl_svc), prefix="/api/v1")
    app.include_router(create_filling_router(lambda: fill_svc), prefix="/api/v1")

    client = TestClient(app)

    def _login(sub: str) -> dict[str, str]:
        resp = client.post("/api/v1/auth/login", json={"subject": sub, "password": password})
        assert resp.status_code == 200
        return {"Authorization": f"Bearer {resp.json()['data']['access_token']}"}

    return {
        "client": client,
        "task_store": task_store,
        "parse_runner": parse_runner,
        "tpl_runner": tpl_runner,
        "fill_runner": fill_runner,
        "admin_headers": _login(admin_sub),
        "op_headers": _login(op_sub),
        "rev_headers": _login(rev_sub),
        "op_id": op_id,
        "rev_id": rev_id,
        "op_role_id": op_role_id,
        "rev_role_id": rev_role_id,
        "op_sub": op_sub,
        "rev_sub": rev_sub,
        "login": _login,
    }


def _upload_seal_and_parse(
    client: TestClient,
    parse_runner: ParseTaskRunner,
    headers: dict[str, str],
    *,
    company_id: str | None,
    sensitivity: str,
    docs: list[tuple[str, str, bytes]],
) -> tuple[str, list[str]]:
    manifest = [
        {
            "client_ref": cref,
            "filename": fname,
            "media_type": "application/pdf",
            "size_bytes": len(raw),
            "part_count": 1,
            "sha256": hashlib.sha256(raw).hexdigest(),
        }
        for cref, fname, raw in docs
    ]
    if company_id:
        r_batch = client.post(
            f"/api/v1/companies/{company_id}/batches",
            headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
            json={"sensitivity_level": sensitivity, "documents": manifest},
        )
    else:
        r_batch = client.post(
            "/api/v1/batches",
            headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
            json={"sensitivity_level": sensitivity, "documents": manifest},
        )
    assert r_batch.status_code == 201
    b_data = r_batch.json()["data"]
    batch_id = b_data["batch_id"]
    doc_ids = [d["doc_id"] for d in b_data["documents"]]

    for doc_id, (_, _, raw) in zip(doc_ids, docs, strict=True):
        sha = hashlib.sha256(raw).hexdigest()
        r_part = client.put(
            f"/api/v1/batches/{batch_id}/documents/{doc_id}/parts/1",
            headers={
                **headers,
                "Content-Range": f"bytes 0-{len(raw) - 1}/{len(raw)}",
                "X-Part-SHA256": sha,
            },
            content=raw,
        )
        assert r_part.status_code == 200
        r_comp = client.post(
            f"/api/v1/batches/{batch_id}/documents/{doc_id}/complete",
            headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
            json={"part_count": 1, "sha256": sha},
        )
        assert r_comp.status_code == 200

    r_seal = client.post(
        f"/api/v1/batches/{batch_id}/seal",
        headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"route": "LOCAL"},
    )
    assert r_seal.status_code == 202
    for t in r_seal.json()["data"]["tasks"]:
        snap = parse_runner.run_task(t["task_id"])
        assert snap is not None
        assert snap.status in (TaskStatus.SUCCEEDED, TaskStatus.PARTIAL_SUCCESS)

    return batch_id, doc_ids


def _upload_and_publish_166_template(
    client: TestClient,
    tpl_runner: TemplateImportRunner,
    admin_headers: dict[str, str],
    blank_template_bytes: bytes,
    *,
    enable_bankruptcy_default: bool = True,
) -> str:
    tpl_key = f"bond-166-{uuid.uuid4().hex[:8]}"
    sha = hashlib.sha256(blank_template_bytes).hexdigest()
    r_up = client.post(
        "/api/v1/templates",
        headers={**admin_headers, "Idempotency-Key": str(uuid.uuid4())},
        data={"template_key": tpl_key, "sha256": sha},
        files={"file": ("blank166.pdf", io.BytesIO(blank_template_bytes), "application/pdf")},
    )
    assert r_up.status_code == 202
    tpl_id = r_up.json()["data"]["template_id"]
    snap = tpl_runner.run_task(r_up.json()["data"]["task_id"])
    assert snap is not None
    assert snap.status in (TaskStatus.SUCCEEDED, TaskStatus.PARTIAL_SUCCESS)

    det = client.get(f"/api/v1/templates/{tpl_id}", headers=admin_headers)
    etag = det.headers["ETag"]

    if enable_bankruptcy_default:
        # Locate bankruptcy field (default_rule.rule_id == "default.no_bankruptcy")
        fields_resp = client.get(
            f"/api/v1/templates/{tpl_id}/fields?limit=100", headers=admin_headers
        )
        all_fields = list(fields_resp.json()["data"]["items"])
        next_cur = fields_resp.json()["meta"]["next_cursor"]
        while next_cur:
            nxt = client.get(
                f"/api/v1/templates/{tpl_id}/fields?limit=100&cursor={next_cur}",
                headers=admin_headers,
            )
            all_fields.extend(nxt.json()["data"]["items"])
            next_cur = nxt.json()["meta"]["next_cursor"]

        bank_field = next(
            f
            for f in all_fields
            if f.get("default_rule")
            and f["default_rule"]["rule_id"] == "default.no_bankruptcy"
        )
        dr = DefaultRuleSpec.model_validate(bank_field["default_rule"])
        dr_enabled = dr.model_copy(update={"enabled": True})
        r_patch = client.patch(
            f"/api/v1/templates/{tpl_id}/fields/{bank_field['template_field_id']}",
            headers={
                **admin_headers,
                "If-Match": etag,
                "Idempotency-Key": str(uuid.uuid4()),
            },
            json={
                "field_paths": bank_field["field_paths"],
                "transform_id": bank_field["transform_id"] or "bool_yn",
                "parameters": bank_field.get("parameters") or {},
                "mapping_status": MappingStatus.APPROVED.value,
                "default_rule": dr_enabled.model_dump(mode="json"),
            },
        )
        assert r_patch.status_code == 200
        etag = r_patch.headers["ETag"]

    r_pub = client.post(
        f"/api/v1/templates/{tpl_id}/publish",
        headers={**admin_headers, "If-Match": etag, "Idempotency-Key": str(uuid.uuid4())},
        json={"rule_version": "rules@1"},
    )
    assert r_pub.status_code == 200
    return tpl_id


def test_end_to_end_12_routes_reuse_isolation_defaults_red_alerts_and_corrections(
    filling_harness: dict[str, Any],
    blank_template_bytes: bytes,
    pg_session_factory: sessionmaker[Session],
    minio_object_store: MinioObjectStore,
) -> None:
    client: TestClient = filling_harness["client"]
    parse_runner: ParseTaskRunner = filling_harness["parse_runner"]
    tpl_runner: TemplateImportRunner = filling_harness["tpl_runner"]
    fill_runner: FillTaskRunner = filling_harness["fill_runner"]
    task_store: PostgresTaskStore = filling_harness["task_store"]
    admin_hdr: dict[str, str] = filling_harness["admin_headers"]
    op_hdr: dict[str, str] = filling_harness["op_headers"]
    op_id: uuid.UUID = filling_harness["op_id"]
    rev_id: uuid.UUID = filling_harness["rev_id"]
    op_role_id: uuid.UUID = filling_harness["op_role_id"]
    rev_role_id: uuid.UUID = filling_harness["rev_role_id"]

    tpl_id = _upload_and_publish_166_template(
        client, tpl_runner, admin_hdr, blank_template_bytes, enable_bankruptcy_default=True
    )

    # Create company explicitly
    r_co = client.post(
        "/api/v1/companies",
        headers={**op_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "external_ref": f"co-fill-{uuid.uuid4().hex[:8]}",
            "display_name": "SYNTHETIC WAVE2 LOGISTICS LLC",
        },
    )
    assert r_co.status_code == 201
    company_id = r_co.json()["data"]["company_id"]

    # Grant REVIEWER on this company (without sensitive.download yet for operator to test 403)
    with session_scope(pg_session_factory) as session:
        session.add(
            UserRoleModel(
                user_id=rev_id,
                role_id=rev_role_id,
                company_id=uuid.UUID(company_id),
                permissions=[],
            )
        )

    mrz_l1, mrz_l2 = _build_valid_td3_mrz(
        surname="SYNTHETIC", given="ALEX", dob_yymmdd="880102", exp_yymmdd="230117"
    )
    ein_digits = f"{uuid.uuid4().int % 90 + 10:02d}-{uuid.uuid4().int % 9000000 + 1000000:07d}"
    irs_pdf = _build_text_pdf(
        [
            "INTERNAL REVENUE SERVICE - NOTICE CP 575 A",
            f"Employer Identification Number: {ein_digits}",
            "Exact Legal Entity: SYNTHETIC WAVE2 LOGISTICS LLC",
            "Formation Date: 2020-05-15",
            "Address: 100 SYNTHETIC PLAZA, EXAMPLEVILLE, CA 90001",
        ]
    )
    art_pdf = _build_text_pdf(
        [
            "ARTICLES OF ORGANIZATION - LLC-1",
            "Legal Name: SYNTHETIC WAVE2 LOGISTICS CO",
            "State of Formation: California",
            "Formation Date: 2020-05-15",
            "Address: 100 SYNTHETIC PLAZA, EXAMPLEVILLE, CA 90001",
            "Authorized Signer: ALEX SYNTHETIC",
            "Service Requested: New",
        ]
    )
    passport_pdf = _build_text_pdf(
        [
            "PASSPORT - ICAO 9303",
            "Nationality: USA",
            "Date of Expiry: 2023-01-17",
            mrz_l1,
            mrz_l2,
        ]
    )

    batch_id, doc_ids = _upload_seal_and_parse(
        client,
        parse_runner,
        op_hdr,
        company_id=company_id,
        sensitivity="SENSITIVE",
        docs=[
            ("d_irs", "irs.pdf", irs_pdf),
            ("d_art", "art.pdf", art_pdf),
            ("d_pass", "passport.pdf", passport_pdf),
        ],
    )

    # 1. POST /fill-tasks forbids defaults_applied (extra="forbid" -> 400 REQ_INVALID)
    r_bad_fill = client.post(
        "/api/v1/fill-tasks",
        headers={**op_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "batch_id": batch_id,
            "template_id": tpl_id,
            "defaults_applied": True,
        },
    )
    assert r_bad_fill.status_code == 400
    assert r_bad_fill.json()["code"] == ErrorCode.REQ_INVALID.value

    # 2. First FILL task: provides service_requested, omits requested_bond_limit
    r_fill1 = client.post(
        "/api/v1/fill-tasks",
        headers={**op_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "batch_id": batch_id,
            "template_id": tpl_id,
            "as_of_date": "2026-05-15",
            "application": {
                "application.service_requested": {
                    "value": "New",
                    "evidence": [
                        {
                            "doc_id": doc_ids[1],
                            "page": 1,
                            "evidence_snippet": "Service Requested: New",
                        }
                    ],
                }
            },
        },
    )
    assert r_fill1.status_code == 202
    fill_task_1 = r_fill1.json()["data"]["task_id"]
    snap1 = fill_runner.run_task(fill_task_1)
    assert snap1 is not None
    assert snap1.status == TaskStatus.PARTIAL_SUCCESS

    # Verify exactly 1 BaseProfile version row created
    with session_scope(pg_session_factory) as session:
        ver_cnt = (
            session.query(CompanyProfileVersionModel)
            .filter(CompanyProfileVersionModel.company_id == uuid.UUID(company_id))
            .count()
        )
        assert ver_cnt == 1

    # 3. Verify GET /fill-tasks/{id}, pdf_ready, /fields, /report all report has_red_alerts=true
    r_det1 = client.get(f"/api/v1/fill-tasks/{fill_task_1}", headers=op_hdr)
    assert r_det1.status_code == 200
    assert r_det1.json()["code"] == "PARTIAL_SUCCESS"
    det1 = r_det1.json()["data"]
    assert det1["status"] == "PARTIAL_SUCCESS"
    assert det1["has_red_alerts"] is True
    assert det1["pdf_available"] is True
    assert det1["defaults_applied"] is False
    assert any(e["code"] == ErrorCode.FIELD_REQUIRED_MISSING.value for e in det1["errors"])
    pv1_id = det1["base_profile_version_id"]

    events1 = task_store.replay(fill_task_1, 0)
    pdf_ready_ev = next(e for e in events1 if e.event == SseEventType.PDF_READY)
    assert pdf_ready_ev.data.has_red_alerts is True  # type: ignore[union-attr]

    # Conflict field (b001 legal_name) is straight-filled with conflict metadata
    r_fields1 = client.get(
        f"/api/v1/fill-tasks/{fill_task_1}/fields?limit=100", headers=op_hdr
    )
    assert r_fields1.status_code == 200
    f1_items = list(r_fields1.json()["data"]["items"])
    cur1 = r_fields1.json()["meta"]["next_cursor"]
    assert cur1 is not None
    r_fields1_p2 = client.get(
        f"/api/v1/fill-tasks/{fill_task_1}/fields?limit=100&cursor={cur1}", headers=op_hdr
    )
    assert r_fields1_p2.status_code == 200
    f1_items.extend(r_fields1_p2.json()["data"]["items"])
    assert len(f1_items) == 166
    f1_by_id = {x["field_id"]: x for x in f1_items}
    assert f1_by_id["b001"]["output_value"] in {
        "SYNTHETIC WAVE2 LOGISTICS LLC",
        "SYNTHETIC WAVE2 LOGISTICS CO",
    }
    assert len(f1_by_id["b001"]["conflicts"]) >= 1
    assert f1_by_id["a001"]["output_value"] == "New"
    assert f1_by_id["f009"]["value_source_tier"] == ValueSourceTier.ABSTAIN_NULL.value

    # Workbench reads the report alone. It must be a lossless superset across
    # page boundaries, including a descending sort with many equal primary keys.
    report_rows = []
    report_cursor = None
    for _ in range(3):
        params = {"sort": "-render_status", "limit": "70"}
        if report_cursor:
            params["cursor"] = report_cursor
        response = client.get(
            f"/api/v1/fill-tasks/{fill_task_1}/report", params=params, headers=op_hdr
        )
        assert response.status_code == 200
        payload = response.json()
        report_rows.extend(payload["data"]["items"])
        report_cursor = payload["meta"]["next_cursor"]
        assert payload["meta"]["has_more"] == bool(report_cursor)
    assert report_cursor is None
    assert len(report_rows) == len({r["field_id"] for r in report_rows}) == 166
    statuses = [r["render_status"] for r in report_rows]
    assert statuses == sorted(statuses, reverse=True)
    for row in report_rows:
        assert "evidence" in row and "pending_action" in row
        expected = f1_by_id[row["field_id"]]
        assert {key: row[key] for key in expected} == expected

    # Report summary unaffected by pagination/exceptions_only
    r_rep1 = client.get(
        f"/api/v1/fill-tasks/{fill_task_1}/report?exceptions_only=true&limit=3",
        headers=op_hdr,
    )
    assert r_rep1.status_code == 200
    rep1_data = r_rep1.json()["data"]
    assert rep1_data["has_red_alerts"] is True
    assert rep1_data["summary"]["total_fields"] == 166
    assert len(rep1_data["items"]) == 3
    assert len(rep1_data["missing_required"]) >= 1

    # 4. Download requires sensitive.download on SENSITIVE task
    r_dl_forb = client.post(
        f"/api/v1/fill-tasks/{fill_task_1}/download",
        headers={**op_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={"purpose": "UNDERWRITING_REVIEW"},
    )
    assert r_dl_forb.status_code == 403
    assert r_dl_forb.json()["code"] == ErrorCode.AUTH_FORBIDDEN.value

    # Grant sensitive.download to operator on this company & refresh token
    with session_scope(pg_session_factory) as session:
        ur = (
            session.query(UserRoleModel)
            .filter(
                UserRoleModel.user_id == op_id,
                UserRoleModel.role_id == op_role_id,
                UserRoleModel.company_id == uuid.UUID(company_id),
            )
            .one()
        )
        ur.permissions = [Permission.SENSITIVE_DOWNLOAD.value]

    idem_dl = str(uuid.uuid4())
    r_dl = client.post(
        f"/api/v1/fill-tasks/{fill_task_1}/download",
        headers={**op_hdr, "Idempotency-Key": idem_dl},
        json={"purpose": "UNDERWRITING_REVIEW"},
    )
    assert r_dl.status_code == 200
    dl_data = r_dl.json()["data"]
    assert dl_data["has_red_alerts"] is True
    old_pdf_sha = dl_data["sha256"]

    # Replay download issuance must NOT extend expires_at
    r_dl_replay = client.post(
        f"/api/v1/fill-tasks/{fill_task_1}/download",
        headers={**op_hdr, "Idempotency-Key": idem_dl},
        json={"purpose": "UNDERWRITING_REVIEW"},
    )
    assert r_dl_replay.status_code == 200
    assert r_dl_replay.json()["data"]["expires_at"] == dl_data["expires_at"]

    # GET /downloads/{ticket_id} returns PDF with X-Has-Red-Alerts: true
    r_stream = client.get(dl_data["url"], headers=op_hdr)
    assert r_stream.status_code == 200
    assert r_stream.headers["X-Has-Red-Alerts"] == "true"
    assert r_stream.headers["Content-Disposition"].startswith("attachment;")
    assert hashlib.sha256(r_stream.content).hexdigest() == old_pdf_sha

    # 5. Second task on same batch reuses BaseProfile & does NOT inherit application.*
    r_fill2 = client.post(
        "/api/v1/fill-tasks",
        headers={**op_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "batch_id": batch_id,
            "template_id": tpl_id,
            "as_of_date": "2026-05-15",
        },
    )
    assert r_fill2.status_code == 202
    fill_task_2 = r_fill2.json()["data"]["task_id"]
    snap2 = fill_runner.run_task(fill_task_2)
    assert snap2 is not None

    with session_scope(pg_session_factory) as session:
        ver_cnt = (
            session.query(CompanyProfileVersionModel)
            .filter(CompanyProfileVersionModel.company_id == uuid.UUID(company_id))
            .count()
        )
        assert ver_cnt == 1

    r_fields2 = client.get(
        f"/api/v1/fill-tasks/{fill_task_2}/fields?limit=100", headers=op_hdr
    )
    f2_by_id = {x["field_id"]: x for x in r_fields2.json()["data"]["items"]}
    # Task 1's application.service_requested="New" must NOT leak into Task 2!
    assert f2_by_id["a001"]["value_source_tier"] == ValueSourceTier.ABSTAIN_NULL.value
    assert f2_by_id["a001"]["output_value"] is None

    # 6. Third task via base_profile_version_id reuse also adds zero profile version rows
    r_fill3 = client.post(
        "/api/v1/fill-tasks",
        headers={**op_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "company_id": company_id,
            "base_profile_version_id": pv1_id,
            "template_id": tpl_id,
            "as_of_date": "2026-05-15",
        },
    )
    assert r_fill3.status_code == 202
    fill_runner.run_task(r_fill3.json()["data"]["task_id"])
    with session_scope(pg_session_factory) as session:
        ver_cnt = (
            session.query(CompanyProfileVersionModel)
            .filter(CompanyProfileVersionModel.company_id == uuid.UUID(company_id))
            .count()
        )
        assert ver_cnt == 1

    # 7. POST /fill-tasks/{id}/apply-defaults: confirmed=false -> 400; true -> idempotent new task
    r_def_false = client.post(
        f"/api/v1/fill-tasks/{fill_task_1}/apply-defaults",
        headers={**op_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={"confirmed": False},
    )
    assert r_def_false.status_code == 400

    idem_def = str(uuid.uuid4())
    r_def = client.post(
        f"/api/v1/fill-tasks/{fill_task_1}/apply-defaults",
        headers={**op_hdr, "Idempotency-Key": idem_def},
        json={"confirmed": True},
    )
    assert r_def.status_code == 202
    def_data = r_def.json()["data"]
    derived_task_id = def_data["task_id"]
    assert def_data["source_task_id"] == fill_task_1
    assert def_data["defaults_applied"] is True

    r_def_replay = client.post(
        f"/api/v1/fill-tasks/{fill_task_1}/apply-defaults",
        headers={**op_hdr, "Idempotency-Key": idem_def},
        json={"confirmed": True},
    )
    assert r_def_replay.status_code == 202
    assert r_def_replay.json()["data"]["task_id"] == derived_task_id

    snap_def = fill_runner.run_task(derived_task_id)
    assert snap_def is not None
    assert snap_def.status == TaskStatus.PARTIAL_SUCCESS

    # Cannot apply-defaults again on derived task
    r_def_again = client.post(
        f"/api/v1/fill-tasks/{derived_task_id}/apply-defaults",
        headers={**op_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={"confirmed": True},
    )
    assert r_def_again.status_code == 409

    # Derived task filled f009 with TEMPLATE_DEFAULT="N" and old PDF digest is untouched
    r_def_fields = client.get(
        f"/api/v1/fill-tasks/{derived_task_id}/fields?value_source_tier=TEMPLATE_DEFAULT",
        headers=op_hdr,
    )
    assert r_def_fields.status_code == 200
    def_items = {x["field_id"]: x for x in r_def_fields.json()["data"]["items"]}
    assert def_items["f009"]["output_value"] == "N"

    r_dl_new = client.post(
        f"/api/v1/fill-tasks/{derived_task_id}/download",
        headers={**op_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={"purpose": "UNDERWRITING_REVIEW"},
    )
    assert r_dl_new.status_code == 200
    assert r_dl_new.json()["data"]["sha256"] != old_pdf_sha

    r_dl_old_check = client.post(
        f"/api/v1/fill-tasks/{fill_task_1}/download",
        headers={**op_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={"purpose": "VERIFY_OLD_UNCHANGED"},
    )
    assert r_dl_old_check.status_code == 200
    assert r_dl_old_check.json()["data"]["sha256"] == old_pdf_sha

    # 8. Profile routes (§4.3): GET profile (with ETag), profile-versions, fields, document pages
    r_prof = client.get(f"/api/v1/companies/{company_id}/profile", headers=op_hdr)
    assert r_prof.status_code == 200
    co_etag = r_prof.headers["ETag"]
    assert r_prof.json()["data"]["profile_version_id"] == pv1_id

    r_pvers = client.get(
        f"/api/v1/companies/{company_id}/profile-versions", headers=op_hdr
    )
    assert r_pvers.status_code == 200
    assert len(r_pvers.json()["data"]["items"]) == 1

    r_pfields = client.get(
        f"/api/v1/companies/{company_id}/profile-versions/{pv1_id}/fields?exceptions_only=true",
        headers=op_hdr,
    )
    assert r_pfields.status_code == 200
    exc_fields = {x["field_path"]: x for x in r_pfields.json()["data"]["items"]}
    assert "company.legal_name" in exc_fields
    legal_pf_id = exc_fields["company.legal_name"]["profile_field_id"]

    r_page = client.get(f"/api/v1/documents/{doc_ids[0]}/pages/1", headers=op_hdr)
    assert r_page.status_code == 200
    assert r_page.json()["data"]["page"] == 1
    assert len(r_page.json()["data"]["elements"]) > 0

    # 9. POST /companies/{id}/corrections: ADMIN 403, 428, 412, OPERATOR/REVIEWER 201 (P0-01)
    admin_hdr: dict[str, str] = filling_harness["admin_headers"]
    rev_hdr: dict[str, str] = filling_harness["rev_headers"]
    corr_payload = {
        "base_profile_version_id": pv1_id,
        "profile_field_id": legal_pf_id,
        "new_value": "SYNTHETIC WAVE2 LOGISTICS LLC",
        "reason": "VERIFIED_AGAINST_IRS_CP575",
        "evidence": [
            {
                "doc_id": doc_ids[0],
                "page": 1,
                "evidence_snippet": "SYNTHETIC WAVE2 LOGISTICS LLC",
            }
        ],
    }
    assert (
        client.post(
            f"/api/v1/companies/{company_id}/corrections",
            headers={**admin_hdr, "If-Match": co_etag, "Idempotency-Key": str(uuid.uuid4())},
            json=corr_payload,
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/v1/companies/{company_id}/corrections",
            headers={**rev_hdr, "Idempotency-Key": str(uuid.uuid4())},
            json=corr_payload,
        ).status_code
        == 428
    )
    assert (
        client.post(
            f"/api/v1/companies/{company_id}/corrections",
            headers={**rev_hdr, "If-Match": '"999"', "Idempotency-Key": str(uuid.uuid4())},
            json=corr_payload,
        ).status_code
        == 412
    )

    r_corr = client.post(
        f"/api/v1/companies/{company_id}/corrections",
        headers={**op_hdr, "If-Match": co_etag, "Idempotency-Key": str(uuid.uuid4())},
        json=corr_payload,
    )
    assert r_corr.status_code == 201
    corr_data = r_corr.json()["data"]
    assert corr_data["version_no"] == 2
    assert "company.legal_name" in corr_data["changed_paths"]
    assert r_corr.headers["ETag"] != co_etag

    with session_scope(pg_session_factory) as session:
        hc = session.get(HumanCorrectionModel, uuid.UUID(corr_data["correction_id"]))
        assert hc is not None and hc.review_status == "PENDING"
        new_field = (
            session.query(CompanyProfileFieldModel)
            .filter(
                CompanyProfileFieldModel.profile_version_id
                == uuid.UUID(corr_data["profile_version_id"]),
                CompanyProfileFieldModel.field_path == "company.legal_name",
            )
            .one()
        )
        assert new_field.confirmation_status == ConfirmationStatus.HUMAN_CONFIRMED.value
        assert new_field.alert_level == AlertLevel.YELLOW.value
        assert len(new_field.conflicts) >= 1


def test_clean_non_sensitive_cjk_and_cjk_failure_blocks_download(
    filling_harness: dict[str, Any],
    pg_session_factory: sessionmaker[Session],
) -> None:
    client: TestClient = filling_harness["client"]
    parse_runner: ParseTaskRunner = filling_harness["parse_runner"]
    tpl_runner: TemplateImportRunner = filling_harness["tpl_runner"]
    fill_runner: FillTaskRunner = filling_harness["fill_runner"]
    admin_hdr: dict[str, str] = filling_harness["admin_headers"]
    op_hdr: dict[str, str] = filling_harness["op_headers"]

    # Build a 4-field template where f_cjk has an ad_hoc Chinese field and allow_cjk=False vs True
    tpl_bytes = _build_cjk_template_pdf()
    sha = hashlib.sha256(tpl_bytes).hexdigest()
    r_up = client.post(
        "/api/v1/templates",
        headers={**admin_hdr, "Idempotency-Key": str(uuid.uuid4())},
        data={"template_key": f"cjk-tpl-{uuid.uuid4().hex[:6]}", "sha256": sha},
        files={"file": ("cjk.pdf", io.BytesIO(tpl_bytes), "application/pdf")},
    )
    assert r_up.status_code == 202
    tpl_id = r_up.json()["data"]["template_id"]
    tpl_runner.run_task(r_up.json()["data"]["task_id"])

    fields_resp = client.get(f"/api/v1/templates/{tpl_id}/fields", headers=admin_hdr)
    f_map = {x["field_id"]: x for x in fields_resp.json()["data"]["items"]}
    det = client.get(f"/api/v1/templates/{tpl_id}", headers=admin_hdr)
    etag = det.headers["ETag"]

    # Map f_cjk to ad_hoc custom.cn_note (WITHOUT allow_cjk first -> must fail CJK render check)
    r_p = client.patch(
        f"/api/v1/templates/{tpl_id}/fields/{f_map['f_cjk']['template_field_id']}",
        headers={**admin_hdr, "If-Match": etag, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "field_paths": [],
            "transform_id": "identity",
            "parameters": {
                "ad_hoc": {
                    "field_path": "custom.cn_note",
                    "value_type": "string",
                    "description": "Chinese Note",
                }
            },
            "mapping_status": "APPROVED",
        },
    )
    assert r_p.status_code == 200
    etag = r_p.headers["ETag"]
    r_pub = client.post(
        f"/api/v1/templates/{tpl_id}/publish",
        headers={**admin_hdr, "If-Match": etag, "Idempotency-Key": str(uuid.uuid4())},
        json={"rule_version": "rules@1"},
    )
    assert r_pub.status_code == 200

    # Upload NON_SENSITIVE batch WITHOUT explicit company_id (auto-creates company!)
    ein_digits = f"{uuid.uuid4().int % 90 + 10:02d}-{uuid.uuid4().int % 9000000 + 1000000:07d}"
    clean_company_name = f"SYNTHETIC CLEAN {uuid.uuid4().hex[:8].upper()} CORP"
    doc_bytes = _build_text_pdf(
        [
            "INTERNAL REVENUE SERVICE - NOTICE CP 575 A",
            f"Employer Identification Number: {ein_digits}",
            f"Exact Legal Entity: {clean_company_name}",
            "Formation Date: 2020-05-15",
            "State of Formation: California",
            "Chinese Note: 测试中文备注",
        ]
    )
    batch_id, doc_ids = _upload_seal_and_parse(
        client,
        parse_runner,
        op_hdr,
        company_id=None,
        sensitivity="NON_SENSITIVE",
        docs=[("d1", "clean.pdf", doc_bytes)],
    )

    # Run fill task with allow_cjk=False -> must FAIL render verification and block download!
    r_fail_fill = client.post(
        "/api/v1/fill-tasks",
        headers={**op_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "batch_id": batch_id,
            "template_id": tpl_id,
            "as_of_date": "2026-05-15",
            "application": {
                "application.service_requested": {
                    "value": "New",
                    "evidence": [],
                }
            },
        },
    )
    assert r_fail_fill.status_code == 202
    fail_tid = r_fail_fill.json()["data"]["task_id"]
    snap_fail = fill_runner.run_task(fail_tid)
    assert snap_fail is not None
    assert snap_fail.status == TaskStatus.FAILED
    assert snap_fail.error_code == ErrorCode.PDF_VERIFY_FAILED

    r_fail_det = client.get(f"/api/v1/fill-tasks/{fail_tid}", headers=op_hdr)
    assert r_fail_det.status_code == 200
    assert r_fail_det.json()["data"]["pdf_available"] is False

    r_fail_dl = client.post(
        f"/api/v1/fill-tasks/{fail_tid}/download",
        headers={**op_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={"purpose": "TRY_DOWNLOAD_FAILED"},
    )
    assert r_fail_dl.status_code == 409

    # Enable CJK on f_cjk via font_policy & verify clean run has_red_alerts=false
    with session_scope(pg_session_factory) as session:
        tpl_row = session.get(FormTemplateModel, uuid.UUID(tpl_id))
        assert tpl_row is not None
        tpl_row.font_policy = {"allow_cjk": False, "cjk_allowed_fields": ["f_cjk"]}
        # Confirm auto-created company exists
        batch_row = session.get(CompanyModel, uuid.UUID(r_fail_det.json()["data"]["company_id"]))
        assert batch_row is not None

    r_ok_fill = client.post(
        "/api/v1/fill-tasks",
        headers={**op_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "batch_id": batch_id,
            "template_id": tpl_id,
            "as_of_date": "2026-05-15",
            "application": {
                "application.service_requested": {
                    "value": "New",
                    "evidence": [
                        {
                            "doc_id": doc_ids[0],
                            "page": 1,
                            "evidence_snippet": clean_company_name,
                        }
                    ],
                }
            },
        },
    )
    assert r_ok_fill.status_code == 202
    ok_tid = r_ok_fill.json()["data"]["task_id"]
    snap_ok = fill_runner.run_task(ok_tid)
    assert snap_ok is not None
    assert snap_ok.status == TaskStatus.SUCCEEDED

    r_ok_dl = client.post(
        f"/api/v1/fill-tasks/{ok_tid}/download",
        headers={**op_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={"purpose": "FINAL_EXPORT"},
    )
    assert r_ok_dl.status_code == 200
    assert r_ok_dl.json()["data"]["has_red_alerts"] is False

    r_ok_stream = client.get(r_ok_dl.json()["data"]["url"], headers=op_hdr)
    assert r_ok_stream.status_code == 200
    assert r_ok_stream.headers["X-Has-Red-Alerts"] == "false"

    # REBIND batch to another company -> revokes old fill task download immediately
    r_co2 = client.post(
        "/api/v1/companies",
        headers={**op_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "external_ref": f"co-rebind-{uuid.uuid4().hex[:8]}",
            "display_name": "REBOUND TARGET CO",
        },
    )
    assert r_co2.status_code == 201
    co2_id = r_co2.json()["data"]["company_id"]
    rev_hdr: dict[str, str] = filling_harness["rev_headers"]
    rev_id: uuid.UUID = filling_harness["rev_id"]
    rev_role_id: uuid.UUID = filling_harness["rev_role_id"]
    old_co_id = r_fail_det.json()["data"]["company_id"]
    with session_scope(pg_session_factory) as session:
        for cid in (old_co_id, co2_id):
            session.add(
                UserRoleModel(
                    user_id=rev_id,
                    role_id=rev_role_id,
                    company_id=uuid.UUID(cid),
                    permissions=[],
                )
            )
    b_det = client.get(f"/api/v1/batches/{batch_id}", headers=op_hdr).json()["data"]
    r_rebind = client.post(
        f"/api/v1/batches/{batch_id}/resolve-company",
        headers={**rev_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "action": "REBIND",
            "target_company_id": co2_id,
            "binding_revision": b_det["binding_revision"],
            "reason": "WRONG_ENTITY",
        },
    )
    assert r_rebind.status_code == 200

    # Old ticket and new download issuance for old fill task must now fail
    r_revoked_stream = client.get(r_ok_dl.json()["data"]["url"], headers=op_hdr)
    assert r_revoked_stream.status_code == 409
    r_revoked_issue = client.post(
        f"/api/v1/fill-tasks/{ok_tid}/download",
        headers={**op_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={"purpose": "AFTER_REBIND"},
    )
    assert r_revoked_issue.status_code == 409
