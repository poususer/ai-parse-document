"""Frozen evaluation dataset and sample models for parser and LLM evaluation."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from typing import Any

from pydantic import ConfigDict, Field

from apd.contracts import (
    ApdContractError,
    ContractModel,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    EvalDatasetKind,
    EvalDatasetRef,
    EvalDatasetStatus,
    EvalSplit,
    OpaqueId,
    SensitivityLevel,
    Sha256Hex,
    SourceRef,
    ValueSourceTier,
)


class EvalSampleSpec(ContractModel):
    """Single immutable sample inside an evaluation dataset."""

    sample_id: OpaqueId
    sample_ref: OpaqueId
    sensitivity_level: SensitivityLevel
    split: EvalSplit
    input_ref: SourceRef
    gold_ref: SourceRef | None = None
    gold_fields: dict[str, Any] = Field(default_factory=dict)
    gold_tiers: dict[str, ValueSourceTier] = Field(default_factory=dict)
    gold_required_evidence: dict[str, list[tuple[str, int]]] = Field(default_factory=dict)
    allowed_evidence: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)
    pdf_fields: dict[str, str] = Field(default_factory=dict)
    gold_transcript: str | None = None
    template_id: OpaqueId | None = None
    batch_id: OpaqueId | None = None
    release_audit_id: OpaqueId | None = None
    source_company_id: OpaqueId | None = None
    tags: dict[str, Any] = Field(default_factory=dict)
    sample_hash: Sha256Hex


class FrozenEvalDataset(ContractModel):
    """Frozen immutable evaluation dataset manifest with validated samples."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    dataset_id: OpaqueId
    dataset_key: OpaqueId
    version_no: int = Field(ge=1)
    kind: EvalDatasetKind
    status: EvalDatasetStatus = EvalDatasetStatus.FROZEN
    sensitivity_level: SensitivityLevel
    manifest_hash: Sha256Hex
    samples: tuple[EvalSampleSpec, ...]

    def to_ref(self) -> EvalDatasetRef:
        """Convert frozen dataset manifest into contract EvalDatasetRef."""
        return EvalDatasetRef(
            dataset_id=self.dataset_id,
            dataset_key=self.dataset_key,
            version_no=self.version_no,
            kind=self.kind,
            status=self.status,
            manifest_hash=self.manifest_hash,
            sample_count=len(self.samples),
            sensitivity_level=self.sensitivity_level,
        )


def _invalid_dataset(reason: str, *, ref_id: str) -> ApdContractError:
    return ApdContractError(
        ErrorCode.EVAL_DATASET_INVALID,
        reason,
        errors=[
            ErrorItem(
                scope=ErrorScope.SAMPLE,
                ref_id=ref_id,
                code=ErrorCode.EVAL_DATASET_INVALID,
                retryable=False,
            )
        ],
    )


def freeze_eval_dataset(
    *,
    dataset_id: OpaqueId,
    dataset_key: OpaqueId,
    version_no: int,
    kind: EvalDatasetKind,
    samples: Sequence[EvalSampleSpec],
    expected_sample_count: int | None = None,
) -> FrozenEvalDataset:
    """Validate split isolation, sensitivity, gold completeness, and freeze dataset."""
    if not samples:
        raise _invalid_dataset("Cannot freeze an empty evaluation dataset", ref_id=dataset_id)

    if expected_sample_count is not None and len(samples) != expected_sample_count:
        raise _invalid_dataset(
            f"Expected {expected_sample_count} samples, got {len(samples)}",
            ref_id=dataset_id,
        )

    seen_ids: set[str] = set()
    seen_refs: set[str] = set()
    company_splits: dict[str, set[EvalSplit]] = {}
    any_sensitive = False

    for sample in samples:
        if sample.sample_id in seen_ids:
            raise _invalid_dataset(
                f"Duplicate sample_id {sample.sample_id!r} in dataset",
                ref_id=sample.sample_id,
            )
        seen_ids.add(sample.sample_id)

        if sample.sample_ref in seen_refs:
            raise _invalid_dataset(
                f"Duplicate sample_ref {sample.sample_ref!r} in dataset",
                ref_id=sample.sample_id,
            )
        seen_refs.add(sample.sample_ref)

        # Never allow silent downgrade when input_ref is SENSITIVE.
        if (
            sample.input_ref.sensitivity_level == SensitivityLevel.SENSITIVE
            and sample.sensitivity_level != SensitivityLevel.SENSITIVE
        ):
            raise _invalid_dataset(
                "Sample cannot downgrade sensitivity_level below input_ref.sensitivity_level",
                ref_id=sample.sample_id,
            )

        if sample.tags.get("redacted_copy") is True and (
            sample.sensitivity_level == SensitivityLevel.NON_SENSITIVE
            and sample.release_audit_id is None
        ):
            raise _invalid_dataset(
                "Non-sensitive redacted copy sample requires release_audit_id",
                ref_id=sample.sample_id,
            )

        if sample.sensitivity_level == SensitivityLevel.SENSITIVE:
            any_sensitive = True

        if kind == EvalDatasetKind.GOLDEN and sample.gold_ref is None and not sample.gold_fields:
            raise _invalid_dataset(
                "GOLDEN dataset sample must include gold_ref or gold_fields",
                ref_id=sample.sample_id,
            )

        if sample.source_company_id is not None:
            splits = company_splits.setdefault(sample.source_company_id, set())
            splits.add(sample.split)
            if len(splits) > 1:
                raise _invalid_dataset(
                    f"Company {sample.source_company_id!r} crosses evaluation splits",
                    ref_id=sample.sample_id,
                )

    effective_sensitivity = (
        SensitivityLevel.SENSITIVE if any_sensitive else SensitivityLevel.NON_SENSITIVE
    )

    manifest_payload = {
        "dataset_key": dataset_key,
        "version_no": version_no,
        "kind": kind.value,
        "sensitivity_level": effective_sensitivity.value,
        "samples": [
            {
                "sample_id": s.sample_id,
                "sample_ref": s.sample_ref,
                "split": s.split.value,
                "sample_hash": s.sample_hash,
            }
            for s in sorted(samples, key=lambda item: item.sample_id)
        ],
    }
    manifest_hash = hashlib.sha256(
        json.dumps(manifest_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    return FrozenEvalDataset(
        dataset_id=dataset_id,
        dataset_key=dataset_key,
        version_no=version_no,
        kind=kind,
        status=EvalDatasetStatus.FROZEN,
        sensitivity_level=effective_sensitivity,
        manifest_hash=manifest_hash,
        samples=tuple(samples),
    )


__all__ = [
    "EvalSampleSpec",
    "FrozenEvalDataset",
    "freeze_eval_dataset",
]
