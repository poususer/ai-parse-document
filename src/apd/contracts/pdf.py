"""PDF rendering and independent render-verification contracts."""

from __future__ import annotations

import hashlib

from pydantic import Field, model_validator

from apd.contracts.base import ContractModel, OpaqueId, Score01, Sha256Hex
from apd.contracts.enums import AlertLevel, RenderStatus, ValueSourceTier
from apd.contracts.errors import ErrorItem
from apd.contracts.profile import ConflictRecord, FieldProvenance, ProvenanceInput


class RenderFieldResult(ContractModel):
    """Per-field rendering result (fill_field_results)."""

    field_id: str = Field(min_length=1)
    template_field_id: OpaqueId | None = None
    value_source_tier: ValueSourceTier
    output_value: str | None = None
    confidence_score: Score01
    alert_level: AlertLevel
    conflicts: list[ConflictRecord] = Field(default_factory=list)
    provenance: FieldProvenance = Field(default_factory=FieldProvenance)
    inputs: list[ProvenanceInput] = Field(default_factory=list)
    reason: str | None = None
    render_status: RenderStatus
    ap_present: bool = False
    glyph_coverage_ok: bool = True
    clipped: bool = False
    pixel_diff_detected: bool | None = None


class RenderCheckItem(ContractModel):
    """Individual rendering verification diagnostic item."""

    field_id: str = Field(min_length=1)
    render_status: RenderStatus
    page: int = Field(ge=1)
    detail_code: str | None = None
    message: str | None = None


class RenderCheck(ContractModel):
    """Summary of independent PDF reopen/appearance/pixel verification."""

    page_count: int = Field(ge=1)
    verified_count: int = Field(ge=0)
    blank_count: int = Field(ge=0)
    failed_count: int = Field(ge=0)
    checks: list[RenderCheckItem] = Field(default_factory=list)


class RenderResult(ContractModel):
    """Output contract for PdfEngine.render."""

    template_id: OpaqueId
    field_results: list[RenderFieldResult] = Field(min_length=1)
    render_check: RenderCheck
    pdf_bytes: bytes | None = None
    pdf_sha256: Sha256Hex | None = None
    errors: list[ErrorItem] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_render_invariants(self) -> RenderResult:
        total_checked = (
            self.render_check.verified_count
            + self.render_check.blank_count
            + self.render_check.failed_count
        )
        if total_checked != len(self.field_results):
            raise ValueError(
                "render_check counts (verified + blank + failed) must equal len(field_results)"
            )
        if self.render_check.failed_count > 0 and (
            self.pdf_bytes is not None or self.pdf_sha256 is not None
        ):
            raise ValueError(
                "render_check.failed_count > 0 must not expose publishable pdf_bytes"
            )
        if self.pdf_bytes is not None:
            actual_digest = hashlib.sha256(self.pdf_bytes).hexdigest()
            if self.pdf_sha256 is None:
                self.pdf_sha256 = actual_digest
            elif self.pdf_sha256 != actual_digest:
                raise ValueError("pdf_sha256 does not match SHA-256 of pdf_bytes")
        return self
