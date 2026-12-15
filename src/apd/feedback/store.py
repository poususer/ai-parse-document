"""Offline feedback state store and optional PostgreSQL persistence adapter."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from pydantic import Field
from sqlalchemy.orm import Session, sessionmaker

from apd.contracts import (
    AuditAction,
    ContractModel,
    EvalDatasetKind,
    EvalDatasetStatus,
    EvalSplit,
    EvidenceRef,
    FeedbackExportBatch,
    FeedbackReviewResult,
    FeedbackTargetKind,
    GoldenSampleDraftExport,
    OpaqueId,
    ReviewStatus,
    RuleDraftExport,
    SensitivityLevel,
    SftExportManifest,
    Sha256Hex,
)
from apd.feedback.sanitization import canonical_sha256
from apd.storage.crypto import hex_to_bytes32
from apd.storage.db import session_scope
from apd.storage.models import (
    EvalDatasetModel,
    EvalSampleModel,
    HumanCorrectionModel,
    RuleSetModel,
    UserModel,
)
from apd.storage.repositories import AuditLogRepository


class CorrectionExportContext(ContractModel):
    """Metadata needed to emit de-valued rule drafts, golden drafts, and SFT records."""

    correction_id: OpaqueId
    target_kind: FeedbackTargetKind
    actor_id: OpaqueId
    field_path: str = Field(default="company.legal_name", min_length=1)
    source_company_id: OpaqueId = Field(default="comp-default", min_length=1)
    split: EvalSplit = EvalSplit.TRAIN
    sensitivity_level: SensitivityLevel = SensitivityLevel.NON_SENSITIVE
    source_digest: Sha256Hex
    evidence: list[EvidenceRef] = Field(min_length=1)
    old_value: Any | None = None
    new_value: Any | None = None
    reason: str = Field(min_length=1)
    desensitized_input_object_id: OpaqueId | None = None
    input_sha256: Sha256Hex | None = None
    release_audit_id: OpaqueId | None = None
    expected_fields: dict[str, Any] = Field(default_factory=dict)
    devalued_condition: dict[str, Any] | None = None
    normalizer_spec: dict[str, Any] | None = None
    anti_example_pattern: dict[str, Any] | None = None
    forbidden_literals: list[str] = Field(default_factory=list)
    ir_payload: dict[str, Any] | None = None
    truth_payload: dict[str, Any] | None = None
    prompt_version: str = Field(default="extract@1", min_length=1)
    system_prompt: str = Field(
        default="Extract canonical company fields grounded strictly in ir.v1 evidence.",
        min_length=1,
    )


class TrainHighScoreCandidate(ContractModel):
    """Offline high-score TRAIN sample eligible for SFT/LoRA JSONL export."""

    sample_id: OpaqueId
    source_company_id: OpaqueId
    split: EvalSplit = EvalSplit.TRAIN
    sensitivity_level: SensitivityLevel = SensitivityLevel.NON_SENSITIVE
    score: float = Field(ge=0.0, le=1.0)
    human_verified_truth: bool = True
    matches_filter_policy: bool = True
    approval_audit_id: OpaqueId
    release_audit_id: OpaqueId
    prompt_version: str = Field(default="extract@1", min_length=1)
    system_prompt: str = Field(
        default="Extract canonical company fields grounded strictly in ir.v1 evidence.",
        min_length=1,
    )
    ir_payload: dict[str, Any]
    truth_payload: dict[str, Any]
    forbidden_literals: list[str] = Field(default_factory=list)


class PendingCorrectionRecord(ContractModel):
    """Tracked correction item in offline state (PENDING, APPROVED, or REJECTED)."""

    correction_id: OpaqueId
    target_kind: FeedbackTargetKind
    profile_field_id: OpaqueId | None = None
    template_field_id: OpaqueId | None = None
    result_version_id: OpaqueId | None = None
    result_template_id: OpaqueId | None = None
    actor_id: OpaqueId
    review_status: ReviewStatus = ReviewStatus.PENDING
    reviewed_by: OpaqueId | None = None
    review_audit_id: OpaqueId | None = None
    evidence_verified: bool = False
    scope_verified: bool = False
    reason: str = Field(min_length=1)
    source_digest: Sha256Hex
    evidence: list[EvidenceRef] = Field(min_length=1)
    context: CorrectionExportContext | None = None
    review_result: FeedbackReviewResult | None = None


class FeedbackAuditEntry(ContractModel):
    """Desensitized audit entry emitted during offline review and export."""

    audit_id: OpaqueId
    action: AuditAction
    resource_type: str
    resource_id: OpaqueId
    actor_id: OpaqueId | None = None
    decision: str
    reason_code: str | None = None
    context: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class FeedbackWorkspaceState(ContractModel):
    """Serializable offline state for feedback review, draft export, and SFT manifests."""

    corrections: dict[str, PendingCorrectionRecord] = Field(default_factory=dict)
    reviews: dict[str, FeedbackReviewResult] = Field(default_factory=dict)
    contexts: dict[str, CorrectionExportContext] = Field(default_factory=dict)
    high_score_candidates: list[TrainHighScoreCandidate] = Field(default_factory=list)
    rule_drafts_by_dedup: dict[str, RuleDraftExport] = Field(default_factory=dict)
    golden_drafts_by_dedup: dict[str, GoldenSampleDraftExport] = Field(default_factory=dict)
    export_batches: dict[str, FeedbackExportBatch] = Field(default_factory=dict)
    sft_manifests: dict[str, SftExportManifest] = Field(default_factory=dict)
    audit_entries: list[FeedbackAuditEntry] = Field(default_factory=list)


class JsonFeedbackStateStore:
    """File-backed JSON state store for offline feedback CLI operations."""

    def __init__(self, path: Path) -> None:
        self._path = path

    @property
    def path(self) -> Path:
        """Return underlying state JSON path."""
        return self._path

    def load(self) -> FeedbackWorkspaceState:
        """Load state from disk or return empty state if file does not exist."""
        if not self._path.is_file():
            return FeedbackWorkspaceState()
        raw = self._path.read_text(encoding="utf-8")
        if not raw.strip():
            return FeedbackWorkspaceState()
        return FeedbackWorkspaceState.model_validate(json.loads(raw))

    def save(self, state: FeedbackWorkspaceState) -> None:
        """Persist state deterministically as formatted UTF-8 JSON."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = state.model_dump(mode="json")
        self._path.write_text(
            json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )


class PostgresFeedbackRepository:
    """Optional PostgreSQL adapter syncing offline review & draft exports without publishing."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory
        self._audit_repo = AuditLogRepository()

    def record_review(
        self,
        *,
        correction_id: str,
        reviewer_id: str,
        decision: ReviewStatus,
        source_digest: str,
        dedup_key: str,
        request_id: uuid.UUID | None = None,
    ) -> None:
        """Persist review verdict and FEEDBACK_REVIEWED audit log when UUIDs exist in DB."""
        try:
            corr_uuid = uuid.UUID(correction_id)
            rev_uuid = uuid.UUID(reviewer_id)
        except ValueError:
            return

        with session_scope(self._session_factory) as session:
            corr_row = session.execute(
                sa.select(HumanCorrectionModel)
                .where(HumanCorrectionModel.id == corr_uuid)
                .with_for_update()
            ).scalar_one_or_none()
            reviewer_row = session.execute(
                sa.select(UserModel).where(UserModel.id == rev_uuid)
            ).scalar_one_or_none()
            if corr_row is None or reviewer_row is None:
                return
            if corr_row.actor_id == rev_uuid:
                raise ValueError("Self-review forbidden in human_corrections")

            audit_row = self._audit_repo.append(
                session,
                request_id=request_id or uuid.uuid4(),
                actor_id=rev_uuid,
                action=AuditAction.FEEDBACK_REVIEWED.value,
                resource_type="human_correction",
                resource_id=corr_uuid,
                decision="ALLOW",
                reason_code=decision.value,
                context={
                    "source_digest": source_digest,
                    "dedup_key": dedup_key,
                    "review_status": decision.value,
                },
            )
            corr_row.review_status = decision.value
            corr_row.reviewed_by = rev_uuid
            corr_row.review_audit_id = audit_row.id

    def persist_export_drafts(
        self,
        batch: FeedbackExportBatch,
        *,
        actor_id: str,
        request_id: uuid.UUID | None = None,
    ) -> None:
        """Idempotently persist unpublished rule drafts and unfrozen GOLDEN dataset drafts."""
        if not batch.approved_reviews:
            return
        try:
            actor_uuid = uuid.UUID(actor_id)
        except ValueError:
            return

        with session_scope(self._session_factory) as session:
            actor_row = session.execute(
                sa.select(UserModel).where(UserModel.id == actor_uuid)
            ).scalar_one_or_none()
            if actor_row is None:
                return

            for rule_draft in batch.rule_drafts:
                existing_rule = session.execute(
                    sa.select(RuleSetModel).where(
                        RuleSetModel.rule_version == rule_draft.draft_rule_version
                    )
                ).scalar_one_or_none()
                if existing_rule is None:
                    definitions = {
                        "base_rule_version": rule_draft.base_rule_version,
                        "rollback_rule_version": rule_draft.rollback_rule_version,
                        "dedup_key": rule_draft.dedup_key,
                        "devalued_condition": rule_draft.devalued_condition,
                        "normalizer_spec": rule_draft.normalizer_spec,
                        "anti_example_pattern": rule_draft.anti_example_pattern,
                    }
                    session.add(
                        RuleSetModel(
                            rule_version=rule_draft.draft_rule_version,
                            definitions=definitions,
                            digest=hex_to_bytes32(canonical_sha256(definitions)),
                            published_at=None,
                            approved_by=None,
                        )
                    )

            for golden in batch.golden_sample_drafts:
                dataset_row = session.execute(
                    sa.select(EvalDatasetModel).where(
                        EvalDatasetModel.dataset_key == golden.dataset_key,
                        EvalDatasetModel.version_no == 1,
                    )
                ).scalar_one_or_none()
                if dataset_row is None:
                    dataset_row = EvalDatasetModel(
                        dataset_key=golden.dataset_key,
                        version_no=1,
                        kind=EvalDatasetKind.GOLDEN.value,
                        status=EvalDatasetStatus.DRAFT.value,
                        manifest_hash=None,
                        created_by=actor_uuid,
                        approved_by=None,
                        frozen_at=None,
                    )
                    session.add(dataset_row)
                    session.flush()

                try:
                    input_obj_uuid = uuid.UUID(golden.desensitized_input_object_id)
                except ValueError:
                    input_obj_uuid = None

                if input_obj_uuid is not None:
                    existing_sample = session.execute(
                        sa.select(EvalSampleModel).where(
                            EvalSampleModel.dataset_id == dataset_row.id,
                            EvalSampleModel.sample_ref == golden.draft_id,
                        )
                    ).scalar_one_or_none()
                    if existing_sample is None:
                        session.add(
                            EvalSampleModel(
                                dataset_id=dataset_row.id,
                                sample_ref=golden.draft_id,
                                sensitivity_level=SensitivityLevel.NON_SENSITIVE.value,
                                split=golden.split.value,
                                input_object_id=input_obj_uuid,
                                gold_object_id=None,
                                tags={
                                    "dedup_key": golden.dedup_key,
                                    "source_correction_id": golden.source_correction_id,
                                    "source_company_id": golden.source_company_id,
                                },
                                sample_hash=hex_to_bytes32(golden.input_sha256),
                            )
                        )

            for review in batch.approved_reviews:
                try:
                    corr_uuid = uuid.UUID(review.correction_id)
                except ValueError:
                    continue
                corr_row = session.execute(
                    sa.select(HumanCorrectionModel).where(HumanCorrectionModel.id == corr_uuid)
                ).scalar_one_or_none()
                if corr_row is None:
                    continue
                corr_row.feedback = {
                    "export_id": batch.export_id,
                    "dedup_key": review.dedup_key,
                    "rule_draft_ids": [
                        r.draft_id
                        for r in batch.rule_drafts
                        if review.correction_id in r.source_correction_ids
                    ],
                    "golden_draft_ids": [
                        g.draft_id
                        for g in batch.golden_sample_drafts
                        if g.source_correction_id == review.correction_id
                    ],
                    "auto_published": False,
                }

            self._audit_repo.append(
                session,
                request_id=request_id or uuid.uuid4(),
                actor_id=actor_uuid,
                action=AuditAction.FEEDBACK_EXPORTED.value,
                resource_type="feedback_export_batch",
                resource_id=uuid.uuid5(uuid.NAMESPACE_URL, batch.export_id),
                decision="ALLOW",
                context={
                    "export_id": batch.export_id,
                    "rule_draft_count": len(batch.rule_drafts),
                    "golden_draft_count": len(batch.golden_sample_drafts),
                    "dedup_keys": list(batch.dedup_keys),
                },
            )


__all__ = [
    "CorrectionExportContext",
    "FeedbackAuditEntry",
    "FeedbackWorkspaceState",
    "JsonFeedbackStateStore",
    "PendingCorrectionRecord",
    "PostgresFeedbackRepository",
    "TrainHighScoreCandidate",
]
