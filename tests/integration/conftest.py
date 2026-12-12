"""Shared fixtures and isolated HTTP test stubs for Wave 2 integration tests."""

from __future__ import annotations

import hashlib
import http.server
import io
import json
import threading
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import pymupdf
import pytest
from fastapi.testclient import TestClient
from minio import Minio
from PIL import Image
from redis import Redis
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from apd.auth import AuthSettings
from apd.contracts import RoleCode, SensitivityLevel, TaskSnapshot
from apd.runtime.api import create_api_app
from apd.runtime.celery_app import normalize_broker_queue
from apd.runtime.config import RuntimeSettings
from apd.runtime.container import RuntimeContainer
from apd.runtime.worker_eval import execute_eval_task_with_container
from apd.runtime.worker_online import execute_online_task_with_container
from apd.storage import SeedRepository, StorageSettings, session_scope
from apd.storage.models import UserModel, UserRoleModel


def make_text_pdf_bytes(
    pages_text: list[str],
    *,
    image_only_pages: set[int] | None = None,
) -> bytes:
    """Generate a synthetic PDF with selectable text or image-only pages."""
    img_pages = image_only_pages or set()
    open_pdf: Any = pymupdf.open
    doc: Any = open_pdf()
    try:
        for idx, txt in enumerate(pages_text, start=1):
            page: Any = doc.new_page(width=612, height=792)
            if idx in img_pages:
                img = Image.new("RGB", (240, 160), color=(215, 220, 225))
                buf = io.BytesIO()
                img.save(buf, format="PNG")
                page.insert_image(pymupdf.Rect(50, 50, 300, 300), stream=buf.getvalue())
            else:
                fontname = "china-s" if any(ord(ch) > 127 for ch in txt) else "helv"
                page.insert_text((54, 72), txt, fontsize=10, fontname=fontname)
        return bytes(doc.tobytes())
    finally:
        doc.close()


def make_fillable_template_pdf(
    fields: list[tuple[str, str, bool]] | None = None,
) -> bytes:
    """Generate a minimal fillable PDF form for template import & fill tests."""
    specs = fields or [
        ("f_legal_name", "Exact Legal Name / 法定公司名称", True),
        ("f_ein", "EIN / 联邦税号", False),
        ("f_state", "State of Formation / 注册州", False),
        ("f_service", "Service Requested / 申请服务", False),
        ("f_cjk_note", "Chinese Note / 中文备注", False),
    ]
    open_pdf: Any = pymupdf.open
    doc: Any = open_pdf()
    try:
        page: Any = doc.new_page(width=612, height=792)
        for idx, (fname, tu, required) in enumerate(specs):
            w = pymupdf.Widget()
            w.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
            w.field_name = fname
            w.field_label = tu
            w.rect = pymupdf.Rect(50, 60 + idx * 45, 380, 88 + idx * 45)
            if required:
                w.field_flags = 2
            page.add_widget(w)
        return bytes(doc.tobytes())
    finally:
        doc.close()


class IsolatedHttpStub:
    """Thread-backed local 127.0.0.1 HTTP stub recording every outbound call."""

    def __init__(
        self,
        handler: Callable[[str, dict[str, str], dict[str, Any]], tuple[int, dict[str, Any]]],
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        outer = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    body = json.loads(raw.decode("utf-8"))
                except Exception:
                    body = {"_raw_len": len(raw)}
                headers_lower = {k.lower(): v for k, v in self.headers.items()}
                outer.calls.append(
                    {
                        "path": self.path,
                        "headers": headers_lower,
                        "body": body,
                    }
                )
                status_code, resp_body = handler(self.path, headers_lower, body)
                encoded = json.dumps(resp_body).encode("utf-8")
                self.send_response(status_code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                _ = format, args

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


@dataclass
class IntegrationHarness:
    """Live three-store integration harness wired through RuntimeContainer + TestClient."""

    container: RuntimeContainer
    client: TestClient
    dispatched: list[tuple[str, str]] = field(default_factory=list)
    default_password: str = "Dev123456!"

    def seed_user(
        self,
        *,
        subject: str,
        display_name: str,
        roles: list[tuple[RoleCode, uuid.UUID | None, list[str]]] | None = None,
        password: str | None = None,
    ) -> UserModel:
        """Ensure user + optional role grants exist in DB and LocalIntranetIdentityStore."""
        pw = password or self.default_password
        with session_scope(self.container.session_factory) as session:
            seed = SeedRepository()
            role_map = seed.ensure_default_roles(session)
            user = seed.ensure_user(session, subject=subject, display_name=display_name)
            for role_code, company_id, perms in roles or []:
                session.add(
                    UserRoleModel(
                        user_id=user.id,
                        role_id=role_map[role_code].id,
                        company_id=company_id,
                        permissions=perms,
                    )
                )
        self.container.identity_store.register(subject, pw)
        return user

    def login_headers(self, subject: str, password: str | None = None) -> dict[str, str]:
        """Log in via `POST /api/v1/auth/login` and return Authorization headers."""
        resp = self.client.post(
            "/api/v1/auth/login",
            json={"subject": subject, "password": password or self.default_password},
        )
        assert resp.status_code == 200, resp.text
        token = resp.json()["data"]["access_token"]
        return {"Authorization": f"Bearer {token}"}

    def drain_online_tasks(self) -> list[TaskSnapshot]:
        """Execute all pending dispatched online tasks sequentially."""
        results: list[TaskSnapshot] = []
        remaining: list[tuple[str, str]] = []
        queue_items = list(self.dispatched)
        self.dispatched.clear()
        for queue, tid in queue_items:
            if normalize_broker_queue(queue) == "online":
                snap = execute_online_task_with_container(self.container, tid)
                if snap is not None:
                    results.append(snap)
            else:
                remaining.append((queue, tid))
        self.dispatched.extend(remaining)
        return results

    def drain_eval_tasks(self, *, ignore_online_busy: bool = False) -> list[TaskSnapshot]:
        """Execute all pending dispatched eval tasks."""
        results: list[TaskSnapshot] = []
        remaining: list[tuple[str, str]] = []
        queue_items = list(self.dispatched)
        self.dispatched.clear()
        for queue, tid in queue_items:
            if normalize_broker_queue(queue) == "eval":
                executed, snap = execute_eval_task_with_container(
                    self.container,
                    tid,
                    ignore_online_busy=ignore_online_busy,
                )
                if executed and snap is not None:
                    results.append(snap)
                elif not executed:
                    remaining.append((queue, tid))
            else:
                remaining.append((queue, tid))
        self.dispatched.extend(remaining)
        return results

    def create_and_publish_template(
        self,
        admin_headers: dict[str, str],
        *,
        template_key: str,
        pdf_bytes: bytes | None = None,
        field_mappings: dict[str, dict[str, Any]] | None = None,
    ) -> tuple[str, str]:
        """Upload blank template, execute TEMPLATE_IMPORT, patch mappings, and publish."""
        raw = pdf_bytes or make_fillable_template_pdf()
        sha = hashlib.sha256(raw).hexdigest()
        up = self.client.post(
            "/api/v1/templates",
            headers={**admin_headers, "Idempotency-Key": str(uuid.uuid4())},
            data={"template_key": template_key, "sha256": sha},
            files={"file": (f"{template_key}.pdf", raw, "application/pdf")},
        )
        assert up.status_code == 202, up.text
        template_id = up.json()["data"]["template_id"]
        self.drain_online_tasks()

        detail = self.client.get(f"/api/v1/templates/{template_id}", headers=admin_headers)
        assert detail.status_code == 200, detail.text
        etag = detail.headers["ETag"]

        if field_mappings:
            fields_resp = self.client.get(
                f"/api/v1/templates/{template_id}/fields?limit=100",
                headers=admin_headers,
            )
            assert fields_resp.status_code == 200, fields_resp.text
            for item in fields_resp.json()["data"]["items"]:
                fid = item["field_id"]
                if fid in field_mappings:
                    patch = self.client.patch(
                        f"/api/v1/templates/{template_id}/fields/{item['template_field_id']}",
                        headers={
                            **admin_headers,
                            "If-Match": etag,
                            "Idempotency-Key": str(uuid.uuid4()),
                        },
                        json=field_mappings[fid],
                    )
                    assert patch.status_code == 200, patch.text
                    etag = patch.headers["ETag"]

        pub = self.client.post(
            f"/api/v1/templates/{template_id}/publish",
            headers={
                **admin_headers,
                "If-Match": etag,
                "Idempotency-Key": str(uuid.uuid4()),
            },
            json={"rule_version": "rules@1"},
        )
        assert pub.status_code == 200, pub.text
        return template_id, pub.headers.get("ETag", etag)

    def upload_and_seal_batch(
        self,
        headers: dict[str, str],
        *,
        docs: list[tuple[str, str, bytes]],
        sensitivity: SensitivityLevel = SensitivityLevel.SENSITIVE,
        company_id: str | None = None,
        route: str = "LOCAL",
    ) -> tuple[str, list[dict[str, Any]]]:
        """Create batch, upload parts, complete documents, and seal batch."""
        doc_specs = []
        for idx, (fname, media_type, content) in enumerate(docs, start=1):
            doc_specs.append(
                {
                    "client_ref": f"doc-{idx}",
                    "filename": fname,
                    "media_type": media_type,
                    "size_bytes": len(content),
                    "part_count": 1,
                    "sha256": hashlib.sha256(content).hexdigest(),
                }
            )
        if company_id is not None:
            create_resp = self.client.post(
                f"/api/v1/companies/{company_id}/batches",
                headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
                json={
                    "sensitivity_level": sensitivity.value,
                    "documents": doc_specs,
                },
            )
        else:
            create_resp = self.client.post(
                "/api/v1/batches",
                headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
                json={
                    "sensitivity_level": sensitivity.value,
                    "documents": doc_specs,
                },
            )
        assert create_resp.status_code == 201, create_resp.text
        batch_data = create_resp.json()["data"]
        batch_id = batch_data["batch_id"]
        created_docs = batch_data["documents"]

        for spec, (_, _, content), doc_meta in zip(doc_specs, docs, created_docs, strict=True):
            doc_id = doc_meta["doc_id"]
            part_sha = hashlib.sha256(content).hexdigest()
            put_resp = self.client.put(
                f"/api/v1/batches/{batch_id}/documents/{doc_id}/parts/1",
                headers={
                    **headers,
                    "Content-Range": f"bytes 0-{len(content) - 1}/{len(content)}",
                    "X-Part-SHA256": part_sha,
                    "Content-Type": "application/octet-stream",
                },
                content=content,
            )
            assert put_resp.status_code == 200, put_resp.text

            comp_resp = self.client.post(
                f"/api/v1/batches/{batch_id}/documents/{doc_id}/complete",
                headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
                json={"part_count": 1, "sha256": spec["sha256"]},
            )
            assert comp_resp.status_code == 200, comp_resp.text

        seal_resp = self.client.post(
            f"/api/v1/batches/{batch_id}/seal",
            headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
            json={"route": route},
        )
        assert seal_resp.status_code == 202, seal_resp.text
        return batch_id, seal_resp.json()["data"]["tasks"]


@pytest.fixture
def integration_harness(
    pg_engine: Engine,
    pg_session_factory: sessionmaker[Session],
    minio_client: Minio,
    redis_client: Redis,
    storage_settings: StorageSettings,
) -> Iterator[IntegrationHarness]:
    """Provide an isolated live RuntimeContainer + TestClient against apd_test & Redis DB 15."""
    _ = pg_session_factory
    redis_client.flushdb()
    dispatched: list[tuple[str, str]] = []
    suffix = uuid.uuid4().hex[:8]

    test_storage = StorageSettings(
        database_url=storage_settings.test_database_url,
        test_database_url=storage_settings.test_database_url,
        minio_endpoint=storage_settings.minio_endpoint,
        minio_access_key=storage_settings.minio_access_key,
        minio_secret_key=storage_settings.minio_secret_key,
        minio_secure=storage_settings.minio_secure,
        redis_url=storage_settings.redis_url,
        celery_broker_url=storage_settings.celery_broker_url,
        celery_result_backend=storage_settings.celery_result_backend,
        hmac_key=f"int-hmac-{suffix}-0123456789abcdef",
        encryption_key=f"int-enc-{suffix}-0123456789abcdef",
    )
    auth_settings = AuthSettings(
        app_env="development",
        jwt_secret=f"int-jwt-secret-{suffix}-0123456789abcdef",
        cookie_secure=False,
        dev_default_password="Dev123456!",
    )
    runtime_settings = RuntimeSettings(
        enable_background_timers=False,
        ensure_buckets_on_startup=True,
        seed_dev_accounts=True,
    )

    container = RuntimeContainer.build(
        runtime_settings=runtime_settings,
        storage_settings=test_storage,
        auth_settings=auth_settings,
        engine=pg_engine,
        minio_client=minio_client,
        redis_client=redis_client,
        enqueue_broker=lambda q, tid: dispatched.append((q, tid)),
        owns_resources=False,
    )
    container.bootstrap()

    app = create_api_app(
        container=container,
        enable_timers=False,
        bootstrap_on_startup=False,
    )
    with TestClient(app) as client:
        yield IntegrationHarness(
            container=container,
            client=client,
            dispatched=dispatched,
        )


@pytest.fixture
def isolated_http_stub_factory() -> Iterator[
    Callable[
        [Callable[[str, dict[str, str], dict[str, Any]], tuple[int, dict[str, Any]]]],
        IsolatedHttpStub,
    ]
]:
    """Create isolated 127.0.0.1 HTTP test servers and shut them down after each test."""
    created: list[IsolatedHttpStub] = []

    def _create(
        handler: Callable[[str, dict[str, str], dict[str, Any]], tuple[int, dict[str, Any]]],
    ) -> IsolatedHttpStub:
        stub = IsolatedHttpStub(handler)
        created.append(stub)
        return stub

    try:
        yield _create
    finally:
        for stub in created:
            stub.close()
