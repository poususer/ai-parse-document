"""Canonical Company Profile, conflicts, provenance, and rule snapshot contracts."""

from __future__ import annotations

from datetime import date
from typing import Any

from pydantic import Field, field_validator, model_validator

from apd.contracts.base import (
    BusinessFieldPath,
    ContractModel,
    OpaqueId,
    Score01,
    Sha256Hex,
)
from apd.contracts.enums import (
    AlertLevel,
    AuthorityLevel,
    ConfirmationStatus,
    ConflictDecision,
    ResolutionMethod,
    SensitivityLevel,
    ValueSourceTier,
)
from apd.contracts.refs import DocumentRef, EvidenceRef, IRRef

DYNAMIC_FIELD_PREFIXES: tuple[str, ...] = (
    "application.",
    "checklist.",
    "compliance.",
    "ad_hoc.",
)


class CompanyResolution(ContractModel):
    """Company entity resolution outcome (Data design §3.3)."""

    method: ResolutionMethod
    alert_level: AlertLevel | None = None

    @model_validator(mode="after")
    def _validate_alert_rule(self) -> CompanyResolution:
        if self.method == ResolutionMethod.NAME_STATE:
            if self.alert_level != AlertLevel.YELLOW:
                raise ValueError("NAME_STATE resolution must carry alert_level=YELLOW")
        elif self.alert_level is not None:
            raise ValueError(f"{self.method} resolution must have alert_level=None")
        return self


class ConflictCandidate(ContractModel):
    """Single candidate participating in a field conflict (Data design §3.4)."""

    candidate_id: OpaqueId | None = None
    normalized_value: str | None = None
    raw_value: str | None = None
    authority_level: AuthorityLevel | None = None
    doc_id: OpaqueId
    page: int = Field(ge=1)
    element_id: OpaqueId | None = None
    evidence_snippet: str | None = None


class ConflictRecord(ContractModel):
    """Structured conflict detail attached to profile fields, fill fields, and reports."""

    field_path: BusinessFieldPath
    decision: ConflictDecision
    reason: str = Field(min_length=1)
    selected_value: str | None = None
    candidates: list[ConflictCandidate] = Field(default_factory=list)


class RuleSnapshot(ContractModel):
    """Versioned deterministic rule set snapshot."""

    rule_version: str = Field(min_length=1)
    definitions: dict[str, Any] = Field(default_factory=dict)
    digest: Sha256Hex | None = None
    default_rules_enabled: bool = False


class ProvenanceInput(ContractModel):
    """Ordered input link in fill_field_results.provenance.inputs (Data design §3.5)."""

    position: int = Field(ge=1)
    profile_field_id: OpaqueId | None = None
    field_path: BusinessFieldPath


class FieldProvenance(ContractModel):
    """Structured provenance record for extracted, derived, default, or projected values."""

    algorithm: str | None = None
    inputs: list[ProvenanceInput] = Field(default_factory=list)
    rule_id: str | None = None
    rule_version: str | None = None
    as_of_date: date | None = None
    document_refs: list[DocumentRef] = Field(default_factory=list)
    template_id: OpaqueId | None = None
    source_task_id: OpaqueId | None = None
    normalization_trace: list[str] = Field(default_factory=list)

    @field_validator("inputs")
    @classmethod
    def _validate_consecutive_positions(
        cls, value: list[ProvenanceInput]
    ) -> list[ProvenanceInput]:
        if value:
            positions = [item.position for item in value]
            if positions != list(range(1, len(value) + 1)):
                raise ValueError("provenance inputs positions must be consecutive starting at 1")
        return value


class ProfileField(ContractModel):
    """Static field stored inside a BaseProfile (company_profile_fields)."""

    profile_field_id: OpaqueId | None = None
    field_path: BusinessFieldPath
    person_id: OpaqueId | None = None
    raw_value: Any | None = None
    normalized_value: Any | None = None
    value_source_tier: ValueSourceTier
    confidence_score: Score01
    alert_level: AlertLevel
    confirmation_status: ConfirmationStatus
    evidence: list[EvidenceRef] = Field(default_factory=list)
    provenance: FieldProvenance = Field(default_factory=FieldProvenance)
    conflicts: list[ConflictRecord] = Field(default_factory=list)
    reason: str | None = None

    @field_validator("field_path")
    @classmethod
    def _forbid_dynamic_paths_in_base(cls, value: str) -> str:
        if value.startswith(DYNAMIC_FIELD_PREFIXES):
            raise ValueError(
                f"dynamic/template path {value!r} cannot be materialized into BaseProfile"
            )
        return value

    @model_validator(mode="after")
    def _validate_tier_and_status(self) -> ProfileField:
        if self.value_source_tier == ValueSourceTier.TEMPLATE_DEFAULT:
            raise ValueError("TEMPLATE_DEFAULT is forbidden in BaseProfile")
        if self.value_source_tier == ValueSourceTier.ABSTAIN_NULL:
            if self.normalized_value is not None:
                raise ValueError("ABSTAIN_NULL field must have normalized_value=None")
            if self.confidence_score != 0.0:
                raise ValueError("ABSTAIN_NULL field must have confidence_score=0.0")
            if not self.reason or not self.reason.strip():
                raise ValueError("ABSTAIN_NULL field must provide a non-empty reason")
        elif self.normalized_value is None:
            raise ValueError(
                f"{self.value_source_tier} field must have a non-null normalized_value"
            )
        return self


class BaseProfile(ContractModel):
    """Immutable static Canonical Company Profile snapshot (BASE only)."""

    company_id: OpaqueId
    resolution: CompanyResolution
    profile_version_id: OpaqueId
    version_no: int = Field(ge=1)
    parent_id: OpaqueId | None = None
    batch_id: OpaqueId | None = None
    document_refs: list[DocumentRef] = Field(default_factory=list)
    schema_version: str = "profile.v1"
    rule_version: str = Field(min_length=1)
    as_of_date: date
    sensitivity_level: SensitivityLevel
    input_hash: Sha256Hex | None = None
    fields: list[ProfileField] = Field(default_factory=list)
    conflicts: list[ConflictRecord] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_unique_field_paths(self) -> BaseProfile:
        seen_paths: set[str] = set()
        for field in self.fields:
            if field.field_path in seen_paths:
                raise ValueError(f"duplicate field_path in BaseProfile: {field.field_path!r}")
            seen_paths.add(field.field_path)
        return self


class ProfileRequest(ContractModel):
    """Input contract for ProfileService.materialize."""

    company_id: OpaqueId | None = None
    batch_id: OpaqueId
    ir_refs: list[IRRef] = Field(min_length=1)
    base_profile: BaseProfile | None = None
    rules: RuleSnapshot
    as_of_date: date
