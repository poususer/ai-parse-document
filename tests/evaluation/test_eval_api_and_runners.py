"""Wave 2 live PG/MinIO/Redis tests for all 16 API §5 routes, gold_pdf benchmark & 3D LLM."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import httpx
import pymupdf
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from apd.auth import AuthContainer, AuthSettings, LocalIntranetIdentityStore
from apd.contracts import (
    AlertLevel,
    BatchStatus,
    DocumentUploadStatus,
    ErrorCode,
    EvalDatasetStatus,
    EvidenceRef,
    ExtractedFieldCandidate,
    FillFieldPlan,
    FillPlan,
    GateMode,
    GateStatus,
    LlmEvalMode,
    MappingStatus,
    MaskingMode,
    ModelBudget,
    ModelPurpose,
    ModelRequest,
    ModelResult,
    ModelUsage,
    ObjectPurpose,
    ParseIR,
    ParseRequest,
    ParseRoute,
    ProvenanceInput,
    RoleCode,
    SensitivityLevel,
    SourceRef,
    StorageBucket,
    TaskStatus,
    TemplateMode,
    TemplateSource,
    TemplateStatus,
    ValueSourceTier,
)
from apd.evaluation import (
    EvaluationContainer,
    LlmEvalRunner,
    OnlineEvalScorer,
    ParserEvalRunner,
    create_evaluation_app,
)
from apd.gateway import (
    GovernedModelGateway,
    HttpModelTransport,
    InMemoryPromptRegistry,
    PromptDefinition,
)
from apd.parser_proxy import ParserProxyService, ParserProxySettings, create_parser_proxy_app
from apd.parsing import LocalParserAdapter, ProxyExternalParserAdapter
from apd.pdf import LocalPdfEngine
from apd.storage import (
    MinioObjectStore,
    OutboxDispatcher,
    PostgresTaskStore,
    RedisCoordinationStore,
    SeedRepository,
    StorageSettings,
    build_case_input_source_key,
    build_template_source_key,
    hex_to_bytes32,
    session_scope,
    sha256_hex,
)
from apd.storage.models import (
    CompanyModel,
    CompanyProfileVersionModel,
    DocumentModel,
    FieldDefinitionModel,
    FormTemplateModel,
    TaskEventModel,
    TemplateFieldModel,
    TemplateMappingModel,
    UploadBatchModel,
    UserRoleModel,
)
from apd.templates import LocalTemplateRegistry

pytestmark = pytest.mark.wave2


def _make_pdf_bytes(lines: list[str]) -> bytes:
    doc: Any = pymupdf.open()
    try:
        page: Any = doc.new_page(width=612, height=792)
        page.insert_text((54, 72), "\n".join(lines), fontsize=10)
        return bytes(doc.tobytes())
    finally:
        doc.close()


def _seed_sealed_batch(
    *,
    session_factory: sessionmaker[Session],
    object_store: MinioObjectStore,
    uploaded_by: uuid.UUID,
    company_id: uuid.UUID | None,
    sensitivity: SensitivityLevel,
    raw_bytes: bytes,
    filename: str = "synthetic_doc.pdf",
    media_type: str = "application/pdf",
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    batch_uuid = uuid.uuid4()
    doc_uuid = uuid.uuid4()
    obj_uuid = uuid.uuid4()
    digest_hex = sha256_hex(raw_bytes)
    comp_str = str(company_id) if company_id else None

    stored_ref = object_store.put_verified(
        SourceRef(
            object_id=str(obj_uuid),
            version_id="v1",
            sha256=digest_hex,
            media_type=media_type,
            sensitivity_level=sensitivity,
            doc_id=str(doc_uuid),
            batch_id=str(batch_uuid),
            company_id=comp_str,
            size_bytes=len(raw_bytes),
        ),
        raw_bytes,
        expected_sha256=digest_hex,
        bucket=StorageBucket.CASE_INPUT,
        object_key=build_case_input_source_key(
            company_id=comp_str,
            batch_id=str(batch_uuid),
            doc_id=str(doc_uuid),
            sha256=digest_hex,
        ),
        purpose=ObjectPurpose.SOURCE,
    )

    now = datetime.now(UTC)
    with session_scope(session_factory) as session:
        session.add(
            UploadBatchModel(
                id=batch_uuid,
                company_id=company_id,
                uploaded_by=uploaded_by,
                binding_revision=0,
                resolution={"method": "PENDING", "alert_level": None},
                sensitivity_level=sensitivity.value,
                status=BatchStatus.SEALED.value,
                manifest_hash=hex_to_bytes32(digest_hex),
                sealed_at=now,
                expires_at=now.replace(year=now.year + 1),
            )
        )
        session.flush()
        session.add(
            DocumentModel(
                id=doc_uuid,
                batch_id=batch_uuid,
                client_ref="doc-1",
                filename_enc=filename.encode("utf-8"),
                media_type=media_type,
                size_bytes=len(raw_bytes),
                sha256=hex_to_bytes32(digest_hex),
                object_id=uuid.UUID(stored_ref.object_id),
                upload_status=DocumentUploadStatus.READY.value,
                part_count=1,
            )
        )
    return batch_uuid, doc_uuid, uuid.UUID(stored_ref.object_id)


def _seed_published_customs_template(
    *,
    session_factory: sessionmaker[Session],
    object_store: MinioObjectStore,
    blank_bytes: bytes,
    created_by: uuid.UUID,
) -> tuple[uuid.UUID, Any, dict[str, str]]:
    """Persist published Customs Bond template + field defs in PG; return path->field_id."""
    tpl_uuid = uuid.uuid4()
    obj_uuid = uuid.uuid4()
    digest_hex = sha256_hex(blank_bytes)
    stored_ref = object_store.put_verified(
        SourceRef(
            object_id=str(obj_uuid),
            version_id="v1",
            sha256=digest_hex,
            media_type="application/pdf",
            sensitivity_level=SensitivityLevel.NON_SENSITIVE,
            size_bytes=len(blank_bytes),
        ),
        blank_bytes,
        expected_sha256=digest_hex,
        bucket=StorageBucket.TEMPLATE_ASSETS,
        object_key=build_template_source_key(template_id=str(tpl_uuid), sha256=digest_hex),
        purpose=ObjectPurpose.TEMPLATE_SOURCE,
    )
    tpl_source = TemplateSource(
        template_id=str(tpl_uuid),
        template_key=f"customs-bond-eval-{uuid.uuid4().hex[:8]}",
        version_no=1,
        source_ref=stored_ref,
    )
    schema = LocalTemplateRegistry(object_store).inspect(tpl_source)
    path_to_fid: dict[str, str] = {}

    with session_scope(session_factory) as session:
        seed = SeedRepository()
        seed.ensure_rule_set(
            session,
            rule_version="rules@eval-1",
            definitions={"cbp_importer_suffix": "00"},
            approved_by=created_by,
            published_at=datetime.now(UTC),
        )
        session.add(
            FormTemplateModel(
                id=tpl_uuid,
                template_key=tpl_source.template_key,
                version_no=1,
                object_id=uuid.UUID(stored_ref.object_id),
                mode=TemplateMode.ACROFORM.value,
                status=TemplateStatus.PUBLISHED.value,
                page_count=schema.page_count,
                schema_version="profile.v1",
                rule_version="rules@eval-1",
                mapping_hash=hex_to_bytes32(digest_hex),
                created_by=created_by,
                published_at=datetime.now(UTC),
                revision=1,
            )
        )
        session.flush()

        defs_by_path: dict[str, FieldDefinitionModel] = {}
        for fspec in schema.fields:
            tf_row = TemplateFieldModel(
                template_id=tpl_uuid,
                field_id=fspec.field_id,
                ft=fspec.ft,
                tu=fspec.tu,
                page=fspec.page,
                rect=list(fspec.rect),
                widgets=[w.model_dump(mode="json") for w in fspec.widgets],
                required=fspec.required,
                constraints=dict(fspec.constraints),
                default_rule=(
                    fspec.default_rule.model_dump(mode="json") if fspec.default_rule else None
                ),
                mapping_status=(
                    MappingStatus.APPROVED.value
                    if fspec.mappings
                    else MappingStatus.UNMAPPED.value
                ),
            )
            session.add(tf_row)
            session.flush()

            for mapping in fspec.mappings:
                if mapping.field_path is None:
                    continue
                if mapping.field_path not in path_to_fid and len(fspec.mappings) == 1:
                    path_to_fid[mapping.field_path] = fspec.field_id
                fdef = defs_by_path.get(mapping.field_path)
                if fdef is None:
                    fdef = session.execute(
                        sa.select(FieldDefinitionModel).where(
                            FieldDefinitionModel.schema_version == "profile.v1",
                            FieldDefinitionModel.field_path == mapping.field_path,
                        )
                    ).scalar_one_or_none()
                if fdef is None:
                    fdef = FieldDefinitionModel(
                        schema_version="profile.v1",
                        field_path=mapping.field_path,
                        value_type="string",
                        scope="COMPANY",
                        constraints={},
                    )
                    session.add(fdef)
                    session.flush()
                defs_by_path[mapping.field_path] = fdef

                session.add(
                    TemplateMappingModel(
                        template_field_id=tf_row.id,
                        definition_id=fdef.id,
                        position=mapping.position,
                        transform_id=mapping.transform_id,
                        parameters=dict(mapping.parameters),
                        mapping_source=mapping.mapping_source,
                        confidence=(
                            Decimal(str(mapping.confidence))
                            if mapping.confidence is not None
                            else None
                        ),
                    )
                )

    return tpl_uuid, tpl_source, path_to_fid


@pytest.fixture
def eval_harness(
    pg_session_factory: sessionmaker[Session],
    minio_object_store: MinioObjectStore,
    redis_store: RedisCoordinationStore,
    storage_settings: StorageSettings,
) -> dict[str, Any]:
    dispatched: list[tuple[str, str]] = []
    auth_settings = AuthSettings(
        jwt_secret="-".join(
            ("eval", "test", "jwt", "secret", "at", "least", "32", "bytes", "long")
        ),
        cookie_secure=True,
    )
    directory = LocalIntranetIdentityStore()
    auth_container = AuthContainer.build(
        session_factory=pg_session_factory,
        auth_settings=auth_settings,
        storage_settings=storage_settings,
        identity_verifier=directory,
        redis_store=redis_store,
    )

    suffix = uuid.uuid4().hex[:8]
    with session_scope(pg_session_factory) as session:
        seed = SeedRepository()
        roles = seed.ensure_default_roles(session)

        comp_a = CompanyModel(
            external_ref=f"eval-comp-a-{suffix}",
            display_name=f"Eval Synthetic Co A {suffix}",
        )
        comp_b = CompanyModel(
            external_ref=f"eval-comp-b-{suffix}",
            display_name=f"Eval Synthetic Co B {suffix}",
        )
        session.add_all([comp_a, comp_b])
        session.flush()

        admin_plain = seed.ensure_user(
            session,
            subject=f"eval-admin-plain-{suffix}@local.dev",
            display_name="Plain Admin",
        )
        admin_trace = seed.ensure_user(
            session,
            subject=f"eval-admin-trace-{suffix}@local.dev",
            display_name="Trace Admin",
        )
        reviewer_indep = seed.ensure_user(
            session,
            subject=f"eval-reviewer-{suffix}@local.dev",
            display_name="Independent Reviewer",
        )
        operator_user = seed.ensure_user(
            session,
            subject=f"eval-operator-{suffix}@local.dev",
            display_name="Eval Operator",
        )

        # Plain admin: ADMIN role only (no company read, no eval.trace.read)
        session.add(
            UserRoleModel(
                user_id=admin_plain.id,
                role_id=roles[RoleCode.ADMIN].id,
                company_id=None,
                permissions=[],
            )
        )
        # Trace admin: ADMIN with eval.trace.read + COMPANY_DATA_READ on comp_a (not comp_b)
        session.add(
            UserRoleModel(
                user_id=admin_trace.id,
                role_id=roles[RoleCode.ADMIN].id,
                company_id=None,
                permissions=["eval.trace.read"],
            )
        )
        session.add(
            UserRoleModel(
                user_id=admin_trace.id,
                role_id=roles[RoleCode.OPERATOR].id,
                company_id=comp_a.id,
                permissions=[],
            )
        )
        # Reviewer who also has ADMIN role (to test self-review rejection when author == reviewer)
        session.add(
            UserRoleModel(
                user_id=reviewer_indep.id,
                role_id=roles[RoleCode.REVIEWER].id,
                company_id=None,
                permissions=[],
            )
        )
        session.add(
            UserRoleModel(
                user_id=reviewer_indep.id,
                role_id=roles[RoleCode.ADMIN].id,
                company_id=None,
                permissions=[],
            )
        )
        # Plain operator on comp_a
        session.add(
            UserRoleModel(
                user_id=operator_user.id,
                role_id=roles[RoleCode.OPERATOR].id,
                company_id=comp_a.id,
                permissions=[],
            )
        )
        session.flush()

        comp_a_id = comp_a.id
        comp_b_id = comp_b.id
        admin_plain_id = admin_plain.id
        admin_trace_id = admin_trace.id
        reviewer_id = reviewer_indep.id
        operator_id = operator_user.id

    task_store = PostgresTaskStore(pg_session_factory, default_created_by=admin_plain_id)
    dispatcher = OutboxDispatcher(
        task_store,
        redis_store,
        lambda q, tid: dispatched.append((q, tid)),
    )
    eval_container = EvaluationContainer.build(
        session_factory=pg_session_factory,
        object_store=minio_object_store,
        auth_container=auth_container,
        redis_store=redis_store,
        task_store=task_store,
        outbox_dispatcher=dispatcher,
        external_parser_versions={"external-http@1"},
    )
    app = create_evaluation_app(eval_container)

    def _headers(user_id: uuid.UUID, idem: str | None = None) -> dict[str, str]:
        tok, _ = auth_container.jwt_service.issue_access_token(
            user_id=str(user_id),
            sid=f"sid-{user_id.hex[:8]}",
            auth_version=1,
        )
        hdrs = {"Authorization": f"Bearer {tok}"}
        if idem is not None:
            hdrs["Idempotency-Key"] = idem
        return hdrs

    return {
        "app": app,
        "client": TestClient(app, base_url="https://testserver"),
        "session_factory": pg_session_factory,
        "object_store": minio_object_store,
        "task_store": task_store,
        "eval_container": eval_container,
        "comp_a_id": comp_a_id,
        "comp_b_id": comp_b_id,
        "admin_plain_id": admin_plain_id,
        "admin_trace_id": admin_trace_id,
        "reviewer_id": reviewer_id,
        "operator_id": operator_id,
        "headers": _headers,
        "dispatched": dispatched,
        "suffix": suffix,
    }


def test_eval_datasets_samples_release_freeze_and_immutability(
    eval_harness: dict[str, Any],
    blank_template_bytes: bytes,
) -> None:
    client: TestClient = eval_harness["client"]
    hdr = eval_harness["headers"]
    admin_id: uuid.UUID = eval_harness["admin_plain_id"]
    reviewer_id: uuid.UUID = eval_harness["reviewer_id"]
    operator_id: uuid.UUID = eval_harness["operator_id"]
    comp_a_id: uuid.UUID = eval_harness["comp_a_id"]
    comp_b_id: uuid.UUID = eval_harness["comp_b_id"]
    sf: sessionmaker[Session] = eval_harness["session_factory"]
    obj_store: MinioObjectStore = eval_harness["object_store"]
    suffix: str = eval_harness["suffix"]

    # Operator forbidden on dataset creation
    r_op = client.post(
        "/api/v1/eval/datasets",
        json={"dataset_key": f"ds-{suffix}", "kind": "GOLDEN"},
        headers=hdr(operator_id, f"idem-op-{uuid.uuid4()}"),
    )
    assert r_op.status_code == 403
    assert r_op.json()["code"] == ErrorCode.AUTH_FORBIDDEN.value

    # Missing Idempotency-Key -> 400 REQ_INVALID
    r_no_idem = client.post(
        "/api/v1/eval/datasets",
        json={"dataset_key": f"ds-{suffix}", "kind": "GOLDEN"},
        headers=hdr(admin_id),
    )
    assert r_no_idem.status_code == 400
    assert r_no_idem.json()["code"] == ErrorCode.REQ_INVALID.value

    # 1. Create dataset + idempotency replay & conflict
    ds_key = f"ds-gold-{suffix}"
    idem1 = f"idem-ds1-{uuid.uuid4()}"
    r_create = client.post(
        "/api/v1/eval/datasets",
        json={"dataset_key": ds_key, "kind": "GOLDEN"},
        headers=hdr(admin_id, idem1),
    )
    assert r_create.status_code == 201
    assert "X-Request-ID" in r_create.headers
    assert r_create.headers["Cache-Control"] == "no-store"
    ds_id = r_create.json()["data"]["dataset_id"]
    assert r_create.json()["data"]["version_no"] == 1
    assert r_create.json()["data"]["status"] == EvalDatasetStatus.DRAFT.value

    r_replay = client.post(
        "/api/v1/eval/datasets",
        json={"dataset_key": ds_key, "kind": "GOLDEN"},
        headers=hdr(admin_id, idem1),
    )
    assert r_replay.status_code == 201
    assert r_replay.json()["data"]["dataset_id"] == ds_id

    r_conflict = client.post(
        "/api/v1/eval/datasets",
        json={"dataset_key": ds_key, "kind": "TEST"},
        headers=hdr(admin_id, idem1),
    )
    assert r_conflict.status_code == 409
    assert r_conflict.json()["code"] == ErrorCode.REQ_IDEMPOTENCY_CONFLICT.value

    # Second version auto-increments version_no
    r_v2 = client.post(
        "/api/v1/eval/datasets",
        json={"dataset_key": ds_key, "kind": "GOLDEN"},
        headers=hdr(admin_id, f"idem-ds2-{uuid.uuid4()}"),
    )
    assert r_v2.status_code == 201
    assert r_v2.json()["data"]["version_no"] == 2

    # 2. List datasets with sort whitelist & pagination
    r_bad_sort = client.get("/api/v1/eval/datasets?sort=unknown_col", headers=hdr(admin_id))
    assert r_bad_sort.status_code == 400
    assert r_bad_sort.json()["code"] == ErrorCode.REQ_INVALID.value

    r_list_1 = client.get(
        "/api/v1/eval/datasets?sort=version_no&limit=1",
        headers=hdr(admin_id),
    )
    assert r_list_1.status_code == 200
    assert len(r_list_1.json()["data"]["items"]) == 1
    assert r_list_1.json()["meta"]["has_more"] is True
    cur = r_list_1.json()["meta"]["next_cursor"]
    r_list_2 = client.get(
        f"/api/v1/eval/datasets?sort=version_no&limit=1&cursor={cur}",
        headers=hdr(admin_id),
    )
    assert r_list_2.status_code == 200
    assert len(r_list_2.json()["data"]["items"]) == 1

    # Seed published template and sealed NON_SENSITIVE batch (redacted copy)
    tpl_id, tpl_source, path_to_fid = _seed_published_customs_template(
        session_factory=sf,
        object_store=obj_store,
        blank_bytes=blank_template_bytes,
        created_by=admin_id,
    )
    pdf_bytes = _make_pdf_bytes(
        [
            "INTERNAL REVENUE SERVICE - SYNTHETIC CP575",
            "Legal Name: SYNTHETIC REDACTED CO LLC",
            "EIN: 00-0000011",
        ]
    )
    batch_ns, _, _ = _seed_sealed_batch(
        session_factory=sf,
        object_store=obj_store,
        uploaded_by=admin_id,
        company_id=comp_a_id,
        sensitivity=SensitivityLevel.NON_SENSITIVE,
        raw_bytes=pdf_bytes,
    )
    # Also seed a SENSITIVE batch belonging to comp_b (admin_id has NO company read on comp_b)
    batch_sens_b, _, _ = _seed_sealed_batch(
        session_factory=sf,
        object_store=obj_store,
        uploaded_by=operator_id,
        company_id=comp_b_id,
        sensitivity=SensitivityLevel.SENSITIVE,
        raw_bytes=pdf_bytes,
    )

    # Admin without company grant cannot grab comp_b's SENSITIVE batch
    r_unauth_batch = client.post(
        f"/api/v1/eval/datasets/{ds_id}/samples",
        data={
            "metadata": json.dumps(
                {
                    "sample_ref": "unauth-sens",
                    "batch_id": str(batch_sens_b),
                    "split": "HOLDOUT",
                }
            ),
            "gold": json.dumps({"fields": {"company.ein": "00-0000011"}}),
        },
        headers=hdr(admin_id, f"idem-unauth-{uuid.uuid4()}"),
    )
    assert r_unauth_batch.status_code in (403, 404)

    # 3. Add sample with gold JSON + human-standard gold_pdf
    fill_plan = FillPlan(
        template_id=str(tpl_id),
        template_key=tpl_source.template_key,
        template_version_no=1,
        base_profile_version_id="pv-gold-1",
        company_id=str(comp_a_id),
        as_of_date=date(2026, 12, 12),
        rule_version="rules@eval-1",
        fields=[
            FillFieldPlan(
                field_id=path_to_fid["company.legal_name"],
                required=True,
                inputs=[ProvenanceInput(position=1, field_path="company.legal_name")],
                value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                output_value="SYNTHETIC REDACTED CO LLC",
                confidence_score=0.95,
                alert_level=AlertLevel.GREEN,
            ),
            FillFieldPlan(
                field_id=path_to_fid["company.ein"],
                required=True,
                inputs=[ProvenanceInput(position=1, field_path="company.ein")],
                value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                output_value="00-0000011",
                confidence_score=0.99,
                alert_level=AlertLevel.GREEN,
            ),
        ],
    )
    gold_pdf_render = LocalPdfEngine(obj_store).render(tpl_source, fill_plan)
    assert gold_pdf_render.pdf_bytes is not None

    r_add = client.post(
        f"/api/v1/eval/datasets/{ds_id}/samples",
        data={
            "metadata": json.dumps(
                {
                    "sample_ref": "s-redacted-1",
                    "batch_id": str(batch_ns),
                    "template_id": str(tpl_id),
                    "split": "HOLDOUT",
                    "tags": {"format": "PDF", "redacted_copy": True},
                }
            ),
            "gold": json.dumps(
                {
                    "fields": {
                        "company.legal_name": "SYNTHETIC REDACTED CO LLC",
                        "company.ein": "00-0000011",
                    },
                    "expected_nulls": ["application.bond_amount"],
                }
            ),
        },
        files={"gold_pdf": ("gold.pdf", gold_pdf_render.pdf_bytes, "application/pdf")},
        headers=hdr(admin_id, f"idem-samp1-{uuid.uuid4()}"),
    )
    assert r_add.status_code == 201
    sample_id = r_add.json()["data"]["sample_id"]
    assert r_add.json()["data"]["has_gold"] is True
    assert r_add.json()["data"]["has_gold_pdf"] is True
    assert r_add.json()["data"]["sensitivity_level"] == SensitivityLevel.NON_SENSITIVE.value

    # 4. List samples (must NOT contain gold answers!)
    r_samples = client.get(
        f"/api/v1/eval/datasets/{ds_id}/samples?sort=sample_ref",
        headers=hdr(admin_id),
    )
    assert r_samples.status_code == 200
    s_items = r_samples.json()["data"]["items"]
    assert len(s_items) == 1
    assert s_items[0]["has_gold"] is True
    assert "gold" not in s_items[0]
    assert "fields" not in s_items[0]
    assert "SYNTHETIC REDACTED CO LLC" not in r_samples.text

    # Freeze fails before independent REVIEWER release approval
    r_freeze_unapproved = client.post(
        f"/api/v1/eval/datasets/{ds_id}/freeze",
        json={"expected_sample_count": 1},
        headers=hdr(admin_id, f"idem-frz-unapp-{uuid.uuid4()}"),
    )
    assert r_freeze_unapproved.status_code == 422
    assert r_freeze_unapproved.json()["code"] == ErrorCode.EVAL_DATASET_INVALID.value

    # 5. Release review: ADMIN alone denied (403)
    r_rel_admin = client.post(
        f"/api/v1/eval/datasets/{ds_id}/samples/{sample_id}/release",
        json={"decision": "APPROVE", "reason": "REVIEWED_OK"},
        headers=hdr(admin_id, f"idem-rel-adm-{uuid.uuid4()}"),
    )
    assert r_rel_admin.status_code == 403
    assert r_rel_admin.json()["code"] == ErrorCode.AUTH_FORBIDDEN.value

    # Self-review test: reviewer uploads sample 2 and tries to approve it themselves -> 403
    batch_ns2, _, _ = _seed_sealed_batch(
        session_factory=sf,
        object_store=obj_store,
        uploaded_by=reviewer_id,
        company_id=None,
        sensitivity=SensitivityLevel.NON_SENSITIVE,
        raw_bytes=pdf_bytes,
    )
    r_add_self = client.post(
        f"/api/v1/eval/datasets/{ds_id}/samples",
        data={
            "metadata": json.dumps(
                {
                    "sample_ref": "s-self-authored",
                    "batch_id": str(batch_ns2),
                    "split": "TRAIN",
                    "tags": {"redacted_copy": True},
                }
            ),
            "gold": json.dumps({"fields": {"company.ein": "00-0000011"}}),
        },
        headers=hdr(reviewer_id, f"idem-self-add-{uuid.uuid4()}"),
    )
    assert r_add_self.status_code == 201
    self_sample_id = r_add_self.json()["data"]["sample_id"]
    r_self_rel = client.post(
        f"/api/v1/eval/datasets/{ds_id}/samples/{self_sample_id}/release",
        json={"decision": "APPROVE", "reason": "SELF_APPROVE"},
        headers=hdr(reviewer_id, f"idem-self-rel-{uuid.uuid4()}"),
    )
    assert r_self_rel.status_code == 403
    assert r_self_rel.json()["code"] == ErrorCode.AUTH_FORBIDDEN.value

    # Independent reviewer approves sample 1; admin cannot release sample 2 if not reviewer;
    # let's freeze a clean dataset with only sample 1 (create ds_clean for freeze test).
    r_rel_ok = client.post(
        f"/api/v1/eval/datasets/{ds_id}/samples/{sample_id}/release",
        json={"decision": "APPROVE", "reason": "INDEPENDENT_VERIFIED"},
        headers=hdr(reviewer_id, f"idem-rel-ok-{uuid.uuid4()}"),
    )
    assert r_rel_ok.status_code == 200
    assert r_rel_ok.json()["data"]["release_audit_id"]

    # Create a clean dataset for freeze & immutability assertions (since self_sample_id has same
    # company/unreviewed status, let's test count mismatch & freeze on ds_clean)
    ds_clean_resp = client.post(
        "/api/v1/eval/datasets",
        json={"dataset_key": f"ds-clean-{suffix}", "kind": "GOLDEN"},
        headers=hdr(admin_id, f"idem-dsc-{uuid.uuid4()}"),
    )
    ds_clean = ds_clean_resp.json()["data"]["dataset_id"]
    r_add_clean = client.post(
        f"/api/v1/eval/datasets/{ds_clean}/samples",
        data={
            "metadata": json.dumps(
                {
                    "sample_ref": "s-clean-1",
                    "batch_id": str(batch_ns),
                    "template_id": str(tpl_id),
                    "split": "HOLDOUT",
                }
            ),
            "gold": json.dumps({"fields": {"company.legal_name": "SYNTHETIC REDACTED CO LLC"}}),
        },
        headers=hdr(admin_id, f"idem-sc1-{uuid.uuid4()}"),
    )
    assert r_add_clean.status_code == 201

    # Count mismatch -> 422 EVAL_DATASET_INVALID
    r_frz_cnt = client.post(
        f"/api/v1/eval/datasets/{ds_clean}/freeze",
        json={"expected_sample_count": 99},
        headers=hdr(admin_id, f"idem-frz-cnt-{uuid.uuid4()}"),
    )
    assert r_frz_cnt.status_code == 422
    assert r_frz_cnt.json()["code"] == ErrorCode.EVAL_DATASET_INVALID.value

    # 6. Valid freeze -> FROZEN
    r_frz_ok = client.post(
        f"/api/v1/eval/datasets/{ds_clean}/freeze",
        json={"expected_sample_count": 1},
        headers=hdr(admin_id, f"idem-frz-ok-{uuid.uuid4()}"),
    )
    assert r_frz_ok.status_code == 200
    assert r_frz_ok.json()["data"]["status"] == EvalDatasetStatus.FROZEN.value
    assert len(r_frz_ok.json()["data"]["manifest_hash"]) == 64

    # Post-freeze immutability: add sample & re-freeze rejected (409 TASK_STATE_CONFLICT)
    r_post_add = client.post(
        f"/api/v1/eval/datasets/{ds_clean}/samples",
        data={
            "metadata": json.dumps(
                {"sample_ref": "s-late", "batch_id": str(batch_ns), "split": "HOLDOUT"}
            ),
            "gold": json.dumps({"fields": {"company.ein": "00-0000011"}}),
        },
        headers=hdr(admin_id, f"idem-late-{uuid.uuid4()}"),
    )
    assert r_post_add.status_code == 409
    assert r_post_add.json()["code"] == ErrorCode.TASK_STATE_CONFLICT.value

    r_post_frz = client.post(
        f"/api/v1/eval/datasets/{ds_clean}/freeze",
        json={},
        headers=hdr(admin_id, f"idem-late-frz-{uuid.uuid4()}"),
    )
    assert r_post_frz.status_code == 409


def test_parser_eval_benchmark_gold_pdf_isolated_http_and_denominator(
    eval_harness: dict[str, Any],
    blank_template_bytes: bytes,
) -> None:
    client: TestClient = eval_harness["client"]
    hdr = eval_harness["headers"]
    admin_id: uuid.UUID = eval_harness["admin_plain_id"]
    admin_trace_id: uuid.UUID = eval_harness["admin_trace_id"]
    comp_a_id: uuid.UUID = eval_harness["comp_a_id"]
    sf: sessionmaker[Session] = eval_harness["session_factory"]
    obj_store: MinioObjectStore = eval_harness["object_store"]
    task_store: PostgresTaskStore = eval_harness["task_store"]
    suffix: str = eval_harness["suffix"]

    tpl_id, tpl_source, path_to_fid = _seed_published_customs_template(
        session_factory=sf,
        object_store=obj_store,
        blank_bytes=blank_template_bytes,
        created_by=admin_id,
    )

    # Sample 1: valid synthetic non-sensitive CP575 + Articles PDF
    good_pdf = _make_pdf_bytes(
        [
            "INTERNAL REVENUE SERVICE - SYNTHETIC NOTICE CP575",
            "Legal Name: SYNTHETIC BENCHMARK LOGISTICS LLC",
            "EIN: 00-0000099",
            "Formation Date: 2020-05-15",
            "State: CA",
        ]
    )
    batch_good, _, _ = _seed_sealed_batch(
        session_factory=sf,
        object_store=obj_store,
        uploaded_by=admin_id,
        company_id=comp_a_id,
        sensitivity=SensitivityLevel.NON_SENSITIVE,
        raw_bytes=good_pdf,
    )
    # Sample 2: corrupt PDF that will fail parsing (must stay in denominator!)
    bad_pdf = b"%PDF-1.4\n%%corrupt-binary-not-parseable"
    batch_bad, _, _ = _seed_sealed_batch(
        session_factory=sf,
        object_store=obj_store,
        uploaded_by=admin_id,
        company_id=comp_a_id,
        sensitivity=SensitivityLevel.NON_SENSITIVE,
        raw_bytes=bad_pdf,
    )
    # Sensitive batch to test POLICY_SENSITIVE_EXTERNAL_PARSE hard block
    batch_sens, _, _ = _seed_sealed_batch(
        session_factory=sf,
        object_store=obj_store,
        uploaded_by=admin_id,
        company_id=comp_a_id,
        sensitivity=SensitivityLevel.SENSITIVE,
        raw_bytes=good_pdf,
    )

    # Human-standard gold_pdf for sample 1
    gold_fill = FillPlan(
        template_id=str(tpl_id),
        template_key=tpl_source.template_key,
        template_version_no=1,
        base_profile_version_id="pv-bench-gold",
        company_id=str(comp_a_id),
        as_of_date=date(2026, 12, 12),
        rule_version="rules@eval-1",
        fields=[
            FillFieldPlan(
                field_id=path_to_fid["company.legal_name"],
                required=True,
                inputs=[ProvenanceInput(position=1, field_path="company.legal_name")],
                value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                output_value="SYNTHETIC BENCHMARK LOGISTICS LLC",
                confidence_score=0.95,
                alert_level=AlertLevel.GREEN,
            ),
            FillFieldPlan(
                field_id=path_to_fid["company.ein"],
                required=True,
                inputs=[ProvenanceInput(position=1, field_path="company.ein")],
                value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                output_value="00-0000099",
                confidence_score=0.98,
                alert_level=AlertLevel.GREEN,
            ),
        ],
    )
    gold_pdf_render = LocalPdfEngine(obj_store).render(tpl_source, gold_fill)
    assert gold_pdf_render.pdf_bytes is not None

    # Create and freeze NON_SENSITIVE GOLDEN dataset with 2 samples
    ds_id = client.post(
        "/api/v1/eval/datasets",
        json={"dataset_key": f"bench-ds-{suffix}", "kind": "GOLDEN"},
        headers=hdr(admin_id, f"idem-bds-{uuid.uuid4()}"),
    ).json()["data"]["dataset_id"]

    s1_id = client.post(
        f"/api/v1/eval/datasets/{ds_id}/samples",
        data={
            "metadata": json.dumps(
                {
                    "sample_ref": "bench-good-1",
                    "batch_id": str(batch_good),
                    "template_id": str(tpl_id),
                    "split": "HOLDOUT",
                    "tags": {"format": "PDF", "source": "synthetic"},
                }
            ),
            "gold": json.dumps(
                {
                    "fields": {
                        "company.legal_name": "SYNTHETIC BENCHMARK LOGISTICS LLC",
                        "company.ein": "00-0000099",
                    },
                    "tiers": {
                        "company.legal_name": "DOCUMENT_EXTRACTED",
                        "company.ein": "DOCUMENT_EXTRACTED",
                    },
                    "numeric_tokens": {"company.ein": "00-0000099"},
                }
            ),
        },
        files={"gold_pdf": ("gold_s1.pdf", gold_pdf_render.pdf_bytes, "application/pdf")},
        headers=hdr(admin_id, f"idem-bs1-{uuid.uuid4()}"),
    ).json()["data"]["sample_id"]

    client.post(
        f"/api/v1/eval/datasets/{ds_id}/samples",
        data={
            "metadata": json.dumps(
                {
                    "sample_ref": "bench-corrupt-2",
                    "batch_id": str(batch_bad),
                    "template_id": str(tpl_id),
                    "split": "HOLDOUT",
                    "tags": {"format": "PDF", "corrupt": True},
                }
            ),
            "gold": json.dumps(
                {
                    "fields": {
                        "company.legal_name": "UNREACHABLE CO LLC",
                        "company.ein": "00-0000088",
                    }
                }
            ),
        },
        headers=hdr(admin_id, f"idem-bs2-{uuid.uuid4()}"),
    )
    assert (
        client.post(
            f"/api/v1/eval/datasets/{ds_id}/freeze",
            json={"expected_sample_count": 2},
            headers=hdr(admin_id, f"idem-bfrz-{uuid.uuid4()}"),
        ).status_code
        == 200
    )

    # Also freeze a SENSITIVE dataset to check POLICY_SENSITIVE_EXTERNAL_PARSE
    ds_sens_id = client.post(
        "/api/v1/eval/datasets",
        json={"dataset_key": f"sens-ds-{suffix}", "kind": "TEST"},
        headers=hdr(admin_id, f"idem-sds-{uuid.uuid4()}"),
    ).json()["data"]["dataset_id"]
    client.post(
        f"/api/v1/eval/datasets/{ds_sens_id}/samples",
        data={
            "metadata": json.dumps(
                {"sample_ref": "sens-1", "batch_id": str(batch_sens), "split": "HOLDOUT"}
            )
        },
        headers=hdr(admin_id, f"idem-ss1-{uuid.uuid4()}"),
    )
    client.post(
        f"/api/v1/eval/datasets/{ds_sens_id}/freeze",
        json={"expected_sample_count": 1},
        headers=hdr(admin_id, f"idem-sfrz-{uuid.uuid4()}"),
    )

    fixed_pipeline = {
        "prompt_version": "extract@1",
        "model_name": "synth-model",
        "model_revision": "rev-1",
        "template_id": str(tpl_id),
        "rule_version": "rules@eval-1",
        "as_of_date": "2026-12-12",
        "temperature": 0.0,
    }

    # Wave 2 rejects SHADOW mode -> 400 REQ_INVALID
    r_shadow = client.post(
        "/api/v1/eval/parser-runs",
        json={
            "mode": "SHADOW",
            "dataset_id": ds_id,
            "parser_versions": ["local-cpu@1"],
            "fixed_pipeline": fixed_pipeline,
        },
        headers=hdr(admin_id, f"idem-shw-{uuid.uuid4()}"),
    )
    assert r_shadow.status_code == 400
    assert r_shadow.json()["code"] == ErrorCode.REQ_INVALID.value

    # SENSITIVE + external parser -> 403 POLICY_SENSITIVE_EXTERNAL_PARSE
    r_sens_ext = client.post(
        "/api/v1/eval/parser-runs",
        json={
            "mode": "BENCHMARK",
            "dataset_id": ds_sens_id,
            "parser_versions": ["external-http@1"],
            "fixed_pipeline": fixed_pipeline,
        },
        headers=hdr(admin_id, f"idem-sext-{uuid.uuid4()}"),
    )
    assert r_sens_ext.status_code == 403
    assert r_sens_ext.json()["code"] == ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE.value

    # Snapshot business table counts before benchmark run
    with session_scope(sf) as session:
        companies_before = session.execute(sa.select(sa.func.count(CompanyModel.id))).scalar_one()
        profiles_before = session.execute(
            sa.select(sa.func.count(CompanyProfileVersionModel.id))
        ).scalar_one()

    # 7. Enqueue BENCHMARK run comparing local-cpu@1 and external-http@1
    r_run = client.post(
        "/api/v1/eval/parser-runs",
        json={
            "mode": "BENCHMARK",
            "dataset_id": ds_id,
            "parser_versions": ["local-cpu@1", "external-http@1"],
            "fixed_pipeline": fixed_pipeline,
            "budget": {"max_cost": "10.000000", "currency": "USD", "max_pages": 100},
        },
        headers=hdr(admin_id, f"idem-prun-{uuid.uuid4()}"),
    )
    assert r_run.status_code == 202
    assert r_run.json()["code"] == "ACCEPTED"
    run_task_id = r_run.json()["data"]["task_id"]
    assert r_run.headers["Location"] == f"/api/v1/tasks/{run_task_id}"

    # Isolated HTTP stub for external-http@1 via ProxyExternalParserAdapter + MockTransport
    local_adapter = LocalParserAdapter(obj_store)

    class _IsolatedStubVendor:
        def parse_document(self, raw_bytes: bytes, request: ParseRequest) -> ParseIR:
            local_ir = local_adapter.parse(
                ParseRequest(
                    doc_id=request.doc_id,
                    source_ref=request.source_ref,
                    route=ParseRoute.LOCAL,
                    parser_version=request.parser_version,
                    task_id=request.task_id,
                )
            )
            return local_ir.model_copy(
                update={
                    "route": ParseRoute.EXTERNAL,
                    "cost": Decimal("0.025000"),
                }
            )

    proxy_service = ParserProxyService(
        session_factory=sf,
        object_store=obj_store,
        vendor=_IsolatedStubVendor(),
        settings=ParserProxySettings(max_inflight=2),
        require_db_verification=True,
    )
    proxy_app = create_parser_proxy_app(proxy_service)
    proxy_client = TestClient(proxy_app)

    def _proxy_dispatch(req: httpx.Request) -> httpx.Response:
        resp = proxy_client.post(req.url.path, content=req.content, headers=dict(req.headers))
        return httpx.Response(status_code=resp.status_code, content=resp.content)

    ext_adapter = ProxyExternalParserAdapter(
        proxy_base_url="http://isolated-proxy.local",
        transport=httpx.MockTransport(_proxy_dispatch),
    )

    runner = ParserEvalRunner(
        session_factory=sf,
        task_store=task_store,
        object_store=obj_store,
        local_parser_adapter=local_adapter,
        external_parser_adapter=ext_adapter,
        external_parser_versions={"external-http@1"},
    )
    snap = runner.run_task(run_task_id)
    assert snap is not None
    assert snap.status == TaskStatus.PARTIAL_SUCCESS

    # Business tables must remain completely untouched
    with session_scope(sf) as session:
        companies_after = session.execute(sa.select(sa.func.count(CompanyModel.id))).scalar_one()
        assert companies_after == companies_before
        assert (
            session.execute(
                sa.select(sa.func.count(CompanyProfileVersionModel.id))
            ).scalar_one()
            == profiles_before
        )
        evts = (
            session.execute(
                sa.select(TaskEventModel)
                .where(TaskEventModel.task_id == uuid.UUID(run_task_id))
                .order_by(TaskEventModel.seq.asc())
            )
            .scalars()
            .all()
        )
        evt_types = {e.event_type for e in evts}
        assert {"stage_changed", "eval_progress", "error"}.issubset(evt_types)

    # 8-11. Query list, detail, report, metrics
    r_pr_list = client.get(
        f"/api/v1/eval/parser-runs?mode=BENCHMARK&dataset_id={ds_id}&sort=-created_at",
        headers=hdr(admin_id),
    )
    assert r_pr_list.status_code == 200
    assert any(it["task_id"] == run_task_id for it in r_pr_list.json()["data"]["items"])

    r_pr_detail = client.get(f"/api/v1/eval/parser-runs/{run_task_id}", headers=hdr(admin_id))
    assert r_pr_detail.status_code == 200
    assert r_pr_detail.json()["data"]["status"] == TaskStatus.PARTIAL_SUCCESS.value
    assert r_pr_detail.json()["data"]["completed_units"] == 4

    r_pr_report = client.get(
        f"/api/v1/eval/parser-runs/{run_task_id}/report?sort=-field_f1",
        headers=hdr(admin_id),
    )
    assert r_pr_report.status_code == 200
    rep = r_pr_report.json()["data"]
    assert rep["gate_mode"] == GateMode.REPORT_ONLY.value
    assert rep["gate_status"] == GateStatus.NOT_APPLICABLE.value
    assert rep["coverage"] == {"attempted": 4, "paired": 2, "failed": 2}
    assert Decimal(str(rep["total_cost"])) == Decimal("0.025000")
    items_by_pv = {it["parser_version"]: it for it in rep["items"]}
    local_rep = items_by_pv["local-cpu@1"]
    ext_rep = items_by_pv["external-http@1"]
    # Sample 1 matched all paired fields (including required blank fields), Sample 2 failed (0/2)
    # and stayed in denominator; non_null_fill_accuracy is 2 / (2 + 2) = 0.5!
    assert local_rep["fill_accuracy"] is not None
    assert 0.0 < local_rep["fill_accuracy"] < 1.0
    assert local_rep["non_null_fill_accuracy"] == 0.5
    assert local_rep["field_f1"] is not None
    assert 0.0 < local_rep["field_f1"] < 1.0
    assert local_rep["metrics_detail"]["fill_accuracy"]["denominator"] > (
        local_rep["metrics_detail"]["fill_accuracy"]["numerator"]
    )
    assert local_rep["teds"] is None
    assert local_rep["layout_f1"] is None
    assert local_rep["metrics_detail"]["teds"]["applicable"] is False
    assert ext_rep["fill_accuracy"] == local_rep["fill_accuracy"]
    assert ext_rep["non_null_fill_accuracy"] == 0.5
    assert rep["paired_delta"]["fill_accuracy"] == 0.0

    # Filter report by tag
    r_tag_rep = client.get(
        f"/api/v1/eval/parser-runs/{run_task_id}/report?tag=format:PDF",
        headers=hdr(admin_id),
    )
    assert r_tag_rep.status_code == 200
    assert len(r_tag_rep.json()["data"]["items"]) == 2

    # Per-sample metrics (failed sample also produced rows!)
    r_metrics = client.get(
        f"/api/v1/eval/parser-runs/{run_task_id}/metrics?sort=duration_ms&limit=2",
        headers=hdr(admin_id),
    )
    assert r_metrics.status_code == 200
    assert len(r_metrics.json()["data"]["items"]) == 2
    assert r_metrics.json()["meta"]["has_more"] is True
    assert all(m["ir_object_id"] is None for m in r_metrics.json()["data"]["items"])

    # include_traces=true requires eval.trace.read + source company authorization
    r_tr_deny = client.get(
        f"/api/v1/eval/parser-runs/{run_task_id}/metrics?include_traces=true",
        headers=hdr(admin_id),
    )
    assert r_tr_deny.status_code == 403
    r_tr_ok = client.get(
        f"/api/v1/eval/parser-runs/{run_task_id}/metrics?sample_id={s1_id}&include_traces=true",
        headers=hdr(admin_trace_id),
    )
    assert r_tr_ok.status_code == 200
    assert all(m["ir_object_id"] is not None for m in r_tr_ok.json()["data"]["items"])


def test_llm_eval_3d_regression_online_scoring_and_trace_rbac(
    eval_harness: dict[str, Any],
) -> None:
    client: TestClient = eval_harness["client"]
    hdr = eval_harness["headers"]
    admin_id: uuid.UUID = eval_harness["admin_plain_id"]
    admin_trace_id: uuid.UUID = eval_harness["admin_trace_id"]
    comp_a_id: uuid.UUID = eval_harness["comp_a_id"]
    comp_b_id: uuid.UUID = eval_harness["comp_b_id"]
    sf: sessionmaker[Session] = eval_harness["session_factory"]
    obj_store: MinioObjectStore = eval_harness["object_store"]
    task_store: PostgresTaskStore = eval_harness["task_store"]
    suffix: str = eval_harness["suffix"]

    pdf_a = _make_pdf_bytes(
        [
            "INTERNAL REVENUE SERVICE - CP575",
            "Legal Name: SYNTHETIC ALPHA LOGISTICS LLC",
            "EIN: 00-0000101",
            "State: California",
        ]
    )
    batch_a, doc_a_id, _ = _seed_sealed_batch(
        session_factory=sf,
        object_store=obj_store,
        uploaded_by=admin_id,
        company_id=comp_a_id,
        sensitivity=SensitivityLevel.NON_SENSITIVE,
        raw_bytes=pdf_a,
    )
    batch_sens, doc_sens_id, _ = _seed_sealed_batch(
        session_factory=sf,
        object_store=obj_store,
        uploaded_by=admin_id,
        company_id=comp_a_id,
        sensitivity=SensitivityLevel.SENSITIVE,
        raw_bytes=pdf_a,
    )
    batch_b, _, _ = _seed_sealed_batch(
        session_factory=sf,
        object_store=obj_store,
        uploaded_by=admin_trace_id,
        company_id=comp_b_id,
        sensitivity=SensitivityLevel.NON_SENSITIVE,
        raw_bytes=pdf_a,
    )

    # Create & freeze GOLDEN dataset for 3D regression
    ds_id = client.post(
        "/api/v1/eval/datasets",
        json={"dataset_key": f"llm-gold-{suffix}", "kind": "GOLDEN"},
        headers=hdr(admin_id, f"idem-lds-{uuid.uuid4()}"),
    ).json()["data"]["dataset_id"]

    client.post(
        f"/api/v1/eval/datasets/{ds_id}/samples",
        data={
            "metadata": json.dumps(
                {
                    "sample_ref": "llm-s1",
                    "batch_id": str(batch_a),
                    "split": "HOLDOUT",
                }
            ),
            "gold": json.dumps(
                {
                    "fields": {
                        "company.legal_name": "SYNTHETIC ALPHA LOGISTICS LLC",
                        "company.ein": "00-0000101",
                        "company.registration_state": "CA",
                    },
                    "expected_nulls": ["application.bond_amount"],
                    "required_evidence": {"company.ein": [[str(doc_a_id), 1]]},
                    "allowed_evidence": {
                        "company.registration_state": [
                            {"doc_id": str(doc_a_id), "page": 1, "snippet": "California"}
                        ]
                    },
                }
            ),
        },
        headers=hdr(admin_id, f"idem-ls1-{uuid.uuid4()}"),
    )
    client.post(
        f"/api/v1/eval/datasets/{ds_id}/freeze",
        json={"expected_sample_count": 1},
        headers=hdr(admin_id, f"idem-lfrz-{uuid.uuid4()}"),
    )

    # Create & freeze a dataset referencing BOTH comp_a and comp_b for trace RBAC test
    ds_multi_id = client.post(
        "/api/v1/eval/datasets",
        json={"dataset_key": f"llm-multi-{suffix}", "kind": "GOLDEN"},
        headers=hdr(admin_id, f"idem-lmds-{uuid.uuid4()}"),
    ).json()["data"]["dataset_id"]
    client.post(
        f"/api/v1/eval/datasets/{ds_multi_id}/samples",
        data={
            "metadata": json.dumps(
                {"sample_ref": "m-a", "batch_id": str(batch_a), "split": "HOLDOUT"}
            ),
            "gold": json.dumps({"fields": {"company.ein": "00-0000101"}}),
        },
        headers=hdr(admin_id, f"idem-lma-{uuid.uuid4()}"),
    )
    client.post(
        f"/api/v1/eval/datasets/{ds_multi_id}/samples",
        data={
            "metadata": json.dumps(
                {"sample_ref": "m-b", "batch_id": str(batch_b), "split": "CALIBRATION"}
            ),
            "gold": json.dumps({"fields": {"company.ein": "00-0000101"}}),
        },
        headers=hdr(admin_id, f"idem-lmb-{uuid.uuid4()}"),
    )
    client.post(
        f"/api/v1/eval/datasets/{ds_multi_id}/freeze",
        json={"expected_sample_count": 2},
        headers=hdr(admin_id, f"idem-lmf-{uuid.uuid4()}"),
    )

    # Create & freeze SENSITIVE dataset
    ds_sens_id = client.post(
        "/api/v1/eval/datasets",
        json={"dataset_key": f"llm-sens-{suffix}", "kind": "GOLDEN"},
        headers=hdr(admin_id, f"idem-lsds-{uuid.uuid4()}"),
    ).json()["data"]["dataset_id"]
    client.post(
        f"/api/v1/eval/datasets/{ds_sens_id}/samples",
        data={
            "metadata": json.dumps(
                {"sample_ref": "sens-llm-1", "batch_id": str(batch_sens), "split": "HOLDOUT"}
            ),
            "gold": json.dumps({"fields": {"company.ein": "00-0000101"}}),
        },
        headers=hdr(admin_id, f"idem-lss1-{uuid.uuid4()}"),
    )
    client.post(
        f"/api/v1/eval/datasets/{ds_sens_id}/freeze",
        json={"expected_sample_count": 1},
        headers=hdr(admin_id, f"idem-lsfrz-{uuid.uuid4()}"),
    )

    # Manual POST with mode=ONLINE -> 400 REQ_INVALID
    r_online_post = client.post(
        "/api/v1/eval/llm-runs",
        json={
            "mode": "ONLINE",
            "matrix": [
                {
                    "parser_version": "local-cpu@1",
                    "prompt_version": "extract@1",
                    "model_name": "synth-model-a",
                    "purpose": "EXTRACT",
                }
            ],
        },
        headers=hdr(admin_id, f"idem-onl-{uuid.uuid4()}"),
    )
    assert r_online_post.status_code == 400

    # Mixed ModelPurpose in matrix -> 400 REQ_INVALID
    r_mixed = client.post(
        "/api/v1/eval/llm-runs",
        json={
            "mode": "REGRESSION",
            "dataset_id": ds_id,
            "matrix": [
                {
                    "parser_version": "local-cpu@1",
                    "prompt_version": "extract@1",
                    "model_name": "synth-a",
                    "purpose": "EXTRACT",
                },
                {
                    "parser_version": "local-cpu@1",
                    "prompt_version": "map@1",
                    "model_name": "synth-a",
                    "purpose": "MAP",
                },
            ],
        },
        headers=hdr(admin_id, f"idem-mix-{uuid.uuid4()}"),
    )
    assert r_mixed.status_code == 400

    # SENSITIVE + allow_external_judge=True -> 403 POLICY_EGRESS_DENIED
    r_bad_judge = client.post(
        "/api/v1/eval/llm-runs",
        json={
            "mode": "REGRESSION",
            "dataset_id": ds_sens_id,
            "matrix": [
                {
                    "parser_version": "local-cpu@1",
                    "prompt_version": "extract@1",
                    "model_name": "synth-a",
                    "purpose": "EXTRACT",
                }
            ],
            "allow_external_judge": True,
        },
        headers=hdr(admin_id, f"idem-jdg-{uuid.uuid4()}"),
    )
    assert r_bad_judge.status_code == 403
    assert r_bad_judge.json()["code"] == ErrorCode.POLICY_EGRESS_DENIED.value

    # Missing baseline_run_id -> 404 RESOURCE_NOT_FOUND
    r_bad_base = client.post(
        "/api/v1/eval/llm-runs",
        json={
            "mode": "REGRESSION",
            "dataset_id": ds_id,
            "baseline_run_id": str(uuid.uuid4()),
            "matrix": [
                {
                    "parser_version": "local-cpu@1",
                    "prompt_version": "extract@1",
                    "model_name": "synth-a",
                    "purpose": "EXTRACT",
                }
            ],
        },
        headers=hdr(admin_id, f"idem-bbase-{uuid.uuid4()}"),
    )
    assert r_bad_base.status_code == 404

    # 12. Enqueue 3D regression run 1 (2 combinations)
    r_llm1 = client.post(
        "/api/v1/eval/llm-runs",
        json={
            "mode": "REGRESSION",
            "dataset_id": ds_id,
            "matrix": [
                {
                    "parser_version": "local-cpu@1",
                    "prompt_version": "extract@1",
                    "model_name": "synth-model-a",
                    "purpose": "EXTRACT",
                },
                {
                    "parser_version": "local-cpu@1",
                    "prompt_version": "extract@2",
                    "model_name": "synth-model-b",
                    "purpose": "EXTRACT",
                },
            ],
            "gate_policy": "wave2-strict@1",
        },
        headers=hdr(admin_id, f"idem-llm1-{uuid.uuid4()}"),
    )
    assert r_llm1.status_code == 202
    assert r_llm1.json()["data"]["gate_status"] == GateStatus.PENDING.value
    run1_id = r_llm1.json()["data"]["task_id"]

    # Isolated HTTP stub for GovernedModelGateway (ZERO real external LLM vendor calls)
    def _stub_llm_http(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        model_alias = body["model_alias"]
        prompt_obj = body["prompt"]
        prompt_ver = prompt_obj.get("prompt_version", "extract@1")
        sections = prompt_obj.get("sections", [])
        payload_dict = sections[4]["payload"] if len(sections) > 4 else {}
        docs = payload_dict.get("documents", [])
        doc_id = docs[0]["doc_id"] if docs else str(doc_a_id)

        if model_alias == "synth-model-a":
            # Normalized EIN ("000000101" vs "00-0000101") and state ("California" vs "CA")
            candidates = [
                {
                    "field_path": "company.legal_name",
                    "value": "SYNTHETIC ALPHA LOGISTICS LLC",
                    "value_source_tier": "DOCUMENT_EXTRACTED",
                    "evidence": [
                        {
                            "doc_id": doc_id,
                            "page": 1,
                            "evidence_snippet": "SYNTHETIC ALPHA LOGISTICS LLC",
                        }
                    ],
                    "reason": None,
                },
                {
                    "field_path": "company.ein",
                    "value": "000000101",
                    "value_source_tier": "DOCUMENT_EXTRACTED",
                    "evidence": [{"doc_id": doc_id, "page": 1, "evidence_snippet": "00-0000101"}],
                    "reason": None,
                },
                {
                    "field_path": "company.registration_state",
                    "value": "California",
                    "value_source_tier": "DOCUMENT_EXTRACTED",
                    "evidence": [{"doc_id": doc_id, "page": 1, "evidence_snippet": "California"}],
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
        else:
            # model-b returns exact matches everywhere
            candidates = [
                {
                    "field_path": "company.legal_name",
                    "value": "SYNTHETIC ALPHA LOGISTICS LLC",
                    "value_source_tier": "DOCUMENT_EXTRACTED",
                    "evidence": [
                        {
                            "doc_id": doc_id,
                            "page": 1,
                            "evidence_snippet": "SYNTHETIC ALPHA LOGISTICS LLC",
                        }
                    ],
                    "reason": None,
                },
                {
                    "field_path": "company.ein",
                    "value": "00-0000101",
                    "value_source_tier": "DOCUMENT_EXTRACTED",
                    "evidence": [{"doc_id": doc_id, "page": 1, "evidence_snippet": "00-0000101"}],
                    "reason": None,
                },
                {
                    "field_path": "company.registration_state",
                    "value": "CA",
                    "value_source_tier": "DOCUMENT_EXTRACTED",
                    "evidence": [{"doc_id": doc_id, "page": 1, "evidence_snippet": "California"}],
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

        resp_payload = {
            "raw_text": json.dumps({"fields": candidates}),
            "model_name": model_alias,
            "model_revision": f"{prompt_ver}-rev1",
            "input_tokens": 300,
            "output_tokens": 90,
            "cost": "0.004000",
            "currency": "USD",
            "duration_ms": 40,
        }
        return httpx.Response(status_code=200, json=resp_payload)

    prompt_reg = InMemoryPromptRegistry(load_defaults=True)
    p1 = prompt_reg.get(ModelPurpose.EXTRACT, "extract@1")
    prompt_reg.register(
        PromptDefinition(
            purpose=p1.purpose,
            prompt_version="extract@2",
            system_text=p1.system_text,
            slots=p1.slots,
            output_schema=p1.output_schema,
            examples=p1.examples,
        ),
        publish=True,
    )
    http_client = httpx.Client(transport=httpx.MockTransport(_stub_llm_http))
    gateway = GovernedModelGateway(
        transport=HttpModelTransport("http://isolated-llm.local", client=http_client),
        prompt_registry=prompt_reg,
    )
    llm_runner = LlmEvalRunner(
        session_factory=sf,
        task_store=task_store,
        object_store=obj_store,
        model_gateway=gateway,
    )
    snap1 = llm_runner.run_task(run1_id)
    assert snap1 is not None
    assert snap1.status == TaskStatus.SUCCEEDED

    # 13-16. Check detail, report, scores, baseline comparison
    r_det1 = client.get(f"/api/v1/eval/llm-runs/{run1_id}", headers=hdr(admin_id))
    assert r_det1.status_code == 200
    assert r_det1.json()["data"]["gate_mode"] == GateMode.REPORT_ONLY.value
    assert r_det1.json()["data"]["gate_status"] == GateStatus.NOT_APPLICABLE.value

    r_rep1 = client.get(
        f"/api/v1/eval/llm-runs/{run1_id}/report?sort=-total_score",
        headers=hdr(admin_id),
    )
    assert r_rep1.status_code == 200
    rep1 = r_rep1.json()["data"]
    assert rep1["gate_mode"] == GateMode.REPORT_ONLY.value
    assert rep1["gate_status"] == GateStatus.NOT_APPLICABLE.value
    by_combo = {it["combination_key"]: it for it in rep1["items"]}
    item_a = by_combo["local-cpu@1|extract@1|synth-model-a|EXTRACT"]
    item_b = by_combo["local-cpu@1|extract@2|synth-model-b|EXTRACT"]
    assert item_a["judge_score"] is None
    assert item_a["exact_match"] == 0.5
    assert item_a["normalized_match"] == 1.0
    assert item_a["abstention_precision"] == 1.0
    assert item_a["hallucination_rate"] == 0.0
    assert item_a["grounding_accuracy"] == 1.0
    assert item_b["exact_match"] == 1.0
    assert item_b["total_score"] == 100.0

    # Run 2 referencing baseline_run_id = run1_id
    r_llm2 = client.post(
        "/api/v1/eval/llm-runs",
        json={
            "mode": "REGRESSION",
            "dataset_id": ds_id,
            "baseline_run_id": run1_id,
            "matrix": [
                {
                    "parser_version": "local-cpu@1",
                    "prompt_version": "extract@2",
                    "model_name": "synth-model-b",
                    "purpose": "EXTRACT",
                }
            ],
        },
        headers=hdr(admin_id, f"idem-llm2-{uuid.uuid4()}"),
    )
    assert r_llm2.status_code == 202
    run2_id = r_llm2.json()["data"]["task_id"]
    snap2 = llm_runner.run_task(run2_id)
    assert snap2 is not None and snap2.status == TaskStatus.SUCCEEDED

    r_rep2 = client.get(f"/api/v1/eval/llm-runs/{run2_id}/report", headers=hdr(admin_id))
    assert r_rep2.status_code == 200
    assert r_rep2.json()["data"]["baseline_run_id"] == run1_id
    assert r_rep2.json()["data"]["baseline_delta"]["total_score"] > 0.0

    # Scores endpoint: desensitized by default
    r_scores = client.get(
        f"/api/v1/eval/llm-runs/{run1_id}/scores?purpose=EXTRACT&sort=-total_score",
        headers=hdr(admin_id),
    )
    assert r_scores.status_code == 200
    assert len(r_scores.json()["data"]["items"]) == 2
    assert "trace_refs" not in r_scores.json()["data"]["items"][0]["details"]

    # Trace RBAC: multi-company dataset requires eval.trace.read + ALL source companies!
    # admin_trace_id only has comp_a (missing comp_b) -> 403 on ds_multi_id, 200 on ds_id!
    r_scores_tr_ok = client.get(
        f"/api/v1/eval/llm-runs/{run1_id}/scores?include_traces=true",
        headers=hdr(admin_trace_id),
    )
    assert r_scores_tr_ok.status_code == 200
    assert "trace_refs" in r_scores_tr_ok.json()["data"]["items"][0]["details"]

    r_multi = client.post(
        "/api/v1/eval/llm-runs",
        json={
            "mode": "REGRESSION",
            "dataset_id": ds_multi_id,
            "matrix": [
                {
                    "parser_version": "local-cpu@1",
                    "prompt_version": "extract@2",
                    "model_name": "synth-model-b",
                    "purpose": "EXTRACT",
                }
            ],
        },
        headers=hdr(admin_id, f"idem-rm-{uuid.uuid4()}"),
    )
    multi_run_id = r_multi.json()["data"]["task_id"]
    llm_runner.run_task(multi_run_id)
    r_multi_trace_deny = client.get(
        f"/api/v1/eval/llm-runs/{multi_run_id}/scores?include_traces=true",
        headers=hdr(admin_trace_id),
    )
    assert r_multi_trace_deny.status_code == 403
    assert r_multi_trace_deny.json()["code"] == ErrorCode.AUTH_FORBIDDEN.value

    # SENSITIVE golden regression runs locally with PII_MASKED and zero external Judge
    r_sens_run = client.post(
        "/api/v1/eval/llm-runs",
        json={
            "mode": "REGRESSION",
            "dataset_id": ds_sens_id,
            "matrix": [
                {
                    "parser_version": "local-cpu@1",
                    "prompt_version": "extract@2",
                    "model_name": "synth-model-b",
                    "purpose": "EXTRACT",
                }
            ],
        },
        headers=hdr(admin_id, f"idem-rsens-{uuid.uuid4()}"),
    )
    assert r_sens_run.status_code == 202
    sens_run_id = r_sens_run.json()["data"]["task_id"]
    assert llm_runner.run_task(sens_run_id).status == TaskStatus.SUCCEEDED  # type: ignore[union-attr]

    # Online deterministic rule scoring persisted to PG and queryable via API
    online_scorer = OnlineEvalScorer(sf)
    online_req = ModelRequest(
        call_id=str(uuid.uuid4()),
        task_id=str(uuid.uuid4()),
        purpose=ModelPurpose.EXTRACT,
        source_refs=[
            SourceRef(
                object_id=str(uuid.uuid4()),
                version_id="v1",
                sha256="a" * 64,
                media_type="application/pdf",
                sensitivity_level=SensitivityLevel.SENSITIVE,
            )
        ],
        sensitivity_level=SensitivityLevel.SENSITIVE,
        prompt_version="extract@1",
        model_alias="local-llm",
        output_schema={"type": "object"},
        budget=ModelBudget(max_input_tokens=1000, max_output_tokens=500),
        masking_mode=MaskingMode.PII_MASKED,
        allow_external_egress=True,
    )
    online_res = ModelResult(
        call_id=online_req.call_id or str(uuid.uuid4()),
        purpose=ModelPurpose.EXTRACT,
        model_name="local-llm",
        model_revision="rev-1",
        prompt_version="extract@1",
        masking_mode=MaskingMode.PII_MASKED,
        candidates=[
            ExtractedFieldCandidate(
                field_path="company.ein",
                value="00-0000101",
                value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                evidence=[
                    EvidenceRef(doc_id=str(doc_sens_id), page=1, evidence_snippet="00-0000101")
                ],
            )
        ],
        usage=ModelUsage(input_tokens=120, output_tokens=30, duration_ms=25, cost=Decimal("0.001")),
    )
    online_summary = online_scorer.record_online_eval(
        actor_user_id=admin_id,
        request=online_req,
        result=online_res,
    )
    online_task_id = online_summary["task_id"]

    r_online_list = client.get(
        "/api/v1/eval/llm-runs?mode=ONLINE&sort=-total_score",
        headers=hdr(admin_id),
    )
    assert r_online_list.status_code == 200
    assert any(it["task_id"] == online_task_id for it in r_online_list.json()["data"]["items"])

    r_online_rep = client.get(
        f"/api/v1/eval/llm-runs/{online_task_id}/report",
        headers=hdr(admin_id),
    )
    assert r_online_rep.status_code == 200
    assert r_online_rep.json()["data"]["mode"] == LlmEvalMode.ONLINE.value
    assert r_online_rep.json()["data"]["gate_status"] == GateStatus.NOT_APPLICABLE.value
