"""Pydantic v2 request and response contracts for API §3 (ingest, batches, companies)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import Field, field_validator

from apd.contracts import (
    AlertLevel,
    BatchStatus,
    CompanyResolveAction,
    ContractModel,
    DocumentClassification,
    DocumentUploadStatus,
    IRFailedPage,
    MediaType,
    OpaqueId,
    ParseRoute,
    ResolutionMethod,
    SensitivityLevel,
    Sha256Hex,
    TaskStatus,
)


class CreateCompanyRequest(ContractModel):
    """Request body for `POST /companies`."""

    external_ref: OpaqueId
    display_name: str = Field(min_length=1, max_length=256)

    @field_validator("display_name")
    @classmethod
    def _strip_display_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("display_name must not be blank")
        return cleaned


class CompanyCreatedData(ContractModel):
    """Response data for `POST /companies`."""

    company_id: OpaqueId
    revision: int = Field(ge=0)


class CompanyListItem(ContractModel):
    """Single item in `GET /companies`."""

    company_id: OpaqueId
    display_name: str
    active_profile_version_id: OpaqueId | None = None


class BatchResolutionView(ContractModel):
    """Company resolution status attached to an upload batch."""

    method: ResolutionMethod
    alert_level: AlertLevel | None = None


class DocumentManifestItem(ContractModel):
    """Declared document item in `POST /batches` or `POST /companies/{company_id}/batches`."""

    client_ref: OpaqueId
    filename: str = Field(min_length=1, max_length=512)
    media_type: MediaType
    size_bytes: int = Field(ge=1)
    part_count: int = Field(ge=1)
    sha256: Sha256Hex


class CreateBatchRequest(ContractModel):
    """Request body for `POST /batches` (optional `company_id`, mandatory `sensitivity_level`)."""

    company_id: OpaqueId | None = None
    sensitivity_level: SensitivityLevel
    documents: list[DocumentManifestItem] = Field(min_length=1)


class CreateCompanyBatchRequest(ContractModel):
    """Request body for `POST /companies/{company_id}/batches` (forbids repeating company_id)."""

    sensitivity_level: SensitivityLevel
    documents: list[DocumentManifestItem] = Field(min_length=1)


class BatchCreatedDocItem(ContractModel):
    """Created document summary inside `BatchCreatedData`."""

    client_ref: OpaqueId
    doc_id: OpaqueId


class BatchCreatedData(ContractModel):
    """Response data for `POST /batches` and `POST /companies/{company_id}/batches`."""

    batch_id: OpaqueId
    company_id: OpaqueId | None = None
    binding_revision: int = Field(ge=0)
    resolution: BatchResolutionView
    status: BatchStatus
    sensitivity_level: SensitivityLevel
    part_size_bytes: int = Field(ge=1)
    expires_at: datetime
    documents: list[BatchCreatedDocItem]


class BatchDocumentDetailItem(ContractModel):
    """Per-document status returned by `GET /batches` and `GET /batches/{batch_id}`."""

    doc_id: OpaqueId
    client_ref: OpaqueId
    filename: str | None = None
    media_type: MediaType
    size_bytes: int = Field(ge=1)
    part_count: int = Field(ge=1)
    upload_status: DocumentUploadStatus
    received_parts: list[int] = Field(default_factory=list)
    task_id: OpaqueId | None = None


class BatchDetailData(ContractModel):
    """Response data for `GET /batches/{batch_id}`."""

    batch_id: OpaqueId
    company_id: OpaqueId | None = None
    uploaded_by: OpaqueId | None = None
    part_size_bytes: int | None = None
    binding_revision: int = Field(ge=0)
    resolution: BatchResolutionView
    sensitivity_level: SensitivityLevel
    status: BatchStatus
    created_at: datetime | None = None
    sealed_at: datetime | None = None
    expires_at: datetime | None = None
    documents: list[BatchDocumentDetailItem]


class BatchListItem(ContractModel):
    """Single item in `GET /batches` supporting resumable uploads."""

    batch_id: OpaqueId
    company_id: OpaqueId | None = None
    uploaded_by: OpaqueId
    part_size_bytes: int = Field(ge=1)
    binding_revision: int = Field(ge=0)
    resolution: BatchResolutionView
    sensitivity_level: SensitivityLevel
    status: BatchStatus
    document_count: int = Field(ge=0)
    ready_document_count: int = Field(ge=0)
    uploaded_parts_count: int = Field(ge=0)
    total_parts_count: int = Field(ge=0)
    created_at: datetime
    sealed_at: datetime | None = None
    expires_at: datetime
    documents: list[BatchDocumentDetailItem] = Field(default_factory=list)


class ResolveCompanyRequest(ContractModel):
    """Request body for `POST /batches/{batch_id}/resolve-company`."""

    action: CompanyResolveAction
    target_company_id: OpaqueId
    binding_revision: int = Field(ge=0)
    reason: OpaqueId


class ResolveCompanyData(ContractModel):
    """Response data for `POST /batches/{batch_id}/resolve-company`."""

    batch_id: OpaqueId
    company_id: OpaqueId
    binding_revision: int = Field(ge=0)
    resolution: BatchResolutionView


class PartUploadData(ContractModel):
    """Response data for `PUT /batches/{batch_id}/documents/{doc_id}/parts/{part_no}`."""

    part_no: int = Field(ge=1)
    received: bool = True


class CompleteDocumentRequest(ContractModel):
    """Request body for `POST /batches/{batch_id}/documents/{doc_id}/complete`."""

    part_count: int = Field(ge=1)
    sha256: Sha256Hex


class CompleteDocumentData(ContractModel):
    """Response data for `POST /batches/{batch_id}/documents/{doc_id}/complete`."""

    doc_id: OpaqueId
    upload_status: DocumentUploadStatus


class SealBatchRequest(ContractModel):
    """Request body for `POST /batches/{batch_id}/seal`."""

    route: ParseRoute = ParseRoute.LOCAL
    parser_version: str | None = Field(default=None, min_length=1, max_length=128)


class SealBatchTaskItem(ContractModel):
    """Enqueued parse task summary in `SealBatchData`."""

    doc_id: OpaqueId
    task_id: OpaqueId
    status: TaskStatus


class SealBatchData(ContractModel):
    """Response data for `POST /batches/{batch_id}/seal`."""

    batch_id: OpaqueId
    status: BatchStatus
    tasks: list[SealBatchTaskItem]


class DocumentParseDetailData(ContractModel):
    """Response data for `GET /documents/{doc_id}/parse`."""

    task_id: OpaqueId
    status: TaskStatus
    route: ParseRoute
    parser_version: str
    page_count: int | None = None
    failed_pages: list[IRFailedPage] = Field(default_factory=list)
    classifications: list[DocumentClassification] = Field(default_factory=list)


class TriggerParseJobRequest(ContractModel):
    """Request body for `POST /documents/{doc_id}/parse-jobs`."""

    route: ParseRoute = ParseRoute.LOCAL
    supersedes_task_id: OpaqueId | None = None
    parser_version: str | None = Field(default=None, min_length=1, max_length=128)


class TriggerParseJobData(ContractModel):
    """Response data for `POST /documents/{doc_id}/parse-jobs`."""

    task_id: OpaqueId
    status: TaskStatus


def default_parser_version_for_route(route: ParseRoute) -> str:
    """Return canonical Wave 2 default parser_version for LOCAL or EXTERNAL."""
    return "local-cpu@1" if route == ParseRoute.LOCAL else "external@1"


def canonical_digest_payload(payload: dict[str, Any]) -> bytes:
    """Serialize payload deterministically to UTF-8 JSON bytes for idempotency hashing."""
    import json

    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
