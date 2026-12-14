"""Unit tests for Wave 3 W34 offline review, zero backflow, idempotency, and de-valued drafts."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from apd.contracts import (
    ApdContractError,
    AuditAction,
    ErrorCode,
    EvalSplit,
    EvidenceRef,
    FeedbackReviewRequest,
    FeedbackReviewResult,
    FeedbackService,
    FeedbackTargetKind,
    ReviewStatus,
    RoleCode,
    SensitivityLevel,
)
from apd.feedback import (
    CorrectionExportContext,
    LocalFeedbackService,
    PendingCorrectionRecord,
    compute_feedback_dedup_key,
)
from apd.policy import ActorPrincipal, RoleGrant


def _make_review_request(
    *,
    correction_id: str = "corr-1",
    target_kind: FeedbackTargetKind = FeedbackTargetKind.PROFILE_FIELD,
    actor_id: str = "operator-1",
    reviewer_id: str = "reviewer-1",
    decision: ReviewStatus = ReviewStatus.APPROVED,
    evidence_verified: bool = True,
    scope_verified: bool = True,
    reason: str = "VERIFIED_AGAINST_CP575",
    snippet: str = "SYNTHETIC EXAMPLE LOGISTICS LLC",
    source_digest: str = "a" * 64,
) -> FeedbackReviewRequest:
    if target_kind == FeedbackTargetKind.PROFILE_FIELD:
        return FeedbackReviewRequest(
            correction_id=correction_id,
            target_kind=target_kind,
            profile_field_id="pf-1",
            result_version_id="pv-2",
            actor_id=actor_id,
            reviewer_id=reviewer_id,
            decision=decision,  # type: ignore[arg-type]
            reason=reason,
            evidence_verified=evidence_verified,
            scope_verified=scope_verified,
            source_digest=source_digest,
            evidence=[
                EvidenceRef(
                    doc_id="doc-1",
                    page=1,
                    element_id="el-1",
                    evidence_snippet=snippet,
                )
            ],
        )
    return FeedbackReviewRequest(
        correction_id=correction_id,
        target_kind=target_kind,
        template_field_id="tf-1",
        result_template_id="tpl-2",
        actor_id=actor_id,
        reviewer_id=reviewer_id,
        decision=decision,  # type: ignore[arg-type]
        reason=reason,
        evidence_verified=evidence_verified,
        scope_verified=scope_verified,
        source_digest=source_digest,
        evidence=[
            EvidenceRef(
                doc_id="doc-1",
                page=1,
                element_id="el-1",
                evidence_snippet=snippet,
            )
        ],
    )


def test_local_feedback_service_satisfies_protocol_and_rbac() -> None:
    service = LocalFeedbackService(now_fn=lambda: datetime(2026, 12, 14, 10, 0, tzinfo=UTC))
    assert isinstance(service, FeedbackService)

    req = _make_review_request()

    # OPERATOR lacks FEEDBACK_REVIEW permission
    operator_principal = ActorPrincipal(
        user_id="reviewer-1",
        grants=[RoleGrant(grant_id="g-op", role=RoleCode.OPERATOR)],
    )
    with pytest.raises(ApdContractError) as exc_info:
        service.review(req, reviewer_principal=operator_principal)
    assert exc_info.value.code == ErrorCode.AUTH_FORBIDDEN

    # Independent REVIEWER succeeds and emits FEEDBACK_REVIEWED audit
    reviewer_principal = ActorPrincipal(
        user_id="reviewer-1",
        grants=[RoleGrant(grant_id="g-rev", role=RoleCode.REVIEWER)],
    )
    res = service.review(req, reviewer_principal=reviewer_principal)
    assert res.review_status == ReviewStatus.APPROVED
    assert res.reviewed_by == "reviewer-1"
    assert res.review_audit_id.startswith("audit-rev-")
    assert len(service.audit_entries) == 1
    assert service.audit_entries[0].action == AuditAction.FEEDBACK_REVIEWED

    # Idempotent repeat review returns identical result without extra audit
    res_repeat = service.review(req, reviewer_principal=reviewer_principal)
    assert res_repeat == res
    assert len(service.audit_entries) == 1

    # Conflicting decision on already-reviewed correction raises TASK_STATE_CONFLICT
    conflict_req = _make_review_request(decision=ReviewStatus.REJECTED)
    with pytest.raises(ApdContractError) as conflict_exc:
        service.review(conflict_req)
    assert conflict_exc.value.code == ErrorCode.TASK_STATE_CONFLICT


def test_zero_backflow_for_unreviewed_self_reviewed_and_rejected() -> None:
    service = LocalFeedbackService(now_fn=lambda: datetime(2026, 12, 14, 10, 0, tzinfo=UTC))

    # 1. Pending (unreviewed) correction
    service.register_pending_correction(
        PendingCorrectionRecord(
            correction_id="corr-pending",
            target_kind=FeedbackTargetKind.PROFILE_FIELD,
            profile_field_id="pf-p",
            result_version_id="pv-p",
            actor_id="operator-1",
            review_status=ReviewStatus.PENDING,
            reason="AWAITING_REVIEW",
            source_digest="c" * 64,
            evidence=[EvidenceRef(doc_id="doc-p", page=1, evidence_snippet="SYNTHETIC PENDING")],
        )
    )

    # 2. Forged self-reviewed entry in pending store
    service.register_pending_correction(
        PendingCorrectionRecord(
            correction_id="corr-self",
            target_kind=FeedbackTargetKind.PROFILE_FIELD,
            profile_field_id="pf-s",
            result_version_id="pv-s",
            actor_id="user-same",
            review_status=ReviewStatus.APPROVED,
            reviewed_by="user-same",
            evidence_verified=True,
            scope_verified=True,
            reason="SELF_APPROVED",
            source_digest="d" * 64,
            evidence=[EvidenceRef(doc_id="doc-s", page=1, evidence_snippet="SYNTHETIC SELF")],
        )
    )

    # 3. Rejected correction via independent review
    rejected_req = _make_review_request(
        correction_id="corr-rejected",
        decision=ReviewStatus.REJECTED,
        evidence_verified=False,
        scope_verified=False,
        reason="EVIDENCE_MISMATCH",
    )
    rejected_res = service.review(rejected_req)
    assert rejected_res.review_status == ReviewStatus.REJECTED

    # Direct export_feedback on rejected result must fail
    with pytest.raises(ApdContractError) as exc_info:
        service.export_feedback(
            [rejected_res],
            holdout_company_ids=["comp-holdout-9"],
            base_rule_version="rules@1",
            dataset_key="golden-v2",
        )
    assert exc_info.value.code == ErrorCode.TASK_STATE_CONFLICT

    # State-wide export emits ZERO rule drafts and ZERO golden drafts
    batch, stats = service.export_approved_from_state(
        holdout_company_ids=["comp-holdout-9"],
        base_rule_version="rules@1",
        dataset_key="golden-v2",
    )
    assert batch.approved_reviews == []
    assert batch.rule_drafts == []
    assert batch.golden_sample_drafts == []
    assert batch.auto_published is False
    assert stats.approved_review_count == 0
    assert stats.skipped_unreviewed_count == 1
    assert stats.skipped_rejected_count == 1
    assert stats.skipped_self_review_count == 1
    assert stats.rule_draft_count == 0
    assert stats.golden_draft_count == 0

    # Forged FeedbackReviewResult with reviewer == actor in context is also blocked
    forged_result = FeedbackReviewResult(
        correction_id="corr-forged",
        target_kind=FeedbackTargetKind.PROFILE_FIELD,
        review_status=ReviewStatus.APPROVED,
        reviewed_by="forged-actor",
        review_audit_id="audit-forged",
        source_digest="e" * 64,
        dedup_key="e" * 64,
        reviewed_at=datetime(2026, 12, 14, 10, 0, tzinfo=UTC),
    )
    service.register_context(
        CorrectionExportContext(
            correction_id="corr-forged",
            target_kind=FeedbackTargetKind.PROFILE_FIELD,
            actor_id="forged-actor",
            field_path="company.legal_name",
            source_company_id="comp-1",
            source_digest="e" * 64,
            evidence=[EvidenceRef(doc_id="doc-f", page=1, evidence_snippet="SYNTHETIC")],
            reason="FORGED",
        )
    )
    with pytest.raises(ApdContractError) as forged_exc:
        service.export_feedback(
            [forged_result],
            holdout_company_ids=[],
            base_rule_version="rules@1",
            dataset_key="golden-v2",
        )
    assert forged_exc.value.code == ErrorCode.AUTH_FORBIDDEN


def test_approved_idempotent_export_emits_single_rule_and_golden_draft_unpublished() -> None:
    service = LocalFeedbackService(now_fn=lambda: datetime(2026, 12, 14, 10, 0, tzinfo=UTC))
    req = _make_review_request(
        correction_id="corr-approved-1",
        target_kind=FeedbackTargetKind.TEMPLATE_FIELD,
        reason="FIX_ENTITY_SUFFIX",
    )
    ctx = CorrectionExportContext(
        correction_id="corr-approved-1",
        target_kind=FeedbackTargetKind.TEMPLATE_FIELD,
        actor_id="operator-1",
        field_path="company.legal_name",
        source_company_id="comp-train-1",
        split=EvalSplit.TRAIN,
        source_digest=req.source_digest,
        evidence=req.evidence,
        old_value="SYNTHETIC EXAMPLE LOGISTICS L.L.C.",
        new_value="SYNTHETIC EXAMPLE LOGISTICS LLC",
        reason=req.reason,
        expected_fields={"company.legal_name": "SYNTHETIC EXAMPLE LOGISTICS LLC"},
    )
    rev = service.review(req, context=ctx)
    assert rev.dedup_key == compute_feedback_dedup_key(
        correction_id=req.correction_id,
        target_kind=req.target_kind,
        source_digest=req.source_digest,
    )

    # First export + duplicate review entry in same call -> still 1 rule draft + 1 golden draft
    batch1 = service.export_feedback(
        [rev, rev],
        holdout_company_ids=["comp-holdout-9"],
        base_rule_version="rules@1",
        dataset_key="golden-customs-v2",
    )
    assert len(batch1.approved_reviews) == 1
    assert len(batch1.rule_drafts) == 1
    assert len(batch1.golden_sample_drafts) == 1
    assert batch1.auto_published is False

    rule_draft = batch1.rule_drafts[0]
    assert rule_draft.published is False
    assert rule_draft.base_rule_version == "rules@1"
    assert rule_draft.rollback_rule_version == "rules@1"
    assert rule_draft.draft_rule_version != "rules@1"
    assert rule_draft.source_correction_ids == ["corr-approved-1"]
    assert rule_draft.review_audit_ids == [rev.review_audit_id]

    golden_draft = batch1.golden_sample_drafts[0]
    assert golden_draft.auto_frozen is False
    assert golden_draft.sensitivity_level == SensitivityLevel.NON_SENSITIVE
    assert golden_draft.split == EvalSplit.TRAIN
    assert golden_draft.source_company_id == "comp-train-1"
    assert golden_draft.expected_fields == {"company.legal_name": "SYNTHETIC EXAMPLE LOGISTICS LLC"}

    # Second call is strictly idempotent and adds no duplicate state or audit entries
    batch2 = service.export_feedback(
        [rev],
        holdout_company_ids=["comp-holdout-9"],
        base_rule_version="rules@1",
        dataset_key="golden-customs-v2",
    )
    assert batch2 == batch1
    assert len(service.state.rule_drafts_by_dedup) == 1
    assert len(service.state.golden_drafts_by_dedup) == 1
    export_audits = [a for a in service.audit_entries if a.action == AuditAction.FEEDBACK_EXPORTED]
    assert len(export_audits) == 1


def test_devalued_rule_blocks_raw_pii_and_credentials() -> None:
    service = LocalFeedbackService(now_fn=lambda: datetime(2026, 12, 14, 10, 0, tzinfo=UTC))

    # Credential in review reason is rejected immediately
    cred_token = "pw" + "d=SyntheticTestVal123"
    bad_req = _make_review_request(
        correction_id="corr-cred",
        reason=f"INVALID {cred_token}",
    )
    with pytest.raises(ApdContractError) as cred_exc:
        service.review(bad_req)
    assert cred_exc.value.code == ErrorCode.POLICY_EGRESS_DENIED

    # Custom rule draft leaking raw EIN / email / literal is blocked on export
    req = _make_review_request(correction_id="corr-leak")
    leaky_ctx = CorrectionExportContext(
        correction_id="corr-leak",
        target_kind=FeedbackTargetKind.PROFILE_FIELD,
        actor_id="operator-1",
        field_path="company.ein",
        source_company_id="comp-train-2",
        source_digest=req.source_digest,
        evidence=req.evidence,
        old_value="12-3456789",
        new_value="12-3456789",
        reason=req.reason,
        devalued_condition={"match_pattern": "12-3456789"},
    )
    rev = service.review(req, context=leaky_ctx)
    with pytest.raises(ApdContractError) as leak_exc:
        service.export_feedback(
            [rev],
            holdout_company_ids=[],
            base_rule_version="rules@1",
            dataset_key="golden-v2",
        )
    assert leak_exc.value.code == ErrorCode.POLICY_EGRESS_DENIED


def test_auto_devalued_rule_strips_raw_pii_values_and_isolates_holdout_golden() -> None:
    service = LocalFeedbackService(now_fn=lambda: datetime(2026, 12, 14, 10, 0, tzinfo=UTC))
    fake_ein = "98-7654321"
    fake_email = "owner@example-client.invalid"
    req = _make_review_request(
        correction_id="corr-holdout-ein",
        snippet=f"EIN {fake_ein} Contact {fake_email}",
    )
    ctx = CorrectionExportContext(
        correction_id="corr-holdout-ein",
        target_kind=FeedbackTargetKind.PROFILE_FIELD,
        actor_id="operator-1",
        field_path="company.ein",
        source_company_id="comp-holdout-9",
        split=EvalSplit.TRAIN,  # Even if marked TRAIN, holdout isolation moves it to HOLDOUT
        source_digest=req.source_digest,
        evidence=req.evidence,
        old_value=fake_ein,
        new_value=fake_ein,
        reason=req.reason,
        expected_fields={"company.ein": fake_ein, "contact.email": fake_email},
    )
    rev = service.review(req, context=ctx)
    batch = service.export_feedback(
        [rev],
        holdout_company_ids=["comp-holdout-9"],
        base_rule_version="rules@1",
        dataset_key="golden-v2",
    )

    rule_json = batch.rule_drafts[0].model_dump_json()
    assert fake_ein not in rule_json
    assert fake_email not in rule_json
    assert batch.rule_drafts[0].anti_example_pattern["old_shape"] == "PATTERN:DD-DDDDDDD"

    golden = batch.golden_sample_drafts[0]
    assert golden.split == EvalSplit.HOLDOUT
    golden_json = golden.model_dump_json()
    assert fake_ein not in golden_json
    assert fake_email not in golden_json
    expected: dict[str, Any] = golden.expected_fields
    assert expected["company.ein"] == "[REDACTED_EIN]"
    assert expected["contact.email"] == "[REDACTED_EMAIL]"


def test_standalone_reviews_and_unverified_records_rejected_everywhere() -> None:
    """Blocker 2 regression: standalone reviews without verified PendingCorrectionRecord fail."""
    service = LocalFeedbackService(now_fn=lambda: datetime(2026, 12, 14, 10, 0, tzinfo=UTC))
    standalone = FeedbackReviewResult(
        correction_id="corr-standalone-1",
        target_kind=FeedbackTargetKind.PROFILE_FIELD,
        review_status=ReviewStatus.APPROVED,
        reviewed_by="reviewer-1",
        review_audit_id="audit-standalone-1",
        source_digest="a" * 64,
        dedup_key=compute_feedback_dedup_key(
            correction_id="corr-standalone-1",
            target_kind=FeedbackTargetKind.PROFILE_FIELD,
            source_digest="a" * 64,
        ),
        reviewed_at=datetime(2026, 12, 14, 10, 0, tzinfo=UTC),
    )
    service.register_context(
        CorrectionExportContext(
            correction_id="corr-standalone-1",
            target_kind=FeedbackTargetKind.PROFILE_FIELD,
            actor_id="operator-1",
            field_path="company.legal_name",
            source_company_id="comp-train-1",
            source_digest="a" * 64,
            evidence=[EvidenceRef(doc_id="doc-s", page=1, evidence_snippet="SYNTHETIC")],
            reason="STANDALONE_ATTEMPT",
        )
    )
    service.state.reviews["corr-standalone-1"] = standalone

    with pytest.raises(ApdContractError) as exc_state:
        service.export_approved_from_state(
            holdout_company_ids=[],
            base_rule_version="rules@1",
            dataset_key="golden-v2",
        )
    assert exc_state.value.code == ErrorCode.TASK_STATE_CONFLICT

    with pytest.raises(ApdContractError) as exc_direct:
        service.export_feedback(
            [standalone],
            holdout_company_ids=[],
            base_rule_version="rules@1",
            dataset_key="golden-v2",
        )
    assert exc_direct.value.code == ErrorCode.TASK_STATE_CONFLICT

    # SFT export also excludes standalone reviews without verified PendingCorrectionRecord
    sft_out = service.prepare_sft_export()
    assert sft_out.approved_correction_count == 0
    assert sft_out.excluded_unapproved_count == 1
    assert len(sft_out.records) == 0

    # Even with PendingCorrectionRecord, missing evidence_verified or scope_verified is blocked
    service.state.corrections["corr-standalone-1"] = PendingCorrectionRecord(
        correction_id="corr-standalone-1",
        target_kind=FeedbackTargetKind.PROFILE_FIELD,
        profile_field_id="pf-1",
        result_version_id="pv-1",
        actor_id="operator-1",
        review_status=ReviewStatus.APPROVED,
        reviewed_by="reviewer-1",
        evidence_verified=False,
        scope_verified=True,
        reason="MISSING_EVIDENCE_VERIFY",
        source_digest="a" * 64,
        evidence=[EvidenceRef(doc_id="doc-s", page=1, evidence_snippet="SYNTHETIC")],
        review_result=standalone,
    )
    batch, stats = service.export_approved_from_state(
        holdout_company_ids=[],
        base_rule_version="rules@1",
        dataset_key="golden-v2",
    )
    assert len(batch.approved_reviews) == 0
    assert stats.skipped_unreviewed_count == 1

    with pytest.raises(ApdContractError) as exc_ev:
        service.export_feedback(
            [standalone],
            holdout_company_ids=[],
            base_rule_version="rules@1",
            dataset_key="golden-v2",
        )
    assert exc_ev.value.code == ErrorCode.FIELD_EVIDENCE_INVALID


def test_forged_mismatched_pending_review_result_rejected_everywhere() -> None:
    """R2 regression: mismatched or forged pending.review_result cannot bypass review()."""
    service = LocalFeedbackService(now_fn=lambda: datetime(2026, 12, 14, 10, 0, tzinfo=UTC))
    digest = "a" * 64
    forged_rev = FeedbackReviewResult(
        correction_id="corr-forged-rr",
        target_kind=FeedbackTargetKind.PROFILE_FIELD,
        review_status=ReviewStatus.APPROVED,
        reviewed_by="reviewer-1",
        review_audit_id="audit-rev-forged",
        source_digest=digest,
        dedup_key=compute_feedback_dedup_key(
            correction_id="corr-forged-rr",
            target_kind=FeedbackTargetKind.PROFILE_FIELD,
            source_digest=digest,
        ),
        reviewed_at=datetime(2026, 12, 14, 10, 0, tzinfo=UTC),
    )

    # 1. register_pending_correction rejects a PENDING record carrying an APPROVED review_result
    with pytest.raises(ApdContractError) as exc_reg_pending:
        service.register_pending_correction(
            PendingCorrectionRecord(
                correction_id="corr-forged-rr",
                target_kind=FeedbackTargetKind.PROFILE_FIELD,
                profile_field_id="pf-1",
                result_version_id="pv-1",
                actor_id="operator-1",
                review_status=ReviewStatus.PENDING,
                reason="FORGED_RR_ON_PENDING",
                source_digest=digest,
                evidence=[EvidenceRef(doc_id="doc-1", page=1, evidence_snippet="SYNTHETIC")],
                review_result=forged_rev,
            )
        )
    assert exc_reg_pending.value.code == ErrorCode.TASK_STATE_CONFLICT
    assert "corr-forged-rr" not in service.state.corrections

    # 2. register_pending_correction rejects APPROVED record with unissued review_result
    with pytest.raises(ApdContractError) as exc_reg_unissued:
        service.register_pending_correction(
            PendingCorrectionRecord(
                correction_id="corr-forged-rr",
                target_kind=FeedbackTargetKind.PROFILE_FIELD,
                profile_field_id="pf-1",
                result_version_id="pv-1",
                actor_id="operator-1",
                review_status=ReviewStatus.APPROVED,
                reviewed_by="reviewer-1",
                review_audit_id="audit-rev-forged",
                evidence_verified=True,
                scope_verified=True,
                reason="FORGED_APPROVED_WITHOUT_REVIEW",
                source_digest=digest,
                evidence=[EvidenceRef(doc_id="doc-1", page=1, evidence_snippet="SYNTHETIC")],
                review_result=forged_rev,
            )
        )
    assert exc_reg_unissued.value.code == ErrorCode.TASK_STATE_CONFLICT

    # 3. Direct state tampering with mismatched pending.review_result fails all export paths
    service.register_context(
        CorrectionExportContext(
            correction_id="corr-forged-rr",
            target_kind=FeedbackTargetKind.PROFILE_FIELD,
            actor_id="operator-1",
            field_path="company.legal_name",
            source_company_id="comp-train-1",
            source_digest=digest,
            evidence=[EvidenceRef(doc_id="doc-1", page=1, evidence_snippet="SYNTHETIC")],
            reason="TAMPER_TEST",
        )
    )
    service.state.reviews["corr-forged-rr"] = forged_rev
    service.state.corrections["corr-forged-rr"] = PendingCorrectionRecord(
        correction_id="corr-forged-rr",
        target_kind=FeedbackTargetKind.PROFILE_FIELD,
        profile_field_id="pf-1",
        result_version_id="pv-1",
        actor_id="operator-1",
        review_status=ReviewStatus.APPROVED,
        reviewed_by="reviewer-2",  # mismatches forged_rev.reviewed_by="reviewer-1"
        review_audit_id="audit-rev-other",
        evidence_verified=True,
        scope_verified=True,
        reason="TAMPER_TEST",
        source_digest=digest,
        evidence=[EvidenceRef(doc_id="doc-1", page=1, evidence_snippet="SYNTHETIC")],
        review_result=forged_rev,
    )

    with pytest.raises(ApdContractError) as exc_exp_state:
        service.export_approved_from_state(
            holdout_company_ids=[],
            base_rule_version="rules@1",
            dataset_key="golden-v2",
        )
    assert exc_exp_state.value.code == ErrorCode.TASK_STATE_CONFLICT

    with pytest.raises(ApdContractError) as exc_exp_direct:
        service.export_feedback(
            [forged_rev],
            holdout_company_ids=[],
            base_rule_version="rules@1",
            dataset_key="golden-v2",
        )
    assert exc_exp_direct.value.code == ErrorCode.AUTH_FORBIDDEN

    # Same reviewed_by but mismatched review_audit_id / pending.review_result -> TASK_STATE_CONFLICT
    service.state.corrections["corr-forged-rr"] = PendingCorrectionRecord(
        correction_id="corr-forged-rr",
        target_kind=FeedbackTargetKind.PROFILE_FIELD,
        profile_field_id="pf-1",
        result_version_id="pv-1",
        actor_id="operator-1",
        review_status=ReviewStatus.APPROVED,
        reviewed_by="reviewer-1",
        review_audit_id="audit-rev-different",
        evidence_verified=True,
        scope_verified=True,
        reason="TAMPER_AUDIT_ID",
        source_digest=digest,
        evidence=[EvidenceRef(doc_id="doc-1", page=1, evidence_snippet="SYNTHETIC")],
        review_result=forged_rev,
    )
    with pytest.raises(ApdContractError) as exc_exp_audit_mismatch:
        service.export_feedback(
            [forged_rev],
            holdout_company_ids=[],
            base_rule_version="rules@1",
            dataset_key="golden-v2",
        )
    assert exc_exp_audit_mismatch.value.code == ErrorCode.TASK_STATE_CONFLICT

    sft_out = service.prepare_sft_export(approved_reviews=[forged_rev])
    assert sft_out.approved_correction_count == 0
    assert sft_out.excluded_unapproved_count == 1
    assert len(sft_out.records) == 0
