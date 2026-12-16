"""End-to-end live PG/MinIO/Redis integration tests for Stage 1 P0-01~P0-07."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from apd.contracts import ConfirmationStatus, ErrorCode, RoleCode, SensitivityLevel
from apd.policy import RoleGrant
from apd.storage import session_scope
from apd.storage.models import EvalSampleModel
from tests.integration.conftest import (
    IntegrationHarness,
    make_fillable_template_pdf,
    make_text_pdf_bytes,
)


def _auth_hdr(h: IntegrationHarness, subject: str) -> dict[str, str]:
    return h.login_headers(subject)


def test_p0_01_02_03_operator_closed_loop_supplementation_and_application_refill(
    integration_harness: IntegrationHarness,
) -> None:
    """Verify P0-01, P0-02, and P0-03 end-to-end with live Postgres, MinIO, and Redis."""
    h = integration_harness
    suffix = uuid.uuid4().hex[:8]
    op_hdr = _auth_hdr(h, "user@local.dev")
    admin_hdr = _auth_hdr(h, "admin@local.dev")

    rev_subj = f"s1-rev-{suffix}@local.dev"
    h.seed_user(
        subject=rev_subj,
        display_name="Stage1 Reviewer",
        roles=[(RoleCode.REVIEWER, None, ["sensitive.download"])],
    )
    rev_hdr = _auth_hdr(h, rev_subj)

    # P0-01 + P0-04: local dev `user@local.dev` has sensitive.download & closed-loop caps.
    me_resp = h.client.get("/api/v1/auth/me", headers=op_hdr)
    assert me_resp.status_code == 200, me_resp.text
    me_data = me_resp.json()["data"]
    assert "sensitive.download" in me_data["extra_permissions"]
    assert me_data["has_org_scope"] is True
    caps = me_data["capabilities"]
    assert caps["can_fill"] is True
    assert caps["can_correct_profile"] is True
    assert caps["can_resolve_company"] is True
    assert caps["can_sensitive_download"] is True

    # Create company and an OPEN batch to verify P0-01 resolve-company & P0-03 GET /batches.
    comp_resp = h.client.post(
        "/api/v1/companies",
        headers={**op_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={"external_ref": f"s1-co-{suffix}", "display_name": f"Closed Loop {suffix} LLC"},
    )
    assert comp_resp.status_code == 201, comp_resp.text
    company_id = comp_resp.json()["data"]["company_id"]

    partial_bytes = b"Partial resume test doc"
    open_batch_resp = h.client.post(
        "/api/v1/batches",
        headers={**op_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "company_id": company_id,
            "sensitivity_level": SensitivityLevel.NON_SENSITIVE.value,
            "documents": [
                {
                    "client_ref": "resume-1",
                    "filename": "resume.txt",
                    "media_type": "text/plain",
                    "size_bytes": len(partial_bytes),
                    "part_count": 1,
                    "sha256": hashlib.sha256(partial_bytes).hexdigest(),
                }
            ],
        },
    )
    assert open_batch_resp.status_code == 201, open_batch_resp.text
    open_batch_id = open_batch_resp.json()["data"]["batch_id"]
    open_doc_id = open_batch_resp.json()["data"]["documents"][0]["doc_id"]

    # P0-03: GET /batches returns open batch with upload progress + filename for resumption.
    batches_list = h.client.get(
        f"/api/v1/batches?company_id={company_id}&status=OPEN",
        headers=op_hdr,
    )
    assert batches_list.status_code == 200, batches_list.text
    batch_items = batches_list.json()["data"]["items"]
    assert any(b["batch_id"] == open_batch_id for b in batch_items)
    open_item = next(b for b in batch_items if b["batch_id"] == open_batch_id)
    assert open_item["document_count"] == 1
    assert open_item["ready_document_count"] == 0
    assert open_item["uploaded_parts_count"] == 0
    assert open_item["total_parts_count"] == 1
    assert open_item["documents"][0]["doc_id"] == open_doc_id
    assert open_item["documents"][0]["filename"] == "resume.txt"

    # P0-03 security red line: ADMIN cannot list customer batches (403).
    assert h.client.get("/api/v1/batches", headers=admin_hdr).status_code == 403

    # Upload an unbound SENSITIVE batch, seal it, drain PARSE, then have OPERATOR rebind it (P0-01).
    legal_name = f"CLOSED LOOP {suffix} LLC"
    src_pdf = make_text_pdf_bytes(
        [
            f"Legal Name: {legal_name}\nState: CA\n"
            "Representative: Jane Doe\nRequested Service: Compliance\n"
        ]
    )
    unbound_batch_id, _ = h.upload_and_seal_batch(
        op_hdr,
        docs=[("source.pdf", "application/pdf", src_pdf)],
        sensitivity=SensitivityLevel.SENSITIVE,
        company_id=None,
    )
    h.drain_online_tasks()

    rebind_resp = h.client.post(
        f"/api/v1/batches/{unbound_batch_id}/resolve-company",
        headers={**op_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "action": "REBIND",
            "target_company_id": company_id,
            "binding_revision": 0,
            "reason": "OPERATOR_CLOSED_LOOP_BIND",
        },
    )
    assert rebind_resp.status_code == 200, rebind_resp.text
    assert rebind_resp.json()["data"]["company_id"] == company_id

    # Publish template: legal_name, address.registered.agent, application.requested_service.
    tpl_pdf = make_fillable_template_pdf(
        [
            ("f_legal_name", "Legal Name", True),
            ("f_agent", "Registered Agent", True),
            ("f_service", "Requested Service", True),
        ]
    )
    template_id, _ = h.create_and_publish_template(
        admin_hdr,
        template_key=f"s1-tpl-{suffix}",
        pdf_bytes=tpl_pdf,
        field_mappings={
            "f_legal_name": {
                "field_paths": ["company.legal_name"],
                "transform_id": "identity",
                "mapping_status": "APPROVED",
                "required": True,
            },
            "f_agent": {
                "field_paths": ["address.registered.agent"],
                "transform_id": "identity",
                "mapping_status": "APPROVED",
                "required": True,
            },
            "f_service": {
                "field_paths": ["application.requested_service"],
                "transform_id": "identity",
                "mapping_status": "APPROVED",
                "required": True,
            },
        },
    )

    # Trigger initial fill WITHOUT application.requested_service (RED alerts).
    fill_resp = h.client.post(
        "/api/v1/fill-tasks",
        headers={**op_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "batch_id": unbound_batch_id,
            "company_id": company_id,
            "template_id": template_id,
            "as_of_date": "2026-12-16",
        },
    )
    assert fill_resp.status_code == 202, fill_resp.text
    fill_task_1 = fill_resp.json()["data"]["task_id"]
    h.drain_online_tasks()

    detail_1 = h.client.get(f"/api/v1/fill-tasks/{fill_task_1}", headers=op_hdr)
    assert detail_1.status_code == 200, detail_1.text
    d1_json = detail_1.json()["data"]
    assert d1_json["status"] == "PARTIAL_SUCCESS"
    assert d1_json["has_red_alerts"] is True
    assert d1_json["batch_id"] == unbound_batch_id
    assert d1_json["application"] == {}
    pv1_id = d1_json["base_profile_version_id"]

    # P0-03: /tasks and /tasks/{task_id} populate batch_id, template_id, company_id, resource_id.
    task_snap = h.client.get(f"/api/v1/tasks/{fill_task_1}", headers=op_hdr)
    assert task_snap.status_code == 200, task_snap.text
    snap_data = task_snap.json()["data"]
    assert snap_data["company_id"] == company_id
    assert snap_data["batch_id"] == unbound_batch_id
    assert snap_data["template_id"] == template_id
    assert snap_data["resource_id"] == fill_task_1

    tasks_list = h.client.get(f"/api/v1/tasks?company_id={company_id}", headers=op_hdr)
    assert tasks_list.status_code == 200, tasks_list.text
    listed_fill = next(
        t for t in tasks_list.json()["data"]["items"] if t["task_id"] == fill_task_1
    )
    assert listed_fill["batch_id"] == unbound_batch_id
    assert listed_fill["template_id"] == template_id

    # Fetch doc_id & profile ETag.
    doc_id = h.client.get(f"/api/v1/batches/{unbound_batch_id}", headers=op_hdr).json()["data"][
        "documents"
    ][0]["doc_id"]
    prof_resp = h.client.get(f"/api/v1/companies/{company_id}/profile", headers=op_hdr)
    assert prof_resp.status_code == 200
    co_etag = prof_resp.headers["ETag"]
    fields_v1 = h.client.get(
        f"/api/v1/companies/{company_id}/profile-versions/{pv1_id}/fields?limit=50",
        headers=op_hdr,
    )
    assert fields_v1.status_code == 200
    existing_paths = {f["field_path"] for f in fields_v1.json()["data"]["items"]}
    assert existing_paths is not None
    assert "address.registered.agent" not in existing_paths

    # P0-02: Dynamic standard_path on profile corrections must be rejected (400).
    bad_dyn_corr = h.client.post(
        f"/api/v1/companies/{company_id}/corrections",
        headers={**op_hdr, "If-Match": co_etag, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "base_profile_version_id": pv1_id,
            "standard_path": "application.requested_service",
            "new_value": "Illegal",
            "reason": "SHOULD_FAIL",
            "evidence": [{"doc_id": doc_id, "page": 1, "evidence_snippet": "Requested Service"}],
        },
    )
    assert bad_dyn_corr.status_code == 400, bad_dyn_corr.text

    # P0-02 + P0-01: OPERATOR supplements un-extracted address.registered.agent by standard_path.
    supp_corr = h.client.post(
        f"/api/v1/companies/{company_id}/corrections",
        headers={**op_hdr, "If-Match": co_etag, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "base_profile_version_id": pv1_id,
            "standard_path": "address.registered.agent",
            "new_value": "Jane Doe",
            "reason": "SUPPLEMENT_MISSING_AGENT",
            "evidence": [
                {
                    "doc_id": doc_id,
                    "page": 1,
                    "evidence_snippet": "Representative: Jane Doe",
                }
            ],
        },
    )
    assert supp_corr.status_code == 201, supp_corr.text
    pv2_id = supp_corr.json()["data"]["profile_version_id"]
    assert "address.registered.agent" in supp_corr.json()["data"]["changed_paths"]

    fields_v2 = h.client.get(
        f"/api/v1/companies/{company_id}/profile-versions/{pv2_id}/fields?limit=50",
        headers=op_hdr,
    )
    assert fields_v2.status_code == 200
    agent_field = next(
        f
        for f in fields_v2.json()["data"]["items"]
        if f["field_path"] == "address.registered.agent"
    )
    assert agent_field["confirmation_status"] == ConfirmationStatus.HUMAN_CONFIRMED.value
    assert agent_field["normalized_value"] == "Jane Doe"
    assert agent_field["confidence_score"] == 0.95

    # P0-02: PATCH /fill-tasks/{task_id}/application supplies application.requested_service.
    app_patch = h.client.patch(
        f"/api/v1/fill-tasks/{fill_task_1}/application",
        headers={**op_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "use_latest_profile": True,
            "application": {
                "application.requested_service": {
                    "value": "Annual Compliance Filing",
                    "evidence": [
                        {
                            "doc_id": doc_id,
                            "page": 1,
                            "evidence_snippet": "Requested Service: Compliance",
                        }
                    ],
                }
            },
        },
    )
    assert app_patch.status_code == 202, app_patch.text
    fill_task_2 = app_patch.json()["data"]["task_id"]
    assert app_patch.json()["data"]["base_profile_version_id"] == pv2_id
    assert app_patch.json()["data"]["application_keys"] == ["application.requested_service"]
    h.drain_online_tasks()

    detail_2 = h.client.get(f"/api/v1/fill-tasks/{fill_task_2}", headers=op_hdr)
    assert detail_2.status_code == 200, detail_2.text
    d2_json = detail_2.json()["data"]
    report_2 = h.client.get(f"/api/v1/fill-tasks/{fill_task_2}/report", headers=op_hdr)
    assert d2_json["status"] == "SUCCEEDED", f"detail={d2_json}\nreport={report_2.text}"
    assert d2_json["has_red_alerts"] is False
    assert d2_json["pdf_available"] is True
    assert d2_json["application"]["application.requested_service"]["value"] == (
        "Annual Compliance Filing"
    )

    # P0-01: Seeded OPERATOR can download SENSITIVE PDF directly; REVIEWER can also trigger refill.
    dl_issue = h.client.post(
        f"/api/v1/fill-tasks/{fill_task_2}/download",
        headers={**op_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={"purpose": "CLOSED_LOOP_DELIVERY"},
    )
    assert dl_issue.status_code == 200, dl_issue.text
    dl_stream = h.client.get(dl_issue.json()["data"]["url"], headers=op_hdr)
    assert dl_stream.status_code == 200
    assert dl_stream.content.startswith(b"%PDF-")

    rev_refill = h.client.post(
        "/api/v1/fill-tasks",
        headers={**rev_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "company_id": company_id,
            "base_profile_version_id": pv2_id,
            "template_id": template_id,
            "as_of_date": "2026-12-16",
            "application": {
                "application.requested_service": {
                    "value": "Reviewer Refill",
                    "evidence": [],
                }
            },
        },
    )
    assert rev_refill.status_code == 202, rev_refill.text


def test_p0_04_05_admin_user_grants_and_org_scope_constraints(
    integration_harness: IntegrationHarness,
) -> None:
    """Verify P0-04 user/grant APIs and P0-05 no scoped ADMIN + org-level OPERATOR/REVIEWER."""
    h = integration_harness
    suffix = uuid.uuid4().hex[:8]
    admin_hdr = _auth_hdr(h, "admin@local.dev")
    op_hdr = _auth_hdr(h, "user@local.dev")

    # Seed another org operator, a target user, and a company.
    comp_resp = h.client.post(
        "/api/v1/companies",
        headers={**op_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={"external_ref": f"p05-co-{suffix}", "display_name": f"Org Scope {suffix}"},
    )
    assert comp_resp.status_code == 201
    comp_id = comp_resp.json()["data"]["company_id"]

    org_op2_subj = f"p05-op2-{suffix}@local.dev"
    h.seed_user(
        subject=org_op2_subj,
        display_name="Second Org Operator",
        roles=[(RoleCode.OPERATOR, None, [])],
    )
    org_op2_hdr = _auth_hdr(h, org_op2_subj)

    org_rev_subj = f"p05-rev-{suffix}@local.dev"
    h.seed_user(
        subject=org_rev_subj,
        display_name="Org Reviewer",
        roles=[(RoleCode.REVIEWER, None, [])],
    )
    org_rev_hdr = _auth_hdr(h, org_rev_subj)

    target_subj = f"p04-target-{suffix}@local.dev"
    target_user = h.seed_user(
        subject=target_subj,
        display_name="Target Grant User",
        roles=[],
    )

    # P0-05: Creating company-scoped ADMIN must be rejected (400 REQ_INVALID).
    bad_admin_grant = h.client.post(
        f"/api/v1/users/{target_user.id}/roles",
        headers={**admin_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={"code": "ADMIN", "company_id": comp_id, "permissions": []},
    )
    assert bad_admin_grant.status_code == 400, bad_admin_grant.text
    assert bad_admin_grant.json()["code"] == ErrorCode.REQ_INVALID.value

    # P0-05: ORG-level OPERATOR and ORG-level REVIEWER can read org companies and batches.
    batch_id, _ = h.upload_and_seal_batch(
        op_hdr,
        docs=[(f"p05-{suffix}.txt", "text/plain", b"Org visible batch text\n")],
        sensitivity=SensitivityLevel.NON_SENSITIVE,
        company_id=comp_id,
    )
    h.drain_online_tasks()
    for role_hdr in (org_op2_hdr, org_rev_hdr):
        co_list = h.client.get("/api/v1/companies", headers=role_hdr)
        assert co_list.status_code == 200
        assert any(c["company_id"] == comp_id for c in co_list.json()["data"]["items"])
        b_list = h.client.get("/api/v1/batches", headers=role_hdr)
        assert b_list.status_code == 200
        assert any(b["batch_id"] == batch_id for b in b_list.json()["data"]["items"])

    # P0-04: Non-ADMIN cannot list users or grants.
    assert h.client.get("/api/v1/users", headers=op_hdr).status_code == 403
    assert h.client.get("/api/v1/role-grants", headers=op_hdr).status_code == 403

    # Grant REVIEWER, then PATCH to add sensitive.download + batch:<id> + expires_at.
    grant_resp = h.client.post(
        f"/api/v1/users/{target_user.id}/roles",
        headers={**admin_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={"code": "REVIEWER", "company_id": None, "permissions": []},
    )
    assert grant_resp.status_code == 201, grant_resp.text
    grant_id = grant_resp.json()["data"]["grant_id"]

    future_exp = (datetime.now(UTC) + timedelta(days=7)).isoformat()
    patch_resp = h.client.patch(
        f"/api/v1/users/{target_user.id}/roles/{grant_id}",
        headers={**admin_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "permissions": ["sensitive.download", f"batch:{batch_id}"],
            "expires_at": future_exp,
        },
    )
    assert patch_resp.status_code == 200, patch_resp.text
    p_data = patch_resp.json()["data"]
    assert p_data["extra_permissions"] == ["sensitive.download"]
    assert p_data["batch_ids"] == [batch_id]
    assert p_data["expires_at"] is not None

    # Admin reads GET /users & GET /role-grants.
    users_resp = h.client.get(f"/api/v1/users?subject={target_subj}", headers=admin_hdr)
    assert users_resp.status_code == 200
    u_items = users_resp.json()["data"]["items"]
    assert len(u_items) == 1
    assert u_items[0]["active_grants"][0]["grant_id"] == grant_id

    grants_resp = h.client.get(
        f"/api/v1/role-grants?user_id={target_user.id}&active_only=true",
        headers=admin_hdr,
    )
    assert grants_resp.status_code == 200
    g_items = grants_resp.json()["data"]["items"]
    assert len(g_items) == 1
    assert g_items[0]["extra_permissions"] == ["sensitive.download"]
    assert g_items[0]["batch_ids"] == [batch_id]

    # Target user sees updated grants, extra_permissions, batch_ids, and capabilities in /auth/me.
    target_hdr = _auth_hdr(h, target_subj)
    target_me = h.client.get("/api/v1/auth/me", headers=target_hdr).json()["data"]
    assert target_me["extra_permissions"] == ["sensitive.download"]
    assert target_me["batch_ids"] == [batch_id]
    assert target_me["has_org_scope"] is False
    assert target_me["capabilities"]["can_sensitive_download"] is True
    assert target_me["capabilities"]["can_review_redacted_copy"] is True


def test_p0_06_07_release_queue_redacted_copy_and_reject_recovery(
    integration_harness: IntegrationHarness,
) -> None:
    """Verify P0-06 release queue + redacted_file upload and P0-07 REJECT sample recovery."""
    h = integration_harness
    suffix = uuid.uuid4().hex[:8]
    admin_hdr = _auth_hdr(h, "admin@local.dev")
    op_hdr = _auth_hdr(h, "user@local.dev")

    rev_subj = f"p06-rev-{suffix}@local.dev"
    h.seed_user(
        subject=rev_subj,
        display_name="Release Queue Reviewer",
        roles=[(RoleCode.REVIEWER, None, [])],
    )
    rev_hdr = _auth_hdr(h, rev_subj)

    # Seed a SENSITIVE source batch and a NON_SENSITIVE source batch.
    comp_id = h.client.post(
        "/api/v1/companies",
        headers={**op_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={"external_ref": f"p06-co-{suffix}", "display_name": f"Eval Co {suffix}"},
    ).json()["data"]["company_id"]

    sens_batch_id, _ = h.upload_and_seal_batch(
        op_hdr,
        docs=[
            (
                f"sens-{suffix}.pdf",
                "application/pdf",
                make_text_pdf_bytes(["Sensitive content"]),
            )
        ],
        sensitivity=SensitivityLevel.SENSITIVE,
        company_id=comp_id,
    )
    nonsens_batch_id, _ = h.upload_and_seal_batch(
        op_hdr,
        docs=[(f"ns-{suffix}.txt", "text/plain", b"Non sensitive sanitized source\n")],
        sensitivity=SensitivityLevel.NON_SENSITIVE,
        company_id=comp_id,
    )
    h.drain_online_tasks()

    ds_resp = h.client.post(
        "/api/v1/eval/datasets",
        headers={**admin_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={"dataset_key": f"p06-ds-{suffix}", "kind": "GOLDEN"},
    )
    assert ds_resp.status_code == 201
    ds_id = ds_resp.json()["data"]["dataset_id"]

    gold_payload = json.dumps(
        {
            "fields": {"company.legal_name": f"Eval Co {suffix}"},
            "expected_nulls": [],
            "allowed_evidence": {},
        }
    ).encode("utf-8")

    # ADMIN cannot read raw SENSITIVE customer batch -> 403 AUTH_FORBIDDEN.
    assert (
        h.client.post(
            f"/api/v1/eval/datasets/{ds_id}/samples",
            headers={**admin_hdr, "Idempotency-Key": str(uuid.uuid4())},
            data={
                "metadata": json.dumps(
                    {
                        "sample_ref": f"admin-raw-{suffix}",
                        "batch_id": sens_batch_id,
                        "split": "HOLDOUT",
                        "redacted_copy": True,
                    }
                )
            },
            files={"gold": ("gold.json", gold_payload, "application/json")},
        ).status_code
        == 403
    )

    # Even for a user with both OPERATOR + ADMIN(EVAL_MANAGE), marking raw SENSITIVE batch
    # as redacted_copy without uploading a redacted_file is rejected -> 422 EVAL_DATASET_INVALID.
    dual_subj = f"p06-dual-{suffix}@local.dev"
    h.seed_user(
        subject=dual_subj,
        display_name="Dual Operator Eval",
        roles=[(RoleCode.OPERATOR, None, []), (RoleCode.ADMIN, None, [])],
    )
    dual_hdr = _auth_hdr(h, dual_subj)
    bad_raw = h.client.post(
        f"/api/v1/eval/datasets/{ds_id}/samples",
        headers={**dual_hdr, "Idempotency-Key": str(uuid.uuid4())},
        data={
            "metadata": json.dumps(
                {
                    "sample_ref": f"bad-raw-{suffix}",
                    "batch_id": sens_batch_id,
                    "split": "HOLDOUT",
                    "redacted_copy": True,
                }
            )
        },
        files={"gold": ("gold.json", gold_payload, "application/json")},
    )
    assert bad_raw.status_code == 422, bad_raw.text

    # P0-06: Upload sample 1 with redacted_file + gold JSON.
    redacted_pdf_v1 = make_text_pdf_bytes([f"Redacted Sample v1 {suffix}"])
    s1_resp = h.client.post(
        f"/api/v1/eval/datasets/{ds_id}/samples",
        headers={**admin_hdr, "Idempotency-Key": str(uuid.uuid4())},
        data={
            "metadata": json.dumps(
                {
                    "sample_ref": f"redacted-1-{suffix}",
                    "split": "HOLDOUT",
                    "redacted_copy": True,
                }
            )
        },
        files={
            "redacted_file": ("redacted_v1.pdf", redacted_pdf_v1, "application/pdf"),
            "gold": ("gold.json", gold_payload, "application/json"),
        },
    )
    assert s1_resp.status_code == 201, s1_resp.text
    s1_id = s1_resp.json()["data"]["sample_id"]
    assert s1_resp.json()["data"]["redacted_copy"] is True
    assert s1_resp.json()["data"]["release_status"] == "PENDING"

    # P0-06: Add sample 2 from NON_SENSITIVE batch without tag, then PATCH redacted_copy=true.
    s2_resp = h.client.post(
        f"/api/v1/eval/datasets/{ds_id}/samples",
        headers={**admin_hdr, "Idempotency-Key": str(uuid.uuid4())},
        data={
            "metadata": json.dumps(
                {
                    "sample_ref": f"redacted-2-{suffix}",
                    "batch_id": nonsens_batch_id,
                    "split": "HOLDOUT",
                }
            )
        },
        files={"gold": ("gold.json", gold_payload, "application/json")},
    )
    assert s2_resp.status_code == 201, s2_resp.text
    s2_id = s2_resp.json()["data"]["sample_id"]

    patch_s2 = h.client.patch(
        f"/api/v1/eval/datasets/{ds_id}/samples/{s2_id}",
        headers={**admin_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={"redacted_copy": True, "tags": {"sanitized_by": "admin"}},
    )
    assert patch_s2.status_code == 200, patch_s2.text
    assert patch_s2.json()["data"]["redacted_copy"] is True
    assert patch_s2.json()["data"]["release_status"] == "PENDING"

    # P0-06: ADMIN cannot read release queue (403); REVIEWER can read PENDING release queue.
    assert h.client.get("/api/v1/eval/release-queue", headers=admin_hdr).status_code == 403
    queue_resp = h.client.get(
        f"/api/v1/eval/release-queue?dataset_id={ds_id}&status=PENDING",
        headers=rev_hdr,
    )
    assert queue_resp.status_code == 200, queue_resp.text
    q_items = queue_resp.json()["data"]["items"]
    assert {q["sample_id"] for q in q_items} == {s1_id, s2_id}
    assert all(q["can_review"] is True for q in q_items)

    # Reject s1 -> freeze fails 422.
    rej_s1 = h.client.post(
        f"/api/v1/eval/datasets/{ds_id}/samples/{s1_id}/release",
        headers={**rev_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={"decision": "REJECT", "reason": "PII_RESIDUE_FOUND"},
    )
    assert rej_s1.status_code == 200, rej_s1.text

    freeze_blocked = h.client.post(
        f"/api/v1/eval/datasets/{ds_id}/freeze",
        headers={**admin_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={},
    )
    assert freeze_blocked.status_code == 422, freeze_blocked.text

    # P0-07 Flow A: Replace rejected s1 via PUT (resets release_decision/audit to PENDING).
    redacted_pdf_v2 = make_text_pdf_bytes([f"Redacted Sample v2 Clean {suffix}"])
    put_s1 = h.client.put(
        f"/api/v1/eval/datasets/{ds_id}/samples/{s1_id}",
        headers={**admin_hdr, "Idempotency-Key": str(uuid.uuid4())},
        data={
            "metadata": json.dumps(
                {
                    "sample_ref": f"redacted-1-{suffix}",
                    "split": "HOLDOUT",
                    "redacted_copy": True,
                }
            )
        },
        files={
            "redacted_file": ("redacted_v2.pdf", redacted_pdf_v2, "application/pdf"),
            "gold": ("gold.json", gold_payload, "application/json"),
        },
    )
    assert put_s1.status_code == 200, put_s1.text
    assert put_s1.json()["data"]["release_status"] == "PENDING"

    # Approve s1, reject s2, then DELETE rejected s2 (P0-07 Flow B).
    app_s1 = h.client.post(
        f"/api/v1/eval/datasets/{ds_id}/samples/{s1_id}/release",
        headers={**rev_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={"decision": "APPROVE", "reason": "CLEAN_AFTER_REPLACE"},
    )
    assert app_s1.status_code == 200, app_s1.text

    rej_s2 = h.client.post(
        f"/api/v1/eval/datasets/{ds_id}/samples/{s2_id}/release",
        headers={**rev_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={"decision": "REJECT", "reason": "DROP_NOISY_SAMPLE"},
    )
    assert rej_s2.status_code == 200, rej_s2.text

    del_s2 = h.client.delete(
        f"/api/v1/eval/datasets/{ds_id}/samples/{s2_id}",
        headers={**admin_hdr, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert del_s2.status_code == 200, del_s2.text
    assert del_s2.json()["data"]["deleted"] is True
    assert del_s2.json()["data"]["previous_release_decision"] == "REJECT"

    with session_scope(h.container.session_factory) as session:
        assert session.get(EvalSampleModel, uuid.UUID(s2_id)) is None

    # Freeze succeeds now that rejected sample was replaced/removed!
    freeze_ok = h.client.post(
        f"/api/v1/eval/datasets/{ds_id}/freeze",
        headers={**admin_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={"expected_sample_count": 1},
    )
    assert freeze_ok.status_code == 200, freeze_ok.text
    assert freeze_ok.json()["data"]["status"] == "FROZEN"

    # Frozen dataset forbids PATCH / PUT / DELETE (409 TASK_STATE_CONFLICT).
    assert (
        h.client.patch(
            f"/api/v1/eval/datasets/{ds_id}/samples/{s1_id}",
            headers={**admin_hdr, "Idempotency-Key": str(uuid.uuid4())},
            json={"tags": {"after_freeze": True}},
        ).status_code
        == 409
    )
    assert (
        h.client.delete(
            f"/api/v1/eval/datasets/{ds_id}/samples/{s1_id}",
            headers={**admin_hdr, "Idempotency-Key": str(uuid.uuid4())},
        ).status_code
        == 409
    )


def test_p0_05_role_grant_rejects_company_scoped_admin_at_contract_layer() -> None:
    """Verify RoleGrant contract refuses non-null company_id when role=ADMIN."""
    with pytest.raises(ValueError, match="ADMIN"):
        RoleGrant(grant_id="g-bad", role=RoleCode.ADMIN, company_id="comp-1")


def test_concurrent_preview_audit_and_profile_correction_no_deadlock(
    integration_harness: IntegrationHarness,
) -> None:
    """Preview audit append and company correction must not deadlock."""
    from concurrent.futures import ThreadPoolExecutor

    h = integration_harness
    suffix = uuid.uuid4().hex[:8]
    op_hdr = _auth_hdr(h, "user@local.dev")
    admin_hdr = _auth_hdr(h, "admin@local.dev")

    comp_resp = h.client.post(
        "/api/v1/companies",
        headers={**op_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={"external_ref": f"deadlock-{suffix}", "display_name": f"Deadlock Free {suffix} LLC"},
    )
    assert comp_resp.status_code == 201, comp_resp.text
    company_id = comp_resp.json()["data"]["company_id"]

    src_pdf = make_text_pdf_bytes(
        [f"Legal Name: DEADLOCK FREE {suffix} LLC\nState: CA\nAgent: PAT JONES\n"]
    )
    batch_id, docs_meta = h.upload_and_seal_batch(
        op_hdr,
        docs=[("source.pdf", "application/pdf", src_pdf)],
        sensitivity=SensitivityLevel.SENSITIVE,
        company_id=company_id,
    )
    doc_id = docs_meta[0]["doc_id"]
    h.drain_online_tasks()

    tpl_pdf = make_fillable_template_pdf([("f_legal_name", "Legal Name", True)])
    template_id, _ = h.create_and_publish_template(
        admin_hdr,
        template_key=f"deadlock-tpl-{suffix}",
        pdf_bytes=tpl_pdf,
        field_mappings={
            "f_legal_name": {
                "field_paths": ["company.legal_name"],
                "transform_id": "identity",
                "mapping_status": "APPROVED",
                "required": True,
            },
        },
    )
    fill_resp = h.client.post(
        "/api/v1/fill-tasks",
        headers={**op_hdr, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "batch_id": batch_id,
            "company_id": company_id,
            "template_id": template_id,
            "as_of_date": "2026-12-16",
        },
    )
    assert fill_resp.status_code == 202, fill_resp.text
    h.drain_online_tasks()

    prof_resp = h.client.get(f"/api/v1/companies/{company_id}/profile", headers=op_hdr)
    assert prof_resp.status_code == 200, prof_resp.text
    prof_ver_id = prof_resp.json()["data"]["profile_version_id"]
    etag = prof_resp.headers["ETag"]

    def _preview_call() -> int:
        r = h.client.get(f"/api/v1/documents/{doc_id}/preview/pages/1", headers=op_hdr)
        return r.status_code

    def _correct_call() -> int:
        r = h.client.post(
            f"/api/v1/companies/{company_id}/corrections",
            headers={**op_hdr, "Idempotency-Key": str(uuid.uuid4()), "If-Match": etag},
            json={
                "base_profile_version_id": prof_ver_id,
                "standard_path": "address.registered.agent",
                "new_value": "PAT JONES",
                "reason": "CONCURRENT_REGRESSION_CHECK",
                "evidence": [{"doc_id": doc_id, "page": 1, "evidence_snippet": "PAT JONES"}],
            },
        )
        return r.status_code

    with ThreadPoolExecutor(max_workers=4) as pool:
        f_prev = [pool.submit(_preview_call) for _ in range(3)]
        f_corr = pool.submit(_correct_call)
        prev_codes = [f.result() for f in f_prev]
        corr_code = f_corr.result()

    assert all(code == 200 for code in prev_codes), prev_codes
    assert corr_code == 201, corr_code
