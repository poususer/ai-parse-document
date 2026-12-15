"""Unit & subprocess CLI tests for SFT/LoRA JSONL export, holdout isolation, and CLI commands."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from apd.contracts import (
    ApdContractError,
    ErrorCode,
    EvalSplit,
    EvidenceRef,
    FeedbackReviewRequest,
    FeedbackTargetKind,
    ReviewStatus,
    SensitivityLevel,
    SftExportManifest,
    SftJsonlMessage,
    SftJsonlRecord,
    SftSampleProvenance,
)
from apd.feedback import (
    CorrectionExportContext,
    LocalFeedbackService,
    TrainHighScoreCandidate,
    assert_no_pii_or_credentials,
)
from apd.feedback.cli import main as cli_main


def _make_ir(doc_id: str, markdown: str) -> dict[str, object]:
    return {
        "schema_version": "ir.v1",
        "doc_id": doc_id,
        "pages": [{"page": 1, "markdown": markdown}],
    }


def test_sft_export_splits_high_score_and_corrections_and_excludes_holdout_and_pii() -> None:
    service = LocalFeedbackService(now_fn=lambda: datetime(2026, 12, 14, 10, 0, tzinfo=UTC))
    holdout_ids = ["comp-holdout-9"]

    # 1. Eligible TRAIN high-score sample (contains PII in IR that must be sanitized)
    hs_train = TrainHighScoreCandidate(
        sample_id="hs-train-1",
        source_company_id="comp-train-1",
        split=EvalSplit.TRAIN,
        sensitivity_level=SensitivityLevel.NON_SENSITIVE,
        score=0.96,
        human_verified_truth=True,
        matches_filter_policy=True,
        approval_audit_id="audit-hs-1",
        release_audit_id="audit-rel-hs-1",
        ir_payload=_make_ir(
            "doc-hs-1",
            "Legal Name: SYNTHETIC EXAMPLE LOGISTICS LLC, "
            "Email: ops@example-corp.invalid, SSN: 123-45-6789",
        ),
        truth_payload={"company.legal_name": "SYNTHETIC EXAMPLE LOGISTICS LLC"},
    )
    # 2. Same-company holdout high-score sample -> MUST BE EXCLUDED
    hs_holdout = TrainHighScoreCandidate(
        sample_id="hs-holdout-1",
        source_company_id="comp-holdout-9",
        split=EvalSplit.TRAIN,
        sensitivity_level=SensitivityLevel.NON_SENSITIVE,
        score=0.99,
        human_verified_truth=True,
        matches_filter_policy=True,
        approval_audit_id="audit-hs-2",
        release_audit_id="audit-rel-hs-2",
        ir_payload=_make_ir("doc-hs-holdout", "Legal Name: HOLDOUT EXAMPLE CO"),
        truth_payload={"company.legal_name": "HOLDOUT EXAMPLE CO"},
    )
    # 3. Low-score / non-TRAIN high-score candidates -> MUST BE EXCLUDED
    hs_low = TrainHighScoreCandidate(
        sample_id="hs-low-1",
        source_company_id="comp-train-2",
        split=EvalSplit.TRAIN,
        score=0.65,
        human_verified_truth=True,
        matches_filter_policy=True,
        approval_audit_id="audit-hs-3",
        release_audit_id="audit-rel-hs-3",
        ir_payload=_make_ir("doc-hs-low", "Legal Name: LOW SCORE CO"),
        truth_payload={"company.legal_name": "LOW SCORE CO"},
    )
    hs_calib = TrainHighScoreCandidate(
        sample_id="hs-calib-1",
        source_company_id="comp-calib-1",
        split=EvalSplit.CALIBRATION,
        score=0.98,
        human_verified_truth=True,
        matches_filter_policy=True,
        approval_audit_id="audit-hs-4",
        release_audit_id="audit-rel-hs-4",
        ir_payload=_make_ir("doc-hs-calib", "Legal Name: CALIB CO"),
        truth_payload={"company.legal_name": "CALIB CO"},
    )
    # 4. Duplicate of hs_train -> deduplicated
    hs_dup = TrainHighScoreCandidate(
        sample_id="hs-train-1-dup",
        source_company_id="comp-train-1",
        split=EvalSplit.TRAIN,
        score=0.97,
        human_verified_truth=True,
        matches_filter_policy=True,
        approval_audit_id="audit-hs-1b",
        release_audit_id="audit-rel-hs-1b",
        ir_payload=_make_ir(
            "doc-hs-1",
            "Legal Name: SYNTHETIC EXAMPLE LOGISTICS LLC, "
            "Email: ops@example-corp.invalid, SSN: 123-45-6789",
        ),
        truth_payload={"company.legal_name": "SYNTHETIC EXAMPLE LOGISTICS LLC"},
    )

    # 5. Approved correction for train company -> included as APPROVED_CORRECTION
    corr_train_req = FeedbackReviewRequest(
        correction_id="corr-sft-train",
        target_kind=FeedbackTargetKind.PROFILE_FIELD,
        profile_field_id="pf-1",
        result_version_id="pv-2",
        actor_id="operator-1",
        reviewer_id="reviewer-1",
        decision=ReviewStatus.APPROVED,
        reason="VERIFIED_CORRECTION",
        evidence_verified=True,
        scope_verified=True,
        source_digest="a" * 64,
        evidence=[EvidenceRef(doc_id="doc-c1", page=1, evidence_snippet="SYNTHETIC TRAIN LLC")],
    )
    corr_train_ctx = CorrectionExportContext(
        correction_id="corr-sft-train",
        target_kind=FeedbackTargetKind.PROFILE_FIELD,
        actor_id="operator-1",
        field_path="company.legal_name",
        source_company_id="comp-train-3",
        source_digest="a" * 64,
        evidence=corr_train_req.evidence,
        reason="VERIFIED_CORRECTION",
        ir_payload=_make_ir("doc-c1", "Legal Name: SYNTHETIC TRAIN LLC, Phone: 415-555-0199"),
        truth_payload={"company.legal_name": "SYNTHETIC TRAIN LLC"},
    )
    service.review(corr_train_req, context=corr_train_ctx)

    # 6. Approved correction for holdout company -> MUST BE EXCLUDED from SFT
    corr_holdout_req = FeedbackReviewRequest(
        correction_id="corr-sft-holdout",
        target_kind=FeedbackTargetKind.PROFILE_FIELD,
        profile_field_id="pf-2",
        result_version_id="pv-3",
        actor_id="operator-1",
        reviewer_id="reviewer-1",
        decision=ReviewStatus.APPROVED,
        reason="VERIFIED_HOLDOUT",
        evidence_verified=True,
        scope_verified=True,
        source_digest="b" * 64,
        evidence=[EvidenceRef(doc_id="doc-c2", page=1, evidence_snippet="HOLDOUT CORP")],
    )
    corr_holdout_ctx = CorrectionExportContext(
        correction_id="corr-sft-holdout",
        target_kind=FeedbackTargetKind.PROFILE_FIELD,
        actor_id="operator-1",
        field_path="company.legal_name",
        source_company_id="comp-holdout-9",
        source_digest="b" * 64,
        evidence=corr_holdout_req.evidence,
        reason="VERIFIED_HOLDOUT",
        ir_payload=_make_ir("doc-c2", "Legal Name: HOLDOUT CORP"),
        truth_payload={"company.legal_name": "HOLDOUT CORP"},
    )
    service.review(corr_holdout_req, context=corr_holdout_ctx)

    # 7. Rejected correction -> MUST BE EXCLUDED
    corr_rej_req = FeedbackReviewRequest(
        correction_id="corr-sft-rej",
        target_kind=FeedbackTargetKind.PROFILE_FIELD,
        profile_field_id="pf-3",
        result_version_id="pv-4",
        actor_id="operator-1",
        reviewer_id="reviewer-1",
        decision=ReviewStatus.REJECTED,
        reason="REJECTED_SAMPLE",
        evidence_verified=False,
        scope_verified=False,
        source_digest="c" * 64,
        evidence=[EvidenceRef(doc_id="doc-c3", page=1, evidence_snippet="REJECTED CORP")],
    )
    service.review(corr_rej_req)

    outcome = service.prepare_sft_export(
        high_score_candidates=[hs_train, hs_holdout, hs_low, hs_calib, hs_dup],
        holdout_company_ids=holdout_ids,
    )

    assert outcome.high_score_count == 1
    assert outcome.approved_correction_count == 1
    assert outcome.excluded_holdout_count == 2
    assert outcome.excluded_unapproved_count == 3
    assert outcome.deduplicated_count == 1
    assert len(outcome.records) == 2

    manifest: SftExportManifest = outcome.manifest
    assert manifest.training_executed is False
    assert manifest.deployed is False
    assert manifest.credentials_checked is True
    assert manifest.holdout_company_ids == ["comp-holdout-9"]
    assert {e.source_kind for e in manifest.entries} == {
        "TRAIN_HIGH_SCORE",
        "APPROVED_CORRECTION",
    }
    assert all(e.source_company_id not in holdout_ids for e in manifest.entries)
    assert all(e.split == EvalSplit.TRAIN for e in manifest.entries)

    # Partitioned JSONL outputs each contain exactly 1 line, and zero PII remains
    hs_lines = [line for line in outcome.high_score_jsonl_text.splitlines() if line.strip()]
    corr_lines = [
        line for line in outcome.approved_correction_jsonl_text.splitlines() if line.strip()
    ]
    assert len(hs_lines) == 1
    assert len(corr_lines) == 1
    assert "123-45-6789" not in outcome.jsonl_text
    assert "ops@example-corp.invalid" not in outcome.jsonl_text
    assert "415-555-0199" not in outcome.jsonl_text
    assert "HOLDOUT CORP" not in outcome.jsonl_text
    assert "HOLDOUT EXAMPLE CO" not in outcome.jsonl_text
    assert_no_pii_or_credentials(
        outcome.jsonl_text,
        ref_id=manifest.manifest_id,
        context_label="sft_jsonl_output",
    )


def test_build_sft_manifest_blocks_direct_holdout_or_pii_leak() -> None:
    service = LocalFeedbackService()
    rec = SftJsonlRecord(
        messages=(
            SftJsonlMessage(role="system", content="sys"),
            SftJsonlMessage(role="user", content='{"schema_version":"ir.v1"}'),
            SftJsonlMessage(role="assistant", content='{"company.legal_name":"SYNTHETIC CO"}'),
        )
    )
    prov = SftSampleProvenance(
        sample_id="s-1",
        sample_hash="1" * 64,
        prompt_version="extract@1",
        source_kind="TRAIN_HIGH_SCORE",
        source_company_id="comp-holdout-9",
        approval_audit_id="audit-a1",
        release_audit_id="audit-r1",
        record_sha256="2" * 64,
    )
    with pytest.raises(ApdContractError) as exc_info:
        service.build_sft_manifest(
            [rec],
            [prov],
            holdout_company_ids=["comp-holdout-9"],
            export_filter_policy="train@1",
            jsonl_object_id="obj-1",
            jsonl_sha256="3" * 64,
        )
    assert exc_info.value.code == ErrorCode.EVAL_DATASET_INVALID

    # Unmasked PII inside direct build_sft_manifest call is also blocked
    leaky_rec = SftJsonlRecord(
        messages=(
            SftJsonlMessage(role="system", content="sys"),
            SftJsonlMessage(role="user", content='{"ssn":"123-45-6789"}'),
            SftJsonlMessage(role="assistant", content='{"company.legal_name":"SYNTHETIC CO"}'),
        )
    )
    safe_prov = prov.model_copy(update={"source_company_id": "comp-train-1"})
    with pytest.raises(ApdContractError) as pii_exc:
        service.build_sft_manifest(
            [leaky_rec],
            [safe_prov],
            holdout_company_ids=["comp-holdout-9"],
            export_filter_policy="train@1",
            jsonl_object_id="obj-1",
            jsonl_sha256="3" * 64,
        )
    assert pii_exc.value.code == ErrorCode.POLICY_EGRESS_DENIED


def test_cli_review_and_export_subcommands_end_to_end(tmp_path: Path) -> None:
    state_file = tmp_path / "feedback_state.json"
    out_dir = tmp_path / "export_out"

    # 1. Self-review via CLI returns exit code 2 and creates no approved review
    rc_self = cli_main(
        [
            "review",
            "--state-file",
            str(state_file),
            "--correction-id",
            "corr-cli-self",
            "--target-kind",
            "PROFILE_FIELD",
            "--profile-field-id",
            "pf-1",
            "--result-version-id",
            "pv-2",
            "--actor-id",
            "same-user",
            "--reviewer-id",
            "same-user",
            "--decision",
            "APPROVED",
            "--reason",
            "SELF_APPROVE",
            "--source-digest",
            "a" * 64,
            "--evidence-verified",
            "--scope-verified",
            "--doc-id",
            "doc-1",
            "--evidence-snippet",
            "SYNTHETIC SELF",
        ]
    )
    assert rc_self == 2

    # 2. Seed pending + rejected + high-score train + holdout candidates in export input bundle
    bundle_path = tmp_path / "export_input.json"
    bundle_payload = {
        "pending_corrections": [
            {
                "correction_id": "corr-cli-pending",
                "target_kind": "PROFILE_FIELD",
                "profile_field_id": "pf-pending",
                "result_version_id": "pv-pending",
                "actor_id": "operator-1",
                "review_status": "PENDING",
                "reason": "UNREVIEWED_CORRECTION",
                "source_digest": "b" * 64,
                "evidence": [
                    {"doc_id": "doc-p", "page": 1, "evidence_snippet": "SYNTHETIC PENDING"}
                ],
            }
        ],
        "high_score_candidates": [
            {
                "sample_id": "hs-cli-1",
                "source_company_id": "comp-train-1",
                "split": "TRAIN",
                "sensitivity_level": "NON_SENSITIVE",
                "score": 0.95,
                "human_verified_truth": True,
                "matches_filter_policy": True,
                "approval_audit_id": "audit-hs-cli-1",
                "release_audit_id": "audit-rel-cli-1",
                "ir_payload": _make_ir("doc-hs-cli", "Legal Name: SYNTHETIC CLI LOGISTICS LLC"),
                "truth_payload": {"company.legal_name": "SYNTHETIC CLI LOGISTICS LLC"},
            },
            {
                "sample_id": "hs-cli-holdout",
                "source_company_id": "comp-holdout-9",
                "split": "TRAIN",
                "sensitivity_level": "NON_SENSITIVE",
                "score": 0.99,
                "human_verified_truth": True,
                "matches_filter_policy": True,
                "approval_audit_id": "audit-hs-cli-2",
                "release_audit_id": "audit-rel-cli-2",
                "ir_payload": _make_ir("doc-hs-holdout", "Legal Name: HOLDOUT CLI CORP"),
                "truth_payload": {"company.legal_name": "HOLDOUT CLI CORP"},
            },
        ],
    }
    bundle_path.write_text(json.dumps(bundle_payload), encoding="utf-8")

    # 3. Independent review approval via `python -m apd.feedback review` subprocess
    review_req_path = tmp_path / "review_approved.json"
    review_req_path.write_text(
        json.dumps(
            {
                "request": {
                    "correction_id": "corr-cli-approved",
                    "target_kind": "PROFILE_FIELD",
                    "profile_field_id": "pf-1",
                    "result_version_id": "pv-2",
                    "actor_id": "operator-1",
                    "reviewer_id": "reviewer-1",
                    "decision": "APPROVED",
                    "reason": "VERIFIED_AGAINST_SOURCE",
                    "evidence_verified": True,
                    "scope_verified": True,
                    "source_digest": "c" * 64,
                    "evidence": [
                        {
                            "doc_id": "doc-cli-1",
                            "page": 1,
                            "evidence_snippet": "SYNTHETIC CLI APPROVED LLC",
                        }
                    ],
                },
                "context": {
                    "correction_id": "corr-cli-approved",
                    "target_kind": "PROFILE_FIELD",
                    "actor_id": "operator-1",
                    "field_path": "company.legal_name",
                    "source_company_id": "comp-train-2",
                    "source_digest": "c" * 64,
                    "evidence": [
                        {
                            "doc_id": "doc-cli-1",
                            "page": 1,
                            "evidence_snippet": "SYNTHETIC CLI APPROVED LLC",
                        }
                    ],
                    "old_value": "SYNTHETIC CLI APPROVED L.L.C.",
                    "new_value": "SYNTHETIC CLI APPROVED LLC",
                    "reason": "VERIFIED_AGAINST_SOURCE",
                    "expected_fields": {"company.legal_name": "SYNTHETIC CLI APPROVED LLC"},
                },
            }
        ),
        encoding="utf-8",
    )
    proc_rev = subprocess.run(
        [
            sys.executable,
            "-m",
            "apd.feedback",
            "review",
            "--state-file",
            str(state_file),
            "--input",
            str(review_req_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    rev_out = json.loads(proc_rev.stdout)
    assert rev_out["review_status"] == "APPROVED"
    assert rev_out["correction_id"] == "corr-cli-approved"

    # 4. Run `python -m apd.feedback export` twice -> idempotent drafts + split SFT JSONL
    export_cmd = [
        sys.executable,
        "-m",
        "apd.feedback",
        "export",
        "--state-file",
        str(state_file),
        "--output-dir",
        str(out_dir),
        "--input",
        str(bundle_path),
        "--base-rule-version",
        "rules@1",
        "--dataset-key",
        "golden-cli-v2",
        "--holdout-company-id",
        "comp-holdout-9",
    ]
    proc_exp1 = subprocess.run(export_cmd, capture_output=True, text=True, check=True)
    summary1 = json.loads(proc_exp1.stdout)
    proc_exp2 = subprocess.run(export_cmd, capture_output=True, text=True, check=True)
    summary2 = json.loads(proc_exp2.stdout)

    assert summary1["export_id"] == summary2["export_id"]
    assert summary1["manifest_id"] == summary2["manifest_id"]
    assert summary1["stats"]["rule_draft_count"] == 1
    assert summary1["stats"]["golden_draft_count"] == 1
    assert summary1["stats"]["skipped_unreviewed_count"] == 1
    assert summary1["stats"]["sft_high_score_count"] == 1
    assert summary1["stats"]["sft_approved_correction_count"] == 1
    assert summary1["stats"]["sft_excluded_holdout_count"] == 1
    assert summary1["stats"]["auto_published"] is False
    assert summary1["stats"]["training_executed"] is False
    assert summary1["stats"]["deployed"] is False

    rule_drafts = json.loads((out_dir / "rule_drafts.json").read_text(encoding="utf-8"))
    golden_drafts = json.loads((out_dir / "golden_drafts.json").read_text(encoding="utf-8"))
    manifest = json.loads((out_dir / "sft_manifest.json").read_text(encoding="utf-8"))
    sft_lines = [
        json.loads(line)
        for line in (out_dir / "sft_train.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]

    assert len(rule_drafts) == 1
    assert rule_drafts[0]["published"] is False
    assert len(golden_drafts) == 1
    assert golden_drafts[0]["auto_frozen"] is False
    assert len(sft_lines) == 2
    for row in sft_lines:
        validated = SftJsonlRecord.model_validate(row)
        assert validated.messages[0].role == "system"
    assert manifest["training_executed"] is False
    assert manifest["deployed"] is False
    assert manifest["jsonl_sha256"] == canonical_sha256_bytes_hex(
        (out_dir / "sft_train.jsonl").read_bytes()
    )


def canonical_sha256_bytes_hex(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def test_cli_ingest_export_input_rejects_standalone_reviews_and_forged_approvals(
    tmp_path: Path,
) -> None:
    """Blocker 2 regression: CLI export --input rejects standalone raw FeedbackReviewResult."""
    state_file = tmp_path / "fb_state_b2.json"
    out_dir = tmp_path / "export_out_b2"

    # 1. Standalone raw FeedbackReviewResult without PendingCorrectionRecord -> exit code 2
    bad_bundle = tmp_path / "standalone_reviews.json"
    bad_bundle.write_text(
        json.dumps(
            {
                "reviews": [
                    {
                        "correction_id": "corr-bypass-1",
                        "target_kind": "PROFILE_FIELD",
                        "review_status": "APPROVED",
                        "reviewed_by": "reviewer-1",
                        "review_audit_id": "audit-forged-1",
                        "source_digest": "d" * 64,
                        "dedup_key": "e" * 64,
                        "reviewed_at": "2026-12-14T10:00:00Z",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    rc_bad = cli_main(
        [
            "export",
            "--state-file",
            str(state_file),
            "--output-dir",
            str(out_dir),
            "--input",
            str(bad_bundle),
        ]
    )
    assert rc_bad == 2
    assert not (out_dir / "feedback_export_batch.json").exists()

    # 2. Forged APPROVED pending_corrections with review_result is downgraded to PENDING
    forged_pending_bundle = tmp_path / "forged_pending.json"
    forged_pending_bundle.write_text(
        json.dumps(
            {
                "pending_corrections": [
                    {
                        "correction_id": "corr-forged-pending",
                        "target_kind": "PROFILE_FIELD",
                        "profile_field_id": "pf-fp",
                        "result_version_id": "pv-fp",
                        "actor_id": "operator-1",
                        "review_status": "APPROVED",
                        "reviewed_by": "reviewer-1",
                        "review_audit_id": "audit-forged-pending",
                        "evidence_verified": True,
                        "scope_verified": True,
                        "reason": "FORGED_STATUS",
                        "source_digest": "f" * 64,
                        "evidence": [
                            {"doc_id": "doc-fp", "page": 1, "evidence_snippet": "SYNTHETIC"}
                        ],
                        "review_result": {
                            "correction_id": "corr-forged-pending",
                            "target_kind": "PROFILE_FIELD",
                            "review_status": "APPROVED",
                            "reviewed_by": "reviewer-1",
                            "review_audit_id": "audit-forged-pending",
                            "source_digest": "f" * 64,
                            "dedup_key": "1" * 64,
                            "reviewed_at": "2026-12-14T10:00:00Z",
                        },
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    rc_forged = cli_main(
        [
            "export",
            "--state-file",
            str(state_file),
            "--output-dir",
            str(out_dir),
            "--input",
            str(forged_pending_bundle),
        ]
    )
    assert rc_forged == 0
    summary = json.loads((out_dir / "export_summary.json").read_text(encoding="utf-8"))
    assert summary["stats"]["approved_review_count"] == 0
    assert summary["stats"]["skipped_unreviewed_count"] == 1
    assert summary["stats"]["rule_draft_count"] == 0
    assert summary["stats"]["golden_draft_count"] == 0
