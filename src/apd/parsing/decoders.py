"""Specialized passport MRZ and driver license PDF417 (AAMVA) decoders with OCR fallback."""

from __future__ import annotations

import io
import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from dataclasses import dataclass

from PIL import Image, ImageOps

from apd.contracts import DocumentCategory, ElementKind
from apd.parsing.common import (
    ParsedOcrElement,
    ParsedOcrPage,
    filter_dl_back_return_address,
    parse_and_verify_td3_mrz,
)

_AAMVA_HEADER_RE = re.compile(r"ANSI\s*636\d{3}", re.IGNORECASE)
_AAMVA_LINE_CODE_RE = re.compile(r"^(D[A-Z]{2})(.*)$")

# Strictly permitted AAMVA holder fields on PERSONAL_ID_DL_BACK.
# Return/agency mail-to lines are never extracted on either PDF417 or OCR paths.
_AAMVA_ALLOWED_HOLDER_TAGS = frozenset(
    {
        "DCS",  # Last name
        "DAC",  # First name
        "DCT",  # Given name
        "DAD",  # Middle name
        "DBB",  # Date of birth
        "DBA",  # Expiration date
        "DAQ",  # License/ID number
        "DAG",  # Holder street 1
        "DAH",  # Holder street 2
        "DAI",  # Holder city
        "DAJ",  # Holder state
        "DAK",  # Holder postal code
        "DCG",  # Country
        "DBC",  # Sex
    }
)


@dataclass(frozen=True)
class AamvaDlBackResult:
    """Decoded AAMVA PDF417 holder fields excluding any return address."""

    full_name: str | None
    license_number: str | None
    date_of_birth: str | None
    expiry_date: str | None
    holder_address: str | None
    state: str | None
    country: str | None


def _format_aamva_date(raw_val: str) -> str | None:
    digits = re.sub(r"\D", "", raw_val)
    if len(digits) != 8:
        return None
    # AAMVA uses MMDDYYYY (US) or YYYYMMDD (ISO/Canada)
    year_first = int(digits[0:4])
    if 1900 <= year_first <= 2100:
        return f"{digits[0:4]}-{digits[4:6]}-{digits[6:8]}"
    month = int(digits[0:2])
    day = int(digits[2:4])
    year = int(digits[4:8])
    if 1 <= month <= 12 and 1 <= day <= 31 and 1900 <= year <= 2100:
        return f"{year:04d}-{month:02d}-{day:02d}"
    return None


def parse_aamva_pdf417(payload: str) -> AamvaDlBackResult | None:
    """Parse an AAMVA PDF417 barcode payload into holder-only fields (no return address)."""
    if not payload or not payload.strip():
        return None

    normalized = payload.replace("\r\n", "\n").replace("\r", "\n").replace("\x1e", "\n")
    lines = [line.strip() for line in normalized.splitlines() if line.strip()]
    has_header = bool(_AAMVA_HEADER_RE.search(normalized))

    tags: dict[str, str] = {}
    for line in lines:
        # Strip leading subfile designator like "DLDAQ..." -> "DAQ..."
        candidate = line
        if (
            candidate.startswith("DL")
            and len(candidate) > 5
            and candidate[2:5] in _AAMVA_ALLOWED_HOLDER_TAGS
        ):
            candidate = candidate[2:]
        m = _AAMVA_LINE_CODE_RE.match(candidate)
        if not m:
            continue
        code, value = m.group(1), m.group(2).strip()
        if code not in _AAMVA_ALLOWED_HOLDER_TAGS:
            continue
        cleaned_val, is_return = filter_dl_back_return_address(value)
        if is_return or "[RETURN_ADDRESS_EXCLUDED]" in cleaned_val:
            continue
        if cleaned_val and cleaned_val.upper() != "NONE":
            tags[code] = cleaned_val

    if not has_header and not ({"DCS", "DAQ"} & set(tags)):
        return None

    first = tags.get("DAC") or tags.get("DCT") or ""
    middle = tags.get("DAD") or ""
    last = tags.get("DCS") or ""
    name_parts = [p for p in (first, middle, last) if p]
    full_name = " ".join(name_parts) if name_parts else None

    street_parts = [p for p in (tags.get("DAG"), tags.get("DAH")) if p]
    city = tags.get("DAI")
    state = tags.get("DAJ")
    zip_code = tags.get("DAK")
    if zip_code and len(zip_code) == 9 and zip_code.isdigit():
        zip_code = f"{zip_code[:5]}-{zip_code[5:]}"
    country = tags.get("DCG")

    holder_address: str | None = None
    if street_parts and city and state:
        tail = f"{city}, {state}" + (f" {zip_code}" if zip_code else "")
        holder_address = ", ".join([*street_parts, tail])

    dob = _format_aamva_date(tags["DBB"]) if "DBB" in tags else None
    expiry = _format_aamva_date(tags["DBA"]) if "DBA" in tags else None

    if not any((full_name, tags.get("DAQ"), dob, expiry)):
        return None

    return AamvaDlBackResult(
        full_name=full_name,
        license_number=tags.get("DAQ"),
        date_of_birth=dob,
        expiry_date=expiry,
        holder_address=holder_address,
        state=state,
        country=country,
    )


def _extract_td3_mrz_lines(raw_text: str) -> tuple[str, str] | None:
    lines = [
        re.sub(r"\s+", "", line.strip().upper())
        for line in raw_text.splitlines()
        if line.strip()
    ]
    for idx in range(len(lines) - 1):
        if len(lines[idx]) == 44 and len(lines[idx + 1]) == 44 and lines[idx].startswith("P"):
            return lines[idx], lines[idx + 1]
    return None


class DefaultSpecializedDecoder:
    """Specialized decoder for passport ICAO 9303 MRZ and driver license PDF417."""

    def __init__(
        self,
        *,
        mrz_reader: Callable[[bytes], str | None] | None = None,
        pdf417_reader: Callable[[bytes], str | None] | None = None,
        timeout_seconds: float = 5.0,
    ) -> None:
        self._mrz_reader = mrz_reader
        self._pdf417_reader = pdf417_reader
        self._timeout_seconds = timeout_seconds

    def _run_with_timeout(
        self, fn: Callable[[bytes], str | None], image_bytes: bytes
    ) -> str | None:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(fn, image_bytes)
            try:
                return future.result(timeout=self._timeout_seconds)
            except FuturesTimeoutError:
                return None

    def _read_metadata_hint(self, image_bytes: bytes, keys: tuple[str, ...]) -> str | None:
        try:
            with Image.open(io.BytesIO(image_bytes)) as img:
                transposed = ImageOps.exif_transpose(img)
                _ = transposed.size
                for k in keys:
                    val = img.info.get(k)
                    if isinstance(val, str) and val.strip():
                        return val
        except Exception:
            return None
        return None

    def decode(self, image_bytes: bytes, *, category: DocumentCategory) -> ParsedOcrPage | None:
        """Attempt specialized decoding; return None on failure, timeout, or invalid checks."""
        if category == DocumentCategory.PERSONAL_ID_PASSPORT:
            raw_mrz: str | None = None
            if self._mrz_reader is not None:
                raw_mrz = self._run_with_timeout(self._mrz_reader, image_bytes)
            else:
                raw_mrz = self._read_metadata_hint(image_bytes, ("apd_mrz", "mrz_text"))
            if not raw_mrz:
                return None
            pair = _extract_td3_mrz_lines(raw_mrz)
            if pair is None:
                return None
            mrz_res = parse_and_verify_td3_mrz(pair[0], pair[1])
            if mrz_res is None or not mrz_res.valid_check_digits:
                return None
            return ParsedOcrPage(
                elements=(
                    ParsedOcrElement(
                        text=pair[0],
                        bbox=(0.05, 0.72, 0.95, 0.82),
                        confidence=0.98,
                        kind=ElementKind.TEXT,
                    ),
                    ParsedOcrElement(
                        text=pair[1],
                        bbox=(0.05, 0.83, 0.95, 0.93),
                        confidence=0.98,
                        kind=ElementKind.TEXT,
                    ),
                ),
                warnings=("MRZ_DECODED_VERIFIED",),
            )

        if category == DocumentCategory.PERSONAL_ID_DL_BACK:
            raw_pdf417: str | None = None
            if self._pdf417_reader is not None:
                raw_pdf417 = self._run_with_timeout(self._pdf417_reader, image_bytes)
            else:
                raw_pdf417 = self._read_metadata_hint(image_bytes, ("apd_pdf417", "pdf417_payload"))
            if not raw_pdf417:
                return None
            parsed = parse_aamva_pdf417(raw_pdf417)
            if parsed is None:
                return None

            lines: list[str] = []
            if parsed.full_name:
                lines.append(f"DL Holder: {parsed.full_name}")
            if parsed.license_number:
                lines.append(f"License Number: {parsed.license_number}")
            if parsed.date_of_birth:
                lines.append(f"Date of Birth: {parsed.date_of_birth}")
            if parsed.expiry_date:
                lines.append(f"Expiration Date: {parsed.expiry_date}")
            if parsed.holder_address:
                lines.append(f"Holder Address: {parsed.holder_address}")
            elif parsed.state:
                lines.append(f"State: {parsed.state}")

            if not lines:
                return None
            return ParsedOcrPage(
                elements=tuple(
                    ParsedOcrElement(
                        text=line,
                        bbox=(0.08, 0.12 + 0.08 * idx, 0.92, 0.19 + 0.08 * idx),
                        confidence=0.97,
                        kind=ElementKind.TEXT,
                    )
                    for idx, line in enumerate(lines)
                ),
                warnings=("PDF417_DECODED_HOLDER_ONLY",),
            )

        return None
