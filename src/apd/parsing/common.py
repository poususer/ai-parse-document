"""Shared parsing helpers: bbox normalization, HTML escaping, MRZ validation, and OCR ports."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

from apd.contracts import DocumentCategory, ElementKind, IRTableCell, SourceRef
from apd.parsing.classifier import PageClassificationResult

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_LATIN_RE = re.compile(r"[A-Za-z]")
_DL_RETURN_ADDR_RE = re.compile(
    r"(?im)^.*(?:if\s+found\s*,?\s*return\s+to|return\s+to\s*:|return\s+address\s*:|"
    r"mail\s+to\s*:|undeliverable|penndot|dmv\s+return|"
    r"harrisburg\s*,?\s*pa|p\.?o\.?\s*box\s+\d+).*$"
)


@dataclass(frozen=True)
class ParsedOcrElement:
    """Single element returned by an injected local CPU OCR or barcode backend."""

    text: str
    bbox: tuple[float, float, float, float] | None = None
    confidence: float | None = None
    kind: ElementKind = ElementKind.TEXT


@dataclass(frozen=True)
class ParsedOcrPage:
    """Page result returned by an injected local CPU OCR or barcode backend."""

    elements: tuple[ParsedOcrElement, ...]
    warnings: tuple[str, ...] = ()


@runtime_checkable
class OcrBackend(Protocol):
    """Protocol for pluggable local CPU OCR / barcode / MRZ engines."""

    def extract_page(
        self,
        image_bytes: bytes,
        *,
        page: int,
        category_hint: DocumentCategory | None = None,
    ) -> ParsedOcrPage:
        """Extract text elements from a single rasterized page image."""
        ...


@runtime_checkable
class ImagePreClassifier(Protocol):
    """Protocol for pre-OCR image classification (visual evidence gate)."""

    def classify(
        self,
        image_bytes: bytes,
        *,
        source_ref: SourceRef,
        page: int,
    ) -> PageClassificationResult | None:
        """Return a pre-OCR category or None if undetermined."""
        ...


@dataclass(frozen=True)
class TD3MrzResult:
    """Validated ICAO 9303 TD3 passport MRZ fields."""

    document_number: str
    nationality: str
    date_of_birth_yymmdd: str
    sex: str
    expiry_date_yymmdd: str
    valid_check_digits: bool


def _mrz_char_value(ch: str) -> int:
    if "0" <= ch <= "9":
        return ord(ch) - ord("0")
    if "A" <= ch <= "Z":
        return ord(ch) - ord("A") + 10
    if ch == "<":
        return 0
    raise ValueError(f"Invalid MRZ character: {ch!r}")


def compute_mrz_check_digit(field: str) -> str:
    """Compute ICAO 9303 weighted mod-10 check digit (weights 7, 3, 1)."""
    weights = (7, 3, 1)
    total = sum(_mrz_char_value(ch) * weights[idx % 3] for idx, ch in enumerate(field))
    return str(total % 10)


def parse_and_verify_td3_mrz(line1: str, line2: str) -> TD3MrzResult | None:
    """Parse and verify an ICAO 9303 TD3 2x44 passport MRZ."""
    l1 = line1.strip().upper()
    l2 = line2.strip().upper()
    if len(l1) != 44 or len(l2) != 44 or not l1.startswith("P"):
        return None
    try:
        doc_no = l2[0:9]
        doc_check = l2[9]
        nationality = l2[10:13]
        dob = l2[13:19]
        dob_check = l2[19]
        sex = l2[20]
        expiry = l2[21:27]
        expiry_check = l2[27]
        composite_input = l2[0:10] + l2[13:20] + l2[21:43]
        composite_check = l2[43]

        checks_ok = (
            compute_mrz_check_digit(doc_no) == doc_check
            and compute_mrz_check_digit(dob) == dob_check
            and compute_mrz_check_digit(expiry) == expiry_check
            and compute_mrz_check_digit(composite_input) == composite_check
        )
    except ValueError:
        return None

    return TD3MrzResult(
        document_number=doc_no.replace("<", ""),
        nationality=nationality.replace("<", ""),
        date_of_birth_yymmdd=dob,
        sex=sex,
        expiry_date_yymmdd=expiry,
        valid_check_digits=checks_ok,
    )


def filter_dl_back_return_address(text: str) -> tuple[str, bool]:
    """Strip driver license back return-address lines to prevent address contamination."""
    filtered, hits = _DL_RETURN_ADDR_RE.subn("[RETURN_ADDRESS_EXCLUDED]", text)
    return filtered, hits > 0


def normalize_rotation(degrees: int | float) -> Literal[0, 90, 180, 270]:
    """Normalize clockwise page rotation degrees to 0, 90, 180, or 270."""
    rounded = (round(degrees / 90.0) * 90) % 360
    if rounded == 90:
        return 90
    if rounded == 180:
        return 180
    if rounded == 270:
        return 270
    return 0


def normalize_bbox(
    raw_bbox: tuple[float, float, float, float],
    width: float,
    height: float,
) -> tuple[float, float, float, float] | None:
    """Normalize (x0, y0, x1, y1) by page width/height into [0, 1] with positive area."""
    if width <= 0.0 or height <= 0.0:
        return None
    rx0, ry0, rx1, ry1 = raw_bbox
    x0 = max(0.0, min(1.0, min(rx0, rx1) / width))
    x1 = max(0.0, min(1.0, max(rx0, rx1) / width))
    y0 = max(0.0, min(1.0, min(ry0, ry1) / height))
    y1 = max(0.0, min(1.0, max(ry0, ry1) / height))
    if not (0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0):
        return None
    return (round(x0, 6), round(y0, 6), round(x1, 6), round(y1, 6))


def build_table_html(cells: list[IRTableCell]) -> str:
    """Build safe escaped HTML table markup from IRTableCell items (no active content)."""
    if not cells:
        return "<table></table>"
    rows_map: dict[int, list[IRTableCell]] = {}
    for cell in cells:
        rows_map.setdefault(cell.row, []).append(cell)

    parts = ["<table>"]
    for row_idx in sorted(rows_map):
        parts.append("<tr>")
        for cell in sorted(rows_map[row_idx], key=lambda c: c.col):
            attrs = ""
            if cell.rowspan > 1:
                attrs += f' rowspan="{cell.rowspan}"'
            if cell.colspan > 1:
                attrs += f' colspan="{cell.colspan}"'
            escaped = html.escape(cell.text, quote=True)
            parts.append(f"<td{attrs}>{escaped}</td>")
        parts.append("</tr>")
    parts.append("</table>")
    return "".join(parts)


def detect_languages(texts: list[str]) -> list[str]:
    """Deterministically detect present languages ('en', 'zh') from cleaned text."""
    joined = "\n".join(texts)
    langs: list[str] = []
    if _LATIN_RE.search(joined):
        langs.append("en")
    if _CJK_RE.search(joined):
        langs.append("zh")
    return langs
