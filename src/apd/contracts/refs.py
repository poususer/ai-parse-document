"""Immutable reference models (IDs, versions, digests only; no URLs or paths)."""

from __future__ import annotations

from pydantic import Field, model_validator

from apd.contracts.base import (
    BBox,
    ImmutableRef,
    MediaType,
    OpaqueId,
    Sha256Hex,
)
from apd.contracts.enums import (
    MatchMethod,
    ParseRoute,
    SensitivityLevel,
    TemplateMode,
)


class SourceRef(ImmutableRef):
    """Immutable reference to an uploaded or stored binary object."""

    object_id: OpaqueId
    version_id: OpaqueId
    sha256: Sha256Hex
    media_type: MediaType
    sensitivity_level: SensitivityLevel
    doc_id: OpaqueId | None = None
    batch_id: OpaqueId | None = None
    company_id: OpaqueId | None = None
    size_bytes: int | None = Field(default=None, ge=0)


class ChildRef(ImmutableRef):
    """Reserved container-expanded child reference (AI design §2.1)."""

    parent_doc_id: OpaqueId
    ordinal: int = Field(ge=1)
    object_id: OpaqueId
    media_type: MediaType
    sha256: Sha256Hex
    sensitivity_level: SensitivityLevel


class IRRef(ImmutableRef):
    """Immutable reference to a persisted Canonical Parse IR artifact."""

    doc_id: OpaqueId
    parse_task_id: OpaqueId
    artifact_id: OpaqueId
    ir_object_id: OpaqueId
    ir_hash: Sha256Hex
    schema_version: str = "ir.v1"
    parser_version: str = Field(min_length=1)
    route: ParseRoute
    sensitivity_level: SensitivityLevel
    failed_pages: tuple[int, ...] = ()


class DocumentRef(ImmutableRef):
    """Entry in company_profile_versions.document_refs (Data design §3.4)."""

    doc_id: OpaqueId
    parse_task_id: OpaqueId
    artifact_id: OpaqueId | None = None
    failed_pages: tuple[int, ...] = ()


class TemplateSource(ImmutableRef):
    """Immutable reference to a blank PDF template version."""

    template_id: OpaqueId
    template_key: OpaqueId
    version_no: int = Field(ge=1)
    mode: TemplateMode = TemplateMode.ACROFORM
    source_ref: SourceRef


class EvidenceRef(ImmutableRef):
    """Document-level evidence pointer (page >= 1 and snippet or bbox required)."""

    artifact_id: OpaqueId | None = None
    doc_id: OpaqueId
    page: int = Field(ge=1)
    element_id: OpaqueId | None = None
    evidence_snippet: str | None = None
    bbox: BBox | None = None
    match_method: MatchMethod | None = None

    @model_validator(mode="after")
    def _require_snippet_or_bbox(self) -> EvidenceRef:
        has_snippet = bool(self.evidence_snippet and self.evidence_snippet.strip())
        if not has_snippet and self.bbox is None:
            raise ValueError("evidence must provide at least one of evidence_snippet or bbox")
        return self
