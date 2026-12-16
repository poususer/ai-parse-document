"""Pydantic request/response schemas for API §4.2 (filling/download) and §4.3 (profile)."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from pydantic import Field, field_validator, model_validator

from apd.contracts import (
    AlertLevel,
    CompanyResolution,
    ConfirmationStatus,
    ConflictRecord,
    ContractModel,
    ErrorItem,
    EvidenceRef,
    OpaqueId,
    PageKind,
    ProvenanceInput,
    QualityCheckItem,
    RenderCheck,
    RenderStatus,
    SensitivityLevel,
    Sha256Hex,
    TaskStage,
    TaskStatus,
    ValueSourceTier,
)


class ApplicationInputItem(ContractModel):
    """Dynamic per-task application field input with optional document evidence."""

    value: Any
    evidence: list[EvidenceRef] = Field(default_factory=list)


class CreateFillTaskRequest(ContractModel):
    """`POST /fill-tasks` request payload (API §4.2)."""

    batch_id: OpaqueId | None = None
    base_profile_version_id: OpaqueId | None = None
    company_id: OpaqueId | None = None
    template_id: OpaqueId
    as_of_date: date | None = None
    application: dict[str, ApplicationInputItem] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_source_xor_and_application_paths(self) -> CreateFillTaskRequest:
        has_batch = self.batch_id is not None
        has_profile = self.base_profile_version_id is not None
        if has_batch == has_profile:
            raise ValueError(
                "Exactly one of batch_id or base_profile_version_id must be provided"
            )
        for path in self.application:
            if not path.startswith("application."):
                raise ValueError(
                    f"application key {path!r} must use 'application.' prefix"
                )
        return self


class CreateFillTaskResponse(ContractModel):
    """`POST /fill-tasks` 202 response."""

    task_id: OpaqueId
    status: TaskStatus
    stage: TaskStage


class ApplyDefaultsRequest(ContractModel):
    """`POST /fill-tasks/{task_id}/apply-defaults` request payload."""

    confirmed: bool


class ApplyDefaultsResponse(ContractModel):
    """`POST /fill-tasks/{task_id}/apply-defaults` 202 response."""

    task_id: OpaqueId
    source_task_id: OpaqueId
    status: TaskStatus
    stage: TaskStage
    defaults_applied: bool


class FillTaskDetailResponse(ContractModel):
    """`GET /fill-tasks/{task_id}` response."""

    task_id: OpaqueId
    status: TaskStatus
    stage: TaskStage
    company_id: OpaqueId | None = None
    batch_id: OpaqueId | None = None
    resolution: CompanyResolution
    template_id: OpaqueId
    base_profile_version_id: OpaqueId | None = None
    as_of_date: date
    source_task_id: OpaqueId | None = None
    defaults_applied: bool = False
    application: dict[str, ApplicationInputItem] = Field(default_factory=dict)
    task_trust_score: float | None = None
    has_red_alerts: bool | None = None
    render_check: RenderCheck | dict[str, Any] | None = None
    pdf_available: bool = False
    errors: list[ErrorItem] = Field(default_factory=list)


class UpdateFillApplicationRequest(ContractModel):
    """`PATCH /fill-tasks/{task_id}/application` request payload."""

    application: dict[str, ApplicationInputItem] = Field(default_factory=dict)
    use_latest_profile: bool = True

    @model_validator(mode="after")
    def _validate_application_keys(self) -> UpdateFillApplicationRequest:
        for path in self.application:
            if not path.startswith("application."):
                raise ValueError(
                    f"application key {path!r} must use 'application.' prefix"
                )
        return self


class UpdateFillApplicationResponse(ContractModel):
    """`PATCH /fill-tasks/{task_id}/application` 202 response."""

    task_id: OpaqueId
    source_task_id: OpaqueId
    status: TaskStatus
    stage: TaskStage
    base_profile_version_id: OpaqueId | None = None
    application_keys: list[str] = Field(default_factory=list)


class FillTaskFieldItem(ContractModel):
    """`GET /fill-tasks/{task_id}/fields` item."""

    template_field_id: OpaqueId
    field_id: str
    output_value: str | None = None
    value_source_tier: ValueSourceTier
    confidence_score: float
    alert_level: AlertLevel
    conflicts: list[ConflictRecord] = Field(default_factory=list)
    render_status: RenderStatus
    reason: str | None = None
    inputs: list[ProvenanceInput] = Field(default_factory=list)


class FillReportFieldItem(FillTaskFieldItem):
    """Per-field report item with evidence and pending action."""

    evidence: list[EvidenceRef] = Field(default_factory=list)
    pending_action: str | None = None


class FillTaskReportResponse(ContractModel):
    """`GET /fill-tasks/{task_id}/report` response (summary unaffected by pagination)."""

    task_id: OpaqueId
    status: TaskStatus
    task_trust_score: float | None = None
    has_red_alerts: bool | None = None
    resolution: CompanyResolution
    conflicts: list[ConflictRecord] = Field(default_factory=list)
    summary: dict[str, Any] = Field(default_factory=dict)
    missing_required: list[str] = Field(default_factory=list)
    uncovered_documents: list[str] = Field(default_factory=list)
    checks: list[QualityCheckItem] = Field(default_factory=list)
    items: list[FillReportFieldItem] = Field(default_factory=list)


class IssueDownloadRequest(ContractModel):
    """`POST /fill-tasks/{task_id}/download` request payload."""

    purpose: str = Field(min_length=1)

    @field_validator("purpose")
    @classmethod
    def _clean_purpose(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("purpose must not be blank")
        return cleaned


class IssueDownloadResponse(ContractModel):
    """`POST /fill-tasks/{task_id}/download` response."""

    url: str
    expires_at: datetime
    sha256: Sha256Hex
    has_red_alerts: bool


class CompanyProfileResponse(ContractModel):
    """`GET /companies/{company_id}/profile` response."""

    company_id: OpaqueId
    profile_version_id: OpaqueId
    version_no: int
    parent_id: OpaqueId | None = None
    batch_id: OpaqueId | None = None
    schema_version: str
    rule_version: str
    as_of_date: date
    sensitivity_level: SensitivityLevel
    revision: int


class ProfileVersionListItem(ContractModel):
    """`GET /companies/{company_id}/profile-versions` list item."""

    profile_version_id: OpaqueId
    parent_id: OpaqueId | None = None
    version_no: int
    batch_id: OpaqueId | None = None
    rule_version: str
    as_of_date: date
    sensitivity_level: SensitivityLevel
    created_at: datetime


class ProfileFieldItem(ContractModel):
    """`GET /companies/{company_id}/profile-versions/{profile_version_id}/fields` item."""

    profile_field_id: OpaqueId
    field_path: str
    raw_value: Any | None = None
    normalized_value: Any | None = None
    value_source_tier: ValueSourceTier
    confidence_score: float
    alert_level: AlertLevel
    confirmation_status: ConfirmationStatus
    reason: str | None = None
    conflicts: list[ConflictRecord] = Field(default_factory=list)
    evidence: list[EvidenceRef] = Field(default_factory=list)


class DocumentPageResponse(ContractModel):
    """`GET /documents/{doc_id}/pages/{page}` response."""

    doc_id: OpaqueId
    artifact_id: OpaqueId
    page: int
    page_kind: PageKind
    width: float | None = None
    height: float | None = None
    rotation: int = 0
    source_ref: str | None = None
    elements: list[dict[str, Any]] = Field(default_factory=list)
    tables: list[dict[str, Any]] = Field(default_factory=list)


class CreateProfileCorrectionRequest(ContractModel):
    """`POST /companies/{company_id}/corrections` request payload."""

    base_profile_version_id: OpaqueId
    profile_field_id: OpaqueId | None = None
    field_path: str | None = None
    standard_path: str | None = None
    new_value: Any
    reason: str = Field(min_length=1)
    evidence: list[EvidenceRef] = Field(min_length=1)

    @field_validator("reason")
    @classmethod
    def _clean_reason(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("reason must not be blank")
        return cleaned

    @model_validator(mode="after")
    def _require_target_selector(self) -> CreateProfileCorrectionRequest:
        if self.profile_field_id is None and self.field_path is None and self.standard_path is None:
            raise ValueError("Must specify profile_field_id, field_path, or standard_path")
        if (
            self.field_path is not None
            and self.standard_path is not None
            and self.field_path != self.standard_path
        ):
            raise ValueError("field_path and standard_path must match when both are provided")
        return self


class CreateProfileCorrectionResponse(ContractModel):
    """`POST /companies/{company_id}/corrections` 201 response."""

    correction_id: OpaqueId
    profile_version_id: OpaqueId
    version_no: int
    changed_paths: list[str]
    revision: int


class PreviewPageDimension(ContractModel):
    """Pixel dimension summary for a single previewable page."""

    page: int = Field(ge=1)
    width: int = Field(ge=1)
    height: int = Field(ge=1)


class FillTaskPreviewMetaResponse(ContractModel):
    """`GET /fill-tasks/{task_id}/preview` metadata response."""

    task_id: OpaqueId
    status: TaskStatus
    pdf_available: bool
    has_red_alerts: bool
    media_type: str = "application/pdf"
    render_mode: str = "PDF_RASTER"
    page_count: int = Field(ge=1)
    pages: list[PreviewPageDimension] = Field(default_factory=list)
    supported_formats: list[str] = Field(default_factory=list)
    default_dpi: int
    max_dpi: int


class DocumentPreviewMetaResponse(ContractModel):
    """`GET /documents/{doc_id}/preview` metadata response."""

    doc_id: OpaqueId
    batch_id: OpaqueId
    media_type: str
    sensitivity_level: SensitivityLevel
    preview_supported: bool
    render_mode: str
    page_count: int | None = None
    pages: list[PreviewPageDimension] = Field(default_factory=list)
    unsupported_reason: str | None = None
    supported_formats: list[str] = Field(default_factory=list)
    default_dpi: int
    max_dpi: int
