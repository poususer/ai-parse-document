"""Asynchronous task snapshot and 6 SSE event payload contracts (API design §6)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import Field, model_validator

from apd.contracts.base import BusinessFieldPath, ContractModel, OpaqueId
from apd.contracts.enums import (
    TASK_STAGE_SEQUENCE,
    ConfirmationStatus,
    ErrorScope,
    SseEventType,
    TaskKind,
    TaskStage,
    TaskStatus,
    ValueSourceTier,
)
from apd.contracts.errors import ErrorCode, ErrorItem


class StageChangedEventData(ContractModel):
    """Payload for SSE event `stage_changed`."""

    event_type: Literal[SseEventType.STAGE_CHANGED] = SseEventType.STAGE_CHANGED
    task_id: OpaqueId
    revision: int = Field(ge=0)
    status: TaskStatus
    stage: TaskStage
    completed_units: int = Field(ge=0)
    total_units: int = Field(ge=0)


class DocParsedEventData(ContractModel):
    """Payload for SSE event `doc_parsed`."""

    event_type: Literal[SseEventType.DOC_PARSED] = SseEventType.DOC_PARSED
    task_id: OpaqueId
    revision: int = Field(ge=0)
    doc_id: OpaqueId
    page_count: int = Field(ge=1)
    failed_page_count: int = Field(ge=0)


class FieldExtractedEventData(ContractModel):
    """Payload for SSE event `field_extracted` (no raw values or snippets)."""

    event_type: Literal[SseEventType.FIELD_EXTRACTED] = SseEventType.FIELD_EXTRACTED
    task_id: OpaqueId
    revision: int = Field(ge=0)
    profile_version_id: OpaqueId
    field_path: BusinessFieldPath
    confirmation_status: ConfirmationStatus
    value_source_tier: ValueSourceTier


class PdfReadyEventData(ContractModel):
    """Payload for SSE event `pdf_ready` (no signed URLs)."""

    event_type: Literal[SseEventType.PDF_READY] = SseEventType.PDF_READY
    task_id: OpaqueId
    revision: int = Field(ge=0)
    base_profile_version_id: OpaqueId
    pdf_available: bool
    has_red_alerts: bool


class EvalProgressEventData(ContractModel):
    """Payload for SSE event `eval_progress`."""

    event_type: Literal[SseEventType.EVAL_PROGRESS] = SseEventType.EVAL_PROGRESS
    task_id: OpaqueId
    revision: int = Field(ge=0)
    completed_units: int = Field(ge=0)
    total_units: int = Field(ge=0)
    failed_units: int = Field(ge=0)


class ErrorEventData(ContractModel):
    """Payload for SSE event `error` (desensitized)."""

    event_type: Literal[SseEventType.ERROR] = SseEventType.ERROR
    task_id: OpaqueId
    revision: int = Field(ge=0)
    code: ErrorCode
    scope: ErrorScope
    ref_id: str = Field(min_length=1)
    retryable: bool


TaskEventData = Annotated[
    StageChangedEventData
    | DocParsedEventData
    | FieldExtractedEventData
    | PdfReadyEventData
    | EvalProgressEventData
    | ErrorEventData,
    Field(discriminator="event_type"),
]


class TaskEvent(ContractModel):
    """Ordered SSE event record stored in task_events."""

    task_id: OpaqueId
    id: int = Field(ge=1)
    event: SseEventType
    data: TaskEventData

    @model_validator(mode="after")
    def _validate_event_alignment(self) -> TaskEvent:
        if self.data.event_type != self.event:
            raise ValueError("event and data.event_type must match")
        if self.data.task_id != self.task_id:
            raise ValueError("task_id and data.task_id must match")
        return self


class TaskSnapshot(ContractModel):
    """Authoritative task polling snapshot (API design §6)."""

    task_id: OpaqueId
    kind: TaskKind
    status: TaskStatus
    stage: TaskStage
    completed_units: int = Field(ge=0)
    total_units: int = Field(ge=0)
    revision: int = Field(ge=0)
    last_event_id: str = Field(default="0", pattern=r"^\d+$")
    cancel_requested: bool = False
    error_code: ErrorCode | None = None
    errors: list[ErrorItem] = Field(default_factory=list)
    company_id: OpaqueId | None = None
    batch_id: OpaqueId | None = None
    template_id: OpaqueId | None = None
    resource_id: OpaqueId | None = None
    created_at: datetime | None = None

    @model_validator(mode="after")
    def _validate_stage_for_kind(self) -> TaskSnapshot:
        allowed_stages = TASK_STAGE_SEQUENCE[self.kind]
        if self.stage not in allowed_stages:
            raise ValueError(f"stage {self.stage} is invalid for task kind {self.kind}")
        if self.total_units > 0 and self.completed_units > self.total_units:
            raise ValueError("completed_units cannot exceed total_units")
        return self
