"""Wave 3 offline review feedback approval, draft export, and SFT/LoRA JSONL contracts."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator

from apd.contracts.base import ContractModel, OpaqueId, Sha256Hex
from apd.contracts.enums import (
    EvalDatasetKind,
    EvalDatasetStatus,
    EvalSplit,
    FeedbackArtifactKind,
    FeedbackTargetKind,
    ReviewStatus,
    SensitivityLevel,
)
from apd.contracts.refs import EvidenceRef

_FORBIDDEN_DEVALUED_RULE_KEYS: frozenset[str] = frozenset(
    {
        "raw_value",
        "old_value",
        "new_value",
        "customer_name",
        "client_value",
        "ein",
        "ssn",
        "passport_number",
    }
)


def _contains_forbidden_raw_key(obj: Any) -> str | None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            lowered = str(k).lower()
            if lowered in _FORBIDDEN_DEVALUED_RULE_KEYS:
                return lowered
            nested = _contains_forbidden_raw_key(v)
            if nested is not None:
                return nested
    elif isinstance(obj, list):
        for item in obj:
            nested = _contains_forbidden_raw_key(item)
            if nested is not None:
                return nested
    return None


class FeedbackReviewRequest(ContractModel):
    """Offline independent REVIEWER approval input for `human_corrections` (AI design §5)."""

    correction_id: OpaqueId
    target_kind: FeedbackTargetKind
    profile_field_id: OpaqueId | None = None
    template_field_id: OpaqueId | None = None
    result_version_id: OpaqueId | None = None
    result_template_id: OpaqueId | None = None
    actor_id: OpaqueId
    reviewer_id: OpaqueId
    decision: Literal[ReviewStatus.APPROVED, ReviewStatus.REJECTED]
    reason: str = Field(min_length=1)
    evidence_verified: bool
    scope_verified: bool
    source_digest: Sha256Hex
    evidence: list[EvidenceRef] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_independence_xor_and_evidence(self) -> FeedbackReviewRequest:
        if self.reviewer_id == self.actor_id:
            raise ValueError("reviewer_id must differ from actor_id (self-review is forbidden)")

        if self.target_kind == FeedbackTargetKind.PROFILE_FIELD:
            if (
                self.profile_field_id is None
                or self.result_version_id is None
                or self.template_field_id is not None
                or self.result_template_id is not None
            ):
                raise ValueError(
                    "PROFILE_FIELD review requires profile_field_id & result_version_id only"
                )
        else:
            if (
                self.template_field_id is None
                or self.result_template_id is None
                or self.profile_field_id is not None
                or self.result_version_id is not None
            ):
                raise ValueError(
                    "TEMPLATE_FIELD review requires template_field_id & result_template_id only"
                )

        if self.decision == ReviewStatus.APPROVED and (
            not self.evidence_verified or not self.scope_verified
        ):
            raise ValueError(
                "APPROVED feedback review requires evidence_verified and scope_verified"
            )
        return self


class FeedbackReviewResult(ContractModel):
    """Persisted offline review verdict linked to audit log and dedup key."""

    correction_id: OpaqueId
    target_kind: FeedbackTargetKind
    review_status: Literal[ReviewStatus.APPROVED, ReviewStatus.REJECTED]
    reviewed_by: OpaqueId
    review_audit_id: OpaqueId
    source_digest: Sha256Hex
    dedup_key: Sha256Hex
    reviewed_at: datetime


class RuleDraftExport(ContractModel):
    """De-valued rule draft exported into `rule_sets` (never auto-published)."""

    draft_id: OpaqueId
    artifact_kind: Literal[FeedbackArtifactKind.RULE_DRAFT] = FeedbackArtifactKind.RULE_DRAFT
    base_rule_version: str = Field(min_length=1)
    draft_rule_version: str = Field(min_length=1)
    rollback_rule_version: str = Field(min_length=1)
    source_correction_ids: list[OpaqueId] = Field(min_length=1)
    review_audit_ids: list[OpaqueId] = Field(min_length=1)
    dedup_key: Sha256Hex
    devalued_condition: dict[str, Any] = Field(default_factory=dict)
    normalizer_spec: dict[str, Any] = Field(default_factory=dict)
    anti_example_pattern: dict[str, Any] = Field(default_factory=dict)
    published: Literal[False] = False

    @model_validator(mode="after")
    def _validate_devalued_and_rollback_chain(self) -> RuleDraftExport:
        for payload in (self.devalued_condition, self.normalizer_spec, self.anti_example_pattern):
            bad_key = _contains_forbidden_raw_key(payload)
            if bad_key is not None:
                raise ValueError(
                    f"RuleDraftExport must be de-valued; forbidden raw key {bad_key!r} present"
                )
        if self.draft_rule_version == self.base_rule_version:
            raise ValueError("draft_rule_version must differ from base_rule_version")
        return self


class GoldenSampleDraftExport(ContractModel):
    """Desensitized, holdout-isolated GOLDEN dataset sample draft (never auto-frozen)."""

    draft_id: OpaqueId
    artifact_kind: Literal[FeedbackArtifactKind.GOLDEN_SAMPLE_DRAFT] = (
        FeedbackArtifactKind.GOLDEN_SAMPLE_DRAFT
    )
    dataset_key: OpaqueId
    dataset_kind: Literal[EvalDatasetKind.GOLDEN] = EvalDatasetKind.GOLDEN
    dataset_status: Literal[EvalDatasetStatus.DRAFT] = EvalDatasetStatus.DRAFT
    source_correction_id: OpaqueId
    review_audit_id: OpaqueId
    release_audit_id: OpaqueId
    dedup_key: Sha256Hex
    source_company_id: OpaqueId
    split: EvalSplit
    sensitivity_level: Literal[SensitivityLevel.NON_SENSITIVE] = SensitivityLevel.NON_SENSITIVE
    desensitized_input_object_id: OpaqueId
    input_sha256: Sha256Hex
    evidence: list[EvidenceRef] = Field(min_length=1)
    expected_fields: dict[str, Any] = Field(min_length=1)
    auto_frozen: Literal[False] = False


class FeedbackExportBatch(ContractModel):
    """Idempotent offline export output from approved reviews (zero live auto-publish)."""

    export_id: OpaqueId
    approved_reviews: list[FeedbackReviewResult] = Field(default_factory=list)
    rule_drafts: list[RuleDraftExport] = Field(default_factory=list)
    golden_sample_drafts: list[GoldenSampleDraftExport] = Field(default_factory=list)
    dedup_keys: list[Sha256Hex] = Field(default_factory=list)
    holdout_company_ids: list[OpaqueId] = Field(default_factory=list)
    auto_published: Literal[False] = False

    @model_validator(mode="after")
    def _validate_approved_only_dedup_and_holdout_isolation(self) -> FeedbackExportBatch:
        if any(r.review_status != ReviewStatus.APPROVED for r in self.approved_reviews):
            raise ValueError("FeedbackExportBatch accepts APPROVED reviews only")
        if not self.approved_reviews and (self.rule_drafts or self.golden_sample_drafts):
            raise ValueError("Cannot emit feedback drafts without approved reviews")
        if len(self.dedup_keys) != len(set(self.dedup_keys)):
            raise ValueError("duplicate dedup_keys detected in FeedbackExportBatch")
        holdout_set = set(self.holdout_company_ids)
        for sample in self.golden_sample_drafts:
            if sample.split != EvalSplit.HOLDOUT and sample.source_company_id in holdout_set:
                raise ValueError(
                    "GoldenSampleDraftExport source_company_id overlaps holdout_company_ids"
                )
        return self


class SftJsonlMessage(ContractModel):
    """Single role/content turn in reserved SFT/LoRA JSONL training record (Data design §3.7)."""

    role: Literal["system", "user", "assistant"]
    content: str = Field(min_length=1)


class SftJsonlRecord(ContractModel):
    """Reserved UTF-8 JSONL training record (`system`, `user` IR JSON, `assistant` truth JSON)."""

    messages: tuple[SftJsonlMessage, SftJsonlMessage, SftJsonlMessage]

    @field_validator("messages")
    @classmethod
    def _validate_message_roles_and_json_payloads(
        cls,
        value: tuple[SftJsonlMessage, SftJsonlMessage, SftJsonlMessage],
    ) -> tuple[SftJsonlMessage, SftJsonlMessage, SftJsonlMessage]:
        roles = [msg.role for msg in value]
        if roles != ["system", "user", "assistant"]:
            raise ValueError("SftJsonlRecord messages must be ordered [system, user, assistant]")
        try:
            ir_obj = json.loads(value[1].content)
        except json.JSONDecodeError as exc:
            raise ValueError("SFT user.content must be valid sanitized ir.v1 JSON") from exc
        if not isinstance(ir_obj, dict):
            raise ValueError("SFT user.content must decode to a JSON object")
        try:
            truth_obj = json.loads(value[2].content)
        except json.JSONDecodeError as exc:
            raise ValueError(
                "SFT assistant.content must be valid verified ground truth JSON"
            ) from exc
        if not isinstance(truth_obj, dict):
            raise ValueError("SFT assistant.content must decode to a JSON object")
        return value


class SftSampleProvenance(ContractModel):
    """Controlled sidecar provenance entry for one SFT/LoRA JSONL sample (no holdout leakage)."""

    sample_id: OpaqueId
    sample_hash: Sha256Hex
    prompt_version: str = Field(min_length=1)
    source_kind: Literal["TRAIN_HIGH_SCORE", "APPROVED_CORRECTION"]
    source_company_id: OpaqueId
    split: Literal[EvalSplit.TRAIN] = EvalSplit.TRAIN
    sensitivity_level: Literal[SensitivityLevel.NON_SENSITIVE] = SensitivityLevel.NON_SENSITIVE
    approval_audit_id: OpaqueId
    release_audit_id: OpaqueId
    record_sha256: Sha256Hex


class SftExportManifest(ContractModel):
    """Controlled manifest sidecar reserving SFT/LoRA exports without training or deployment."""

    manifest_id: OpaqueId
    schema_version: str = "sft-jsonl.v1"
    artifact_kind: Literal[FeedbackArtifactKind.SFT_LORA_JSONL] = (
        FeedbackArtifactKind.SFT_LORA_JSONL
    )
    export_filter_policy: str = Field(min_length=1)
    jsonl_object_id: OpaqueId
    jsonl_sha256: Sha256Hex
    holdout_company_ids: list[OpaqueId] = Field(default_factory=list)
    entries: list[SftSampleProvenance] = Field(default_factory=list)
    credentials_checked: Literal[True] = True
    training_executed: Literal[False] = False
    deployed: Literal[False] = False

    @model_validator(mode="after")
    def _validate_dedup_and_holdout_isolation(self) -> SftExportManifest:
        seen_hashes: set[str] = set()
        holdout_set = set(self.holdout_company_ids)
        for entry in self.entries:
            if entry.sample_hash in seen_hashes:
                raise ValueError(f"duplicate sample_hash in SftExportManifest: {entry.sample_hash}")
            seen_hashes.add(entry.sample_hash)
            if entry.source_company_id in holdout_set:
                raise ValueError(
                    "SftExportManifest must exclude holdout same-company sources "
                    f"({entry.source_company_id})"
                )
        return self


__all__ = [
    "FeedbackExportBatch",
    "FeedbackReviewRequest",
    "FeedbackReviewResult",
    "GoldenSampleDraftExport",
    "RuleDraftExport",
    "SftExportManifest",
    "SftJsonlMessage",
    "SftJsonlRecord",
    "SftSampleProvenance",
]
