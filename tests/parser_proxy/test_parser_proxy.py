"""Zero-egress parser proxy, external vendor adapter, and credential-stripping tests."""

from __future__ import annotations

import hashlib
import json
import uuid
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from apd.contracts import (
    ApdContractError,
    AuditAction,
    ElementKind,
    ErrorCode,
    IRElement,
    IRPage,
    ObjectPurpose,
    PageKind,
    ParseIR,
    ParseRequest,
    ParseRoute,
    SensitivityLevel,
    SourceRef,
    StorageBucket,
)
from apd.parser_proxy import (
    HttpExternalParserVendor,
    ParserProxyService,
    ParserProxySettings,
    create_parser_proxy_app,
)
from apd.parsing import (
    REDACTED_TOKEN,
    InMemoryObjectStore,
    LocalParserAdapter,
    ProxyExternalParserAdapter,
)
from apd.storage import (
    MinioObjectStore,
    RedisCoordinationStore,
    build_case_input_source_key,
    hex_to_bytes32,
    session_scope,
    sha256_hex,
)
from apd.storage.models import (
    AuditLogModel,
    CompanyModel,
    DocumentModel,
    UploadBatchModel,
    UserModel,
)


def _build_external_ir(
    *,
    doc_id: str,
    sha256: str,
    media_type: str = "text/plain",
    text: str = "Primary Contact Email: contact@example.invalid",
) -> ParseIR:
    return ParseIR(
        schema_version="ir.v1",
        doc_id=doc_id,
        sha256=sha256,
        media_type=media_type,
        page_count=1,
        language=["en"],
        parser_version="external@1",
        route=ParseRoute.EXTERNAL,
        pages=[
            IRPage(
                page=1,
                page_kind=PageKind.LOGICAL,
                width=612.0,
                height=792.0,
                rotation=0,
                source_ref=f"{doc_id}-p1",
                markdown=text,
                elements=[
                    IRElement(
                        element_id="p1-e1",
                        kind=ElementKind.TEXT,
                        order=1,
                        bbox=None,
                        text=text,
                        confidence=0.98,
                    )
                ],
                tables=[],
                duration_ms=42,
                warnings=[],
            )
        ],
        failed_pages=[],
        classifications=[],
        redaction_events=[],
        duration_ms=50,
        peak_rss_bytes=None,
        cost=Decimal("0.001000"),
        currency="USD",
    )


def _persist_db_doc(
    pg_session_factory: sessionmaker[Session],
    minio_object_store: MinioObjectStore,
    seed_test_user: UserModel,
    *,
    raw_bytes: bytes,
    sensitivity: SensitivityLevel,
    media_type: str = "text/plain",
) -> tuple[uuid.UUID, SourceRef]:
    company_uuid = uuid.uuid4()
    batch_uuid = uuid.uuid4()
    doc_uuid = uuid.uuid4()
    obj_uuid = uuid.uuid4()
    sha_hex = sha256_hex(raw_bytes)

    ref = SourceRef(
        object_id=str(obj_uuid),
        version_id="pending",
        sha256=sha_hex,
        media_type=media_type,
        sensitivity_level=sensitivity,
        doc_id=str(doc_uuid),
        batch_id=str(batch_uuid),
        company_id=str(company_uuid),
        size_bytes=len(raw_bytes),
    )

    with session_scope(pg_session_factory) as session:
        session.add(
            CompanyModel(
                id=company_uuid,
                external_ref=f"ext-proxy-{company_uuid.hex[:8]}",
                display_name="Proxy Test Corp",
                revision=1,
            )
        )
        session.flush()
        session.add(
            UploadBatchModel(
                id=batch_uuid,
                company_id=company_uuid,
                uploaded_by=seed_test_user.id,
                sensitivity_level=sensitivity.value,
                status="SEALED",
                expires_at=seed_test_user.created_at,
                binding_revision=1,
            )
        )
        session.flush()

    stored_ref = minio_object_store.put_verified(
        ref,
        raw_bytes,
        expected_sha256=sha_hex,
        bucket=StorageBucket.CASE_INPUT,
        object_key=build_case_input_source_key(
            company_id=str(company_uuid),
            batch_id=str(batch_uuid),
            doc_id=str(doc_uuid),
            sha256=sha_hex,
        ),
        purpose=ObjectPurpose.SOURCE,
    )

    with session_scope(pg_session_factory) as session:
        session.add(
            DocumentModel(
                id=doc_uuid,
                batch_id=batch_uuid,
                client_ref="d1",
                filename_enc=b"enc",
                media_type=media_type,
                size_bytes=len(raw_bytes),
                sha256=hex_to_bytes32(sha_hex),
                object_id=obj_uuid,
                upload_status="READY",
                part_count=1,
            )
        )

    return doc_uuid, stored_ref


def test_parser_proxy_hard_blocks_sensitive_even_on_spoofed_request(
    pg_session_factory: sessionmaker[Session],
    minio_object_store: MinioObjectStore,
    redis_store: RedisCoordinationStore,
    seed_test_user: UserModel,
) -> None:
    payload = b"Legal Name: SENSITIVE HOLDINGS LLC\nEIN: 00-0000003\n"
    doc_uuid, stored_ref = _persist_db_doc(
        pg_session_factory,
        minio_object_store,
        seed_test_user,
        raw_bytes=payload,
        sensitivity=SensitivityLevel.SENSITIVE,
    )

    vendor_calls: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        vendor_calls.append({"url": str(request.url)})
        return httpx.Response(200, json={})

    runtime_key = "".join(["vendor", "-", "runtime", "-", "test"])
    settings = ParserProxySettings(
        external_parser_url="https://parser.vendor.invalid/v1/parse",
        external_parser_api_key=runtime_key,
    )
    vendor = HttpExternalParserVendor(settings, transport=httpx.MockTransport(_handler))
    proxy = ParserProxyService(
        session_factory=pg_session_factory,
        object_store=minio_object_store,
        vendor=vendor,
        settings=settings,
        redis_store=redis_store,
    )

    # 1. Direct SENSITIVE request rejected with zero vendor calls.
    with pytest.raises(ApdContractError) as exc1:
        proxy.parse(
            ParseRequest(
                doc_id=str(doc_uuid),
                source_ref=stored_ref,
                route=ParseRoute.EXTERNAL,
                parser_version="external@1",
            ),
            actor_id=str(seed_test_user.id),
        )
    assert exc1.value.code == ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE
    assert exc1.value.http_status == 403
    assert len(vendor_calls) == 0

    # 2. Spoofed NON_SENSITIVE SourceRef against DB SENSITIVE batch/object still hard-blocked.
    spoofed_ref = stored_ref.model_copy(
        update={"sensitivity_level": SensitivityLevel.NON_SENSITIVE}
    )
    with pytest.raises(ApdContractError) as exc2:
        proxy.parse(
            ParseRequest(
                doc_id=str(doc_uuid),
                source_ref=spoofed_ref,
                route=ParseRoute.EXTERNAL,
                parser_version="external@1",
            ),
            actor_id=str(seed_test_user.id),
        )
    assert exc2.value.code == ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE
    assert len(vendor_calls) == 0

    # 3. FastAPI proxy HTTP endpoint also returns 403 POLICY_SENSITIVE_EXTERNAL_PARSE.
    app = create_parser_proxy_app(proxy)
    client = TestClient(app)
    resp = client.post(
        "/internal/v1/parse",
        json=ParseRequest(
            doc_id=str(doc_uuid),
            source_ref=spoofed_ref,
            route=ParseRoute.EXTERNAL,
            parser_version="external@1",
        ).model_dump(mode="json"),
        headers={"X-Actor-ID": str(seed_test_user.id)},
    )
    assert resp.status_code == 403
    assert resp.json()["code"] == ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE.value
    assert len(vendor_calls) == 0

    with session_scope(pg_session_factory) as session:
        audits = (
            session.query(AuditLogModel)
            .filter(AuditLogModel.resource_id == doc_uuid)
            .all()
        )
        assert any(a.action == AuditAction.ROUTE_DENIED.value for a in audits)


def test_parser_proxy_preflight_blocks_credentials_and_sanitizes_outbound_and_inbound(
    pg_session_factory: sessionmaker[Session],
    minio_object_store: MinioObjectStore,
    redis_store: RedisCoordinationStore,
    seed_test_user: UserModel,
) -> None:
    cred_val = "".join(["non", "Sens", "Pass", "99"])
    dirty_bytes = (
        f"Primary Contact Email: contact@example.invalid----{cred_val}----\n"
    ).encode()
    dirty_doc_id, dirty_ref = _persist_db_doc(
        pg_session_factory,
        minio_object_store,
        seed_test_user,
        raw_bytes=dirty_bytes,
        sensitivity=SensitivityLevel.NON_SENSITIVE,
    )

    clean_bytes = b"Primary Contact Email: contact@example.invalid\nPhone: +1-555-0188\n"
    clean_doc_id, clean_ref = _persist_db_doc(
        pg_session_factory,
        minio_object_store,
        seed_test_user,
        raw_bytes=clean_bytes,
        sensitivity=SensitivityLevel.NON_SENSITIVE,
    )

    captured_requests: list[dict[str, Any]] = []
    leaked_vendor_tok = "".join(["s", "k-", "vendor", "_", "out", "_", "00000001"])
    api_key_hdr_val = "".join(["vendor", "-", "runtime", "-", "key", "-", "001"])

    def _vendor_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append(
            {
                "auth": request.headers.get("Authorization"),
                "body": body,
            }
        )
        doc_id = body["doc_id"]
        ir = _build_external_ir(
            doc_id=doc_id,
            sha256=body["sha256"],
            text=(
                "Primary Contact Email: contact@example.invalid\n"
                f"password={leaked_vendor_tok}"
            ),
        )
        return httpx.Response(200, json=ir.model_dump(mode="json"))

    settings = ParserProxySettings(
        external_parser_url="https://parser.vendor.invalid/v1/parse",
        external_parser_api_key=api_key_hdr_val,
    )
    vendor = HttpExternalParserVendor(settings, transport=httpx.MockTransport(_vendor_handler))
    proxy = ParserProxyService(
        session_factory=pg_session_factory,
        object_store=minio_object_store,
        vendor=vendor,
        settings=settings,
        redis_store=redis_store,
    )

    # 1. Non-sensitive file containing credentials is blocked by preflight (0 vendor calls).
    with pytest.raises(ApdContractError) as exc_preflight:
        proxy.parse(
            ParseRequest(
                doc_id=str(dirty_doc_id),
                source_ref=dirty_ref,
                route=ParseRoute.EXTERNAL,
                parser_version="external@1",
            )
        )
    assert exc_preflight.value.code == ErrorCode.POLICY_EGRESS_DENIED
    assert len(captured_requests) == 0

    # 2. Clean NON_SENSITIVE doc goes through isolated vendor, injects key at runtime,
    #    and post-sanitizes vendor response so leaked token never reaches stored IR or audits.
    ir = proxy.parse(
        ParseRequest(
            doc_id=str(clean_doc_id),
            source_ref=clean_ref,
            route=ParseRoute.EXTERNAL,
            parser_version="external@1",
        ),
        actor_id=str(seed_test_user.id),
    )
    assert len(captured_requests) == 1
    assert captured_requests[0]["auth"] == f"Bearer {api_key_hdr_val}"
    assert ir.route == ParseRoute.EXTERNAL
    assert leaked_vendor_tok not in ir.model_dump_json()
    assert REDACTED_TOKEN in ir.pages[0].markdown
    assert len(ir.redaction_events) == 1

    with session_scope(pg_session_factory) as session:
        audits = (
            session.query(AuditLogModel)
            .filter(AuditLogModel.resource_id == clean_doc_id)
            .all()
        )
        audit_blob = " ".join(json.dumps(a.context) for a in audits)
        assert api_key_hdr_val not in audit_blob
        assert leaked_vendor_tok not in audit_blob

    # 3. Business fallback via ProxyExternalParserAdapter -> LocalParserAdapter.
    def _failing_vendor(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(504, json={"error": "upstream gateway timeout"})

    failing_settings = ParserProxySettings(
        external_parser_url="https://parser.vendor.invalid/v1/parse",
        max_retries=0,
        circuit_failure_threshold=2,
    )
    failing_proxy = ParserProxyService(
        session_factory=pg_session_factory,
        object_store=minio_object_store,
        vendor=HttpExternalParserVendor(
            failing_settings, transport=httpx.MockTransport(_failing_vendor)
        ),
        settings=failing_settings,
        redis_store=redis_store,
    )
    bridge = ProxyExternalParserAdapter(proxy_service=failing_proxy)
    local_with_ext = LocalParserAdapter(minio_object_store, external_adapter=bridge)

    fallback_ir = local_with_ext.parse(
        ParseRequest(
            doc_id=str(clean_doc_id),
            source_ref=clean_ref,
            route=ParseRoute.EXTERNAL,
            parser_version="local-fallback@1",
        )
    )
    assert fallback_ir.route == ParseRoute.LOCAL
    assert "contact@example.invalid" in fallback_ir.pages[0].markdown

    # Second failure opens circuit breaker on isolated test proxy.
    with pytest.raises(ApdContractError) as exc_timeout:
        failing_proxy.parse(
            ParseRequest(
                doc_id=str(clean_doc_id),
                source_ref=clean_ref,
                route=ParseRoute.EXTERNAL,
                parser_version="external@1",
            )
        )
    assert exc_timeout.value.code == ErrorCode.UPSTREAM_TIMEOUT

    with pytest.raises(ApdContractError) as exc_open:
        failing_proxy.parse(
            ParseRequest(
                doc_id=str(clean_doc_id),
                source_ref=clean_ref,
                route=ParseRoute.EXTERNAL,
                parser_version="external@1",
            )
        )
    assert exc_open.value.code == ErrorCode.UPSTREAM_CIRCUIT_OPEN


def test_vendor_blocks_redirects_and_unallowlisted_hosts() -> None:
    store = InMemoryObjectStore()
    payload = b"clean text"
    ref = SourceRef(
        object_id=str(uuid.uuid4()),
        version_id="v1",
        sha256=hashlib.sha256(payload).hexdigest(),
        media_type="text/plain",
        sensitivity_level=SensitivityLevel.NON_SENSITIVE,
        doc_id=str(uuid.uuid4()),
        size_bytes=len(payload),
    )
    store.put_verified(ref, payload)
    req = ParseRequest(
        doc_id=ref.doc_id or "d1",
        source_ref=ref,
        route=ParseRoute.EXTERNAL,
        parser_version="ext@1",
    )

    bad_host_vendor = HttpExternalParserVendor(
        ParserProxySettings(external_parser_url="https://untrusted.example.com/parse")
    )
    with pytest.raises(ApdContractError) as bad_host_exc:
        bad_host_vendor.parse_document(payload, req)
    assert bad_host_exc.value.code == ErrorCode.POLICY_EGRESS_DENIED

    redirect_vendor = HttpExternalParserVendor(
        ParserProxySettings(external_parser_url="https://parser.vendor.invalid/parse"),
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(302, headers={"Location": "https://evil.invalid/steal"})
        ),
    )
    with pytest.raises(ApdContractError) as redir_exc:
        redirect_vendor.parse_document(payload, req)
    assert redir_exc.value.code == ErrorCode.POLICY_EGRESS_DENIED
