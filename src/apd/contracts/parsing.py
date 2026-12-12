"""Parsing, Canonical Parse IR (ir.v1), classification, and redaction event contracts."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import Field, field_validator, model_validator

from apd.contracts.base import (
    BBox,
    ContractModel,
    CurrencyCode,
    MediaType,
    MoneyDecimal,
    OpaqueId,
    Score01,
    Sha256Hex,
)
from apd.contracts.enums import (
    VISUAL_EVIDENCE_CATEGORIES,
    AuditAction,
    DocumentCategory,
    ElementKind,
    PageKind,
    ParseRoute,
)
from apd.contracts.errors import ErrorCode
from apd.contracts.refs import SourceRef


class ExpandLimits(ContractModel):
    """Safety limits reserved for future archive/email container expansion."""

    max_depth: int = Field(default=2, ge=1)
    max_entries: int = Field(default=50, ge=1)
    max_total_bytes: int = Field(default=524_288_000, ge=1)
    max_inflation_ratio: float = Field(default=20.0, gt=0.0)


class ParseRequest(ContractModel):
    """Input contract for ParserAdapter.parse."""

    doc_id: OpaqueId
    source_ref: SourceRef
    pages: list[int] | None = None
    route: ParseRoute = ParseRoute.LOCAL
    parser_version: str = Field(min_length=1)
    deadline: datetime | None = None
    task_id: OpaqueId | None = None

    @field_validator("pages")
    @classmethod
    def _validate_pages(cls, value: list[int] | None) -> list[int] | None:
        if value is None:
            return None
        if not value:
            raise ValueError("pages when specified must not be empty")
        if any(page < 1 for page in value):
            raise ValueError("page numbers must be >= 1")
        if len(set(value)) != len(value):
            raise ValueError("pages must not contain duplicate page numbers")
        return value


class IRElement(ContractModel):
    """Single element inside an IR page."""

    element_id: OpaqueId
    kind: ElementKind
    order: int = Field(ge=1)
    bbox: BBox | None = None
    text: str
    confidence: Score01 | None = None


class IRTableCell(ContractModel):
    """Single cell inside an IRTable."""

    row: int = Field(ge=0)
    col: int = Field(ge=0)
    rowspan: int = Field(default=1, ge=1)
    colspan: int = Field(default=1, ge=1)
    text: str
    bbox: BBox | None = None
    confidence: Score01 | None = None


class IRTable(ContractModel):
    """Structured table representation in IR."""

    element_id: OpaqueId
    table_id: OpaqueId
    continued_from: OpaqueId | None = None
    html: str
    cells: list[IRTableCell] = Field(default_factory=list)


class IRFailedPage(ContractModel):
    """Failed page record inside ParseIR."""

    page: int = Field(ge=1)
    error_code: ErrorCode


class IRPage(ContractModel):
    """Single parsed page in Canonical Parse IR."""

    page: int = Field(ge=1)
    page_kind: PageKind
    width: float = Field(gt=0.0)
    height: float = Field(gt=0.0)
    rotation: Literal[0, 90, 180, 270] = 0
    source_ref: OpaqueId
    markdown: str = ""
    elements: list[IRElement] = Field(default_factory=list)
    tables: list[IRTable] = Field(default_factory=list)
    duration_ms: int = Field(ge=0)
    warnings: list[str] = Field(default_factory=list)


class DocumentClassification(ContractModel):
    """Pre-extraction document routing classification (AI design §2.1)."""

    doc_id: OpaqueId
    pages: list[int] = Field(min_length=1)
    category: DocumentCategory | None = None
    confidence: Score01 | None = None
    anchors: list[str] = Field(default_factory=list)

    @field_validator("pages")
    @classmethod
    def _validate_pages(cls, value: list[int]) -> list[int]:
        if any(page < 1 for page in value):
            raise ValueError("classification page numbers must be >= 1")
        if len(set(value)) != len(value):
            raise ValueError("classification pages must not contain duplicates")
        return value


class CredentialRedactionEvent(ContractModel):
    """Desensitized credential cleaning audit event (never stores matched text or hash)."""

    action: Literal[AuditAction.CREDENTIAL_REDACTED] = AuditAction.CREDENTIAL_REDACTED
    doc_id: OpaqueId
    rule_version: str = Field(min_length=1)
    redaction_count: int = Field(ge=1)
    page: int | None = Field(default=None, ge=1)
    target: Literal["TEXT", "TABLE", "METADATA", "MODEL_IO", "EXPORT"] = "TEXT"


class ParseIR(ContractModel):
    """Canonical Parse IR (ir.v1) produced by local and external parsers."""

    schema_version: Literal["ir.v1"] = "ir.v1"
    doc_id: OpaqueId
    sha256: Sha256Hex
    media_type: MediaType
    page_count: int = Field(ge=1)
    language: list[str] = Field(default_factory=list)
    parser_version: str = Field(min_length=1)
    route: ParseRoute
    pages: list[IRPage] = Field(default_factory=list)
    failed_pages: list[IRFailedPage] = Field(default_factory=list)
    classifications: list[DocumentClassification] = Field(default_factory=list)
    redaction_events: list[CredentialRedactionEvent] = Field(default_factory=list)
    duration_ms: int = Field(ge=0)
    peak_rss_bytes: int | None = Field(default=None, ge=0)
    cost: MoneyDecimal = Decimal("0.000000")
    currency: CurrencyCode = "USD"

    @model_validator(mode="after")
    def _validate_ir_invariants(self) -> ParseIR:
        success_pages = [p.page for p in self.pages]
        fail_pages = [fp.page for fp in self.failed_pages]

        if len(set(success_pages)) != len(success_pages):
            raise ValueError("pages must not contain duplicate page numbers")
        if len(set(fail_pages)) != len(fail_pages):
            raise ValueError("failed_pages must not contain duplicate page numbers")

        success_set = set(success_pages)
        fail_set = set(fail_pages)
        if not success_set.isdisjoint(fail_set):
            raise ValueError("pages and failed_pages must be mutually exclusive")

        expected_pages = set(range(1, self.page_count + 1))
        if (success_set | fail_set) != expected_pages:
            raise ValueError("union of pages and failed_pages must cover 1..page_count exactly")

        seen_element_ids: set[str] = set()
        page_by_num = {p.page: p for p in self.pages}
        for page_obj in self.pages:
            for elem in page_obj.elements:
                if elem.element_id in seen_element_ids:
                    raise ValueError(f"duplicate element_id in document: {elem.element_id!r}")
                seen_element_ids.add(elem.element_id)

        for cls_item in self.classifications:
            if cls_item.category in VISUAL_EVIDENCE_CATEGORIES:
                for page_num in cls_item.pages:
                    if page_num in fail_set:
                        raise ValueError(
                            f"visual evidence page {page_num} must not be marked failed"
                        )
                    page_obj = page_by_num[page_num]
                    if page_obj.markdown or page_obj.elements or page_obj.tables:
                        raise ValueError(
                            f"visual evidence page {page_num} must have empty markdown, "
                            "elements, and tables"
                        )
        return self
