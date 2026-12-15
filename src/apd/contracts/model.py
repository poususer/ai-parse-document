"""Model Gateway input/output contracts."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal

from pydantic import Field, model_validator

from apd.contracts.base import (
    BusinessFieldPath,
    ContractModel,
    CurrencyCode,
    MoneyDecimal,
    OpaqueId,
)
from apd.contracts.enums import (
    ConflictDecision,
    MaskingMode,
    ModelPurpose,
    SensitivityLevel,
    ValueSourceTier,
)
from apd.contracts.errors import ErrorCode
from apd.contracts.refs import EvidenceRef, SourceRef


class ModelBudget(ContractModel):
    """Execution budget for a single ModelGateway invocation."""

    max_input_tokens: int = Field(gt=0)
    max_output_tokens: int = Field(gt=0)
    timeout_seconds: int = Field(default=90, gt=0)
    max_cost: MoneyDecimal | None = None
    currency: CurrencyCode = "USD"


class ModelRequest(ContractModel):
    """Input contract for ModelGateway.invoke."""

    call_id: OpaqueId | None = None
    task_id: OpaqueId
    purpose: ModelPurpose
    source_refs: list[SourceRef] = Field(min_length=1)
    sensitivity_level: SensitivityLevel
    prompt_version: str = Field(min_length=1)
    model_alias: str = Field(min_length=1)
    output_schema: dict[str, Any] = Field(min_length=1)
    payload: dict[str, Any] = Field(default_factory=dict)
    budget: ModelBudget
    masking_mode: MaskingMode = MaskingMode.PII_MASKED
    allow_external_egress: bool = False
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)

    @model_validator(mode="after")
    def _enforce_sensitivity_policy(self) -> ModelRequest:
        effective_sensitive = (
            self.sensitivity_level == SensitivityLevel.SENSITIVE
            or any(ref.sensitivity_level == SensitivityLevel.SENSITIVE for ref in self.source_refs)
        )
        if effective_sensitive and self.sensitivity_level != SensitivityLevel.SENSITIVE:
            raise ValueError(
                "sensitivity_level must be SENSITIVE when any source_ref is SENSITIVE"
            )
        if (
            effective_sensitive
            and self.purpose == ModelPurpose.JUDGE
            and self.allow_external_egress
        ):
            raise ValueError("SENSITIVE inputs must never allow external LLM-as-a-Judge egress")
        if (
            effective_sensitive
            and self.allow_external_egress
            and self.masking_mode != MaskingMode.PII_MASKED
        ):
            raise ValueError("SENSITIVE external egress requires masking_mode=PII_MASKED")
        return self


class ModelUsage(ContractModel):
    """Token, timing, and cost accounting for a model call."""

    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    duration_ms: int = Field(default=0, ge=0)
    cost: MoneyDecimal = Decimal("0.000000")
    currency: CurrencyCode = "USD"


class ExtractedFieldCandidate(ContractModel):
    """Structured field candidate emitted by an extractor (AI design §3.2)."""

    field_path: BusinessFieldPath
    value: Any | None = None
    value_source_tier: Literal[
        ValueSourceTier.DOCUMENT_EXTRACTED,
        ValueSourceTier.ABSTAIN_NULL,
    ]
    evidence: list[EvidenceRef] = Field(default_factory=list)
    reason: str | None = None

    @model_validator(mode="after")
    def _validate_tier_invariants(self) -> ExtractedFieldCandidate:
        if self.value_source_tier == ValueSourceTier.DOCUMENT_EXTRACTED:
            if self.value is None:
                raise ValueError("DOCUMENT_EXTRACTED candidate must have a non-null value")
            if not self.evidence:
                raise ValueError("DOCUMENT_EXTRACTED candidate must include at least one evidence")
        else:
            if self.value is not None:
                raise ValueError("ABSTAIN_NULL candidate must have value=None")
            if not self.reason or not self.reason.strip():
                raise ValueError("ABSTAIN_NULL candidate must provide a non-empty reason")
        return self


class ConflictResolutionDecision(ContractModel):
    """Arbitration verdict returned for conflicting candidates."""

    field_path: BusinessFieldPath
    selected_candidate_id: str | None = None
    decision: ConflictDecision
    reason: str = Field(min_length=1)


class ModelResult(ContractModel):
    """Output contract for ModelGateway.invoke."""

    call_id: OpaqueId
    purpose: ModelPurpose
    model_name: str = Field(min_length=1)
    model_revision: str = Field(min_length=1)
    prompt_version: str = Field(min_length=1)
    masking_mode: MaskingMode
    structured_output: dict[str, Any] = Field(default_factory=dict)
    candidates: list[ExtractedFieldCandidate] = Field(default_factory=list)
    conflict_decisions: list[ConflictResolutionDecision] = Field(default_factory=list)
    usage: ModelUsage
    attempt: int = Field(default=1, ge=1)
    error_code: ErrorCode | None = None
