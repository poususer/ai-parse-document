"""Wave 3 three-store integration tests: 58 routes, dashboard, shadow, judge/gate, feedback."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa

from apd.contracts import (
    API_V1_ROUTES,
    SORT_WHITELISTS,
    WAVE2_API_ROUTES,
    WAVE2_SORT_WHITELISTS,
    ApdContractError,
    CoverageStrategy,
    CutoverApproval,
    DeploymentVersionRef,
    ElementKind,
    ErrorCode,
    EvalCoverage,
    EvalDatasetKind,
    EvalDatasetStatus,
    EvalReport,
    EvalSplit,
    EvidenceRef,
    FeedbackReviewRequest,
    FeedbackTargetKind,
    GateMode,
    GateStatus,
    IRElement,
    IRPage,
    IRTable,
    IRTableCell,
    JudgeEvaluationRequest,
    LlmEvalItem,
    MaskingMode,
    MetricValue,
    ModelBudget,
    ModelPurpose,
    ModelRequest,
    ModelResult,
    ModelUsage,
    ObjectPurpose,
    PageKind,
    ParseIR,
    ParseRoute,
    QualityGatePolicy,
    QualityGatePriorCheck,
    ReviewStatus,
    RoleCode,
    RollbackRequest,
    RollbackTrigger,
    SensitivityLevel,
    SftJsonlRecord,
    ShadowSamplingWindow,
    SourceRef,
    StorageBucket,
    TaskKind,
    TaskStatus,
)
from apd.evaluation import LlmEvalRunner, OnlineEvalScorer
from apd.feedback import (
    CorrectionExportContext,
    PendingCorrectionRecord,
    TrainHighScoreCandidate,
)
from apd.feedback import (
    main as feedback_cli_main,
)
from apd.gateway import (
    GovernedModelGateway,
    PostgresModelCallRecorder,
    PostgresPromptRegistry,
)
from apd.parser_proxy import HttpExternalParserVendor, ParserProxyService, ParserProxySettings
from apd.parsing import ProxyExternalParserAdapter
from apd.policy import PiiMasker, RedisEncryptedMaskStore
from apd.quality import OnlineJudgeSamplingPolicy, apply_judge_results_to_llm_item
from apd.runtime.config import RuntimeSettings
from apd.runtime.model_gateway import create_model_gateway_app
from apd.shadow import aggregate_shadow_results, assert_non_sensitive_shadow_sources
from apd.storage import build_eval_asset_key, session_scope, sha256_bytes, sha256_hex
from apd.storage.models import (
    AuditLogModel,
    CompanyProfileFieldModel,
    EvalDatasetModel,
    EvalSampleModel,
    HumanCorrectionModel,
    LlmEvalRunModel,
    RuleSetModel,
    TaskModel,
    UserModel,
    UserRoleModel,
)
from tests.integration.conftest import (
    IntegrationHarness,
    IsolatedHttpStub,
    make_fillable_template_pdf,
    make_text_pdf_bytes,
)

pytestmark = pytest.mark.wave3


def _ir_doc(
    doc_id: str,
    *,
    sha256: str = "a" * 64,
    parser_version: str = "local-cpu@1",
    route: ParseRoute = ParseRoute.LOCAL,
    text: str = "Legal Name: SYNTHETIC SHADOW CO\nEIN: 00-1234567",
    shift_bbox: float = 0.0,
    include_header_footer: bool = False,
    duration_ms: int = 40,
    cost: Decimal = Decimal("0.000000"),
) -> ParseIR:
    elements: list[IRElement] = [
        IRElement(
            element_id="e1",
            kind=ElementKind.TEXT,
            order=2 if include_header_footer else 1,
            bbox=(0.10 + shift_bbox, 0.15, 0.80 + shift_bbox, 0.25),
            text=text,
        ),
        IRElement(
            element_id="e2",
            kind=ElementKind.TABLE,
            order=3 if include_header_footer else 2,
            bbox=(0.10, 0.30, 0.85, 0.55),
            text="Table",
        ),
    ]
    if include_header_footer:
        elements.insert(
            0,
            IRElement(
                element_id="e0",
                kind=ElementKind.HEADER,
                order=1,
                bbox=(0.10, 0.02, 0.85, 0.08),
                text="SYNTHETIC HEADER",
            ),
        )
    return ParseIR(
        doc_id=doc_id,
        sha256=sha256,
        media_type="application/pdf",
        page_count=1,
        parser_version=parser_version,
        route=route,
        pages=[
            IRPage(
                page=1,
                page_kind=PageKind.PHYSICAL,
                width=612.0,
                height=792.0,
                source_ref=doc_id,
                markdown=text,
                elements=elements,
                tables=[
                    IRTable(
                        element_id="e2",
                        table_id="t1",
                        html="<table><tr><td>EIN</td><td>00-1234567</td></tr></table>",
                        cells=[
                            IRTableCell(row=0, col=0, text="EIN"),
                            IRTableCell(row=0, col=1, text="00-1234567"),
                        ],
                    )
                ],
                duration_ms=duration_ms,
            )
        ],
        duration_ms=duration_ms,
        cost=cost,
    )


def test_wave3_58_routes_18_sort_whitelists_and_llm_dashboard_e2e(
    integration_harness: IntegrationHarness,
) -> None:
    """Verify 58 OpenAPI routes, Wave 2 57-route subset, 18 sort lists & live PG/MinIO dashboard."""
    h = integration_harness

    # 1. Runtime app exposes Wave 3 containers and mounts all 58 `/api/v1` routes
    assert hasattr(h.client.app.state, "dashboard_container")  # type: ignore[union-attr]
    assert hasattr(h.client.app.state, "shadow_eval_service")  # type: ignore[union-attr]
    assert hasattr(h.client.app.state, "quality_gate_service")  # type: ignore[union-attr]
    assert hasattr(h.client.app.state, "feedback_service")  # type: ignore[union-attr]

    mounted_routes: set[tuple[str, str]] = set()
    openapi_resp = h.client.get("/openapi.json")
    assert openapi_resp.status_code == 200
    for full_path, methods_map in openapi_resp.json()["paths"].items():
        if full_path.startswith("/api/v1/"):
            rel_path = full_path.removeprefix("/api/v1")
            for method in methods_map:
                m_upper = method.upper()
                if m_upper in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
                    mounted_routes.add((m_upper, rel_path))

    expected_58 = {(r.method, r.path) for r in API_V1_ROUTES}
    expected_57 = {(r.method, r.path) for r in WAVE2_API_ROUTES}
    assert len(expected_58) == 58
    assert len(expected_57) == 57
    assert expected_57.issubset(mounted_routes)
    assert mounted_routes == expected_58
    assert ("GET", "/eval/llm-dashboard") in mounted_routes

    assert len(SORT_WHITELISTS) == 18
    assert len(WAVE2_SORT_WHITELISTS) == 17
    assert SORT_WHITELISTS["/eval/llm-dashboard"].tie_breaker_keys == (
        "task_id",
        "combination_key",
    )

    # 2. AuthN/AuthZ on Route #58
    unauth = h.client.get("/api/v1/eval/llm-dashboard")
    assert unauth.status_code == 401
    assert unauth.json()["code"] == ErrorCode.AUTH_REQUIRED.value

    query_tok = h.client.get("/api/v1/eval/llm-dashboard?token=forbidden-query-jwt")
    assert query_tok.status_code == 401
    assert query_tok.json()["code"] == ErrorCode.AUTH_REQUIRED.value

    op_headers = h.login_headers("user@local.dev")
    op_denied = h.client.get("/api/v1/eval/llm-dashboard", headers=op_headers)
    assert op_denied.status_code == 403
    assert op_denied.json()["code"] == ErrorCode.AUTH_FORBIDDEN.value

    suffix = uuid.uuid4().hex[:8]
    rev_subj = f"w3-rev-{suffix}@local.dev"
    h.seed_user(
        subject=rev_subj,
        display_name="Wave 3 Reviewer",
        roles=[(RoleCode.REVIEWER, None, [])],
    )
    rev_headers = h.login_headers(rev_subj)
    rev_denied = h.client.get("/api/v1/eval/llm-dashboard", headers=rev_headers)
    assert rev_denied.status_code == 403
    assert rev_denied.json()["code"] == ErrorCode.AUTH_FORBIDDEN.value

    admin_headers = h.login_headers("admin@local.dev")

    # 3. Seed real REGRESSION + ONLINE LLM eval runs in PG & MinIO
    comp_id = h.client.post(
        "/api/v1/companies",
        headers={**op_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"external_ref": f"dash-{suffix}", "display_name": f"Dash Co {suffix}"},
    ).json()["data"]["company_id"]

    legal_name = f"SYNTHETIC DASHBOARD {suffix} LLC"
    ein_val = "00-7654321"
    pdf_bytes = make_text_pdf_bytes(
        [
            "INTERNAL REVENUE SERVICE NOTICE CP575\n"
            f"Legal Name: {legal_name}\n"
            f"EIN: {ein_val}\n"
            "State: NY\n"
        ]
    )
    batch_id, _ = h.upload_and_seal_batch(
        op_headers,
        docs=[(f"dash_{suffix}.pdf", "application/pdf", pdf_bytes)],
        sensitivity=SensitivityLevel.NON_SENSITIVE,
        company_id=comp_id,
    )
    h.drain_online_tasks()

    ds_id = h.client.post(
        "/api/v1/eval/datasets",
        headers={**admin_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"dataset_key": f"w3-dash-ds-{suffix}", "kind": "GOLDEN"},
    ).json()["data"]["dataset_id"]

    doc_id = h.client.get(f"/api/v1/batches/{batch_id}", headers=op_headers).json()["data"][
        "documents"
    ][0]["doc_id"]

    sample_resp = h.client.post(
        f"/api/v1/eval/datasets/{ds_id}/samples",
        headers={**admin_headers, "Idempotency-Key": str(uuid.uuid4())},
        data={
            "metadata": json.dumps(
                {
                    "sample_ref": "dash-s1",
                    "batch_id": batch_id,
                    "split": "HOLDOUT",
                    "tags": {"redacted_copy": True},
                }
            ),
            "gold": json.dumps(
                {
                    "fields": {"company.legal_name": legal_name, "company.ein": ein_val},
                    "tiers": {
                        "company.legal_name": "DOCUMENT_EXTRACTED",
                        "company.ein": "DOCUMENT_EXTRACTED",
                    },
                    "allowed_evidence": {
                        "company.legal_name": [
                            {"doc_id": doc_id, "page": 1, "snippet": legal_name}
                        ],
                        "company.ein": [
                            {"doc_id": doc_id, "page": 1, "snippet": ein_val}
                        ],
                    },
                }
            ),
        },
    )
    assert sample_resp.status_code == 201, sample_resp.text
    sample_id = sample_resp.json()["data"]["sample_id"]

    rel_resp = h.client.post(
        f"/api/v1/eval/datasets/{ds_id}/samples/{sample_id}/release",
        headers={**rev_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"decision": "APPROVE", "reason": "SYNTHETIC_NON_SENSITIVE_VERIFIED"},
    )
    assert rel_resp.status_code == 200, rel_resp.text
    frz_resp = h.client.post(
        f"/api/v1/eval/datasets/{ds_id}/freeze",
        headers={**admin_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"expected_sample_count": 1},
    )
    assert frz_resp.status_code == 200, frz_resp.text

    run_resp = h.client.post(
        "/api/v1/eval/llm-runs",
        headers={**admin_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "mode": "REGRESSION",
            "dataset_id": ds_id,
            "matrix": [
                {
                    "parser_version": "local-cpu@1",
                    "prompt_version": "extract@1",
                    "model_name": f"dash-model-a-{suffix}",
                    "purpose": "EXTRACT",
                },
                {
                    "parser_version": "local-cpu@1",
                    "prompt_version": "extract@1",
                    "model_name": f"dash-model-b-{suffix}",
                    "purpose": "EXTRACT",
                },
            ],
            "gate_policy": "wave3-report-only@1",
        },
    )
    assert run_resp.status_code == 202, run_resp.text
    reg_task_id = run_resp.json()["data"]["task_id"]

    def _predictor(
        _sample: Any, combo: Any, ir_by_doc: dict[str, ParseIR]
    ) -> tuple[ModelRequest, ModelResult]:
        d_id = next(iter(ir_by_doc))
        ref = SourceRef(
            object_id="obj-dash",
            version_id="v1",
            sha256="a" * 64,
            media_type="application/pdf",
            sensitivity_level=SensitivityLevel.NON_SENSITIVE,
            doc_id=d_id,
            size_bytes=100,
        )
        req = ModelRequest(
            call_id=f"call-{uuid.uuid4().hex[:8]}",
            task_id=reg_task_id,
            purpose=ModelPurpose.EXTRACT,
            source_refs=[ref],
            sensitivity_level=SensitivityLevel.NON_SENSITIVE,
            prompt_version=combo.prompt_version,
            model_alias=combo.model_name,
            output_schema={"type": "object"},
            payload={"field_paths": ["company.legal_name", "company.ein"]},
            budget=ModelBudget(max_input_tokens=4096, max_output_tokens=1024),
        )
        from apd.contracts import ExtractedFieldCandidate, ValueSourceTier

        cands = [
            ExtractedFieldCandidate(
                field_path="company.legal_name",
                value=legal_name,
                value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                evidence=[EvidenceRef(doc_id=d_id, page=1, evidence_snippet=legal_name)],
            )
        ]
        if "model-a" in combo.model_name:
            cands.append(
                ExtractedFieldCandidate(
                    field_path="company.ein",
                    value=ein_val,
                    value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                    evidence=[EvidenceRef(doc_id=d_id, page=1, evidence_snippet=ein_val)],
                )
            )
        res = ModelResult(
            call_id=req.call_id,
            purpose=ModelPurpose.EXTRACT,
            model_name=combo.model_name,
            model_revision="rev-1",
            prompt_version=combo.prompt_version,
            masking_mode=MaskingMode.NONE,
            candidates=cands,
            usage=ModelUsage(
                input_tokens=120,
                output_tokens=40,
                duration_ms=25,
                cost=Decimal("0.001000"),
            ),
        )
        return req, res

    runner = LlmEvalRunner(
        session_factory=h.container.session_factory,
        task_store=h.container.task_store,
        object_store=h.container.object_store,
        sample_predictor=_predictor,
    )
    snap = runner.run_task(reg_task_id)
    assert snap is not None and snap.status == TaskStatus.SUCCEEDED

    # Also record an ONLINE eval score so REGRESSION and ONLINE groups separate cleanly
    online_scorer = OnlineEvalScorer(h.container.session_factory)
    from apd.storage.models import UserModel

    with session_scope(h.container.session_factory) as session:
        admin_uid = session.execute(
            sa.select(UserModel.id).where(UserModel.subject == "admin@local.dev")
        ).scalar_one()
    online_req = ModelRequest(
        call_id=str(uuid.uuid4()),
        task_id=str(uuid.uuid4()),
        purpose=ModelPurpose.EXTRACT,
        source_refs=[
            SourceRef(
                object_id="obj-onl",
                version_id="v1",
                sha256="b" * 64,
                media_type="application/pdf",
                sensitivity_level=SensitivityLevel.NON_SENSITIVE,
                doc_id="doc-onl",
                size_bytes=50,
            )
        ],
        sensitivity_level=SensitivityLevel.NON_SENSITIVE,
        prompt_version="extract@1",
        model_alias=f"dash-model-a-{suffix}",
        output_schema={"type": "object"},
        payload={"field_paths": ["company.legal_name"]},
        budget=ModelBudget(max_input_tokens=4096, max_output_tokens=1024),
    )
    from apd.contracts import ExtractedFieldCandidate, ValueSourceTier

    online_res = ModelResult(
        call_id=online_req.call_id,
        purpose=ModelPurpose.EXTRACT,
        model_name=f"dash-model-a-{suffix}",
        model_revision="rev-1",
        prompt_version="extract@1",
        masking_mode=MaskingMode.NONE,
        candidates=[
            ExtractedFieldCandidate(
                field_path="company.legal_name",
                value=legal_name,
                value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                evidence=[EvidenceRef(doc_id="doc-onl", page=1, evidence_snippet=legal_name)],
            )
        ],
        usage=ModelUsage(input_tokens=60, output_tokens=20, duration_ms=12),
    )
    online_summary = online_scorer.record_online_eval(
        actor_user_id=admin_uid,
        request=online_req,
        result=online_res,
    )
    online_task_id = online_summary["task_id"]

    # 4. Query Route #58 with filters, sort whitelist #18, cursor pagination & permission check
    dash_p1 = h.client.get(
        f"/api/v1/eval/llm-dashboard?dataset_id={ds_id}&sort=-total_score&limit=1",
        headers=admin_headers,
    )
    assert dash_p1.status_code == 200, dash_p1.text
    d1 = dash_p1.json()
    assert len(d1["data"]["items"]) == 1
    assert d1["meta"]["has_more"] is True
    cursor = d1["meta"]["next_cursor"]
    assert cursor

    dash_p2 = h.client.get(
        f"/api/v1/eval/llm-dashboard?dataset_id={ds_id}&sort=-total_score&limit=1&cursor={cursor}",
        headers=admin_headers,
    )
    assert dash_p2.status_code == 200, dash_p2.text
    d2 = dash_p2.json()
    assert len(d2["data"]["items"]) == 1
    assert (
        d1["data"]["items"][0]["combination_key"]
        != d2["data"]["items"][0]["combination_key"]
    )
    assert d1["data"]["items"][0]["total_score"] >= d2["data"]["items"][0]["total_score"]

    # Comparable grouping separates REGRESSION (RULE_AND_GOLDEN) vs ONLINE (RULE_ONLY)
    all_dash = h.client.get(
        f"/api/v1/eval/llm-dashboard?model_name=dash-model-a-{suffix}&limit=20",
        headers=admin_headers,
    )
    assert all_dash.status_code == 200, all_dash.text
    modes_seen = {item["eval_mode"] for item in all_dash.json()["data"]["items"]}
    strategies_seen = {item["coverage_strategy"] for item in all_dash.json()["data"]["items"]}
    assert modes_seen == {"REGRESSION", "ONLINE"}
    assert strategies_seen == {"RULE_AND_GOLDEN", "RULE_ONLY"}
    group_modes = {g["eval_mode"] for g in all_dash.json()["data"]["groups"]}
    assert group_modes == {"REGRESSION", "ONLINE"}
    assert any(it["task_id"] == online_task_id for it in all_dash.json()["data"]["items"])

    # Invalid sort & unknown query parameter -> 400 REQ_INVALID
    bad_sort = h.client.get("/api/v1/eval/llm-dashboard?sort=unknown_col", headers=admin_headers)
    assert bad_sort.status_code == 400
    assert bad_sort.json()["code"] == ErrorCode.REQ_INVALID.value

    bad_param = h.client.get("/api/v1/eval/llm-dashboard?bogus=1", headers=admin_headers)
    assert bad_param.status_code == 400
    assert bad_param.json()["code"] == ErrorCode.REQ_INVALID.value

    # Permission change invalidates signed cursor
    extra_admin = f"w3-admin2-{suffix}@local.dev"
    admin2_user = h.seed_user(
        subject=extra_admin,
        display_name="Wave 3 Admin 2",
        roles=[(RoleCode.ADMIN, None, [])],
    )
    admin2_headers = h.login_headers(extra_admin)
    a2_p1 = h.client.get(
        f"/api/v1/eval/llm-dashboard?dataset_id={ds_id}&limit=1",
        headers=admin2_headers,
    )
    assert a2_p1.status_code == 200
    a2_cursor = a2_p1.json()["meta"]["next_cursor"]
    assert a2_cursor
    with session_scope(h.container.session_factory) as session:
        session.execute(
            sa.update(UserRoleModel)
            .where(UserRoleModel.user_id == admin2_user.id)
            .values(permissions=["eval.trace.read"])
        )
    stale_cursor = h.client.get(
        f"/api/v1/eval/llm-dashboard?dataset_id={ds_id}&limit=1&cursor={a2_cursor}",
        headers=admin2_headers,
    )
    assert stale_cursor.status_code == 400
    assert stale_cursor.json()["code"] == ErrorCode.REQ_INVALID.value

    with session_scope(h.container.session_factory) as session:
        dash_audit_count = session.execute(
            sa.select(sa.func.count())
            .select_from(AuditLogModel)
            .where(AuditLogModel.action == "LLM_EVAL_DASHBOARD")
        ).scalar_one()
        assert dash_audit_count >= 1


def test_wave3_shadow_layout_teds_hard_case_only_and_unlabeled_null_accuracy(
    integration_harness: IntegrationHarness,
    isolated_http_stub_factory: Any,
) -> None:
    """Verify shadow sampling, zero sensitive shadow, unlabeled null & hard-case CER/TEDS."""
    h = integration_harness
    shadow_svc = h.container.shadow_eval_service
    suffix = uuid.uuid4().hex[:8]
    now = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)

    window = ShadowSamplingWindow(
        window_id=f"win-{suffix}",
        dataset_id=f"ds-{suffix}",
        enabled=True,
        kill_switch_triggered=False,
        sensitivity_level=SensitivityLevel.NON_SENSITIVE,
        sample_rate_pct=100.0,
        batch_hash_salt=f"salt-{suffix}",
        daily_sample_limit=10,
        daily_page_limit=50,
        daily_cost_limit=Decimal("5.000000"),
        window_start=now - timedelta(hours=1),
        window_end=now + timedelta(hours=1),
    )
    assert window.allow_auto_cutover is False

    # 1. SENSITIVE source is never sampled and raises POLICY_EGRESS_DENIED with 0 stub calls
    parser_stub: IsolatedHttpStub = isolated_http_stub_factory(
        lambda _p, _h, body: (
            200,
            _ir_doc(
                body["doc_id"],
                sha256=body["sha256"],
                parser_version=body["parser_version"],
                route=ParseRoute.EXTERNAL,
                duration_ms=22,
                cost=Decimal("0.002000"),
            ).model_dump(mode="json"),
        )
    )
    sens_ref = SourceRef(
        object_id=str(uuid.uuid4()),
        version_id="v1",
        sha256="c" * 64,
        media_type="application/pdf",
        sensitivity_level=SensitivityLevel.SENSITIVE,
        doc_id="doc-sens-shadow",
        batch_id=f"batch-sens-{suffix}",
        company_id="comp-sens",
        size_bytes=512,
    )
    sens_decisions = shadow_svc.sample(window, f"batch-sens-{suffix}", [sens_ref], now=now)
    assert len(sens_decisions) == 1
    assert sens_decisions[0].selected is False
    assert sens_decisions[0].reason == "SENSITIVE_SOURCE_REJECTED"
    with pytest.raises(ApdContractError) as exc_sens:
        assert_non_sensitive_shadow_sources([sens_ref], ref_id="shadow-sens")
    assert exc_sens.value.code == ErrorCode.POLICY_EGRESS_DENIED
    assert len(parser_stub.calls) == 0

    # 2. NON_SENSITIVE sealed batch sampled & parsed via MinIO + ParserProxyService
    op_headers = h.login_headers("user@local.dev")
    comp_id = h.client.post(
        "/api/v1/companies",
        headers={**op_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"external_ref": f"shw-{suffix}", "display_name": f"Shadow Co {suffix}"},
    ).json()["data"]["company_id"]
    pdf_bytes = make_text_pdf_bytes(["Legal Name: SYNTHETIC SHADOW CO\nEIN: 00-1234567\n"])
    batch_id, _ = h.upload_and_seal_batch(
        op_headers,
        docs=[(f"shadow_{suffix}.pdf", "application/pdf", pdf_bytes)],
        sensitivity=SensitivityLevel.NON_SENSITIVE,
        company_id=comp_id,
        route="LOCAL",
    )
    h.drain_online_tasks()

    from apd.storage.models import DocumentModel, ObjectModel

    with session_scope(h.container.session_factory) as session:
        doc_row = session.execute(
            sa.select(DocumentModel).where(DocumentModel.batch_id == uuid.UUID(batch_id))
        ).scalar_one()
        assert doc_row.object_id is not None
        obj_row = session.get(ObjectModel, doc_row.object_id)
        assert obj_row is not None
        ns_ref = SourceRef(
            object_id=str(obj_row.id),
            version_id=obj_row.version_id,
            sha256=obj_row.sha256.hex(),
            media_type=obj_row.media_type,
            sensitivity_level=SensitivityLevel.NON_SENSITIVE,
            doc_id=str(doc_row.id),
            batch_id=batch_id,
            company_id=comp_id,
            size_bytes=obj_row.size_bytes,
        )

    ns_decisions = shadow_svc.sample(window, batch_id, [ns_ref], now=now)
    assert len(ns_decisions) == 1 and ns_decisions[0].selected is True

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
    ext_adapter = ProxyExternalParserAdapter(proxy_service=proxy_svc)
    from apd.contracts import ParseRequest

    ext_ir = ext_adapter.parse(
        ParseRequest(
            doc_id=ns_ref.doc_id or "doc-ns",
            source_ref=ns_ref,
            route=ParseRoute.EXTERNAL,
            parser_version="external@1",
        )
    )
    assert len(parser_stub.calls) == 1

    # 3. Unlabeled shadow samples -> accuracy metrics MUST be None/non-applicable
    base_unlabeled = shadow_svc.evaluate_sample(
        sample_id="s-unl-1",
        parser_version="local-cpu@1",
        source_ref=ns_ref,
        predicted=_ir_doc(ns_ref.doc_id or "doc-ns", sha256=ns_ref.sha256),
        reference=None,
    )
    cand_unlabeled = shadow_svc.evaluate_sample(
        sample_id="s-unl-1",
        parser_version="external@1",
        source_ref=ns_ref,
        predicted=ext_ir,
        reference=None,
        cost=Decimal("0.002000"),
    )
    assert cand_unlabeled.sample_result.has_ground_truth is False
    assert cand_unlabeled.sample_result.accuracy_applicable is False
    agg_unl, cov_unl = aggregate_shadow_results(
        parser_version="external@1",
        outcomes=[cand_unlabeled],
        baseline_outcomes=[base_unlabeled],
        bootstrap_iterations=100,
    )
    assert cov_unl.attempted == 1 and cov_unl.paired == 1
    assert agg_unl.teds is not None and agg_unl.teds.value is None
    assert agg_unl.layout_f1 is not None and agg_unl.layout_f1.value is None
    assert agg_unl.cer is not None and agg_unl.cer.value is None
    assert agg_unl.field_f1 is not None and agg_unl.field_f1.value is None
    assert agg_unl.page_p50_ms is not None
    assert agg_unl.total_cost == Decimal("0.002000")

    acc_ci = shadow_svc.compute_paired_ci(
        [base_unlabeled.sample_result],
        [cand_unlabeled.sample_result],
        metric_name="element_f1",
        bootstrap_iterations=100,
    )
    assert acc_ci.applicable is False and acc_ci.reason == "NO_LABELED_SAMPLES"

    # 4. Hard-case-only CER/TEDS & failure denominator + company-clustered paired CI
    gold_ir = _ir_doc("doc-gold", include_header_footer=True)
    non_hard = shadow_svc.evaluate_sample(
        sample_id="s-nonhard",
        parser_version="external@1",
        source_ref=ns_ref,
        predicted=ext_ir,
        reference=gold_ir,
        is_hard_case=False,
        gold_transcript="Legal Name: SYNTHETIC SHADOW CO\nEIN: 00-1234567",
    )
    assert non_hard.cer.applicable is False and non_hard.cer.value is None
    assert non_hard.sample_result.teds_detail is not None
    assert non_hard.sample_result.teds_detail.structure_teds.applicable is False
    assert non_hard.sample_result.teds_detail.structure_teds.value is None
    assert non_hard.sample_result.layout_detail is not None
    assert non_hard.sample_result.layout_detail.element_f1.value is not None

    ref2 = SourceRef(
        object_id=str(uuid.uuid4()),
        version_id="v1",
        sha256="d" * 64,
        media_type="application/pdf",
        sensitivity_level=SensitivityLevel.NON_SENSITIVE,
        doc_id="doc-hard-2",
        company_id="comp-hard-2",
        size_bytes=200,
    )
    hard_ok = shadow_svc.evaluate_sample(
        sample_id="s-hard-1",
        parser_version="external@1",
        source_ref=ns_ref,
        predicted=ext_ir,
        reference=gold_ir,
        is_hard_case=True,
        gold_transcript="Legal Name: SYNTHETIC SHADOW CO\nEIN: 00-1234567",
    )
    hard_fail = shadow_svc.evaluate_sample(
        sample_id="s-hard-2",
        parser_version="external@1",
        source_ref=ref2,
        predicted=None,
        reference=gold_ir,
        is_hard_case=True,
        gold_transcript="Legal Name: SYNTHETIC SHADOW CO\nEIN: 00-1234567",
        error_code=ErrorCode.UPSTREAM_TIMEOUT,
    )
    assert hard_ok.cer.applicable is True and hard_ok.cer.value == 0.0
    assert hard_ok.sample_result.teds_detail is not None
    assert hard_ok.sample_result.teds_detail.content_teds.value == 1.0
    assert hard_fail.sample_result.counted_in_denominator is True
    assert hard_fail.cer.value == 1.0

    hard_base_1 = shadow_svc.evaluate_sample(
        sample_id="s-hard-1",
        parser_version="local-cpu@1",
        source_ref=ns_ref,
        predicted=_ir_doc("doc-gold", shift_bbox=0.05),
        reference=gold_ir,
        is_hard_case=True,
        gold_transcript="Legal Name: SYNTHETIC SHADOW CO\nEIN: 00-1234567",
    )
    hard_base_2 = shadow_svc.evaluate_sample(
        sample_id="s-hard-2",
        parser_version="local-cpu@1",
        source_ref=ref2,
        predicted=gold_ir,
        reference=gold_ir,
        is_hard_case=True,
        gold_transcript="Legal Name: SYNTHETIC SHADOW CO\nEIN: 00-1234567",
    )
    agg_hard, cov_hard = aggregate_shadow_results(
        parser_version="external@1",
        outcomes=[hard_ok, hard_fail],
        baseline_outcomes=[hard_base_1, hard_base_2],
        bootstrap_iterations=100,
    )
    assert cov_hard.attempted == 2 and cov_hard.paired == 1 and cov_hard.failed == 1
    assert agg_hard.teds is not None and agg_hard.teds.value == 0.5
    assert agg_hard.cer is not None and agg_hard.cer.value == 0.5
    assert any(ci.resampling_unit == "COMPANY" for ci in agg_hard.paired_ci)


def test_wave3_blind_judge_zero_sensitive_egress_anti_recursion_and_enforce_gate_rollback(
    integration_harness: IntegrationHarness,
    isolated_http_stub_factory: Any,
) -> None:
    """Verify SENSITIVE Judge zero-egress, blind non-recursive Judge, ENFORCE gate & rollback."""
    h = integration_harness
    h.container.bootstrap()

    judge_stub: IsolatedHttpStub = isolated_http_stub_factory(
        lambda _p, _h, body: (
            200,
            {
                "raw_text": json.dumps(
                    {
                        "faithfulness": 4,
                        "coverage": 3,
                        "conflict_handling": 4,
                        "clarity": 4,
                        "deductions": [
                            {
                                "dimension": "coverage",
                                "reason": "MINOR_DETAIL_OMITTED",
                                "evidence_refs": ["e1"],
                            }
                        ],
                    }
                ),
                "model_name": "judge-stub",
                "model_revision": "judge-rev-1",
                "input_tokens": 180,
                "output_tokens": 45,
                "cost": "0.002500",
                "currency": "USD",
                "duration_ms": 15,
            },
        )
    )
    gw_settings = RuntimeSettings(
        external_model_url=f"{judge_stub.base_url}/complete",
        allowed_model_hosts=("127.0.0.1",),
        enable_background_timers=False,
    )
    gw_app = create_model_gateway_app(gw_settings)
    from fastapi.testclient import TestClient

    gw_client = TestClient(gw_app)

    class _GatewayClientTransport:
        def complete(
            self,
            *,
            task_id: str,
            call_id: str,
            model_alias: str,
            prompt: dict[str, Any],
            output_schema: dict[str, Any],
            temperature: float,
            max_output_tokens: int,
            timeout_seconds: int,
        ) -> Any:
            from apd.gateway import ModelTransportResponse

            _ = timeout_seconds
            resp = gw_client.post(
                "/v1/complete",
                json={
                    "task_id": task_id,
                    "call_id": call_id,
                    "model_alias": model_alias,
                    "prompt": prompt,
                    "output_schema": output_schema,
                    "temperature": temperature,
                    "max_output_tokens": max_output_tokens,
                },
            )
            assert resp.status_code == 200, resp.text
            d = resp.json()
            return ModelTransportResponse(
                raw_text=d["raw_text"],
                model_name=d["model_name"],
                model_revision=d["model_revision"],
                input_tokens=d["input_tokens"],
                output_tokens=d["output_tokens"],
                cost=Decimal(d["cost"]),
                currency=d["currency"],
                duration_ms=d["duration_ms"],
            )

    import base64

    fernet_key = base64.urlsafe_b64encode(
        sha256_bytes(h.container.storage_settings.encryption_key.encode("utf-8"))
    )
    governed_gw = GovernedModelGateway(
        transport=_GatewayClientTransport(),
        prompt_registry=PostgresPromptRegistry(h.container.session_factory),
        pii_masker=PiiMasker(
            store=RedisEncryptedMaskStore(h.container.redis_client),
            fernet_key=fernet_key,
        ),
        call_recorder=PostgresModelCallRecorder(h.container.session_factory),
        redis_store=h.container.redis_store,
        is_external_provider=True,
    )

    v1_prod = DeploymentVersionRef(
        version_id="ver-prod-1",
        parser_version="local-cpu@1",
        prompt_version="extract@1",
        model_name="prod-model",
        model_revision="rev-1",
        rule_version="rules@1",
        purpose=ModelPurpose.EXTRACT,
        sensitivity_scope=SensitivityLevel.NON_SENSITIVE,
        rollbackable=True,
    )
    v2_cand = DeploymentVersionRef(
        version_id="ver-cand-2",
        parser_version="local-cpu@1",
        prompt_version="extract@2",
        model_name="cand-model",
        model_revision="rev-2",
        rule_version="rules@1",
        purpose=ModelPurpose.EXTRACT,
        sensitivity_scope=SensitivityLevel.NON_SENSITIVE,
        rollbackable=True,
    )
    quality_svc = h.container.build_quality_gate_service(
        model_gateway=governed_gw,
        initial_versions=[v1_prod],
    )

    # 1. SENSITIVE source -> zero external Judge calls
    sens_ref = SourceRef(
        object_id="obj-sens-j",
        version_id="v1",
        sha256="e" * 64,
        media_type="application/pdf",
        sensitivity_level=SensitivityLevel.SENSITIVE,
        doc_id="doc-sens-j",
        size_bytes=120,
    )
    sens_online = quality_svc.sample_online_judge(
        target_call_id="call-sens-1",
        run_id="run-sens-1",
        target_purpose=ModelPurpose.EXTRACT,
        sensitivity_level=SensitivityLevel.SENSITIVE,
        source_refs=[sens_ref],
        prompt_text="Judge extraction",
        approved_evidence=[EvidenceRef(doc_id="doc-sens-j", page=1, evidence_snippet="ACME")],
        candidate_output={"company.legal_name": "ACME"},
        policy=OnlineJudgeSamplingPolicy(sample_rate_pct=100.0),
    )
    assert sens_online.selected is False
    assert sens_online.reason == "SENSITIVE_DATA_ZERO_JUDGE"
    assert len(judge_stub.calls) == 0

    # 2. NON_SENSITIVE blind Judge through model-gateway + Redis + PG prompt registry
    ns_ref = SourceRef(
        object_id="obj-ns-j",
        version_id="v1",
        sha256="f" * 64,
        media_type="application/pdf",
        sensitivity_level=SensitivityLevel.NON_SENSITIVE,
        doc_id="doc-ns-j",
        size_bytes=120,
    )
    judge_req = JudgeEvaluationRequest(
        judge_request_id="jreq-1",
        run_id="run-enforce-pass",
        target_call_id="call-ns-1",
        target_purpose=ModelPurpose.EXTRACT,
        sensitivity_level=SensitivityLevel.NON_SENSITIVE,
        source_refs=[ns_ref],
        candidate_alias="anon-slot-1",
        prompt_text="Evaluate grounded extraction quality.",
        approved_evidence=[
            EvidenceRef(
                doc_id="doc-ns-j",
                page=1,
                element_id="e1",
                evidence_snippet="SYNTHETIC JUDGE CORP",
            )
        ],
        candidate_output={
            "company.legal_name": "SYNTHETIC JUDGE CORP",
            "model_name": "must-be-stripped",
            "order": 99,
        },
    )
    judge_res = quality_svc.evaluate_judge(judge_req)
    assert len(judge_stub.calls) == 1
    assert judge_res.judge_score == 0.9375
    outbound_text = json.dumps(judge_stub.calls[0]["body"])
    assert "must-be-stripped" not in outbound_text

    # 3. Anti-recursion: Judge call cannot be sampled or judged again
    recursive_online = quality_svc.sample_online_judge(
        target_call_id=judge_res.judge_call_id,
        run_id="run-rec",
        target_purpose=ModelPurpose.EXTRACT,
        sensitivity_level=SensitivityLevel.NON_SENSITIVE,
        source_refs=[ns_ref],
        prompt_text="Recursive check",
        approved_evidence=[EvidenceRef(doc_id="doc-ns-j", page=1, evidence_snippet="SYNTHETIC")],
        candidate_output={"faithfulness": 4},
        policy=OnlineJudgeSamplingPolicy(sample_rate_pct=100.0),
    )
    assert recursive_online.selected is False
    assert recursive_online.reason == "ANTI_RECURSION_JUDGE_CALL_EXCLUDED"

    origin_rec = quality_svc.sample_online_judge(
        target_call_id="call-ns-2",
        run_id="run-rec-2",
        target_purpose=ModelPurpose.JUDGE,
        sensitivity_level=SensitivityLevel.NON_SENSITIVE,
        source_refs=[ns_ref],
        prompt_text="Recursive purpose check",
        approved_evidence=[EvidenceRef(doc_id="doc-ns-j", page=1, evidence_snippet="SYNTHETIC")],
        candidate_output={"faithfulness": 4},
        policy=OnlineJudgeSamplingPolicy(sample_rate_pct=100.0),
        is_judge_origin=True,
    )
    assert origin_rec.selected is False
    assert origin_rec.reason == "ANTI_RECURSION_JUDGE_CALL_EXCLUDED"
    assert len(judge_stub.calls) == 1

    # 4. ENFORCE Quality Gate blocks insufficient samples, gate failures, and missing approvals
    enforce_policy = QualityGatePolicy(
        policy_version="wave3-enforce@1",
        mode=GateMode.ENFORCE,
        coverage_strategy=CoverageStrategy.FULL_THREE_LAYER,
        approved_by="admin-1",
        approved_at=datetime(2026, 12, 13, 12, 0, tzinfo=UTC),
    )
    with pytest.raises(ValueError):
        QualityGatePolicy(
            policy_version="unapproved-enforce@1",
            mode=GateMode.ENFORCE,
            approved_by=None,
            approved_at=None,
        )

    def _mk_report(task_id: str, *, total_score: float, judge_score: float | None) -> EvalReport:
        raw_item = LlmEvalItem(
            combination_key="local-cpu@1|extract@2|cand-model|EXTRACT",
            parser_version="local-cpu@1",
            prompt_version="extract@2",
            model_name="cand-model",
            purpose=ModelPurpose.EXTRACT,
            rule_score=0.96,
            golden_score=0.96,
            judge_score=judge_score,
            total_score=total_score,
            normalized_match=MetricValue(numerator=98.0, denominator=100.0, value=0.98),
            abstention_precision=MetricValue(numerator=35.0, denominator=35.0, value=1.0),
            hallucination_rate=MetricValue(numerator=0.0, denominator=100.0, value=0.0),
            grounding_accuracy=MetricValue(numerator=99.0, denominator=100.0, value=0.99),
            p95_ms=500.0,
            cost=Decimal("1.000000"),
            coverage_strategy=CoverageStrategy.FULL_THREE_LAYER,
        )
        item = (
            apply_judge_results_to_llm_item(
                raw_item, [judge_res], coverage_strategy=CoverageStrategy.FULL_THREE_LAYER
            )
            if judge_score is not None and total_score >= 90.0
            else raw_item
        )
        return EvalReport(
            task_id=task_id,
            eval_kind=TaskKind.LLM_EVAL,
            status=TaskStatus.SUCCEEDED,
            coverage_strategy=CoverageStrategy.FULL_THREE_LAYER,
            total_score=item.total_score,
            coverage=EvalCoverage(attempted=100, paired=100, failed=0),
            llm_items=[item],
            total_cost=Decimal("1.000000"),
        )

    base_report = _mk_report("run-base", total_score=94.0, judge_score=0.90)

    # 4a. Insufficient observations -> INSUFFICIENT -> cutover denied
    insuff_verdict = quality_svc.evaluate_gate(
        _mk_report("run-insuff", total_score=95.0, judge_score=0.9375),
        enforce_policy,
        QualityGatePriorCheck(
            regression_tasks_all_succeeded=True,
            required_layers_present=True,
            baseline_present=True,
            blind_judge_completed=True,
            min_observed_critical_field_count=50,
            observed_abstention_count=10,
        ),
        baseline=base_report,
    )
    assert insuff_verdict.gate_status == GateStatus.INSUFFICIENT
    assert insuff_verdict.can_cutover is False
    with pytest.raises(ApdContractError) as exc_insuff:
        quality_svc.approve_cutover(
            CutoverApproval(
                approval_id="appr-insuff",
                offline_report_task_id="run-insuff",
                approval_audit_id="audit-insuff",
                approved_by="admin-1",
                approved_at=datetime(2026, 12, 13, 12, 5, tzinfo=UTC),
                candidate_version=v2_cand,
                rollback_target=v1_prod,
            )
        )
    assert exc_insuff.value.code == ErrorCode.REQ_PRECONDITION

    # 4b. Gate failure -> FAIL -> cutover denied
    fail_verdict = quality_svc.evaluate_gate(
        _mk_report("run-fail", total_score=85.0, judge_score=0.9375),
        enforce_policy,
        QualityGatePriorCheck(
            regression_tasks_all_succeeded=True,
            required_layers_present=True,
            baseline_present=True,
            blind_judge_completed=True,
            min_observed_critical_field_count=120,
            observed_abstention_count=35,
            critical_hallucination_detected=True,
        ),
        baseline=base_report,
    )
    assert fail_verdict.gate_status == GateStatus.FAIL
    assert fail_verdict.can_cutover is False
    with pytest.raises(ApdContractError) as exc_fail:
        quality_svc.approve_cutover(
            CutoverApproval(
                approval_id="appr-fail",
                offline_report_task_id="run-fail",
                approval_audit_id="audit-fail",
                approved_by="admin-1",
                approved_at=datetime(2026, 12, 13, 12, 6, tzinfo=UTC),
                candidate_version=v2_cand,
                rollback_target=v1_prod,
            )
        )
    assert exc_fail.value.code == ErrorCode.REQ_PRECONDITION

    # 4c. Missing approval / missing verdict -> cutover denied
    with pytest.raises(ApdContractError) as exc_missing:
        quality_svc.approve_cutover(
            CutoverApproval(
                approval_id="appr-missing",
                offline_report_task_id="run-un-evaluated",
                approval_audit_id="audit-missing",
                approved_by="admin-1",
                approved_at=datetime(2026, 12, 13, 12, 7, tzinfo=UTC),
                candidate_version=v2_cand,
                rollback_target=v1_prod,
            )
        )
    assert exc_missing.value.code == ErrorCode.REQ_PRECONDITION

    # 5. ENFORCE PASS -> Cutover succeeds -> Rollback restores historical v1_prod
    pass_verdict = quality_svc.evaluate_gate(
        _mk_report("run-enforce-pass", total_score=95.0, judge_score=0.9375),
        enforce_policy,
        QualityGatePriorCheck(
            regression_tasks_all_succeeded=True,
            required_layers_present=True,
            baseline_present=True,
            blind_judge_completed=True,
            min_observed_critical_field_count=120,
            observed_abstention_count=35,
        ),
        baseline=base_report,
    )
    assert pass_verdict.gate_status == GateStatus.PASS
    assert pass_verdict.can_cutover is True

    quality_svc.approve_cutover(
        CutoverApproval(
            approval_id="appr-pass",
            offline_report_task_id="run-enforce-pass",
            approval_audit_id="audit-pass",
            approved_by="admin-1",
            approved_at=datetime(2026, 12, 13, 12, 10, tzinfo=UTC),
            candidate_version=v2_cand,
            rollback_target=v1_prod,
        )
    )
    assert quality_svc.get_active_version(ModelPurpose.EXTRACT) == v2_cand

    rb_req = RollbackRequest(
        target_version=v1_prod,
        from_version=v2_cand,
        trigger_source=RollbackTrigger.MANUAL_ADMIN,
        reason_code="LATENCY_DRIFT_ROLLBACK",
        approved_by="admin-1",
        approval_audit_id="audit-rb-1",
    )
    rb_rec = quality_svc.execute_rollback(rb_req)
    assert rb_rec.restored_version == v1_prod
    assert quality_svc.get_active_version(ModelPurpose.EXTRACT) == v1_prod
    assert quality_svc.execute_rollback(rb_req) == rb_rec


def test_wave3_feedback_review_export_postgres_and_sft_jsonl_holdout_isolation(
    integration_harness: IntegrationHarness,
    tmp_path: Path,
) -> None:
    """Verify unreviewed/self/rejected zero export, idempotent PG drafts & SFT holdout isolation."""
    h = integration_harness
    suffix = uuid.uuid4().hex[:8]
    op_headers = h.login_headers("user@local.dev")
    admin_headers = h.login_headers("admin@local.dev")

    rev_subj = f"fb-rev-{suffix}@local.dev"
    rev_user = h.seed_user(
        subject=rev_subj,
        display_name="Feedback Reviewer",
        roles=[(RoleCode.REVIEWER, None, [])],
    )

    # Seed Company A (TRAIN) and Company B (HOLDOUT) + batch/profile/human_corrections in PG
    comp_a_id = h.client.post(
        "/api/v1/companies",
        headers={**op_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"external_ref": f"fb-a-{suffix}", "display_name": f"Train Co {suffix}"},
    ).json()["data"]["company_id"]
    comp_b_id = h.client.post(
        "/api/v1/companies",
        headers={**op_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"external_ref": f"fb-b-{suffix}", "display_name": f"Holdout Co {suffix}"},
    ).json()["data"]["company_id"]

    pdf_a = make_text_pdf_bytes([f"Legal Name: Train Co {suffix}\nEIN: 00-1111111\n"])
    batch_a_id, _ = h.upload_and_seal_batch(
        op_headers,
        docs=[(f"train_{suffix}.pdf", "application/pdf", pdf_a)],
        sensitivity=SensitivityLevel.NON_SENSITIVE,
        company_id=comp_a_id,
    )
    h.drain_online_tasks()

    tpl_id, _ = h.create_and_publish_template(
        admin_headers,
        template_key=f"fb-tpl-{suffix}",
        pdf_bytes=make_fillable_template_pdf(
            [("f_legal", "Legal Name / 法定名称", True)]
        ),
        field_mappings={
            "f_legal": {
                "field_paths": ["company.legal_name"],
                "transform_id": "identity",
                "required": True,
                "mapping_status": "APPROVED",
            }
        },
    )
    fill_resp = h.client.post(
        "/api/v1/fill-tasks",
        headers={**op_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"batch_id": batch_a_id, "template_id": tpl_id},
    )
    assert fill_resp.status_code == 202
    h.drain_online_tasks()

    from apd.storage.models import CompanyProfileVersionModel, DocumentModel, UserModel

    desensitized_bytes = b'{"schema_version":"ir.v1","pages":[{"page":1,"markdown":"CORP"}]}'
    desens_sha = sha256_hex(desensitized_bytes)
    desens_ref = h.container.object_store.put_verified(
        SourceRef(
            object_id=str(uuid.uuid4()),
            version_id="v1",
            sha256=desens_sha,
            media_type="application/json",
            sensitivity_level=SensitivityLevel.NON_SENSITIVE,
            size_bytes=len(desensitized_bytes),
        ),
        desensitized_bytes,
        expected_sha256=desens_sha,
        bucket=StorageBucket.EVAL_ASSETS,
        object_key=build_eval_asset_key(
            dataset_id=f"fb-{suffix}",
            sample_id=f"s-{suffix}",
            kind="desensitized",
            sha256=desens_sha,
        ),
        purpose=ObjectPurpose.EVAL_INPUT,
    )

    corr_pending_id = str(uuid.uuid4())
    corr_reject_id = str(uuid.uuid4())
    corr_approve_id = str(uuid.uuid4())
    corr_holdout_id = str(uuid.uuid4())

    with session_scope(h.container.session_factory) as session:
        op_uid = session.execute(
            sa.select(UserModel.id).where(UserModel.subject == "user@local.dev")
        ).scalar_one()
        doc_a = session.execute(
            sa.select(DocumentModel).where(DocumentModel.batch_id == uuid.UUID(batch_a_id))
        ).scalar_one()
        cpv = session.execute(
            sa.select(CompanyProfileVersionModel).where(
                CompanyProfileVersionModel.company_id == uuid.UUID(comp_a_id)
            )
        ).scalars().first()
        assert cpv is not None
        cpf = session.execute(
            sa.select(CompanyProfileFieldModel).where(
                CompanyProfileFieldModel.profile_version_id == cpv.id
            )
        ).scalars().first()
        assert cpf is not None

        for cid in (corr_pending_id, corr_reject_id, corr_approve_id, corr_holdout_id):
            session.add(
                HumanCorrectionModel(
                    id=uuid.UUID(cid),
                    actor_id=op_uid,
                    profile_field_id=cpf.id,
                    result_version_id=cpv.id,
                    old_value={"v": "OLD"},
                    new_value={"v": "NEW"},
                    evidence=[{"doc_id": str(doc_a.id), "page": 1, "evidence_snippet": "Train"}],
                    reason="CORRECTION_WITH_EVIDENCE",
                    review_status="PENDING",
                )
            )

        rules_before = session.execute(
            sa.select(sa.func.count()).select_from(RuleSetModel)
        ).scalar_one()
        datasets_before = session.execute(
            sa.select(sa.func.count()).select_from(EvalDatasetModel)
        ).scalar_one()

    op_uid_str = str(op_uid)
    rev_uid_str = str(rev_user.id)
    doc_a_str = str(doc_a.id)
    cpv_str = str(cpv.id)
    cpf_str = str(cpf.id)
    digest_hex = hashlib.sha256(b"corr-digest").hexdigest()

    state_file = tmp_path / "feedback_state.json"
    fb_svc = h.container.build_feedback_service(state_path=state_file)

    def _ctx(cid: str, company_id: str, split: EvalSplit) -> CorrectionExportContext:
        return CorrectionExportContext(
            correction_id=cid,
            target_kind=FeedbackTargetKind.PROFILE_FIELD,
            actor_id=op_uid_str,
            field_path="company.legal_name",
            source_company_id=company_id,
            split=split,
            sensitivity_level=SensitivityLevel.NON_SENSITIVE,
            source_digest=digest_hex,
            evidence=[
                EvidenceRef(
                    doc_id=doc_a_str,
                    page=1,
                    element_id="e1",
                    evidence_snippet="LEGAL NAME NORMALIZATION",
                )
            ],
            old_value="OLD CORP",
            new_value="NEW CORP",
            reason="NORMALIZE_LEGAL_SUFFIX",
            desensitized_input_object_id=desens_ref.object_id,
            input_sha256=desens_sha,
            release_audit_id=f"rel-{cid[:8]}",
            expected_fields={"company.legal_name": "SYNTHETIC CORP LLC"},
            devalued_condition={"field_path": "company.legal_name", "pattern": "UPPER_TRIM"},
            normalizer_spec={"normalizer": "legal_name_nfkc_v1"},
            anti_example_pattern={"anti_pattern": "MISSING_SUFFIX"},
            ir_payload={"schema_version": "ir.v1", "doc_id": doc_a_str, "pages": [{"page": 1}]},
            truth_payload={"fields": [{"field_path": "company.legal_name", "value": "SYNTHETIC"}]},
        )

    # Register pending item (unreviewed)
    fb_svc.register_pending_correction(
        PendingCorrectionRecord(
            correction_id=corr_pending_id,
            target_kind=FeedbackTargetKind.PROFILE_FIELD,
            profile_field_id=cpf_str,
            result_version_id=cpv_str,
            actor_id=op_uid_str,
            reason="PENDING_CORRECTION",
            source_digest=digest_hex,
            evidence=[EvidenceRef(doc_id=doc_a_str, page=1, evidence_snippet="SYNTHETIC")],
            context=_ctx(corr_pending_id, comp_a_id, EvalSplit.TRAIN),
        )
    )

    # 1. Self-review forbidden -> ValidationError / AUTH_FORBIDDEN & CLI exit code 2
    with pytest.raises(ValueError):
        FeedbackReviewRequest(
            correction_id=corr_pending_id,
            target_kind=FeedbackTargetKind.PROFILE_FIELD,
            profile_field_id=cpf_str,
            result_version_id=cpv_str,
            actor_id=op_uid_str,
            reviewer_id=op_uid_str,
            decision=ReviewStatus.APPROVED,
            reason="SELF_REVIEW_ATTEMPT",
            evidence_verified=True,
            scope_verified=True,
            source_digest=digest_hex,
            evidence=[EvidenceRef(doc_id=doc_a_str, page=1, evidence_snippet="SYNTHETIC")],
        )
    with pytest.raises(ApdContractError) as exc_self:
        fb_svc.review(
            FeedbackReviewRequest.model_construct(
                correction_id=corr_pending_id,
                target_kind=FeedbackTargetKind.PROFILE_FIELD,
                profile_field_id=cpf_str,
                result_version_id=cpv_str,
                actor_id=op_uid_str,
                reviewer_id=op_uid_str,
                decision=ReviewStatus.APPROVED,
                reason="SELF_REVIEW_ATTEMPT",
                evidence_verified=True,
                scope_verified=True,
                source_digest=digest_hex,
                evidence=[EvidenceRef(doc_id=doc_a_str, page=1, evidence_snippet="SYNTHETIC")],
            )
        )
    assert exc_self.value.code == ErrorCode.AUTH_FORBIDDEN

    # 2. Rejected review -> zero drafts exported
    fb_svc.review(
        FeedbackReviewRequest(
            correction_id=corr_reject_id,
            target_kind=FeedbackTargetKind.PROFILE_FIELD,
            profile_field_id=cpf_str,
            result_version_id=cpv_str,
            actor_id=op_uid_str,
            reviewer_id=rev_uid_str,
            decision=ReviewStatus.REJECTED,
            reason="REJECTED_LACKS_SCOPE",
            evidence_verified=False,
            scope_verified=False,
            source_digest=digest_hex,
            evidence=[EvidenceRef(doc_id=doc_a_str, page=1, evidence_snippet="SYNTHETIC")],
        ),
        context=_ctx(corr_reject_id, comp_a_id, EvalSplit.TRAIN),
    )

    batch_empty, stats_empty = fb_svc.export_approved_from_state(
        holdout_company_ids=[comp_b_id],
        base_rule_version="rules@1",
        dataset_key=f"golden-fb-{suffix}",
    )
    assert len(batch_empty.rule_drafts) == 0
    assert len(batch_empty.golden_sample_drafts) == 0
    assert stats_empty.skipped_unreviewed_count == 1
    assert stats_empty.skipped_rejected_count == 1

    # 3. Independent REVIEWER approves corr_approve_id (TRAIN) and corr_holdout_id (HOLDOUT co)
    for cid, c_comp, c_split in (
        (corr_approve_id, comp_a_id, EvalSplit.TRAIN),
        (corr_holdout_id, comp_b_id, EvalSplit.HOLDOUT),
    ):
        req_file = tmp_path / f"req_{cid}.json"
        req_file.write_text(
            json.dumps(
                {
                    "request": {
                        "correction_id": cid,
                        "target_kind": "PROFILE_FIELD",
                        "profile_field_id": cpf_str,
                        "result_version_id": cpv_str,
                        "actor_id": op_uid_str,
                        "reviewer_id": rev_uid_str,
                        "decision": "APPROVED",
                        "reason": "VERIFIED_AGAINST_IR_EVIDENCE",
                        "evidence_verified": True,
                        "scope_verified": True,
                        "source_digest": digest_hex,
                        "evidence": [
                            {
                                "doc_id": doc_a_str,
                                "page": 1,
                                "element_id": "e1",
                                "evidence_snippet": "SYNTHETIC",
                            }
                        ],
                    },
                    "context": _ctx(cid, c_comp, c_split).model_dump(mode="json"),
                }
            ),
            encoding="utf-8",
        )
        rc = feedback_cli_main(
            [
                "review",
                "--state-file",
                str(state_file),
                "--input",
                str(req_file),
                "--database-url",
                h.container.storage_settings.test_database_url,
            ]
        )
        assert rc == 0

    # Also register TRAIN_HIGH_SCORE candidates (Company A eligible, Company B holdout-excluded)
    fb_svc_reloaded = h.container.build_feedback_service(state_path=state_file)
    fb_svc_reloaded.register_high_score_candidate(
        TrainHighScoreCandidate(
            sample_id=f"hs-train-{suffix}",
            source_company_id=comp_a_id,
            split=EvalSplit.TRAIN,
            sensitivity_level=SensitivityLevel.NON_SENSITIVE,
            score=0.96,
            human_verified_truth=True,
            matches_filter_policy=True,
            approval_audit_id="appr-hs-1",
            release_audit_id="rel-hs-1",
            ir_payload={"schema_version": "ir.v1", "doc_id": "hs-doc-1", "pages": [{"page": 1}]},
            truth_payload={"fields": [{"field_path": "company.legal_name", "value": "SYNTHETIC"}]},
        )
    )
    fb_svc_reloaded.register_high_score_candidate(
        TrainHighScoreCandidate(
            sample_id=f"hs-holdout-leak-{suffix}",
            source_company_id=comp_b_id,
            split=EvalSplit.TRAIN,
            sensitivity_level=SensitivityLevel.NON_SENSITIVE,
            score=0.99,
            human_verified_truth=True,
            matches_filter_policy=True,
            approval_audit_id="appr-hs-2",
            release_audit_id="rel-hs-2",
            ir_payload={"schema_version": "ir.v1", "doc_id": "hs-doc-2", "pages": [{"page": 1}]},
            truth_payload={"fields": [{"field_path": "company.legal_name", "value": "HOLDOUT"}]},
        )
    )

    # 4. Run offline export CLI twice -> idempotent drafts (no auto-publish) + SFT JSONL
    out_dir = tmp_path / "export_out"
    ds_key = f"golden-fb-cli-{suffix}"
    for _ in range(2):
        rc_exp = feedback_cli_main(
            [
                "export",
                "--state-file",
                str(state_file),
                "--output-dir",
                str(out_dir),
                "--base-rule-version",
                "rules@1",
                "--dataset-key",
                ds_key,
                "--holdout-company-ids",
                comp_b_id,
                "--database-url",
                h.container.storage_settings.test_database_url,
            ]
        )
        assert rc_exp == 0

    # Also verify PG draft persistence via PostgresFeedbackRepository (no auto-publish)
    fb_svc_final = h.container.build_feedback_service(state_path=state_file)
    pg_batch, _ = fb_svc_final.export_approved_from_state(
        holdout_company_ids=[comp_b_id],
        base_rule_version="rules@1",
        dataset_key=ds_key,
    )
    fb_svc_final.export_approved_from_state(
        holdout_company_ids=[comp_b_id],
        base_rule_version="rules@1",
        dataset_key=ds_key,
    )
    assert pg_batch.auto_published is False

    with session_scope(h.container.session_factory) as session:
        corr_row = session.get(HumanCorrectionModel, uuid.UUID(corr_approve_id))
        assert corr_row is not None
        assert corr_row.review_status == "APPROVED"
        assert corr_row.reviewed_by == rev_user.id

        rules_after = session.execute(
            sa.select(sa.func.count()).select_from(RuleSetModel)
        ).scalar_one()
        datasets_after = session.execute(
            sa.select(sa.func.count()).select_from(EvalDatasetModel)
        ).scalar_one()
        # Exactly 1 unpublished rule draft & 1 unfrozen GOLDEN dataset draft (idempotent!)
        assert rules_after == rules_before + 2
        assert datasets_after == datasets_before + 1

        new_ds = session.execute(
            sa.select(EvalDatasetModel).where(EvalDatasetModel.dataset_key == ds_key)
        ).scalar_one()
        assert new_ds.kind == EvalDatasetKind.GOLDEN.value
        assert new_ds.status == EvalDatasetStatus.DRAFT.value
        assert new_ds.frozen_at is None
        sample_cnt = session.execute(
            sa.select(sa.func.count())
            .select_from(EvalSampleModel)
            .where(EvalSampleModel.dataset_id == new_ds.id)
        ).scalar_one()
        assert sample_cnt == 2  # corr_approve (TRAIN) + corr_holdout (HOLDOUT), zero duplicates

        unpublished_rules = session.execute(
            sa.select(RuleSetModel).where(RuleSetModel.published_at.is_(None))
        ).scalars().all()
        assert len(unpublished_rules) >= 1

    # 5. Verify SFT/LoRA JSONL structure, high-score/correction split, and holdout isolation
    summary_data = json.loads((out_dir / "export_summary.json").read_text(encoding="utf-8"))
    assert summary_data["stats"]["auto_published"] is False
    assert summary_data["stats"]["training_executed"] is False
    assert summary_data["stats"]["deployed"] is False
    assert summary_data["stats"]["sft_high_score_count"] == 1
    assert summary_data["stats"]["sft_approved_correction_count"] == 1
    assert summary_data["stats"]["sft_excluded_holdout_count"] == 2

    manifest = json.loads((out_dir / "sft_manifest.json").read_text(encoding="utf-8"))
    assert manifest["training_executed"] is False
    assert manifest["deployed"] is False
    assert {e["source_kind"] for e in manifest["entries"]} == {
        "TRAIN_HIGH_SCORE",
        "APPROVED_CORRECTION",
    }
    assert all(e["source_company_id"] == comp_a_id for e in manifest["entries"])

    for fname, expected_lines in (
        ("sft_train.jsonl", 2),
        ("sft_high_score.jsonl", 1),
        ("sft_approved_corrections.jsonl", 1),
    ):
        lines = [
            ln
            for ln in (out_dir / fname).read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        assert len(lines) == expected_lines
        for ln in lines:
            rec = SftJsonlRecord.model_validate(json.loads(ln))
            assert rec.messages[0].role == "system"
            assert "HOLDOUT" not in ln


def test_wave3_regression_pg_policy_gate_judge_and_restart_cutover_rollback(
    integration_harness: IntegrationHarness,
    isolated_http_stub_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Blocker 1 regression: PG gate policy resolution, Judge+Gate in runner, restart rollback."""
    h = integration_harness
    suffix = uuid.uuid4().hex[:8]
    op_headers = h.login_headers("user@local.dev")
    admin_headers = h.login_headers("admin@local.dev")

    rev_subj = f"w3-b1-rev-{suffix}@local.dev"
    h.seed_user(
        subject=rev_subj,
        display_name="Wave 3 B1 Reviewer",
        roles=[(RoleCode.REVIEWER, None, [])],
    )
    rev_headers = h.login_headers(rev_subj)

    with session_scope(h.container.session_factory) as session:
        admin_uid = session.execute(
            sa.select(UserModel.id).where(UserModel.subject == "admin@local.dev")
        ).scalar_one()

    # 1. Seed a NON_SENSITIVE FROZEN dataset with 100+ critical field observations & abstention
    comp_id = h.client.post(
        "/api/v1/companies",
        headers={**op_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"external_ref": f"b1-{suffix}", "display_name": f"B1 Co {suffix}"},
    ).json()["data"]["company_id"]
    legal_name = f"SYNTHETIC GATE CORP {suffix}"
    ein_val = "00-9876543"
    pdf_bytes = make_text_pdf_bytes([f"Legal Name: {legal_name}\nEIN: {ein_val}\nState: CA\n"])
    batch_id, _ = h.upload_and_seal_batch(
        op_headers,
        docs=[(f"gate_{suffix}.pdf", "application/pdf", pdf_bytes)],
        sensitivity=SensitivityLevel.NON_SENSITIVE,
        company_id=comp_id,
    )
    h.drain_online_tasks()
    doc_id = h.client.get(f"/api/v1/batches/{batch_id}", headers=op_headers).json()["data"][
        "documents"
    ][0]["doc_id"]

    ds_id = h.client.post(
        "/api/v1/eval/datasets",
        headers={**admin_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"dataset_key": f"b1-gate-ds-{suffix}", "kind": "GOLDEN"},
    ).json()["data"]["dataset_id"]

    s_resp = h.client.post(
        f"/api/v1/eval/datasets/{ds_id}/samples",
        headers={**admin_headers, "Idempotency-Key": str(uuid.uuid4())},
        data={
            "metadata": json.dumps(
                {
                    "sample_ref": "b1-s1",
                    "batch_id": batch_id,
                    "split": "HOLDOUT",
                    "tags": {"redacted_copy": True},
                }
            ),
            "gold": json.dumps(
                {
                    "fields": {
                        "company.legal_name": legal_name,
                        "company.ein": ein_val,
                        "company.registration_state": "CA",
                        "application.bond_amount": None,
                    },
                    "tiers": {
                        "company.legal_name": "DOCUMENT_EXTRACTED",
                        "company.ein": "DOCUMENT_EXTRACTED",
                        "company.registration_state": "DOCUMENT_EXTRACTED",
                    },
                    "allowed_evidence": {
                        "company.legal_name": [
                            {"doc_id": doc_id, "page": 1, "snippet": legal_name}
                        ],
                        "company.ein": [{"doc_id": doc_id, "page": 1, "snippet": ein_val}],
                        "company.registration_state": [
                            {"doc_id": doc_id, "page": 1, "snippet": "State: CA"}
                        ],
                    },
                }
            ),
        },
    )
    assert s_resp.status_code == 201, s_resp.text
    sample_id = s_resp.json()["data"]["sample_id"]
    assert (
        h.client.post(
            f"/api/v1/eval/datasets/{ds_id}/samples/{sample_id}/release",
            headers={**rev_headers, "Idempotency-Key": str(uuid.uuid4())},
            json={"decision": "APPROVE", "reason": "NON_SENSITIVE_GATE_TEST"},
        ).status_code
        == 200
    )
    assert (
        h.client.post(
            f"/api/v1/eval/datasets/{ds_id}/freeze",
            headers={**admin_headers, "Idempotency-Key": str(uuid.uuid4())},
            json={"expected_sample_count": 1},
        ).status_code
        == 200
    )

    # 2. Client passing an unapproved policy name MUST NOT escalate to ENFORCE
    unapproved_resp = h.client.post(
        "/api/v1/eval/llm-runs",
        headers={**admin_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "mode": "REGRESSION",
            "dataset_id": ds_id,
            "matrix": [
                {
                    "parser_version": "local-cpu@1",
                    "prompt_version": "extract@1",
                    "model_name": f"b1-model-{suffix}",
                    "purpose": "EXTRACT",
                }
            ],
            "gate_policy": f"client-forged-enforce-{suffix}@1",
        },
    )
    assert unapproved_resp.status_code == 202
    unapproved_tid = unapproved_resp.json()["data"]["task_id"]
    unapproved_det = h.client.get(
        f"/api/v1/eval/llm-runs/{unapproved_tid}", headers=admin_headers
    ).json()["data"]
    assert unapproved_det["gate_mode"] == GateMode.REPORT_ONLY.value

    # 3. Persist server-approved ENFORCE QualityGatePolicy in PG `rule_sets`
    enforce_policy_ver = f"wave3-enforce-{suffix}@1"
    enforce_policy = QualityGatePolicy(
        policy_version=enforce_policy_ver,
        mode=GateMode.ENFORCE,
        coverage_strategy=CoverageStrategy.FULL_THREE_LAYER,
        min_critical_field_observations=1,
        min_abstention_observations=1,
        require_baseline=False,
        require_blind_judge_for_semantic=True,
        approved_by=str(admin_uid),
        approved_at=datetime(2026, 12, 14, 10, 0, tzinfo=UTC),
    )
    h.container.quality_gate_service.register_gate_policy(
        enforce_policy, actor_uuid=admin_uid
    )

    # 4. Run real LlmEvalRunner with isolated HTTP blind Judge stub + ENFORCE policy
    model_stub: IsolatedHttpStub = isolated_http_stub_factory(
        lambda _p, _h, body: (
            200,
            {
                "raw_text": json.dumps(
                    {
                        "faithfulness": 4,
                        "coverage": 4,
                        "conflict_handling": 4,
                        "clarity": 4,
                        "deductions": [],
                    }
                )
                if "rubric_version" in json.dumps(body)
                else json.dumps(
                    {
                        "fields": [
                            {
                                "field_path": "company.legal_name",
                                "value": legal_name,
                                "value_source_tier": "DOCUMENT_EXTRACTED",
                                "evidence": [
                                    {
                                        "doc_id": doc_id,
                                        "page": 1,
                                        "evidence_snippet": legal_name,
                                    }
                                ],
                                "reason": None,
                            },
                            {
                                "field_path": "company.ein",
                                "value": ein_val,
                                "value_source_tier": "DOCUMENT_EXTRACTED",
                                "evidence": [
                                    {
                                        "doc_id": doc_id,
                                        "page": 1,
                                        "evidence_snippet": ein_val,
                                    }
                                ],
                                "reason": None,
                            },
                            {
                                "field_path": "company.registration_state",
                                "value": "CA",
                                "value_source_tier": "DOCUMENT_EXTRACTED",
                                "evidence": [
                                    {
                                        "doc_id": doc_id,
                                        "page": 1,
                                        "evidence_snippet": "State: CA",
                                    }
                                ],
                                "reason": None,
                            },
                            {
                                "field_path": "application.bond_amount",
                                "value": None,
                                "value_source_tier": "ABSTAIN_NULL",
                                "evidence": [],
                                "reason": "NOT_IN_SOURCE",
                            },
                        ]
                    }
                ),
                "model_name": body.get("model_alias", "stub"),
                "model_revision": "rev-b1",
                "input_tokens": 150,
                "output_tokens": 50,
                "cost": "0.002000",
                "currency": "USD",
                "duration_ms": 15,
            },
        )
    )
    gw_settings = RuntimeSettings(
        external_model_url=f"{model_stub.base_url}/complete",
        allowed_model_hosts=("127.0.0.1",),
        enable_background_timers=False,
    )
    gw_app = create_model_gateway_app(gw_settings)
    from fastapi.testclient import TestClient

    gw_client = TestClient(gw_app)

    class _LocalGwTransport:
        def complete(
            self,
            *,
            task_id: str,
            call_id: str,
            model_alias: str,
            prompt: dict[str, Any],
            output_schema: dict[str, Any],
            temperature: float,
            max_output_tokens: int,
            timeout_seconds: int,
        ) -> Any:
            from apd.gateway import ModelTransportResponse

            _ = timeout_seconds
            resp = gw_client.post(
                "/v1/complete",
                json={
                    "task_id": task_id,
                    "call_id": call_id,
                    "model_alias": model_alias,
                    "prompt": prompt,
                    "output_schema": output_schema,
                    "temperature": temperature,
                    "max_output_tokens": max_output_tokens,
                },
            )
            assert resp.status_code == 200, resp.text
            d = resp.json()
            return ModelTransportResponse(
                raw_text=d["raw_text"],
                model_name=d["model_name"],
                model_revision=d["model_revision"],
                input_tokens=d["input_tokens"],
                output_tokens=d["output_tokens"],
                cost=Decimal(d["cost"]),
                currency=d["currency"],
                duration_ms=d["duration_ms"],
            )

    import base64

    fernet_key = base64.urlsafe_b64encode(
        sha256_bytes(h.container.storage_settings.encryption_key.encode("utf-8"))
    )
    governed_gw = GovernedModelGateway(
        transport=_LocalGwTransport(),
        prompt_registry=PostgresPromptRegistry(h.container.session_factory),
        pii_masker=PiiMasker(
            store=RedisEncryptedMaskStore(h.container.redis_client),
            fernet_key=fernet_key,
        ),
        call_recorder=PostgresModelCallRecorder(h.container.session_factory),
        redis_store=h.container.redis_store,
        is_external_provider=True,
    )

    from apd.gateway import InMemoryPromptRegistry, PromptDefinition

    base_extract_prompt = InMemoryPromptRegistry(load_defaults=True).get(
        ModelPurpose.EXTRACT, "extract@1"
    )
    prompt_ver = f"b1-extract-{suffix}@1"
    pg_prompts = PostgresPromptRegistry(h.container.session_factory)
    pg_prompts.register(
        PromptDefinition(
            purpose=ModelPurpose.EXTRACT,
            prompt_version=prompt_ver,
            system_text=base_extract_prompt.system_text,
            slots=base_extract_prompt.slots,
            output_schema=base_extract_prompt.output_schema,
            examples=base_extract_prompt.examples,
        )
    )
    pg_prompts.publish(ModelPurpose.EXTRACT, prompt_ver)

    # When APD_ALLOW_EXTERNAL_JUDGE=false, client allow_external_judge=True cannot enable Judge
    monkeypatch.setenv("APD_ALLOW_EXTERNAL_JUDGE", "false")
    blocked_resp = h.client.post(
        "/api/v1/eval/llm-runs",
        headers={**admin_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "mode": "REGRESSION",
            "dataset_id": ds_id,
            "matrix": [
                {
                    "parser_version": "local-cpu@1",
                    "prompt_version": prompt_ver,
                    "model_name": f"b1-enf-model-{suffix}",
                    "purpose": "EXTRACT",
                }
            ],
            "gate_policy": enforce_policy_ver,
            "allow_external_judge": True,
        },
    )
    assert blocked_resp.status_code == 202, blocked_resp.text
    blocked_tid = blocked_resp.json()["data"]["task_id"]
    with session_scope(h.container.session_factory) as session:
        blocked_task = session.get(TaskModel, uuid.UUID(blocked_tid))
        assert blocked_task is not None
        assert (blocked_task.snapshot or {}).get("allow_external_judge") is False

    # Enable backend APD_ALLOW_EXTERNAL_JUDGE=true + policy FULL_THREE_LAYER + client request
    monkeypatch.setenv("APD_ALLOW_EXTERNAL_JUDGE", "true")
    enf_resp = h.client.post(
        "/api/v1/eval/llm-runs",
        headers={**admin_headers, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "mode": "REGRESSION",
            "dataset_id": ds_id,
            "matrix": [
                {
                    "parser_version": "local-cpu@1",
                    "prompt_version": prompt_ver,
                    "model_name": f"b1-enf-model-{suffix}",
                    "purpose": "EXTRACT",
                }
            ],
            "gate_policy": enforce_policy_ver,
            "allow_external_judge": True,
        },
    )
    assert enf_resp.status_code == 202, enf_resp.text
    enf_tid = enf_resp.json()["data"]["task_id"]

    runner = h.container.build_llm_eval_runner(
        model_gateway=governed_gw,
        allow_external_judge=True,
    )
    snap = runner.run_task(enf_tid)
    assert snap is not None and snap.status == TaskStatus.SUCCEEDED

    rep = h.client.get(f"/api/v1/eval/llm-runs/{enf_tid}/report", headers=admin_headers).json()[
        "data"
    ]
    assert rep["gate_mode"] == GateMode.ENFORCE.value, rep
    assert rep["gate_status"] == GateStatus.PASS.value, rep
    assert rep["gate_verdict"] is not None, rep
    assert rep["gate_verdict"]["can_cutover"] is True, rep
    assert rep["items"][0]["judge_score"] == 1.0
    assert "WAVE3_JUDGE_DISABLED" not in rep["reasons"]
    assert "BLIND_JUDGE_EXECUTED" in rep["reasons"]

    with session_scope(h.container.session_factory) as session:
        run_row = session.get(LlmEvalRunModel, uuid.UUID(enf_tid))
        assert run_row is not None
        assert run_row.gate_status == GateStatus.PASS.value
        assert run_row.gate_policy["mode"] == GateMode.ENFORCE.value

    # 5. Cutover in container1 -> restart into fresh container2 -> rollback succeeds after restart!
    from apd.runtime.container import RuntimeContainer

    base_ver = h.container.quality_gate_service.get_active_version(ModelPurpose.EXTRACT)
    assert base_ver is not None
    cand_ver = DeploymentVersionRef(
        version_id=f"ver-cand-{suffix}",
        parser_version="local-cpu@1",
        prompt_version=prompt_ver,
        model_name=f"b1-enf-model-{suffix}",
        model_revision="rev-b1",
        rule_version="rules@1",
        purpose=ModelPurpose.EXTRACT,
        sensitivity_scope=SensitivityLevel.NON_SENSITIVE,
        rollbackable=True,
    )
    h.container.quality_gate_service.approve_cutover(
        CutoverApproval(
            approval_id=f"appr-b1-{suffix}",
            offline_report_task_id=enf_tid,
            approval_audit_id=f"audit-b1-{suffix}",
            approved_by=str(admin_uid),
            approved_at=datetime(2026, 12, 14, 11, 0, tzinfo=UTC),
            candidate_version=cand_ver,
            rollback_target=base_ver,
        )
    )
    assert h.container.quality_gate_service.get_active_version(ModelPurpose.EXTRACT) == cand_ver

    restarted_container = RuntimeContainer.build(
        runtime_settings=h.container.runtime_settings,
        storage_settings=h.container.storage_settings,
        auth_settings=h.container.auth_settings,
        engine=h.container.engine,
        minio_client=h.container.minio_client,
        redis_client=h.container.redis_client,
        owns_resources=False,
    )
    restarted_container.bootstrap(ensure_buckets=False)

    assert (
        restarted_container.quality_gate_service.get_active_version(ModelPurpose.EXTRACT)
        == cand_ver
    )
    approved_hist = {
        v.version_id
        for v in restarted_container.quality_gate_service.list_approved_versions(
            ModelPurpose.EXTRACT
        )
    }
    assert base_ver.version_id in approved_hist
    assert cand_ver.version_id in approved_hist

    rb_rec = restarted_container.quality_gate_service.execute_rollback(
        RollbackRequest(
            target_version=base_ver,
            from_version=cand_ver,
            trigger_source=RollbackTrigger.MANUAL_ADMIN,
            reason_code="POST_RESTART_ROLLBACK",
            approved_by=str(admin_uid),
            approval_audit_id=f"audit-rb-b1-{suffix}",
        )
    )
    assert rb_rec.restored_version == base_ver
    assert (
        restarted_container.quality_gate_service.get_active_version(ModelPurpose.EXTRACT)
        == base_ver
    )

    restarted_container2 = RuntimeContainer.build(
        runtime_settings=h.container.runtime_settings,
        storage_settings=h.container.storage_settings,
        auth_settings=h.container.auth_settings,
        engine=h.container.engine,
        minio_client=h.container.minio_client,
        redis_client=h.container.redis_client,
        owns_resources=False,
    )
    restarted_container2.bootstrap(ensure_buckets=False)
    assert (
        restarted_container2.quality_gate_service.get_active_version(ModelPurpose.EXTRACT)
        == base_ver
    )
    h.container.quality_gate_service.restore_from_db()
