"""Deterministic local quality checks, check-digits, expiry, and recomputable scoring."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date

from apd.contracts import AlertLevel, FieldQualityResult

_ALERT_SEVERITY: dict[AlertLevel, int] = {
    AlertLevel.GREEN: 0,
    AlertLevel.YELLOW: 1,
    AlertLevel.RED: 2,
}

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_EIN_DIGITS_RE = re.compile(r"^\d{9}$")
_CBP_IMPORTER_RE = re.compile(r"^\d{2}-\d{7}[0-9A-Za-z]{2}$")
_SSN_RE = re.compile(r"^\d{3}-?\d{2}-?\d{4}$")
_ZIP_RE = re.compile(r"^\d{5}(?:-\d{4})?$")
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
_MRZ_WEIGHTS = (7, 3, 1)


def max_alert(*levels: AlertLevel) -> AlertLevel:
    """Return the most severe AlertLevel among inputs (RED > YELLOW > GREEN)."""
    if not levels:
        return AlertLevel.GREEN
    return max(levels, key=lambda lvl: _ALERT_SEVERITY[lvl])


def _mrz_char_value(ch: str) -> int | None:
    if ch == "<":
        return 0
    if "0" <= ch <= "9":
        return ord(ch) - ord("0")
    if "A" <= ch <= "Z":
        return ord(ch) - ord("A") + 10
    return None


def compute_mrz_check_digit(data: str) -> str:
    """Compute ICAO 9303 mod-10 check digit using weights 7, 3, 1."""
    total = 0
    for idx, ch in enumerate(data):
        val = _mrz_char_value(ch.upper())
        if val is None:
            raise ValueError(f"invalid MRZ character: {ch!r}")
        total += val * _MRZ_WEIGHTS[idx % 3]
    return str(total % 10)


def verify_mrz_check_digit(data: str, expected_digit: str) -> bool:
    """Verify a single ICAO 9303 MRZ field against its check digit."""
    if len(expected_digit) != 1 or not expected_digit.isdigit():
        return False
    try:
        return compute_mrz_check_digit(data) == expected_digit
    except ValueError:
        return False


def verify_mrz_td3_line2(line2: str) -> bool:
    """Verify all 5 check digits on a 44-character TD3 passport MRZ line 2."""
    cleaned = line2.strip().upper()
    if len(cleaned) != 44:
        return False
    checks = (
        (cleaned[0:9], cleaned[9]),
        (cleaned[13:19], cleaned[19]),
        (cleaned[21:27], cleaned[27]),
        (cleaned[28:42], cleaned[42]),
        (cleaned[0:10] + cleaned[13:20] + cleaned[21:43], cleaned[43]),
    )
    return all(verify_mrz_check_digit(data, digit) for data, digit in checks)


def verify_aba_routing_check_digit(routing: str) -> bool:
    """Verify 9-digit US ABA routing number checksum."""
    digits_only = routing.strip()
    if len(digits_only) != 9 or not digits_only.isdigit():
        return False
    d = [int(ch) for ch in digits_only]
    checksum = 3 * (d[0] + d[3] + d[6]) + 7 * (d[1] + d[4] + d[7]) + (d[2] + d[5] + d[8])
    return checksum % 10 == 0


def verify_luhn_check_digit(number: str) -> bool:
    """Verify standard Luhn mod-10 check digit on a numeric string."""
    cleaned = re.sub(r"[\s-]", "", number)
    if len(cleaned) < 2 or not cleaned.isdigit():
        return False
    total = 0
    for idx, ch in enumerate(reversed(cleaned)):
        digit = int(ch)
        if idx % 2 == 1:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


def verify_ein_format(value: str) -> bool:
    """Validate EIN as exactly 9 ASCII digits after optional hyphen stripping."""
    digits = value.strip().replace("-", "")
    return _EIN_DIGITS_RE.fullmatch(digits) is not None


def verify_cbp_importer_number(value: str) -> bool:
    """Validate CBP importer number NN-NNNNNNNXX (e.g. 41-405609800)."""
    return _CBP_IMPORTER_RE.fullmatch(value.strip()) is not None


def verify_ssn_format(value: str) -> bool:
    """Validate US SSN format (9 digits, non-zero groups)."""
    trimmed = value.strip()
    if not _SSN_RE.fullmatch(trimmed):
        return False
    digits = trimmed.replace("-", "")
    return digits[0:3] != "000" and digits[3:5] != "00" and digits[5:9] != "0000"


def verify_zip_format(value: str) -> bool:
    """Validate US 5-digit or ZIP+4 postal code."""
    return _ZIP_RE.fullmatch(value.strip()) is not None


def verify_email_format(value: str) -> bool:
    """Validate email syntax."""
    return _EMAIL_RE.fullmatch(value.strip()) is not None


def parse_iso_date(value: str) -> date | None:
    """Parse strict YYYY-MM-DD ISO date string, returning None if invalid."""
    trimmed = value.strip()
    if not _ISO_DATE_RE.fullmatch(trimmed):
        return None
    try:
        return date.fromisoformat(trimmed)
    except ValueError:
        return None


def verify_expiry_date(value: str, as_of_date: date) -> tuple[bool, str | None]:
    """Verify certificate/ID expiry date against frozen business as_of_date."""
    parsed = parse_iso_date(value)
    if parsed is None:
        return False, "INVALID_EXPIRY_DATE_FORMAT"
    if parsed < as_of_date:
        return False, "DOCUMENT_EXPIRED"
    return True, None


def compute_recomputable_confidence(
    *,
    authority_level: int | None,
    ocr_quality: float | None,
    evidence_match_score: float,
    validation_pass_ratio: float,
    independent_support_count: int,
    has_conflict: bool,
) -> float:
    """Compute AI design §4.2 deterministic raw confidence score in [0, 1]."""
    authority_map = {1: 1.0, 2: 0.85, 3: 0.70, 4: 0.60}
    a_score = authority_map.get(authority_level, 0.50) if authority_level is not None else 0.50
    q_score = ocr_quality if ocr_quality is not None else 0.50
    e_score = max(0.0, min(1.0, evidence_match_score))
    v_score = max(0.0, min(1.0, validation_pass_ratio))
    d_score = min(1.0, max(0, independent_support_count - 1) / 2.0)
    i_penalty = 1.0 if has_conflict else 0.0
    raw = 0.30 * a_score + 0.20 * q_score + 0.25 * e_score + 0.15 * v_score + 0.10 * d_score - (
        0.10 * i_penalty
    )
    clamped = max(0.0, min(1.0, raw))
    return round(clamped, 5)


def compute_task_trust_score(
    field_qualities: Sequence[FieldQualityResult],
    scored_field_ids: set[str],
) -> float:
    """Compute recomputable task_trust_score across required/written fields (RED counts 0)."""
    contributions: list[float] = []
    for fq in field_qualities:
        if fq.field_id not in scored_field_ids:
            continue
        if fq.alert_level == AlertLevel.RED:
            contributions.append(0.0)
        else:
            contributions.append(fq.confidence_score)
    if not contributions:
        return 0.0
    return round(sum(contributions) / len(contributions), 5)


__all__ = [
    "compute_mrz_check_digit",
    "compute_recomputable_confidence",
    "compute_task_trust_score",
    "max_alert",
    "parse_iso_date",
    "verify_aba_routing_check_digit",
    "verify_cbp_importer_number",
    "verify_ein_format",
    "verify_email_format",
    "verify_expiry_date",
    "verify_luhn_check_digit",
    "verify_mrz_check_digit",
    "verify_mrz_td3_line2",
    "verify_ssn_format",
    "verify_zip_format",
]
