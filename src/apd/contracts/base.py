"""Base types, immutable Ref primitives, and pure validation helpers."""

from __future__ import annotations

import math
import re
from decimal import Decimal
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MEDIA_TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*$")
_DOTTED_FIELD_PATH_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z0-9_]+)+$")
_PDF_FIELD_ID_RE = re.compile(r"^[a-j]\d{3}$")

_FORBIDDEN_REF_SUBSTRINGS = (
    "://",
    "/",
    "\\",
    "..",
    "$(",
    "`",
    ";",
    "<script",
    "javascript:",
    "eval(",
    "exec(",
)


def validate_sha256(value: str) -> str:
    """Validate and normalize a lowercase 64-character SHA-256 hex digest."""
    normalized = value.strip().lower()
    if not _SHA256_RE.fullmatch(normalized):
        raise ValueError("sha256 must be a 64-character hexadecimal digest")
    return normalized


def validate_opaque_id(value: str) -> str:
    """Validate an immutable opaque identifier (no URLs, object paths, or expressions)."""
    if not value or value != value.strip():
        raise ValueError("identifier must be non-empty without surrounding whitespace")
    if any(ch.isspace() for ch in value):
        raise ValueError("identifier must not contain whitespace")
    lowered = value.lower()
    for forbidden in _FORBIDDEN_REF_SUBSTRINGS:
        if forbidden in lowered:
            raise ValueError(f"identifier contains forbidden sequence: {forbidden!r}")
    return value


def validate_media_type(value: str) -> str:
    """Validate and normalize a MIME media type."""
    normalized = value.strip().lower()
    if not _MEDIA_TYPE_RE.fullmatch(normalized):
        raise ValueError(f"invalid media_type: {value!r}")
    return normalized


def validate_currency(value: str) -> str:
    """Validate a 3-letter uppercase ISO currency code."""
    normalized = value.strip().upper()
    if len(normalized) != 3 or not normalized.isalpha():
        raise ValueError("currency must be a 3-letter alphabetic code")
    return normalized


def validate_bbox(value: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    """Validate normalized [0, 1] bounding box [x0, y0, x1, y1] with positive area."""
    if len(value) != 4:
        raise ValueError("bbox must have exactly 4 coordinates")
    x0, y0, x1, y1 = value
    if not all(math.isfinite(coord) for coord in value):
        raise ValueError("bbox coordinates must be finite numbers")
    if not (0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0):
        raise ValueError("bbox must satisfy 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1")
    return value


def validate_pdf_rect(
    value: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    """Validate PDF point rectangle [x0, y0, x1, y1] with positive area."""
    if len(value) != 4:
        raise ValueError("rect must have exactly 4 coordinates")
    x0, y0, x1, y1 = value
    if not all(math.isfinite(coord) for coord in value):
        raise ValueError("rect coordinates must be finite numbers")
    if not (x1 > x0 and y1 > y0):
        raise ValueError("rect must have positive area (x1 > x0 and y1 > y0)")
    return value


def validate_score01(value: float) -> float:
    """Validate a finite confidence/evaluation score in [0.0, 1.0]."""
    if not math.isfinite(value) or not (0.0 <= value <= 1.0):
        raise ValueError("score must be a finite float in [0.0, 1.0]")
    return value


def validate_non_negative_decimal(value: Decimal) -> Decimal:
    """Validate a finite non-negative Decimal amount."""
    if not value.is_finite() or value < Decimal("0"):
        raise ValueError("monetary amount must be finite and non-negative")
    return value


def validate_business_field_path(value: str) -> str:
    """Validate a canonical dotted field_path and reject PDF field IDs."""
    if _PDF_FIELD_ID_RE.fullmatch(value):
        raise ValueError(f"PDF field id {value!r} cannot be used as a business field_path")
    if not _DOTTED_FIELD_PATH_RE.fullmatch(value):
        raise ValueError(
            f"field_path {value!r} must be a lowercase dotted canonical path (e.g. company.ein)"
        )
    return value


Sha256Hex = Annotated[str, AfterValidator(validate_sha256)]
OpaqueId = Annotated[str, AfterValidator(validate_opaque_id)]
MediaType = Annotated[str, AfterValidator(validate_media_type)]
CurrencyCode = Annotated[str, AfterValidator(validate_currency)]
BBox = Annotated[tuple[float, float, float, float], AfterValidator(validate_bbox)]
PdfRect = Annotated[tuple[float, float, float, float], AfterValidator(validate_pdf_rect)]
Score01 = Annotated[float, AfterValidator(validate_score01)]
MoneyDecimal = Annotated[Decimal, AfterValidator(validate_non_negative_decimal)]
BusinessFieldPath = Annotated[str, AfterValidator(validate_business_field_path)]


class ContractModel(BaseModel):
    """Base model for all v1.1 contracts; strictly forbids unknown fields."""

    model_config = ConfigDict(extra="forbid")


class ImmutableRef(ContractModel):
    """Immutable reference base model; forbids mutation and arbitrary URLs/paths."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class MetricValue(ContractModel):
    """Rational metric value with numerator/denominator and applicability reason."""

    numerator: float | None = None
    denominator: float | None = None
    value: float | None = None
    applicable: bool = True
    reason: str | None = None
