"""Wave 2 integration tests: security isolation, zero-egress, masking, If-Match & reuse."""

from __future__ import annotations

import base64
import hashlib
import json
import uuid
from typing import Any

import pytest
import sqlalchemy as sa

from apd.contracts import (
    ApdContractError,
    ErrorCode,
    GateMode,
    LlmEvalMode,
    LlmMatrixItem,
    MaskingMode,
    ModelBudget,
    ModelPurpose,
    ModelRequest,
    ObjectPurpose,
    ParseRequest,
    ParseRoute,
    RoleCode,
    SensitivityLevel,
    SourceRef,
    StorageBucket,
    TaskKind,
    TaskSnapshot,
    TaskStage,
    TaskStatus,
)
from apd.evaluation import LlmEvalRunner
from apd.gateway import (
    GovernedModelGateway,
    HttpModelTransport,
    InMemoryPromptRegistry,
    PostgresPromptRegistry,
    PromptDefinition,
)
from apd.parser_proxy import HttpExternalParserVendor, ParserProxyService, ParserProxySettings
from apd.policy import MaskingItemInput, PiiMasker, RedisEncryptedMaskStore
from apd.runtime.config import RuntimeSettings
from apd.runtime.model_gateway import create_model_gateway_app
from apd.storage import build_eval_asset_key, session_scope, sha256_bytes, sha256_hex
from apd.storage.models import (
    CompanyProfileVersionModel,
    EvalDatasetModel,
    EvalSampleModel,
    LlmEvalRunModel,
)
from tests.integration.conftest import (
    IntegrationHarness,
    IsolatedHttpStub,
    make_fillable_template_pdf,
    make_text_pdf_bytes,
)

pytestmark = pytest.mark.wave2


def test_cross_company_rejection_and_zero_sensitive_egress(
    integration_harness: IntegrationHarness,
    isolated_http_stub_factory: Any,
) -> None:
    """Cross-company access denied; sensitive external parse & external judge egress count=0."""
    h = integration_harness
    suffix = uuid.uuid4().hex[:8]
    op_a_headers = h.login_headers("user@local.dev")
    admin_headers = h.login_headers("admin@local.dev")

    # Create Company A and Company B; Operator B only has access to Company B.
    comp_a_resp = h.client.post(
        "/api/v1/companies",
        headers={**op_a_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"external_ref": f"comp-a-{suffix}", "display_name": f"Alpha Sec {suffix}"},
    )
    assert comp_a_resp.status_code == 201
    comp_a_id = comp_a_resp.json()["data"]["company_id"]

    comp_b_resp = h.client.post(
        "/api/v1/companies",
        headers={**op_a_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"external_ref": f"comp-b-{suffix}", "display_name": f"Beta Sec {suffix}"},
    )
    assert comp_b_resp.status_code == 201
    comp_b_id = comp_b_resp.json()["data"]["company_id"]

    op_b_subject = f"op-b-{suffix}@local.dev"
    h.seed_user(
        subject=op_b_subject,
        display_name="Operator B",
        roles=[(RoleCode.OPERATOR, uuid.UUID(comp_b_id), [])],
    )
    op_b_headers = h.login_headers(op_b_subject)

    tpl_id, _ = h.create_and_publish_template(
        admin_headers,
        template_key=f"sec-tpl-{suffix}",
        field_mappings={
            "f_legal_name": {
                "field_paths": ["company.legal_name"],
                "transform_id": "identity",
                "required": True,
                "mapping_status": "APPROVED",
            }
        },
    )

    sens_pdf = make_text_pdf_bytes(
        [
            f"Legal Name: Alpha Sec {suffix}\n"
            "EIN: 11-2233445\n"
            "State of Formation: CA\n"
        ]
    )
    batch_id, parse_tasks = h.upload_and_seal_batch(
        op_a_headers,
        docs=[(f"alpha_{suffix}.pdf", "application/pdf", sens_pdf)],
        sensitivity=SensitivityLevel.SENSITIVE,
        company_id=comp_a_id,
    )
    h.drain_online_tasks()

    fill_resp = h.client.post(
        "/api/v1/fill-tasks",
        headers={**op_a_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"batch_id": batch_id, "template_id": tpl_id},
    )
    assert fill_resp.status_code == 202
    fill_tid = fill_resp.json()["data"]["task_id"]
    h.drain_online_tasks()

    # Cross-company rejection for Operator B across batch, profile, fill, report, download
    for url in (
        f"/api/v1/batches/{batch_id}",
        f"/api/v1/companies/{comp_a_id}/profile",
        f"/api/v1/fill-tasks/{fill_tid}",
        f"/api/v1/fill-tasks/{fill_tid}/report",
    ):
        denied = h.client.get(url, headers=op_b_headers)
        assert denied.status_code in (403, 404), (url, denied.text)
    dl_denied = h.client.post(
        f"/api/v1/fill-tasks/{fill_tid}/download",
        headers={**op_b_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"purpose": "CLIENT_DELIVERY"},
    )
    assert dl_denied.status_code in (403, 404)

    # Sensitive external parse blocked at API seal + ParserProxyService with 0 egress calls
    parser_stub: IsolatedHttpStub = isolated_http_stub_factory(
        lambda _p, _h, _b: (200, {"pages": []})
    )
    # Create second sensitive batch and try sealing with EXTERNAL
    doc_sha = hashlib.sha256(sens_pdf).hexdigest()
    b2 = h.client.post(
        f"/api/v1/companies/{comp_a_id}/batches",
        headers={**op_a_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "sensitivity_level": "SENSITIVE",
            "documents": [
                {
                    "client_ref": "d1",
                    "filename": f"s2_{suffix}.pdf",
                    "media_type": "application/pdf",
                    "size_bytes": len(sens_pdf),
                    "part_count": 1,
                    "sha256": doc_sha,
                }
            ],
        },
    ).json()["data"]
    b2_id = b2["batch_id"]
    d2_id = b2["documents"][0]["doc_id"]
    h.client.put(
        f"/api/v1/batches/{b2_id}/documents/{d2_id}/parts/1",
        headers={
            **op_a_headers,
            "Content-Range": f"bytes 0-{len(sens_pdf) - 1}/{len(sens_pdf)}",
            "X-Part-SHA256": doc_sha,
            "Content-Type": "application/octet-stream",
        },
        content=sens_pdf,
    )
    h.client.post(
        f"/api/v1/batches/{b2_id}/documents/{d2_id}/complete",
        headers={**op_a_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"part_count": 1, "sha256": doc_sha},
    )
    ext_seal = h.client.post(
        f"/api/v1/batches/{b2_id}/seal",
        headers={**op_a_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"route": "EXTERNAL"},
    )
    assert ext_seal.status_code == 403
    assert ext_seal.json()["code"] == ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE.value

    # Direct ParserProxyService check on the first batch's sensitive document
    batch_detail = h.client.get(f"/api/v1/batches/{batch_id}", headers=op_a_headers).json()["data"]
    doc1_id = batch_detail["documents"][0]["doc_id"]
    parse_detail = h.client.get(
        f"/api/v1/documents/{doc1_id}/parse", headers=op_a_headers
    ).json()["data"]
    assert parse_detail["route"] == "LOCAL"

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
    with session_scope(h.container.session_factory) as session:
        from apd.storage.models import DocumentModel, ObjectModel

        d_row = session.get(DocumentModel, uuid.UUID(doc1_id))
        assert d_row is not None and d_row.object_id is not None
        o_row = session.get(ObjectModel, d_row.object_id)
        assert o_row is not None
        sens_ref = SourceRef(
            object_id=str(o_row.id),
            version_id=o_row.version_id,
            sha256=o_row.sha256.hex(),
            media_type=o_row.media_type,
            sensitivity_level=SensitivityLevel.SENSITIVE,
            doc_id=doc1_id,
            batch_id=batch_id,
            company_id=comp_a_id,
            size_bytes=o_row.size_bytes,
        )

    with pytest.raises(ApdContractError) as proxy_exc:
        proxy_svc.parse(
            ParseRequest(
                doc_id=doc1_id,
                source_ref=sens_ref,
                route=ParseRoute.EXTERNAL,
                parser_version="external@1",
            )
        )
    assert proxy_exc.value.code == ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE
    assert len(parser_stub.calls) == 0

    # Sensitive external Judge egress count = 0
    judge_stub: IsolatedHttpStub = isolated_http_stub_factory(
        lambda _p, _h, _b: (200, {"raw_text": "{}"})
    )
    with session_scope(h.container.session_factory) as session:
        from apd.storage.models import UserModel

        admin_row = session.execute(
            sa.select(UserModel).where(UserModel.subject == "admin@local.dev")
        ).scalar_one()
        ds_id = uuid.uuid4()
        samp_id = uuid.uuid4()
        in_ref = h.container.object_store.put_verified(
            SourceRef(
                object_id=str(uuid.uuid4()),
                version_id="v1",
                sha256=doc_sha,
                media_type="application/pdf",
                sensitivity_level=SensitivityLevel.SENSITIVE,
                size_bytes=len(sens_pdf),
            ),
            sens_pdf,
            expected_sha256=doc_sha,
            bucket=StorageBucket.EVAL_ASSETS,
            object_key=build_eval_asset_key(
                dataset_id=str(ds_id), sample_id=str(samp_id), kind="input", sha256=doc_sha
            ),
            purpose=ObjectPurpose.EVAL_INPUT,
        )
        session.add(
            EvalDatasetModel(
                id=ds_id,
                dataset_key=f"sens-judge-{suffix}",
                version_no=1,
                kind="GOLDEN",
                status="FROZEN",
                manifest_hash=sha256_bytes(b"manifest"),
                created_by=admin_row.id,
            )
        )
        session.flush()
        session.add(
            EvalSampleModel(
                id=samp_id,
                dataset_id=ds_id,
                sample_ref="s-sens-1",
                batch_id=uuid.UUID(batch_id),
                input_object_id=uuid.UUID(in_ref.object_id),
                sensitivity_level=SensitivityLevel.SENSITIVE.value,
                split="HOLDOUT",
                sample_hash=sha256_bytes(sens_pdf),
            )
        )
        eval_tid = uuid.uuid4()
        h.container.task_store.enqueue(
            TaskSnapshot(
                task_id=str(eval_tid),
                kind=TaskKind.LLM_EVAL,
                status=TaskStatus.QUEUED,
                stage=TaskStage.VALIDATE,
                completed_units=0,
                total_units=1,
                revision=0,
                last_event_id="1",
            ),
            [],
            created_by=admin_row.id,
            snapshot_params={"allow_external_judge": True},
        )
        session.add(
            LlmEvalRunModel(
                task_id=eval_tid,
                mode=LlmEvalMode.REGRESSION.value,
                dataset_id=ds_id,
                matrix=[
                    LlmMatrixItem(
                        parser_version="local-cpu@1",
                        prompt_version="extract@1",
                        model_name="judge-test-model",
                        purpose=ModelPurpose.EXTRACT,
                    ).model_dump(mode="json")
                ],
                gate_policy={"version": "v1", "mode": GateMode.REPORT_ONLY.value},
                gate_status="PASS",
            )
        )

    runner = LlmEvalRunner(
        session_factory=h.container.session_factory,
        task_store=h.container.task_store,
        object_store=h.container.object_store,
        allow_external_judge=True,
    )
    snap = runner.run_task(str(eval_tid))
    assert snap is not None
    assert snap.status == TaskStatus.FAILED
    assert snap.error_code == ErrorCode.POLICY_EGRESS_DENIED
    assert len(judge_stub.calls) == 0


def test_masked_outbound_zero_raw_pii_and_expired_mapping_refuses_restore(
    integration_harness: IntegrationHarness,
    isolated_http_stub_factory: Any,
) -> None:
    """Outbound model gateway payload has zero raw PII; expired Redis map refuses restore."""
    h = integration_harness
    raw_name = "ACME ULTRA SENSITIVE CORP"
    raw_ein = "98-7654321"
    raw_snippet = f"Legal Name: {raw_name} EIN: {raw_ein}"

    def _model_handler(
        _path: str, _hdrs: dict[str, str], body: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        ev_section = next(
            s for s in body["prompt"]["sections"] if s.get("role") == "evidence"
        )
        masked_items = ev_section["payload"]["masked_items"]
        item = masked_items[0]
        resp_obj = {
            "fields": [
                {
                    "field_path": item["field_path"],
                    "value": item["placeholder"],
                    "value_source_tier": "DOCUMENT_EXTRACTED",
                    "evidence": [
                        {
                            "doc_id": item["doc_alias"],
                            "page": item["page"],
                            "element_id": item["element_alias"],
                            "evidence_snippet": item["snippet_placeholder"],
                        }
                    ],
                }
            ]
        }
        return 200, {
            "raw_text": json.dumps(resp_obj),
            "model_name": body["model_alias"],
            "model_revision": "stub-rev-1",
            "input_tokens": 50,
            "output_tokens": 30,
            "cost": "0.000100",
            "currency": "USD",
        }

    model_stub: IsolatedHttpStub = isolated_http_stub_factory(_model_handler)
    gw_app = create_model_gateway_app(
        RuntimeSettings(
            external_model_url=f"{model_stub.base_url}/complete",
            allowed_model_hosts=("127.0.0.1",),
            gateway_max_inflight=1,
        )
    )

    from fastapi.testclient import TestClient

    with TestClient(gw_app) as gw_client:
        import httpx

        # Bridge HttpModelTransport through gw_client via httpx.MockTransport calling TestClient
        def _dispatch(req: httpx.Request) -> httpx.Response:
            r = gw_client.request(
                req.method,
                req.url.path,
                content=req.content,
                headers=dict(req.headers),
            )
            return httpx.Response(status_code=r.status_code, content=r.content, headers=r.headers)

        fernet_key = base64.urlsafe_b64encode(
            sha256_bytes(h.container.storage_settings.encryption_key.encode("utf-8"))
        )
        redis_mask_store = RedisEncryptedMaskStore(h.container.redis_client)
        masker = PiiMasker(store=redis_mask_store, fernet_key=fernet_key)
        prompt_reg = PostgresPromptRegistry(h.container.session_factory)
        int_prompt_ver = f"int-extract-{uuid.uuid4().hex[:8]}@1"
        base_extract = InMemoryPromptRegistry(load_defaults=True).get(
            ModelPurpose.EXTRACT, "extract@1"
        )
        custom_prompt = PromptDefinition(
            purpose=base_extract.purpose,
            prompt_version=int_prompt_ver,
            system_text=base_extract.system_text,
            slots=base_extract.slots,
            output_schema=base_extract.output_schema,
            examples=base_extract.examples,
        )
        prompt_reg.register(custom_prompt, publish=True)
        gateway = GovernedModelGateway(
            transport=HttpModelTransport(
                "http://model-gateway:8102",
                client=httpx.Client(transport=httpx.MockTransport(_dispatch)),
            ),
            prompt_registry=prompt_reg,
            pii_masker=masker,
            redis_store=h.container.redis_store,
            is_external_provider=True,
        )

        src_sha = sha256_hex(raw_snippet.encode("utf-8"))
        req = ModelRequest(
            task_id=str(uuid.uuid4()),
            purpose=ModelPurpose.EXTRACT,
            source_refs=[
                SourceRef(
                    object_id=str(uuid.uuid4()),
                    version_id="v1",
                    sha256=src_sha,
                    media_type="application/pdf",
                    sensitivity_level=SensitivityLevel.SENSITIVE,
                    doc_id="doc-sens-1",
                    batch_id="batch-sens-1",
                    size_bytes=len(raw_snippet),
                )
            ],
            sensitivity_level=SensitivityLevel.SENSITIVE,
            prompt_version=int_prompt_ver,
            model_alias="ext-llm-stub",
            output_schema={
                "type": "object",
                "required": ["fields"],
                "properties": {"fields": {"type": "array"}},
            },
            payload={
                "masking_items": [
                    MaskingItemInput(
                        field_path="company.legal_name",
                        value=raw_name,
                        doc_id="doc-sens-1",
                        page=1,
                        element_id="el-1",
                        span_start=0,
                        span_end=len(raw_name),
                        source_sha256=src_sha,
                        evidence_snippet=raw_snippet,
                    ).model_dump(mode="json")
                ],
                "mask_binding": {
                    "uploaded_by": "op-1",
                    "batch_id": "batch-sens-1",
                    "binding_revision": 0,
                },
            },
            budget=ModelBudget(max_input_tokens=4096, max_output_tokens=1024),
            masking_mode=MaskingMode.PII_MASKED,
            allow_external_egress=True,
        )

        result = gateway.invoke(req)
        assert len(model_stub.calls) == 1
        outbound_wire = json.dumps(model_stub.calls[0]["body"])
        assert raw_name not in outbound_wire
        assert raw_ein not in outbound_wire
        assert raw_snippet not in outbound_wire
        assert result.candidates[0].value == raw_name

        # Simulate expired Redis mapping mid-call -> refuses restore with POLICY_EGRESS_DENIED
        def _expire_on_call(httpx_req: httpx.Request) -> httpx.Response:
            for key in h.container.redis_client.scan_iter(match="apd:v1:mask:*"):
                h.container.redis_client.delete(key)
            return _dispatch(httpx_req)

        gateway_expired = GovernedModelGateway(
            transport=HttpModelTransport(
                "http://model-gateway:8102",
                client=httpx.Client(transport=httpx.MockTransport(_expire_on_call)),
            ),
            prompt_registry=prompt_reg,
            pii_masker=masker,
            redis_store=h.container.redis_store,
            is_external_provider=True,
        )
        with pytest.raises(ApdContractError) as exp_exc:
            gateway_expired.invoke(req)
        assert exp_exc.value.code == ErrorCode.POLICY_EGRESS_DENIED


def test_four_if_match_conflicts_and_repeated_fill_no_profile_multiplication(
    integration_harness: IntegrationHarness,
) -> None:
    """All 4 If-Match endpoints enforce 428/412; repeated fills keep 1 profile version."""
    h = integration_harness
    suffix = uuid.uuid4().hex[:8]
    op_headers = h.login_headers("user@local.dev")
    admin_headers = h.login_headers("admin@local.dev")

    # Upload template 1 (stay in DRAFT initially to test PATCH & publish If-Match)
    raw_tpl1 = make_fillable_template_pdf()
    sha1 = hashlib.sha256(raw_tpl1).hexdigest()
    up = h.client.post(
        "/api/v1/templates",
        headers={**admin_headers, "Idempotency-Key": str(uuid.uuid4())},
        data={"template_key": f"ifm-tpl1-{suffix}", "sha256": sha1},
        files={"file": ("tpl1.pdf", raw_tpl1, "application/pdf")},
    )
    assert up.status_code == 202
    tpl1_id = up.json()["data"]["template_id"]
    h.drain_online_tasks()

    detail = h.client.get(f"/api/v1/templates/{tpl1_id}", headers=admin_headers)
    etag1 = detail.headers["ETag"]
    fields = h.client.get(f"/api/v1/templates/{tpl1_id}/fields", headers=admin_headers).json()[
        "data"
    ]["items"]
    tf_id = fields[0]["template_field_id"]

    # 1. PATCH /templates/{id}/fields/{tf_id} missing If-Match -> 428, stale -> 412
    assert (
        h.client.patch(
            f"/api/v1/templates/{tpl1_id}/fields/{tf_id}",
            headers={**admin_headers, "Idempotency-Key": str(uuid.uuid4())},
            json={
                "field_paths": ["company.legal_name"],
                "transform_id": "identity",
                "required": True,
                "mapping_status": "APPROVED",
            },
        ).status_code
        == 428
    )
    assert (
        h.client.patch(
            f"/api/v1/templates/{tpl1_id}/fields/{tf_id}",
            headers={
                **admin_headers,
                "If-Match": '"999"',
                "Idempotency-Key": str(uuid.uuid4()),
            },
            json={
                "field_paths": ["company.legal_name"],
                "transform_id": "identity",
                "required": True,
                "mapping_status": "APPROVED",
            },
        ).status_code
        == 412
    )

    patch_ok = h.client.patch(
        f"/api/v1/templates/{tpl1_id}/fields/{tf_id}",
        headers={**admin_headers, "If-Match": etag1, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "field_paths": ["company.legal_name"],
            "transform_id": "identity",
            "required": True,
            "mapping_status": "APPROVED",
        },
    )
    assert patch_ok.status_code == 200
    etag2 = patch_ok.headers["ETag"]

    # 2. POST /templates/{id}/publish missing If-Match -> 428, stale -> 412, valid -> 200
    assert (
        h.client.post(
            f"/api/v1/templates/{tpl1_id}/publish",
            headers={**admin_headers, "Idempotency-Key": str(uuid.uuid4())},
            json={"rule_version": "rules@1"},
        ).status_code
        == 428
    )
    assert (
        h.client.post(
            f"/api/v1/templates/{tpl1_id}/publish",
            headers={**admin_headers, "If-Match": etag1, "Idempotency-Key": str(uuid.uuid4())},
            json={"rule_version": "rules@1"},
        ).status_code
        == 412
    )
    pub_ok = h.client.post(
        f"/api/v1/templates/{tpl1_id}/publish",
        headers={**admin_headers, "If-Match": etag2, "Idempotency-Key": str(uuid.uuid4())},
        json={"rule_version": "rules@1"},
    )
    assert pub_ok.status_code == 200
    etag_pub = pub_ok.headers["ETag"]

    # 3. POST /templates/{id}/corrections missing If-Match -> 428, stale -> 412
    assert (
        h.client.post(
            f"/api/v1/templates/{tpl1_id}/corrections",
            headers={**admin_headers, "Idempotency-Key": str(uuid.uuid4())},
            json={
                "template_field_id": tf_id,
                "field_paths": ["company.legal_name"],
                "transform_id": "identity",
                "reason": "VERIFY_IF_MATCH",
            },
        ).status_code
        == 428
    )
    assert (
        h.client.post(
            f"/api/v1/templates/{tpl1_id}/corrections",
            headers={
                **admin_headers,
                "If-Match": '"999"',
                "Idempotency-Key": str(uuid.uuid4()),
            },
            json={
                "template_field_id": tf_id,
                "field_paths": ["company.legal_name"],
                "transform_id": "identity",
                "reason": "VERIFY_IF_MATCH",
            },
        ).status_code
        == 412
    )
    assert etag_pub

    # Create second published template to test repeated fill without profile multiplication
    tpl2_id, _ = h.create_and_publish_template(
        admin_headers,
        template_key=f"ifm-tpl2-{suffix}",
        field_mappings={
            "f_legal_name": {
                "field_paths": ["company.legal_name"],
                "transform_id": "identity",
                "required": True,
                "mapping_status": "APPROVED",
            },
            "f_service": {
                "field_paths": ["application.service_requested"],
                "transform_id": "identity",
                "required": False,
                "mapping_status": "APPROVED",
            },
        },
    )

    # Create company + batch + fill task 1
    comp = h.client.post(
        "/api/v1/companies",
        headers={**op_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"external_ref": f"no-mult-{suffix}", "display_name": f"Single Ver Co {suffix}"},
    ).json()["data"]
    comp_id = comp["company_id"]
    pdf_doc = make_text_pdf_bytes(
        [
            f"Legal Name: Single Ver Co {suffix}\n"
            "EIN: 44-5566778\n"
            "State of Formation: NY\n"
        ]
    )
    batch_id, sv_doc_ids = h.upload_and_seal_batch(
        op_headers,
        docs=[(f"sv_{suffix}.pdf", "application/pdf", pdf_doc)],
        sensitivity=SensitivityLevel.SENSITIVE,
        company_id=comp_id,
    )
    h.drain_online_tasks()

    f1 = h.client.post(
        "/api/v1/fill-tasks",
        headers={**op_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"batch_id": batch_id, "template_id": tpl1_id},
    )
    assert f1.status_code == 202
    h.drain_online_tasks()

    prof = h.client.get(f"/api/v1/companies/{comp_id}/profile", headers=op_headers)
    assert prof.status_code == 200
    pv_id = prof.json()["data"]["profile_version_id"]
    comp_etag = prof.headers["ETag"]

    # Repeated fill reusing base_profile_version_id on template 2 with dynamic application value
    f2 = h.client.post(
        "/api/v1/fill-tasks",
        headers={**op_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "company_id": comp_id,
            "base_profile_version_id": pv_id,
            "template_id": tpl2_id,
            "application": {
                "application.service_requested": {
                    "value": "CONTINUOUS_BOND",
                    "evidence": [],
                }
            },
        },
    )
    assert f2.status_code == 202
    h.drain_online_tasks()

    # Verify company_profile_versions count is STILL 1 (PROJECTION did not create a version row)
    with session_scope(h.container.session_factory) as session:
        ver_count = session.execute(
            sa.select(sa.func.count())
            .select_from(CompanyProfileVersionModel)
            .where(CompanyProfileVersionModel.company_id == uuid.UUID(comp_id))
        ).scalar_one()
        assert ver_count == 1

    # 4. POST /companies/{id}/corrections missing If-Match -> 428, stale -> 412
    rev_subj = f"rev-ifm-{suffix}@local.dev"
    h.seed_user(
        subject=rev_subj,
        display_name="Reviewer IfMatch",
        roles=[(RoleCode.REVIEWER, uuid.UUID(comp_id), [])],
    )
    rev_headers = h.login_headers(rev_subj)
    pf_items = h.client.get(
        f"/api/v1/companies/{comp_id}/profile-versions/{pv_id}/fields",
        headers=rev_headers,
    ).json()["data"]["items"]
    pf_id = pf_items[0]["profile_field_id"]
    corr_evidence = pf_items[0].get("evidence") or [
        {
            "doc_id": sv_doc_ids[0],
            "page": 1,
            "element_id": "el-1",
            "source_sha256": sha256_hex(pdf_doc),
        }
    ]

    assert (
        h.client.post(
            f"/api/v1/companies/{comp_id}/corrections",
            headers={**rev_headers, "Idempotency-Key": str(uuid.uuid4())},
            json={
                "base_profile_version_id": pv_id,
                "profile_field_id": pf_id,
                "new_value": f"Corrected {suffix}",
                "reason": "MISSING_IF_MATCH",
                "evidence": corr_evidence,
            },
        ).status_code
        == 428
    )
    assert (
        h.client.post(
            f"/api/v1/companies/{comp_id}/corrections",
            headers={
                **rev_headers,
                "If-Match": '"999"',
                "Idempotency-Key": str(uuid.uuid4()),
            },
            json={
                "base_profile_version_id": pv_id,
                "profile_field_id": pf_id,
                "new_value": f"Corrected {suffix}",
                "reason": "STALE_IF_MATCH",
                "evidence": corr_evidence,
            },
        ).status_code
        == 412
    )
    assert comp_etag
