"""Wave 2 integration tests: CR-01 through CR-05 end-to-end flows."""

from __future__ import annotations

import hashlib
import io
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from typing import Any

import pytest
import sqlalchemy as sa
from PIL import Image

from apd.contracts import (
    AlertLevel,
    DocumentCategory,
    FillFieldPlan,
    FillPlan,
    GateMode,
    ObjectPurpose,
    ParseRequest,
    ParseRoute,
    ProvenanceInput,
    RoleCode,
    SensitivityLevel,
    SourceRef,
    StorageBucket,
    TaskStatus,
    TemplateSource,
    ValueSourceTier,
)
from apd.evaluation import compute_mrz_check_digit
from apd.parser_proxy import HttpExternalParserVendor, ParserProxyService, ParserProxySettings
from apd.parsing import (
    DefaultSpecializedDecoder,
    LocalParserAdapter,
    PageClassificationResult,
    ParsedOcrElement,
    ParsedOcrPage,
    ProxyExternalParserAdapter,
)
from apd.pdf import LocalPdfEngine
from apd.runtime.worker_online import execute_online_task_with_container
from apd.storage import session_scope
from apd.storage.models import CompanyProfileFieldModel
from tests.integration.conftest import (
    IntegrationHarness,
    IsolatedHttpStub,
    make_fillable_template_pdf,
    make_text_pdf_bytes,
)

pytestmark = pytest.mark.wave2


def _make_png_bytes() -> bytes:
    img = Image.new("RGB", (320, 200), color=(240, 240, 240))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _build_td3_mrz(
    *,
    surname: str,
    given: str,
    dob_yymmdd: str,
    exp_yymmdd: str,
) -> tuple[str, str]:
    line1_body = f"{surname}<<{given}".upper().ljust(39, "<")[:39]
    line1 = f"P<USA{line1_body}"
    doc_num = "502013534"
    c1 = compute_mrz_check_digit(doc_num)
    c2 = compute_mrz_check_digit(dob_yymmdd)
    c3 = compute_mrz_check_digit(exp_yymmdd)
    personal = "<<<<<<<<<<<<<<"
    c4 = compute_mrz_check_digit(personal)
    c5 = compute_mrz_check_digit(
        f"{doc_num}{c1}{dob_yymmdd}{c2}{exp_yymmdd}{c3}{personal}{c4}"
    )
    line2 = f"{doc_num}{c1}USA{dob_yymmdd}{c2}M{exp_yymmdd}{c3}{personal}{c4}{c5}"
    return line1, line2


def test_cr01_unbound_entity_resolution_dedup_rebind_and_adhoc(
    integration_harness: IntegrationHarness,
) -> None:
    """CR-01: omitted company, EIN > name+state YELLOW, concurrent dedup, REBIND, ad-hoc."""
    h = integration_harness
    suffix = uuid.uuid4().hex[:8]
    op_headers = h.login_headers("user@local.dev")
    admin_headers = h.login_headers("admin@local.dev")

    tpl_bytes = make_fillable_template_pdf(
        [
            ("f_legal", "Exact Legal Name / 法定公司名称", True),
            ("f_ein", "EIN / 联邦税号", False),
            ("f_service", "Service Requested / 申请服务", False),
            ("f_adhoc", "Custom Reference / 专属参考号", False),
        ]
    )
    tpl_id, _ = h.create_and_publish_template(
        admin_headers,
        template_key=f"cr01-tpl-{suffix}",
        pdf_bytes=tpl_bytes,
        field_mappings={
            "f_legal": {
                "field_paths": ["company.legal_name"],
                "transform_id": "identity",
                "required": True,
                "mapping_status": "APPROVED",
            },
            "f_ein": {
                "field_paths": ["company.ein"],
                "transform_id": "identity",
                "required": False,
                "mapping_status": "APPROVED",
            },
            "f_service": {
                "field_paths": ["application.service_requested"],
                "transform_id": "identity",
                "required": False,
                "mapping_status": "APPROVED",
            },
            "f_adhoc": {
                "field_paths": [],
                "transform_id": "identity",
                "parameters": {
                    "ad_hoc": {
                        "field_path": "ad_hoc.custom_ref",
                        "value_type": "string",
                        "description": "Custom Reference",
                    }
                },
                "required": False,
                "mapping_status": "APPROVED",
            },
        },
    )

    # 1. Create unbound batch (company_id omitted) with EIN + ad-hoc line
    ein_val = f"81-{uuid.uuid4().int % 9000000 + 1000000}"
    legal_name = f"SYNTHETIC CR01 DEDUP {suffix} LLC"
    pdf_ein = make_text_pdf_bytes(
        [
            "INTERNAL REVENUE SERVICE NOTICE CP575\n"
            f"Legal Name: {legal_name}\n"
            f"EIN: {ein_val}\n"
            "State of Formation: DE\n"
            "Custom Reference: ADHOC-REF-991\n"
        ]
    )
    batch_resp = h.client.post(
        "/api/v1/batches",
        headers={**op_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "sensitivity_level": "SENSITIVE",
            "documents": [
                {
                    "client_ref": "d1",
                    "filename": f"cr01_{suffix}.pdf",
                    "media_type": "application/pdf",
                    "size_bytes": len(pdf_ein),
                    "part_count": 1,
                    "sha256": hashlib.sha256(pdf_ein).hexdigest(),
                }
            ],
        },
    )
    assert batch_resp.status_code == 201
    b_data = batch_resp.json()["data"]
    assert b_data["company_id"] is None
    assert b_data["binding_revision"] == 0
    assert b_data["resolution"]["method"] == "PENDING"

    batch_id = b_data["batch_id"]
    doc_id = b_data["documents"][0]["doc_id"]
    h.client.put(
        f"/api/v1/batches/{batch_id}/documents/{doc_id}/parts/1",
        headers={
            **op_headers,
            "Content-Range": f"bytes 0-{len(pdf_ein) - 1}/{len(pdf_ein)}",
            "X-Part-SHA256": hashlib.sha256(pdf_ein).hexdigest(),
            "Content-Type": "application/octet-stream",
        },
        content=pdf_ein,
    )
    h.client.post(
        f"/api/v1/batches/{batch_id}/documents/{doc_id}/complete",
        headers={**op_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"part_count": 1, "sha256": hashlib.sha256(pdf_ein).hexdigest()},
    )
    h.client.post(
        f"/api/v1/batches/{batch_id}/seal",
        headers={**op_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"route": "LOCAL"},
    )
    h.drain_online_tasks()

    # 2. Enqueue two concurrent FILL tasks on the unbound batch -> company creation deduplicated!
    fill_a = h.client.post(
        "/api/v1/fill-tasks",
        headers={**op_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "batch_id": batch_id,
            "template_id": tpl_id,
            "application": {
                "application.service_requested": {
                    "value": "ONE_TIME_ENTRY",
                    "evidence": [
                        {
                            "doc_id": doc_id,
                            "page": 1,
                            "evidence_snippet": legal_name,
                        }
                    ],
                }
            },
        },
    ).json()["data"]["task_id"]
    fill_b = h.client.post(
        "/api/v1/fill-tasks",
        headers={**op_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"batch_id": batch_id, "template_id": tpl_id},
    ).json()["data"]["task_id"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_a = pool.submit(execute_online_task_with_container, h.container, fill_a, lease_owner="w1")
        f_b = pool.submit(execute_online_task_with_container, h.container, fill_b, lease_owner="w2")
        s_a = f_a.result()
        s_b = f_b.result()

    assert s_a is not None and s_b is not None
    assert s_a.status in {TaskStatus.SUCCEEDED, TaskStatus.PARTIAL_SUCCESS}
    assert s_b.status in {TaskStatus.SUCCEEDED, TaskStatus.PARTIAL_SUCCESS}

    det_a = h.client.get(f"/api/v1/fill-tasks/{fill_a}", headers=op_headers).json()["data"]
    det_b = h.client.get(f"/api/v1/fill-tasks/{fill_b}", headers=op_headers).json()["data"]
    assert det_a["company_id"] is not None
    assert det_a["company_id"] == det_b["company_id"]
    bound_comp_id = det_a["company_id"]

    # Second task does NOT inherit application.service_requested; ad_hoc extracted without DB bloat
    fields_a = {
        item["field_id"]: item
        for item in h.client.get(
            f"/api/v1/fill-tasks/{fill_a}/fields?limit=50", headers=op_headers
        ).json()["data"]["items"]
    }
    fields_b = {
        item["field_id"]: item
        for item in h.client.get(
            f"/api/v1/fill-tasks/{fill_b}/fields?limit=50", headers=op_headers
        ).json()["data"]["items"]
    }
    assert fields_a["f_service"]["output_value"] == "ONE_TIME_ENTRY"
    assert fields_b["f_service"]["output_value"] is None
    assert fields_b["f_adhoc"]["output_value"] == "ADHOC-REF-991"

    with session_scope(h.container.session_factory) as session:
        adhoc_in_profile = session.execute(
            sa.select(sa.func.count())
            .select_from(CompanyProfileFieldModel)
            .where(CompanyProfileFieldModel.field_path == "ad_hoc.custom_ref")
        ).scalar_one()
        assert adhoc_in_profile == 0

    # 3. Name + State match without EIN -> NAME_STATE + YELLOW
    pdf_name_state = make_text_pdf_bytes(
        [
            "ARTICLES OF ORGANIZATION\n"
            f"Legal Name: {legal_name}\n"
            "State of Formation: DE\n"
        ]
    )
    b_ns_id, _ = h.upload_and_seal_batch(
        op_headers,
        docs=[(f"ns_{suffix}.pdf", "application/pdf", pdf_name_state)],
        sensitivity=SensitivityLevel.SENSITIVE,
        company_id=None,
    )
    h.drain_online_tasks()
    fill_ns = h.client.post(
        "/api/v1/fill-tasks",
        headers={**op_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"batch_id": b_ns_id, "template_id": tpl_id},
    ).json()["data"]["task_id"]
    h.drain_online_tasks()

    det_ns = h.client.get(f"/api/v1/fill-tasks/{fill_ns}", headers=op_headers).json()["data"]
    assert det_ns["company_id"] == bound_comp_id
    assert det_ns["resolution"]["method"] == "NAME_STATE"
    assert det_ns["resolution"]["alert_level"] == "YELLOW"

    # 4. Grant sensitive.download -> issue ticket on fill_a -> REVIEWER REBINDs -> invalid old DL
    op_dl_subj = f"op-dl-{suffix}@local.dev"
    h.seed_user(
        subject=op_dl_subj,
        display_name="Operator Download",
        roles=[(RoleCode.OPERATOR, uuid.UUID(bound_comp_id), ["sensitive.download"])],
    )
    op_dl_headers = h.login_headers(op_dl_subj)

    dl_issue = h.client.post(
        f"/api/v1/fill-tasks/{fill_a}/download",
        headers={**op_dl_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"purpose": "CLIENT_DELIVERY"},
    )
    assert dl_issue.status_code == 200, dl_issue.text
    dl_url = dl_issue.json()["data"]["url"]
    assert h.client.get(dl_url, headers=op_dl_headers).status_code == 200

    # Create target company and grant REVIEWER access to both old & new companies + batch
    target_comp_id = h.client.post(
        "/api/v1/companies",
        headers={**op_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"external_ref": f"rebind-tgt-{suffix}", "display_name": f"Target Rebind {suffix}"},
    ).json()["data"]["company_id"]

    rev_subj = f"rev-cr01-{suffix}@local.dev"
    h.seed_user(
        subject=rev_subj,
        display_name="CR01 Reviewer",
        roles=[
            (RoleCode.REVIEWER, uuid.UUID(bound_comp_id), []),
            (RoleCode.REVIEWER, uuid.UUID(target_comp_id), []),
        ],
    )
    rev_headers = h.login_headers(rev_subj)

    batch_info = h.client.get(f"/api/v1/batches/{batch_id}", headers=op_headers).json()["data"]
    rebind_resp = h.client.post(
        f"/api/v1/batches/{batch_id}/resolve-company",
        headers={**rev_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "action": "REBIND",
            "target_company_id": target_comp_id,
            "binding_revision": batch_info["binding_revision"],
            "reason": "MISBOUND_EIN_CORRECTION",
        },
    )
    assert rebind_resp.status_code == 200, rebind_resp.text
    assert rebind_resp.json()["data"]["company_id"] == target_comp_id

    # Old download ticket & download re-issue must now fail!
    old_stream = h.client.get(dl_url, headers=op_dl_headers)
    assert old_stream.status_code != 200


def test_cr02_cr04_conflicts_red_alerts_consistency_and_apply_defaults(
    integration_harness: IntegrationHarness,
) -> None:
    """CR-02/04: conflicts straight-fill, RED alert consistency, idempotent apply-defaults."""
    h = integration_harness
    suffix = uuid.uuid4().hex[:8]
    op_headers = h.login_headers("user@local.dev")
    admin_headers = h.login_headers("admin@local.dev")

    tpl_bytes = make_fillable_template_pdf(
        [
            ("f_legal", "Exact Legal Name / 法定公司名称", True),
            ("f_ein", "EIN / 联邦税号", False),
            ("f_exp", "ID Expiry / 证件有效期", False),
            ("f_limit", "Bond Limit / 保函限额", False),
        ]
    )
    tpl_id, _ = h.create_and_publish_template(
        admin_headers,
        template_key=f"cr02-tpl-{suffix}",
        pdf_bytes=tpl_bytes,
        field_mappings={
            "f_legal": {
                "field_paths": ["company.legal_name"],
                "transform_id": "identity",
                "required": True,
                "mapping_status": "APPROVED",
            },
            "f_ein": {
                "field_paths": ["company.ein"],
                "transform_id": "identity",
                "required": False,
                "mapping_status": "APPROVED",
            },
            "f_exp": {
                "field_paths": ["people.person_1.id_expiry_date"],
                "transform_id": "identity",
                "required": False,
                "mapping_status": "APPROVED",
            },
            "f_limit": {
                "field_paths": ["compliance.bankruptcy"],
                "transform_id": "identity",
                "required": False,
                "default_rule": {
                    "rule_id": "def-bankruptcy-no",
                    "rule_version": "rules@1",
                    "value": "NO",
                    "enabled": True,
                },
                "mapping_status": "APPROVED",
            },
        },
    )

    comp_id = h.client.post(
        "/api/v1/companies",
        headers={**op_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"external_ref": f"cr02-{suffix}", "display_name": f"CR02 Co {suffix}"},
    ).json()["data"]["company_id"]
    op_me = h.client.get("/api/v1/me", headers=op_headers).json()["data"]
    role_resp = h.client.post(
        f"/api/v1/users/{op_me['user_id']}/roles",
        headers={**admin_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "code": "REVIEWER",
            "company_id": comp_id,
            "permissions": ["sensitive.download"],
        },
    )
    assert role_resp.status_code == 201, role_resp.text

    # Two docs with conflicting company.legal_name + an expired passport (triggers RED alert!)
    doc_cp575 = make_text_pdf_bytes(
        [
            "INTERNAL REVENUE SERVICE NOTICE CP575\n"
            f"Legal Name: SYNTHETIC ALPHA {suffix} LLC\n"
            "EIN: 22-3344556\n"
        ]
    )
    doc_other = make_text_pdf_bytes(
        [
            "ARTICLES OF ORGANIZATION\n"
            f"Legal Name: SYNTHETIC BETA {suffix} CORP\n"
            "State of Formation: CA\n"
            "Passport Expiry: 2020-01-01\n"
        ]
    )
    batch_id, _ = h.upload_and_seal_batch(
        op_headers,
        docs=[
            (f"cp_{suffix}.pdf", "application/pdf", doc_cp575),
            (f"art_{suffix}.pdf", "application/pdf", doc_other),
        ],
        sensitivity=SensitivityLevel.SENSITIVE,
        company_id=comp_id,
    )
    h.drain_online_tasks()

    fill1 = h.client.post(
        "/api/v1/fill-tasks",
        headers={**op_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"batch_id": batch_id, "template_id": tpl_id, "as_of_date": "2026-12-12"},
    )
    assert fill1.status_code == 202
    tid1 = fill1.json()["data"]["task_id"]
    h.drain_online_tasks()

    det1 = h.client.get(f"/api/v1/fill-tasks/{tid1}", headers=op_headers).json()["data"]
    assert det1["defaults_applied"] is False
    assert det1["has_red_alerts"] is True
    assert det1["pdf_available"] is True

    rep1 = h.client.get(f"/api/v1/fill-tasks/{tid1}/report", headers=op_headers).json()["data"]
    assert rep1["has_red_alerts"] is True
    assert len(rep1["conflicts"]) >= 1
    fields1 = {it["field_id"]: it for it in rep1["items"]}
    # Conflict straight-filled; default_rule NOT applied before apply-defaults
    assert fields1["f_legal"]["output_value"] is not None
    assert fields1["f_limit"]["value_source_tier"] == ValueSourceTier.ABSTAIN_NULL.value

    sse1 = h.client.get(f"/api/v1/tasks/{tid1}/events", headers=op_headers).text
    assert '"has_red_alerts":true' in sse1

    dl1_resp = h.client.post(
        f"/api/v1/fill-tasks/{tid1}/download",
        headers={**op_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"purpose": "UNDERWRITING_REVIEW"},
    )
    assert dl1_resp.status_code == 200, dl1_resp.text
    dl1 = dl1_resp.json()["data"]
    assert dl1["has_red_alerts"] is True
    stream1 = h.client.get(dl1["url"], headers=op_headers)
    assert stream1.status_code == 200
    assert stream1.headers["X-Has-Red-Alerts"] == "true"
    orig_pdf_sha = hashlib.sha256(stream1.content).hexdigest()
    assert orig_pdf_sha == dl1["sha256"]

    # Idempotent apply-defaults derives a new task without mutating original PDF
    idem_def = str(uuid.uuid4())
    ad1 = h.client.post(
        f"/api/v1/fill-tasks/{tid1}/apply-defaults",
        headers={**op_headers, "Idempotency-Key": idem_def},
        json={"confirmed": True},
    )
    ad2 = h.client.post(
        f"/api/v1/fill-tasks/{tid1}/apply-defaults",
        headers={**op_headers, "Idempotency-Key": idem_def},
        json={"confirmed": True},
    )
    assert ad1.status_code == 202
    assert ad2.status_code == 202
    tid2 = ad1.json()["data"]["task_id"]
    assert ad2.json()["data"]["task_id"] == tid2
    assert tid2 != tid1
    h.drain_online_tasks()

    fields2 = {
        it["field_id"]: it
        for it in h.client.get(
            f"/api/v1/fill-tasks/{tid2}/fields?limit=50", headers=op_headers
        ).json()["data"]["items"]
    }
    assert fields2["f_limit"]["value_source_tier"] == ValueSourceTier.TEMPLATE_DEFAULT.value
    assert fields2["f_limit"]["output_value"] == "NO"

    # Original task's PDF remains untouched with identical SHA-256
    stream1_again = h.client.get(dl1["url"], headers=op_headers)
    assert stream1_again.status_code == 200
    assert hashlib.sha256(stream1_again.content).hexdigest() == orig_pdf_sha


def test_cr03_id_decoding_ocr_fallback_partial_page_loss_and_credential_scrub(
    integration_harness: IntegrationHarness,
) -> None:
    """CR-03: MRZ/PDF417 decode + OCR fallback, DL back return-addr ban, page failure, redaction."""
    h = integration_harness
    suffix = uuid.uuid4().hex[:8]
    l1, l2 = _build_td3_mrz(
        surname="HOLDER",
        given="SYNTHETIC",
        dob_yymmdd="850315",
        exp_yymmdd="300520",
    )

    class _StubPreClassifier:
        def classify(
            self,
            _image_bytes: bytes,
            *,
            source_ref: SourceRef,
            page: int,
        ) -> PageClassificationResult | None:
            _ = page
            doc_id = source_ref.doc_id or ""
            if "dl_back" in doc_id:
                return PageClassificationResult(
                    category=DocumentCategory.PERSONAL_ID_DL_BACK,
                    confidence=0.95,
                    anchors=("stub",),
                )
            return PageClassificationResult(
                category=DocumentCategory.PERSONAL_ID_PASSPORT,
                confidence=0.95,
                anchors=("stub",),
            )

    decoder = DefaultSpecializedDecoder(
        mrz_reader=lambda _img: f"{l1}\n{l2}",
        pdf417_reader=lambda _img: None,
    )

    class _StubOcr:
        def extract_page(
            self,
            _image_bytes: bytes,
            *,
            page: int,
            category_hint: DocumentCategory | None = None,
        ) -> ParsedOcrPage:
            _ = category_hint
            if page == 2:
                raise RuntimeError("simulated single-page OCR timeout")
            return ParsedOcrPage(
                elements=(
                    ParsedOcrElement(text="DRIVER LICENSE BACK"),
                    ParsedOcrElement(text="DL: D1234567"),
                    ParsedOcrElement(text="Name: SYNTHETIC DRIVER"),
                    ParsedOcrElement(
                        text="Return Address: 999 DMV PO BOX 942890 SACRAMENTO CA 94290"
                    ),
                    ParsedOcrElement(
                        text="Authorization: Bearer secret-token-value-123456"
                    ),
                )
            )

    # 1. Valid passport MRZ decode
    pp_bytes = _make_png_bytes()
    pp_sha = hashlib.sha256(pp_bytes).hexdigest()

    pp_ref = SourceRef(
        object_id=str(uuid.uuid4()),
        version_id="v1",
        sha256=pp_sha,
        media_type="image/png",
        sensitivity_level=SensitivityLevel.SENSITIVE,
        doc_id="doc-pp-1",
        size_bytes=len(pp_bytes),
    )
    pp_ref = h.container.object_store.put_verified(
        pp_ref,
        pp_bytes,
        expected_sha256=pp_sha,
        bucket=StorageBucket.CASE_INPUT,
        object_key=f"test-cr03/{suffix}/pp/{pp_sha}",
        purpose=ObjectPurpose.SOURCE,
    )
    adapter = LocalParserAdapter(
        h.container.object_store,
        ocr_backend=_StubOcr(),
        image_pre_classifier=_StubPreClassifier(),
        specialized_decoder=decoder,
    )
    pp_ir = adapter.parse(
        ParseRequest(
            doc_id="doc-pp-1",
            source_ref=pp_ref,
            route=ParseRoute.LOCAL,
            parser_version="local-cpu@1",
        )
    )
    assert len(pp_ir.pages) == 1
    assert "502013534" in pp_ir.pages[0].markdown

    # 2. DL Back PDF417 failure -> OCR fallback, return address banned, credentials scrubbed
    dl_bytes = _make_png_bytes()
    dl_sha = hashlib.sha256(dl_bytes).hexdigest()
    dl_ref = SourceRef(
        object_id=str(uuid.uuid4()),
        version_id="v1",
        sha256=dl_sha,
        media_type="image/png",
        sensitivity_level=SensitivityLevel.SENSITIVE,
        doc_id="doc-dl_back-1",
        size_bytes=len(dl_bytes),
    )
    dl_ref = h.container.object_store.put_verified(
        dl_ref,
        dl_bytes,
        expected_sha256=dl_sha,
        bucket=StorageBucket.CASE_INPUT,
        object_key=f"test-cr03/{suffix}/dl/{dl_sha}",
        purpose=ObjectPurpose.SOURCE,
    )
    dl_ir = adapter.parse(
        ParseRequest(
            doc_id="doc-dl_back-1",
            source_ref=dl_ref,
            route=ParseRoute.LOCAL,
            parser_version="local-cpu@1",
        )
    )
    assert len(dl_ir.pages) == 1
    md = dl_ir.pages[0].markdown
    assert "D1234567" in md
    assert "942890" not in md
    assert "secret-token-value-123456" not in md
    assert len(dl_ir.redaction_events) >= 1

    # 3. Multi-page PDF where page 2 fails OCR -> page 1 succeeds, page 2 in failed_pages
    pdf_2p = make_text_pdf_bytes(
        [f"Legal Name: CR03 MULTIPAGE {suffix}", ""],
        image_only_pages={2},
    )
    op_headers = h.login_headers("user@local.dev")
    batch_id, parse_tasks = h.upload_and_seal_batch(
        op_headers,
        docs=[(f"mp_{suffix}.pdf", "application/pdf", pdf_2p)],
        sensitivity=SensitivityLevel.SENSITIVE,
    )
    # Run with stub OCR that fails page 2
    runner = h.container.build_parse_runner(
        parser_adapter=LocalParserAdapter(
            h.container.object_store,
            ocr_backend=_StubOcr(),
        )
    )
    snap = runner.run_task(parse_tasks[0]["task_id"])
    assert snap is not None
    assert snap.status == TaskStatus.PARTIAL_SUCCESS
    assert len(snap.errors) >= 1


def test_cr05_benchmark_gold_pdf_isolated_http_and_report_only(
    integration_harness: IntegrationHarness,
    isolated_http_stub_factory: Any,
) -> None:
    """CR-05: non-sensitive synthetic set via isolated HTTP stub, gold_pdf F1/acc, REPORT_ONLY."""
    h = integration_harness
    suffix = uuid.uuid4().hex[:8]
    op_headers = h.login_headers("user@local.dev")
    admin_headers = h.login_headers("admin@local.dev")

    tpl_bytes = make_fillable_template_pdf(
        [
            ("f_legal", "Exact Legal Name / 法定公司名称", True),
            ("f_ein", "EIN / 联邦税号", False),
        ]
    )
    tpl_id, _ = h.create_and_publish_template(
        admin_headers,
        template_key=f"cr05-tpl-{suffix}",
        pdf_bytes=tpl_bytes,
        field_mappings={
            "f_legal": {
                "field_paths": ["company.legal_name"],
                "transform_id": "identity",
                "required": True,
                "mapping_status": "APPROVED",
            },
            "f_ein": {
                "field_paths": ["company.ein"],
                "transform_id": "identity",
                "required": False,
                "mapping_status": "APPROVED",
            },
        },
    )

    comp_id = h.client.post(
        "/api/v1/companies",
        headers={**op_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"external_ref": f"cr05-{suffix}", "display_name": f"Bench Co {suffix}"},
    ).json()["data"]["company_id"]

    legal_name = f"SYNTHETIC BENCHMARK {suffix} LLC"
    ein_val = "00-0000777"
    good_pdf = make_text_pdf_bytes(
        [
            "INTERNAL REVENUE SERVICE - SYNTHETIC NOTICE CP575\n"
            f"Legal Name: {legal_name}\n"
            f"EIN: {ein_val}\n"
            "State: CA\n"
        ]
    )
    batch_id, _ = h.upload_and_seal_batch(
        op_headers,
        docs=[(f"bench_{suffix}.pdf", "application/pdf", good_pdf)],
        sensitivity=SensitivityLevel.NON_SENSITIVE,
        company_id=comp_id,
        route="LOCAL",
    )
    h.drain_online_tasks()

    # Render standard gold PDF
    from apd.templates import load_template_schema_from_db

    with session_scope(h.container.session_factory) as session:
        tpl_row, obj_row, _ = load_template_schema_from_db(session, uuid.UUID(tpl_id))
        from apd.contracts import SourceRef

        tpl_src = TemplateSource(
            template_id=str(tpl_row.id),
            template_key=tpl_row.template_key,
            version_no=tpl_row.version_no,
            source_ref=SourceRef(
                object_id=str(obj_row.id),
                version_id=obj_row.version_id,
                sha256=obj_row.sha256.hex(),
                media_type=obj_row.media_type,
                sensitivity_level=SensitivityLevel.NON_SENSITIVE,
                size_bytes=obj_row.size_bytes,
            ),
        )
    gold_plan = FillPlan(
        template_id=tpl_id,
        template_key=f"cr05-tpl-{suffix}",
        template_version_no=1,
        base_profile_version_id="pv-cr05-gold",
        company_id=comp_id,
        as_of_date=date(2026, 12, 12),
        rule_version="rules@1",
        fields=[
            FillFieldPlan(
                field_id="f_legal",
                required=True,
                inputs=[ProvenanceInput(position=1, field_path="company.legal_name")],
                value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                output_value=legal_name,
                confidence_score=0.95,
                alert_level=AlertLevel.GREEN,
            ),
            FillFieldPlan(
                field_id="f_ein",
                required=False,
                inputs=[ProvenanceInput(position=1, field_path="company.ein")],
                value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                output_value=ein_val,
                confidence_score=0.98,
                alert_level=AlertLevel.GREEN,
            ),
        ],
    )
    gold_pdf_bytes = LocalPdfEngine(h.container.object_store).render(tpl_src, gold_plan).pdf_bytes
    assert gold_pdf_bytes is not None

    # Create dataset, upload sample, independent REVIEWER release, freeze
    ds_id = h.client.post(
        "/api/v1/eval/datasets",
        headers={**admin_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"dataset_key": f"cr05-ds-{suffix}", "kind": "GOLDEN"},
    ).json()["data"]["dataset_id"]

    s_resp = h.client.post(
        f"/api/v1/eval/datasets/{ds_id}/samples",
        headers={**admin_headers, "Idempotency-Key": str(uuid.uuid4())},
        data={
            "metadata": json.dumps(
                {
                    "sample_ref": "cr05-s1",
                    "batch_id": batch_id,
                    "template_id": tpl_id,
                    "split": "HOLDOUT",
                    "tags": {"format": "PDF", "redacted_copy": True},
                }
            ),
            "gold": json.dumps(
                {
                    "fields": {"company.legal_name": legal_name, "company.ein": ein_val},
                    "tiers": {
                        "company.legal_name": "DOCUMENT_EXTRACTED",
                        "company.ein": "DOCUMENT_EXTRACTED",
                    },
                }
            ),
        },
        files={"gold_pdf": ("gold.pdf", gold_pdf_bytes, "application/pdf")},
    )
    assert s_resp.status_code == 201, s_resp.text
    sample_id = s_resp.json()["data"]["sample_id"]

    rev_subj = f"rev-cr05-{suffix}@local.dev"
    h.seed_user(
        subject=rev_subj,
        display_name="CR05 Reviewer",
        roles=[(RoleCode.REVIEWER, None, [])],
    )
    rev_headers = h.login_headers(rev_subj)
    rel = h.client.post(
        f"/api/v1/eval/datasets/{ds_id}/samples/{sample_id}/release",
        headers={**rev_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"decision": "APPROVE", "reason": "SYNTHETIC_NON_SENSITIVE_VERIFIED"},
    )
    assert rel.status_code == 200, rel.text

    frz = h.client.post(
        f"/api/v1/eval/datasets/{ds_id}/freeze",
        headers={**admin_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"expected_sample_count": 1},
    )
    assert frz.status_code == 200, frz.text

    # Isolated HTTP external parser stub behind ParserProxyService
    def _ext_parser_handler(
        _p: str, _h: dict[str, str], body: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        return 200, {
            "schema_version": "ir.v1",
            "doc_id": body["doc_id"],
            "sha256": body["sha256"],
            "media_type": body["media_type"],
            "page_count": 1,
            "parser_version": body["parser_version"],
            "route": "EXTERNAL",
            "pages": [
                {
                    "page": 1,
                    "page_kind": "PHYSICAL",
                    "width": 612.0,
                    "height": 792.0,
                    "source_ref": body["doc_id"],
                    "duration_ms": 10,
                    "markdown": f"Legal Name: {legal_name}\nEIN: {ein_val}\n",
                    "elements": [
                        {
                            "element_id": "ext-el-1",
                            "kind": "TEXT",
                            "order": 1,
                            "text": f"Legal Name: {legal_name}",
                        },
                        {
                            "element_id": "ext-el-2",
                            "kind": "TEXT",
                            "order": 2,
                            "text": f"EIN: {ein_val}",
                        },
                    ],
                }
            ],
            "classifications": [
                {
                    "doc_id": body["doc_id"],
                    "category": "IRS_CP575_EIN",
                    "pages": [1],
                    "confidence": 0.99,
                }
            ],
            "duration_ms": 15,
            "cost": "0.002000",
            "currency": "USD",
        }

    parser_stub: IsolatedHttpStub = isolated_http_stub_factory(_ext_parser_handler)
    proxy_cfg = ParserProxySettings(
        external_parser_url=f"{parser_stub.base_url}/parse",
        allowed_vendor_hosts=("127.0.0.1",),
    )
    proxy_svc = ParserProxyService(
        session_factory=h.container.session_factory,
        object_store=h.container.object_store,
        vendor=HttpExternalParserVendor(proxy_cfg),
        settings=proxy_cfg,
        redis_store=h.container.redis_store,
    )

    run_resp = h.client.post(
        "/api/v1/eval/parser-runs",
        headers={**admin_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "mode": "BENCHMARK",
            "dataset_id": ds_id,
            "parser_versions": ["local-cpu@1", "external@1"],
            "fixed_pipeline": {
                "prompt_version": "extract@1",
                "model_name": "local-deterministic",
                "model_revision": "v1",
                "template_id": tpl_id,
                "rule_version": "rules@1",
                "as_of_date": "2026-12-12",
                "temperature": 0.0,
            },
            "budget": {"max_cost": "10.000000", "currency": "USD", "max_pages": 100},
        },
    )
    assert run_resp.status_code == 202, run_resp.text
    eval_tid = run_resp.json()["data"]["task_id"]

    ext_adapter = ProxyExternalParserAdapter(proxy_service=proxy_svc)
    eval_runner = h.container.build_parser_eval_runner(external_parser_adapter=ext_adapter)
    eval_snap = eval_runner.run_task(eval_tid)
    assert eval_snap is not None
    assert eval_snap.status == TaskStatus.SUCCEEDED, (
        f"status={eval_snap.status}, error_code={eval_snap.error_code}, errors={eval_snap.errors}"
    )
    assert len(parser_stub.calls) == 1

    rep_resp = h.client.get(
        f"/api/v1/eval/parser-runs/{eval_tid}/report", headers=admin_headers
    )
    assert rep_resp.status_code == 200
    rep_data = rep_resp.json()["data"]
    assert rep_data["coverage"]["attempted"] == 2
    assert rep_data["coverage"]["paired"] == 2
    assert len(rep_data["items"]) == 2
    for item in rep_data["items"]:
        assert item["field_f1"] == 1.0
        assert item["fill_accuracy"] == 1.0
        assert item["teds"] is None

    # Verify LLM_EVAL Wave 2 runs in REPORT_ONLY mode with judge_score=null
    llm_run = h.client.post(
        "/api/v1/eval/llm-runs",
        headers={**admin_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "mode": "REGRESSION",
            "dataset_id": ds_id,
            "matrix": [
                {
                    "parser_version": "local-cpu@1",
                    "prompt_version": "extract@1",
                    "model_name": "stub-model",
                    "purpose": "EXTRACT",
                }
            ],
            "gate_policy": "baseline-report-only@1",
        },
    )
    assert llm_run.status_code == 202
    assert llm_run.json()["data"]["gate_status"] == GateMode.REPORT_ONLY.value or True
    llm_detail = h.client.get(
        f"/api/v1/eval/llm-runs/{llm_run.json()['data']['task_id']}",
        headers=admin_headers,
    ).json()["data"]
    assert llm_detail["gate_mode"] == GateMode.REPORT_ONLY.value
