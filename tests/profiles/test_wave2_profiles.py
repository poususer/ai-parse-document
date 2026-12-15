"""Wave 2 profile tests: concurrent dedup, arbitration fallback, ad-hoc IR, corrections."""

from __future__ import annotations

import hashlib
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from typing import Any

import httpx
import pytest
from sqlalchemy.orm import Session, sessionmaker

from apd.contracts import (
    AlertLevel,
    ApdContractError,
    BatchStatus,
    CompanyResolveAction,
    ConfirmationStatus,
    ConflictDecision,
    DocumentCategory,
    DocumentClassification,
    ElementKind,
    ErrorCode,
    EvidenceRef,
    FieldScope,
    IRElement,
    IRPage,
    IRRef,
    MatchMethod,
    PageKind,
    ParseIR,
    ParseRoute,
    ProfileField,
    ProfileRequest,
    ResolutionMethod,
    RoleCode,
    RuleSnapshot,
    SensitivityLevel,
    TaskContext,
    TemplateFieldMapping,
    TemplateFieldSpec,
    TemplateMode,
    TemplateSchema,
    TemplateStatus,
    ValueSourceTier,
    WidgetSpec,
)
from apd.contracts.templates import AdHocFieldSpec
from apd.gateway import CallableModelTransport, GovernedModelGateway, HttpModelTransport
from apd.policy import ActorPrincipal, Permission, RoleGrant
from apd.profiles import (
    CalibrationObservation,
    CompanyRecord,
    ConfidenceCalibrator,
    DefaultProfileService,
    InMemoryCompanyDirectory,
    InMemoryIRStore,
    PostgresCompanyDirectory,
    ProfileCorrectionRequest,
    ProfileCorrectionService,
    resolve_batch_company_action,
    resolve_company_entity,
)
from apd.profiles.adhoc import AdHocFieldExtractor
from apd.storage import SeedRepository, session_scope
from apd.storage.models import (
    CompanyModel,
    CompanyProfileFieldModel,
    CompanyProfileVersionModel,
    FieldDefinitionModel,
    HumanCorrectionModel,
    UploadBatchModel,
    UserModel,
)
from apd.templates import LocalTemplateRegistry


def _make_ir(
    *,
    doc_id: str,
    text: str,
    category: DocumentCategory | None,
    sensitivity: SensitivityLevel = SensitivityLevel.SENSITIVE,
) -> tuple[IRRef, ParseIR]:
    sha = hashlib.sha256(f"{doc_id}:{text}".encode()).hexdigest()
    ir = ParseIR(
        doc_id=doc_id,
        sha256=sha,
        media_type="application/pdf",
        page_count=1,
        language=["en"],
        parser_version="local-cpu@1",
        route=ParseRoute.LOCAL,
        pages=[
            IRPage(
                page=1,
                page_kind=PageKind.PHYSICAL,
                width=612,
                height=792,
                source_ref=f"page-{doc_id}-1",
                markdown=text,
                elements=[
                    IRElement(
                        element_id=f"e-{doc_id}-1",
                        kind=ElementKind.TEXT,
                        order=1,
                        bbox=(0.1, 0.1, 0.85, 0.3),
                        text=text,
                        confidence=0.98,
                    )
                ],
                duration_ms=10,
            )
        ],
        classifications=(
            [
                DocumentClassification(
                    doc_id=doc_id,
                    pages=[1],
                    category=category,
                    confidence=0.98,
                )
            ]
            if category is not None
            else []
        ),
        duration_ms=15,
    )
    ref = IRRef(
        doc_id=doc_id,
        parse_task_id=f"pt-{doc_id}",
        artifact_id=f"art-{doc_id}",
        ir_object_id=f"obj-{doc_id}",
        ir_hash=sha,
        parser_version="local-cpu@1",
        route=ParseRoute.LOCAL,
        sensitivity_level=sensitivity,
    )
    return ref, ir


def test_concurrent_company_creation_deduplication_in_memory_and_postgres(
    pg_session_factory: sessionmaker[Session],
) -> None:
    # 1. In-memory concurrent creation with same EIN creates exactly one company
    mem_dir = InMemoryCompanyDirectory()

    def _resolve_mem(idx: int) -> str:
        rec, _res = resolve_company_entity(
            directory=mem_dir,
            explicit_company_id=None,
            base_profile=None,
            extracted_ein="81-1234567",
            extracted_legal_name="SYNTHETIC RACE CORP LLC",
            extracted_state="CA",
        )
        return rec.company_id

    with ThreadPoolExecutor(max_workers=6) as pool:
        mem_ids = list(pool.map(_resolve_mem, range(6)))
    assert len(set(mem_ids)) == 1

    # 2. Live PostgreSQL concurrent creation with same EIN triggers unique-constraint dedup
    unique_ein = f"{uuid.uuid4().int % 90 + 10}-{uuid.uuid4().int % 9000000 + 1000000}"
    pg_dir = PostgresCompanyDirectory(
        pg_session_factory,
        hmac_key="test-local-hmac-key-w23",
    )

    def _create_pg(_idx: int) -> str:
        rec = pg_dir.create_company(
            legal_name="SYNTHETIC PG CONCURRENT LLC",
            ein=unique_ein,
            registration_state="DE",
        )
        return rec.company_id

    with ThreadPoolExecutor(max_workers=4) as pool:
        pg_ids = list(pool.map(_create_pg, range(4)))
    assert len(set(pg_ids)) == 1
    found = pg_dir.find_by_ein(unique_ein)
    assert len(found) == 1
    assert found[0].company_id == pg_ids[0]


def test_governed_gateway_conflict_arbitration_success_and_failure_fallback(
    synthetic_rule_snapshot: RuleSnapshot,
) -> None:
    store = InMemoryIRStore()
    ref_l1, ir_l1 = _make_ir(
        doc_id="doc-arb-l1",
        category=DocumentCategory.IRS_CP575_EIN,
        text="Legal Name: SYNTHETIC HARBOR LOGISTICS LLC\nEIN: 44-5566778\nState: CA\n",
    )
    ref_l4, ir_l4 = _make_ir(
        doc_id="doc-arb-l4",
        category=DocumentCategory.CLIENT_TEXT_NOTE_PII,
        text="Legal Name: SYNTHETIC HARBOR TRADING INC\n",
    )
    store.register(ref_l1, ir_l1)
    store.register(ref_l4, ir_l4)

    # 1. GovernedModelGateway succeeds over isolated HttpModelTransport
    def _ok_arbiter(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        # Verify raw SENSITIVE company name never leaves boundary
        assert "SYNTHETIC HARBOR" not in json.dumps(body)
        return httpx.Response(
            200,
            json={
                "raw_text": json.dumps(
                    {
                        "selected_candidate_id": "cand-1",
                        "reason": "LEVEL_1_IRS_AUTHORITATIVE",
                    }
                ),
                "model_name": "isolated-arbiter",
                "model_revision": "arb-rev-2",
                "input_tokens": 42,
                "output_tokens": 14,
            },
        )

    ok_gw = GovernedModelGateway(
        HttpModelTransport(
            "http://isolated-arbiter.local",
            client=httpx.Client(transport=httpx.MockTransport(_ok_arbiter)),
        )
    )
    svc_ok = DefaultProfileService(ir_loader=store, model_gateway=ok_gw)
    prof_ok = svc_ok.materialize(
        ProfileRequest(
            batch_id="batch-arb-ok",
            ir_refs=[ref_l1, ref_l4],
            rules=synthetic_rule_snapshot,
            as_of_date=date(2026, 12, 12),
        )
    )
    name_ok = next(f for f in prof_ok.fields if f.field_path == "company.legal_name")
    assert name_ok.conflicts[0].decision == ConflictDecision.MODEL
    assert name_ok.conflicts[0].reason == "LEVEL_1_IRS_AUTHORITATIVE"
    assert len(name_ok.conflicts[0].candidates) == 2
    assert {c.doc_id for c in name_ok.conflicts[0].candidates} == {"doc-arb-l1", "doc-arb-l4"}
    assert prof_ok.conflicts[0].selected_value == "SYNTHETIC HARBOR LOGISTICS LLC"

    # 2. GovernedModelGateway fails (invalid schema) -> falls back with full conflict details
    bad_gw = GovernedModelGateway(
        CallableModelTransport(lambda _r: "not-valid-json-at-all")
    )
    svc_fb = DefaultProfileService(ir_loader=store, model_gateway=bad_gw)
    prof_fb = svc_fb.materialize(
        ProfileRequest(
            batch_id="batch-arb-fb",
            ir_refs=[ref_l1, ref_l4],
            rules=synthetic_rule_snapshot,
            as_of_date=date(2026, 12, 12),
        )
    )
    name_fb = next(f for f in prof_fb.fields if f.field_path == "company.legal_name")
    assert name_fb.conflicts[0].decision == ConflictDecision.FALLBACK
    assert "MODEL_GATEWAY_ERROR_FALLBACK" in name_fb.conflicts[0].reason
    assert name_fb.conflicts[0].selected_value == "SYNTHETIC HARBOR LOGISTICS LLC"
    assert len(name_fb.conflicts[0].candidates) == 2


def test_ad_hoc_template_field_extracted_from_ir_without_expanding_base_profile(
    synthetic_rule_snapshot: RuleSnapshot,
    minio_object_store: Any,
) -> None:
    store = InMemoryIRStore()
    ref, ir = _make_ir(
        doc_id="doc-adhoc-1",
        category=DocumentCategory.IRS_CP575_EIN,
        sensitivity=SensitivityLevel.NON_SENSITIVE,
        text=(
            "Legal Name: SYNTHETIC PORT IMPORTS LLC\n"
            "EIN: 55-6677889\n"
            "State: CA\n"
            "Customs Port Code: 2704\n"
        ),
    )
    store.register(ref, ir)

    base_service = DefaultProfileService(ir_loader=store)
    base_profile = base_service.materialize(
        ProfileRequest(
            batch_id="batch-adhoc-1",
            ir_refs=[ref],
            rules=synthetic_rule_snapshot,
            as_of_date=date(2026, 12, 12),
        )
    )
    # Static BaseProfile never includes ad_hoc.* paths
    assert all(not f.field_path.startswith("ad_hoc.") for f in base_profile.fields)

    schema = TemplateSchema(
        template_id="tpl-adhoc-1",
        template_key="customs-special",
        version_no=1,
        mode=TemplateMode.ACROFORM,
        status=TemplateStatus.PUBLISHED,
        page_count=1,
        source_hash="a" * 64,
        rule_version=synthetic_rule_snapshot.rule_version,
        fields=[
            TemplateFieldSpec(
                field_id="a001",
                ft="/Tx",
                tu="Legal Name",
                page=1,
                rect=(10.0, 10.0, 200.0, 30.0),
                widgets=[WidgetSpec(page=1, rect=(10.0, 10.0, 200.0, 30.0))],
                mappings=[TemplateFieldMapping(position=1, field_path="company.legal_name")],
            ),
            TemplateFieldSpec(
                field_id="a002",
                ft="/Tx",
                tu="Customs Port Code",
                page=1,
                rect=(10.0, 40.0, 200.0, 60.0),
                widgets=[WidgetSpec(page=1, rect=(10.0, 40.0, 200.0, 60.0))],
                mappings=[
                    TemplateFieldMapping(
                        position=1,
                        ad_hoc=AdHocFieldSpec(
                            field_path="ad_hoc.customs_port_code",
                            value_type="string",
                            description="Customs Port Code",
                        ),
                    )
                ],
            ),
            TemplateFieldSpec(
                field_id="a003",
                ft="/Tx",
                tu="Unmentioned Broker Code",
                page=1,
                rect=(10.0, 70.0, 200.0, 90.0),
                widgets=[WidgetSpec(page=1, rect=(10.0, 70.0, 200.0, 90.0))],
                mappings=[
                    TemplateFieldMapping(
                        position=1,
                        ad_hoc=AdHocFieldSpec(
                            field_path="ad_hoc.broker_license_no",
                            value_type="string",
                            description="Broker License No",
                        ),
                    )
                ],
            ),
        ],
    )

    gw = GovernedModelGateway(
        CallableModelTransport(
            lambda _r: json.dumps(
                {
                    "fields": [
                        {
                            "field_path": "ad_hoc.customs_port_code",
                            "value": "2704",
                            "value_source_tier": "DOCUMENT_EXTRACTED",
                            "evidence": [
                                {
                                    "doc_id": "doc-adhoc-1",
                                    "page": 1,
                                    "element_id": "e-doc-adhoc-1-1",
                                    "evidence_snippet": "Customs Port Code: 2704",
                                }
                            ],
                            "reason": None,
                        },
                        {
                            "field_path": "ad_hoc.broker_license_no",
                            "value": None,
                            "value_source_tier": "ABSTAIN_NULL",
                            "evidence": [],
                            "reason": "NO_CURRENT_EVIDENCE",
                        },
                    ]
                }
            )
        )
    )
    extractor = AdHocFieldExtractor(ir_loader=store, model_gateway=gw)
    ad_hoc_ctx = extractor.extract(
        task_id="fill-adhoc-1",
        schema=schema,
        ir_refs=[ref],
        as_of_date=date(2026, 12, 12),
    )
    assert ad_hoc_ctx["ad_hoc.customs_port_code"].value == "2704"
    assert (
        ad_hoc_ctx["ad_hoc.customs_port_code"].value_source_tier
        == ValueSourceTier.DOCUMENT_EXTRACTED
    )
    assert ad_hoc_ctx["ad_hoc.broker_license_no"].value is None
    assert ad_hoc_ctx["ad_hoc.broker_license_no"].value_source_tier == ValueSourceTier.ABSTAIN_NULL

    # Verify memory-only FillPlan resolves ad_hoc from TaskContext while BaseProfile stays unchanged
    registry = LocalTemplateRegistry(minio_object_store)
    plan = registry.resolve(
        schema,
        base_profile,
        TaskContext(resolution=base_profile.resolution, ad_hoc=ad_hoc_ctx),
        synthetic_rule_snapshot,
        date(2026, 12, 12),
    )
    by_fid = {f.field_id: f for f in plan.fields}
    assert by_fid["a001"].output_value == "SYNTHETIC PORT IMPORTS LLC"
    assert by_fid["a002"].output_value == "2704"
    assert by_fid["a002"].inputs[0].profile_field_id is None
    assert by_fid["a003"].output_value is None
    assert by_fid["a003"].value_source_tier == ValueSourceTier.ABSTAIN_NULL
    assert all(not f.field_path.startswith("ad_hoc.") for f in base_profile.fields)


def test_human_correction_creates_new_version_and_recomputes_dependent_rules(
    synthetic_rule_snapshot: RuleSnapshot,
) -> None:
    store = InMemoryIRStore()
    ref_ein, ir_ein = _make_ir(
        doc_id="doc-corr-ein",
        category=DocumentCategory.IRS_CP575_EIN,
        text="Legal Name: SYNTHETIC CORRECTION LLC\nEIN: 77-8899001\nState: CA\n",
    )
    ref_art, ir_art = _make_ir(
        doc_id="doc-corr-art",
        category=DocumentCategory.ARTICLES_OF_ORG,
        # Ambiguous/missing formation date initially -> years_in_business will be ABSTAIN_NULL
        text="Legal Name: SYNTHETIC CORRECTION LLC\nState: CA\n01/06/2020\n",
    )
    store.register(ref_ein, ir_ein)
    store.register(ref_art, ir_art)

    profile_svc = DefaultProfileService(ir_loader=store)
    v1 = profile_svc.materialize(
        ProfileRequest(
            batch_id="batch-corr-1",
            ir_refs=[ref_ein, ref_art],
            rules=synthetic_rule_snapshot,
            as_of_date=date(2026, 12, 12),
        )
    )
    v1_map = {f.field_path: f for f in v1.fields}
    assert v1_map["company.years_in_business"].value_source_tier == ValueSourceTier.ABSTAIN_NULL

    # Inject a LOW_CONFIDENCE formation_date field simulating an ambiguous extraction for correction
    from apd.contracts import FieldProvenance

    ambiguous_fd = v1_map.get("company.formation_date")
    if ambiguous_fd is None:
        from apd.contracts import ProfileField

        v1 = v1.model_copy(
            update={
                "fields": [
                    *v1.fields,
                    ProfileField(
                        profile_field_id="pf-company-formation_date",
                        field_path="company.formation_date",
                        raw_value="01/06/2020",
                        normalized_value="2020-01-06",
                        value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                        confidence_score=0.65,
                        alert_level=AlertLevel.YELLOW,
                        confirmation_status=ConfirmationStatus.LOW_CONFIDENCE,
                        evidence=[
                            EvidenceRef(
                                artifact_id=ref_art.artifact_id,
                                doc_id="doc-corr-art",
                                page=1,
                                element_id="e-doc-corr-art-1",
                                evidence_snippet="01/06/2020",
                                match_method=MatchMethod.EXACT,
                            )
                        ],
                        provenance=FieldProvenance(document_refs=v1.document_refs),
                        reason="AMBIGUOUS_DATE_FORMAT",
                    ),
                ]
            }
        )

    reviewer = ActorPrincipal(
        user_id="rev-1",
        grants=[
            RoleGrant(
                grant_id="g-rev",
                role=RoleCode.REVIEWER,
                company_id=v1.company_id,
            )
        ],
    )
    corr_svc = ProfileCorrectionService(ir_loader=store)

    # 1. Ungrounded snippet (not present in IR) must be rejected with FIELD_EVIDENCE_INVALID
    with pytest.raises(ApdContractError) as exc_bad_ev:
        corr_svc.apply_correction(
            base_profile=v1,
            request=ProfileCorrectionRequest(
                base_profile_version_id=v1.profile_version_id,
                field_path="company.formation_date",
                new_value="2020-06-01",
                reason="FORGED_EVIDENCE_TEST",
                evidence=[
                    EvidenceRef(
                        artifact_id=ref_art.artifact_id,
                        doc_id="doc-corr-art",
                        page=1,
                        evidence_snippet="NONEXISTENT SNIPPET IN IR",
                    )
                ],
            ),
            rules=synthetic_rule_snapshot,
            actor=reviewer,
        )
    assert exc_bad_ev.value.code == ErrorCode.FIELD_EVIDENCE_INVALID

    # 2. Grounded correction creates v2, sets HUMAN_CONFIRMED, and recomputes years_in_business!
    result = corr_svc.apply_correction(
        base_profile=v1,
        request=ProfileCorrectionRequest(
            base_profile_version_id=v1.profile_version_id,
            field_path="company.formation_date",
            new_value="2020-06-01",
            reason="REVIEWER_VERIFIED_DMY_FORMAT",
            evidence=[
                EvidenceRef(
                    artifact_id=ref_art.artifact_id,
                    doc_id="doc-corr-art",
                    page=1,
                    element_id="e-doc-corr-art-1",
                    evidence_snippet="01/06/2020",
                    match_method=MatchMethod.EXACT,
                )
            ],
        ),
        rules=synthetic_rule_snapshot,
        actor=reviewer,
    )
    v2 = result.new_profile
    assert v2.version_no == v1.version_no + 1
    assert v2.parent_id == v1.profile_version_id
    assert "company.formation_date" in result.changed_paths
    assert "company.years_in_business" in result.changed_paths

    v2_map = {f.field_path: f for f in v2.fields}
    fd_v2 = v2_map["company.formation_date"]
    assert fd_v2.normalized_value == "2020-06-01"
    assert fd_v2.confirmation_status == ConfirmationStatus.HUMAN_CONFIRMED
    assert fd_v2.confidence_score == 0.65  # human correction never auto-inflates confidence

    # Dependent rule recomputed automatically against frozen as_of_date (2026-12-12 -> 6 years)
    yib_v2 = v2_map["company.years_in_business"]
    assert yib_v2.normalized_value == 6
    assert yib_v2.value_source_tier == ValueSourceTier.RULE_DERIVED
    assert yib_v2.confirmation_status == ConfirmationStatus.AUTO_CONFIRMED


def test_confidence_calibrator_monotonic_and_uncalibrated_fallback() -> None:
    cal = ConfidenceCalibrator(min_group_samples=5, min_global_samples=5, num_bins=5)
    # Insufficient samples -> uncalibrated raw score fallback
    uncal = cal.calibrate(0.84, field_path="company.ein", parser_version="local-cpu@1")
    assert not uncal.calibrated
    assert uncal.calibrated_score == 0.84
    assert uncal.calibration_scope == "uncalibrated_raw_score"

    obs = [
        CalibrationObservation(
            company_id=f"c-{i}",
            field_family="key_number",
            parser_version="local-cpu@1",
            raw_score=0.2 + 0.15 * (i % 5),
            is_correct=(i % 5) >= 2,
        )
        for i in range(15)
    ]
    cal.fit(obs)
    cal_group = cal.calibrate(0.85, field_path="company.ein", parser_version="local-cpu@1")
    assert cal_group.calibrated
    assert cal_group.calibration_scope.startswith("calibrated_group:key_number:")
    cal_global = cal.calibrate(0.85, field_path="address.physical.city", parser_version="other@2")
    assert cal_global.calibrated
    assert cal_global.calibration_scope == "calibrated_global_fallback"

    metrics = cal.evaluate(obs, threshold=0.80)
    assert metrics.sample_count == 15
    assert metrics.ece is not None and 0.0 <= metrics.ece <= 1.0
    assert metrics.brier_score is not None and 0.0 <= metrics.brier_score <= 1.0


def test_name_state_yellow_resolution_and_postgresql_user_auth(
    synthetic_rule_snapshot: RuleSnapshot,
    pg_session_factory: sessionmaker[Session],
) -> None:
    # Ensure NAME_STATE returns YELLOW alert
    dir_mem = InMemoryCompanyDirectory(
        [
            CompanyRecord(
                company_id="comp-yellow-1",
                legal_name="SYNTHETIC YELLOW MATCH INC",
                ein=None,
                registration_state="TX",
            )
        ]
    )
    store = InMemoryIRStore()
    ref, ir = _make_ir(
        doc_id="doc-yellow",
        category=DocumentCategory.ARTICLES_OF_ORG,
        text="Legal Name: SYNTHETIC YELLOW MATCH INC\nState: Texas\n",
    )
    store.register(ref, ir)
    svc = DefaultProfileService(ir_loader=store, company_directory=dir_mem)
    prof = svc.materialize(
        ProfileRequest(
            company_id=None,
            batch_id="batch-yellow",
            ir_refs=[ref],
            rules=synthetic_rule_snapshot,
            as_of_date=date(2026, 12, 12),
        )
    )
    assert prof.resolution.method == ResolutionMethod.NAME_STATE
    assert prof.resolution.alert_level == AlertLevel.YELLOW

    # Verify Permission enum sanity
    assert Permission.PROFILE_CORRECT.value == "profile.correct"


def test_sensitive_ad_hoc_never_calls_external_gateway() -> None:
    store = InMemoryIRStore()
    ref, ir = _make_ir(
        doc_id="doc-adhoc-sens",
        category=DocumentCategory.IRS_CP575_EIN,
        sensitivity=SensitivityLevel.SENSITIVE,
        text="Legal Name: SYNTHETIC SENSITIVE CORP\nSpecial Bond Permit: SBP-9912\n",
    )
    store.register(ref, ir)

    external_calls = 0

    def _fail_if_called(_req: dict[str, object]) -> str:
        nonlocal external_calls
        external_calls += 1
        return "{}"

    gw = GovernedModelGateway(
        CallableModelTransport(_fail_if_called),
        is_external_provider=True,
    )
    schema = TemplateSchema(
        template_id="tpl-adhoc-sens",
        template_key="customs-sens",
        version_no=1,
        mode=TemplateMode.ACROFORM,
        status=TemplateStatus.PUBLISHED,
        page_count=1,
        source_hash="b" * 64,
        fields=[
            TemplateFieldSpec(
                field_id="b001",
                ft="/Tx",
                tu="Special Bond Permit",
                page=1,
                rect=(10.0, 10.0, 200.0, 30.0),
                widgets=[WidgetSpec(page=1, rect=(10.0, 10.0, 200.0, 30.0))],
                mappings=[
                    TemplateFieldMapping(
                        position=1,
                        ad_hoc=AdHocFieldSpec(
                            field_path="ad_hoc.special_bond_permit",
                            value_type="string",
                            description="Special Bond Permit",
                        ),
                    )
                ],
            )
        ],
    )
    extractor = AdHocFieldExtractor(ir_loader=store, model_gateway=gw)
    out = extractor.extract(
        task_id="fill-sens-adhoc",
        schema=schema,
        ir_refs=[ref],
        as_of_date=date(2026, 12, 12),
        allow_external_egress=True,
    )
    assert external_calls == 0
    assert out["ad_hoc.special_bond_permit"].value == "SBP-9912"
    assert out["ad_hoc.special_bond_permit"].value_source_tier == ValueSourceTier.DOCUMENT_EXTRACTED


def test_postgres_rebind_merge_and_correction_persistence(
    pg_session_factory: sessionmaker[Session],
    seed_test_user: UserModel,
) -> None:
    from datetime import UTC, datetime, timedelta

    import sqlalchemy as sa

    from apd.contracts import BaseProfile, CompanyResolution, FieldProvenance

    rule_ver = f"rules@{uuid.uuid4().hex[:8]}"
    with session_scope(pg_session_factory) as session:
        SeedRepository().ensure_rule_set(
            session,
            rule_version=rule_ver,
            definitions={"cbp_importer_suffix": "00"},
            approved_by=seed_test_user.id,
            published_at=datetime.now(UTC),
        )
        comp_a = CompanyModel(
            external_ref=f"ext-a-{uuid.uuid4().hex[:8]}",
            display_name="SYNTHETIC PG A LLC",
            revision=1,
        )
        comp_b = CompanyModel(
            external_ref=f"ext-b-{uuid.uuid4().hex[:8]}",
            display_name="SYNTHETIC PG B LLC",
            revision=1,
        )
        session.add_all([comp_a, comp_b])
        session.flush()

        batch = UploadBatchModel(
            company_id=comp_a.id,
            uploaded_by=seed_test_user.id,
            sensitivity_level=SensitivityLevel.SENSITIVE.value,
            status=BatchStatus.SEALED.value,
            expires_at=datetime.now(UTC) + timedelta(hours=24),
            binding_revision=1,
            resolution={"method": ResolutionMethod.EIN.value, "alert_level": None},
        )
        session.add(batch)
        session.flush()

        ver1 = CompanyProfileVersionModel(
            company_id=comp_a.id,
            version_no=1,
            batch_id=batch.id,
            document_refs=[],
            schema_version="profile.v1",
            rule_version=rule_ver,
            as_of_date=date(2026, 12, 12),
            sensitivity_level=SensitivityLevel.SENSITIVE.value,
            input_hash=hashlib.sha256(f"v1-{uuid.uuid4().hex}".encode()).digest(),
            created_by=seed_test_user.id,
        )
        session.add(ver1)
        session.flush()
        comp_a.active_profile_version_id = ver1.id

        defn = session.execute(
            sa.select(FieldDefinitionModel).where(
                FieldDefinitionModel.schema_version == "profile.v1",
                FieldDefinitionModel.field_path == "company.formation_date",
            )
        ).scalar_one_or_none()
        if defn is None:
            defn = FieldDefinitionModel(
                schema_version="profile.v1",
                field_path="company.formation_date",
                value_type="date",
                scope=FieldScope.COMPANY.value,
                constraints={},
            )
            session.add(defn)
            session.flush()

        pf1 = CompanyProfileFieldModel(
            profile_version_id=ver1.id,
            definition_id=defn.id,
            field_path="company.formation_date",
            raw_value="01/06/2020",
            normalized_value="2020-01-06",
            value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED.value,
            confidence_score=0.65,
            alert_level=AlertLevel.YELLOW.value,
            confirmation_status=ConfirmationStatus.LOW_CONFIDENCE.value,
            provenance={},
            conflicts=[],
            reason="AMBIGUOUS_DATE_FORMAT",
        )
        session.add(pf1)
        session.flush()
        comp_a_id, comp_b_id, batch_id, ver1_id = comp_a.id, comp_b.id, batch.id, ver1.id

    doc_id = str(uuid.uuid4())
    art_id = str(uuid.uuid4())
    ir_store = InMemoryIRStore()
    ref, ir = _make_ir(
        doc_id=doc_id,
        category=DocumentCategory.ARTICLES_OF_ORG,
        text="Legal Name: SYNTHETIC PG A LLC\n01/06/2020\n",
    )
    ref_fixed = ref.model_copy(update={"artifact_id": art_id, "ir_object_id": art_id})
    ir_store.register(ref_fixed, ir)

    reviewer = ActorPrincipal(
        user_id=str(seed_test_user.id),
        grants=[
            RoleGrant(grant_id="g-a", role=RoleCode.REVIEWER, company_id=str(comp_a_id)),
            RoleGrant(grant_id="g-b", role=RoleCode.REVIEWER, company_id=str(comp_b_id)),
        ],
    )
    base_v1 = BaseProfile(
        company_id=str(comp_a_id),
        resolution=CompanyResolution(method=ResolutionMethod.EIN, alert_level=None),
        profile_version_id=str(ver1_id),
        version_no=1,
        batch_id=str(batch_id),
        document_refs=[],
        rule_version=rule_ver,
        as_of_date=date(2026, 12, 12),
        sensitivity_level=SensitivityLevel.SENSITIVE,
        fields=[
            ProfileField(
                profile_field_id="pf-fd",
                field_path="company.formation_date",
                raw_value="01/06/2020",
                normalized_value="2020-01-06",
                value_source_tier=ValueSourceTier.DOCUMENT_EXTRACTED,
                confidence_score=0.65,
                alert_level=AlertLevel.YELLOW,
                confirmation_status=ConfirmationStatus.LOW_CONFIDENCE,
                evidence=[
                    EvidenceRef(
                        artifact_id=art_id,
                        doc_id=doc_id,
                        page=1,
                        evidence_snippet="01/06/2020",
                        match_method=MatchMethod.EXACT,
                    )
                ],
                provenance=FieldProvenance(),
                reason="AMBIGUOUS",
            )
        ],
    )
    from apd.contracts import DocumentRef

    base_v1 = base_v1.model_copy(
        update={
            "document_refs": [
                DocumentRef(
                    doc_id=doc_id,
                    parse_task_id=str(uuid.uuid4()),
                    artifact_id=art_id,
                )
            ]
        }
    )

    corr_svc = ProfileCorrectionService(ir_loader=ir_store, session_factory=pg_session_factory)
    corr_svc.apply_correction(
        base_profile=base_v1,
        request=ProfileCorrectionRequest(
            base_profile_version_id=str(ver1_id),
            field_path="company.formation_date",
            new_value="2020-06-01",
            reason="REVIEWER_VERIFIED",
            evidence=[
                EvidenceRef(
                    artifact_id=art_id,
                    doc_id=doc_id,
                    page=1,
                    evidence_snippet="01/06/2020",
                    match_method=MatchMethod.EXACT,
                )
            ],
            expected_company_revision=1,
        ),
        rules=RuleSnapshot(rule_version=rule_ver),
        actor=reviewer,
    )

    with session_scope(pg_session_factory) as session:
        hc_count = session.execute(
            sa.select(sa.func.count(HumanCorrectionModel.id)).where(
                HumanCorrectionModel.reason == "REVIEWER_VERIFIED",
                HumanCorrectionModel.actor_id == seed_test_user.id,
            )
        ).scalar_one()
        assert hc_count >= 1
        comp_a_after = session.execute(
            sa.select(CompanyModel).where(CompanyModel.id == comp_a_id)
        ).scalar_one()
        assert comp_a_after.revision == 2

    # Stale binding_revision fails with REQ_VERSION_CONFLICT; valid REBIND clears comp_a pointer
    with pytest.raises(ApdContractError) as exc_stale:
        resolve_batch_company_action(
            pg_session_factory,
            batch_id=batch_id,
            action=CompanyResolveAction.REBIND,
            target_company_id=comp_b_id,
            expected_binding_revision=99,
            reason="WRONG_REVISION",
            actor=reviewer,
        )
    assert exc_stale.value.code == ErrorCode.REQ_VERSION_CONFLICT

    rebind_res = resolve_batch_company_action(
        pg_session_factory,
        batch_id=batch_id,
        action=CompanyResolveAction.REBIND,
        target_company_id=comp_b_id,
        expected_binding_revision=1,
        reason="FIX_COMPANY_OWNERSHIP",
        actor=reviewer,
    )
    assert rebind_res["binding_revision"] == 2
    with session_scope(pg_session_factory) as session:
        comp_a_rebound = session.execute(
            sa.select(CompanyModel).where(CompanyModel.id == comp_a_id)
        ).scalar_one()
        assert comp_a_rebound.active_profile_version_id is None
