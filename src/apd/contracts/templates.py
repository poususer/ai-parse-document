"""Template schema, mapping, TaskContext isolation, and FillPlan contracts."""

from __future__ import annotations

from datetime import date
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator

from apd.contracts.base import (
    BusinessFieldPath,
    ContractModel,
    OpaqueId,
    PdfRect,
    Score01,
    Sha256Hex,
)
from apd.contracts.enums import (
    AlertLevel,
    DocumentCategory,
    MappingStatus,
    TemplateMode,
    TemplateStatus,
    ValueSourceTier,
)
from apd.contracts.profile import (
    BaseProfile,
    CompanyResolution,
    ConflictRecord,
    FieldProvenance,
    ProvenanceInput,
    RuleSnapshot,
)
from apd.contracts.refs import EvidenceRef

STATIC_PROFILE_PREFIXES: tuple[str, ...] = (
    "company.",
    "address.",
    "people.",
    "contact.",
    "importer.",
    "trade.",
    "bond.",
)


class WidgetSpec(ContractModel):
    """Single PDF widget annotation geometry."""

    page: int = Field(ge=1)
    rect: PdfRect
    rotation: Literal[0, 90, 180, 270] = 0
    export_values: list[str] = Field(default_factory=list)


class DefaultRuleSpec(ContractModel):
    """Template-level compliance default rule (disabled by default)."""

    enabled: bool = False
    rule_id: str = Field(min_length=1)
    rule_version: str = Field(min_length=1)
    conditions: dict[str, Any] = Field(default_factory=dict)
    value: str


class AdHocFieldSpec(ContractModel):
    """Template-specific ad-hoc extraction descriptor (Data design §3.5)."""

    field_path: BusinessFieldPath
    value_type: str = Field(min_length=1)
    description: str = Field(min_length=1)

    @field_validator("field_path")
    @classmethod
    def _reject_static_prefix(cls, value: str) -> str:
        if value.startswith(STATIC_PROFILE_PREFIXES):
            raise ValueError(
                f"ad_hoc field_path {value!r} cannot overlap static BaseProfile prefixes"
            )
        return value


class TemplateFieldMapping(ContractModel):
    """Ordered mapping from a template field to a canonical or ad-hoc path."""

    position: int = Field(ge=1)
    field_path: BusinessFieldPath | None = None
    transform_id: str = Field(default="identity", min_length=1)
    parameters: dict[str, Any] = Field(default_factory=dict)
    ad_hoc: AdHocFieldSpec | None = None
    mapping_source: str = Field(default="ALIAS", min_length=1)
    confidence: Score01 | None = None

    @model_validator(mode="after")
    def _validate_definition_xor_ad_hoc(self) -> TemplateFieldMapping:
        has_std = self.field_path is not None
        has_ad_hoc = self.ad_hoc is not None
        if has_std == has_ad_hoc:
            raise ValueError("mapping must specify exactly one of field_path or ad_hoc")
        return self


class TemplateFieldSpec(ContractModel):
    """Inspected AcroForm field specification and mapping metadata."""

    template_field_id: OpaqueId | None = None
    field_id: str = Field(min_length=1)
    ft: str | None = None
    tu: str | None = None
    page: int = Field(ge=1)
    rect: PdfRect
    widgets: list[WidgetSpec] = Field(min_length=1)
    required: bool = False
    max_length: int | None = Field(default=None, ge=1)
    constraints: dict[str, Any] = Field(default_factory=dict)
    default_rule: DefaultRuleSpec | None = None
    mapping_status: MappingStatus = MappingStatus.UNMAPPED
    mappings: list[TemplateFieldMapping] = Field(default_factory=list)

    @field_validator("mappings")
    @classmethod
    def _validate_mapping_positions(
        cls, value: list[TemplateFieldMapping]
    ) -> list[TemplateFieldMapping]:
        if value:
            positions = [m.position for m in value]
            if positions != list(range(1, len(value) + 1)):
                raise ValueError("template field mapping positions must be consecutive from 1")
        return value


class TemplateSchema(ContractModel):
    """Output contract for TemplateRegistry.inspect."""

    template_id: OpaqueId
    template_key: OpaqueId
    version_no: int = Field(default=1, ge=1)
    mode: TemplateMode
    status: TemplateStatus = TemplateStatus.DRAFT
    page_count: int = Field(ge=1)
    source_hash: Sha256Hex
    schema_version: str = "profile.v1"
    rule_version: str | None = None
    mapping_hash: Sha256Hex | None = None
    fields: list[TemplateFieldSpec] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_mode_invariants(self) -> TemplateSchema:
        if self.mode == TemplateMode.COORDINATE_OVERLAY:
            if self.fields:
                raise ValueError("COORDINATE_OVERLAY template must have empty fields")
            if self.status == TemplateStatus.PUBLISHED:
                raise ValueError("COORDINATE_OVERLAY template cannot be PUBLISHED")
        else:
            if not self.fields:
                raise ValueError("ACROFORM template must contain at least one field")
            field_ids = [f.field_id for f in self.fields]
            if len(set(field_ids)) != len(field_ids):
                raise ValueError("template field_ids must be unique")
        return self


class TaskContextEntry(ContractModel):
    """Single dynamic or ad-hoc entry isolated in TaskContext (Data design §3.5)."""

    field_path: BusinessFieldPath
    value: Any | None = None
    value_source_tier: Literal[
        ValueSourceTier.DOCUMENT_EXTRACTED,
        ValueSourceTier.RULE_DERIVED,
        ValueSourceTier.ABSTAIN_NULL,
    ] = ValueSourceTier.DOCUMENT_EXTRACTED
    evidence: list[EvidenceRef] = Field(default_factory=list)
    confidence_score: Score01 = 0.0
    alert_level: AlertLevel = AlertLevel.YELLOW
    conflicts: list[ConflictRecord] = Field(default_factory=list)
    reason: str | None = None

    @model_validator(mode="after")
    def _validate_entry_tier(self) -> TaskContextEntry:
        if self.value_source_tier == ValueSourceTier.ABSTAIN_NULL:
            if self.value is not None:
                raise ValueError("ABSTAIN_NULL task context entry must have value=None")
            if self.confidence_score != 0.0:
                raise ValueError("ABSTAIN_NULL task context entry must have confidence_score=0.0")
            if not self.reason or not self.reason.strip():
                raise ValueError("ABSTAIN_NULL task context entry requires non-empty reason")
        elif self.value is None:
            raise ValueError(f"{self.value_source_tier} task context entry requires non-null value")
        return self


class TaskContext(ContractModel):
    """Per-task dynamic and ad-hoc context isolated from BaseProfile."""

    binding_revision: int = Field(default=0, ge=0)
    resolution: CompanyResolution
    application: dict[str, TaskContextEntry] = Field(default_factory=dict)
    ad_hoc: dict[str, TaskContextEntry] = Field(default_factory=dict)
    checklist_doc_categories: list[DocumentCategory] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_static_dynamic_isolation(self) -> TaskContext:
        for key, entry in self.application.items():
            if not key.startswith("application."):
                raise ValueError(
                    f"application entry key {key!r} must use 'application.' prefix"
                )
            if entry.field_path != key:
                raise ValueError(
                    f"application key {key!r} does not match entry.field_path {entry.field_path!r}"
                )
        for key, entry in self.ad_hoc.items():
            if key.startswith(STATIC_PROFILE_PREFIXES):
                raise ValueError(
                    f"ad_hoc entry key {key!r} cannot overwrite static BaseProfile prefix"
                )
            if entry.field_path != key:
                raise ValueError(
                    f"ad_hoc key {key!r} does not match entry.field_path {entry.field_path!r}"
                )
        return self


class FillFieldPlan(ContractModel):
    """Per-field projected fill plan produced by TemplateRegistry.resolve."""

    template_field_id: OpaqueId | None = None
    field_id: str = Field(min_length=1)
    required: bool = False
    inputs: list[ProvenanceInput] = Field(default_factory=list)
    value_source_tier: ValueSourceTier
    output_value: str | None = None
    reason: str | None = None
    confidence_score: Score01
    alert_level: AlertLevel
    conflicts: list[ConflictRecord] = Field(default_factory=list)
    provenance: FieldProvenance = Field(default_factory=FieldProvenance)
    evidence: list[EvidenceRef] = Field(default_factory=list)

    @field_validator("inputs")
    @classmethod
    def _validate_input_positions(
        cls, value: list[ProvenanceInput]
    ) -> list[ProvenanceInput]:
        if value:
            positions = [item.position for item in value]
            if positions != list(range(1, len(value) + 1)):
                raise ValueError("inputs positions must be consecutive starting at 1")
        return value

    @model_validator(mode="after")
    def _validate_tier_rules(self) -> FillFieldPlan:
        if self.value_source_tier == ValueSourceTier.ABSTAIN_NULL:
            if self.output_value is not None:
                raise ValueError("ABSTAIN_NULL field plan must have output_value=None")
            if self.confidence_score != 0.0:
                raise ValueError("ABSTAIN_NULL field plan must have confidence_score=0.0")
            if not self.reason or not self.reason.strip():
                raise ValueError("ABSTAIN_NULL field plan must provide a non-empty reason")
        elif self.value_source_tier == ValueSourceTier.TEMPLATE_DEFAULT:
            if self.output_value is None:
                raise ValueError("TEMPLATE_DEFAULT field plan must have non-null output_value")
            if self.confidence_score != 0.0:
                raise ValueError("TEMPLATE_DEFAULT field plan must have confidence_score=0.0")
        else:
            if self.output_value is None:
                raise ValueError(
                    f"{self.value_source_tier} field plan must have non-null output_value"
                )
        return self


class FillPlan(ContractModel):
    """Memory-only PROJECTION output from TemplateRegistry.resolve."""

    template_id: OpaqueId
    template_key: OpaqueId
    template_version_no: int = Field(ge=1)
    base_profile_version_id: OpaqueId
    company_id: OpaqueId
    as_of_date: date
    defaults_applied: bool = False
    rule_version: str = Field(min_length=1)
    fields: list[FillFieldPlan] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_defaults_policy(self) -> FillPlan:
        if not self.defaults_applied:
            for field in self.fields:
                if field.value_source_tier == ValueSourceTier.TEMPLATE_DEFAULT:
                    raise ValueError(
                        "TEMPLATE_DEFAULT is forbidden when defaults_applied=False"
                    )
        return self


__all__ = [
    "AdHocFieldSpec",
    "BaseProfile",
    "DefaultRuleSpec",
    "FillFieldPlan",
    "FillPlan",
    "RuleSnapshot",
    "STATIC_PROFILE_PREFIXES",
    "TaskContext",
    "TaskContextEntry",
    "TemplateFieldMapping",
    "TemplateFieldSpec",
    "TemplateSchema",
    "WidgetSpec",
]
