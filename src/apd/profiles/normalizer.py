"""Deterministic field normalizers, validators, and matching helpers (AI design §4.1 & §4.3)."""

from __future__ import annotations

import difflib
import re
import unicodedata
from dataclasses import dataclass
from datetime import date

US_STATE_NAME_TO_CODE: dict[str, str] = {
    "ALABAMA": "AL",
    "ALASKA": "AK",
    "ARIZONA": "AZ",
    "ARKANSAS": "AR",
    "CALIFORNIA": "CA",
    "COLORADO": "CO",
    "CONNECTICUT": "CT",
    "DELAWARE": "DE",
    "DISTRICT OF COLUMBIA": "DC",
    "FLORIDA": "FL",
    "GEORGIA": "GA",
    "HAWAII": "HI",
    "IDAHO": "ID",
    "ILLINOIS": "IL",
    "INDIANA": "IN",
    "IOWA": "IA",
    "KANSAS": "KS",
    "KENTUCKY": "KY",
    "LOUISIANA": "LA",
    "MAINE": "ME",
    "MARYLAND": "MD",
    "MASSACHUSETTS": "MA",
    "MICHIGAN": "MI",
    "MINNESOTA": "MN",
    "MISSISSIPPI": "MS",
    "MISSOURI": "MO",
    "MONTANA": "MT",
    "NEBRASKA": "NE",
    "NEVADA": "NV",
    "NEW HAMPSHIRE": "NH",
    "NEW JERSEY": "NJ",
    "NEW MEXICO": "NM",
    "NEW YORK": "NY",
    "NORTH CAROLINA": "NC",
    "NORTH DAKOTA": "ND",
    "OHIO": "OH",
    "OKLAHOMA": "OK",
    "OREGON": "OR",
    "PENNSYLVANIA": "PA",
    "RHODE ISLAND": "RI",
    "SOUTH CAROLINA": "SC",
    "SOUTH DAKOTA": "SD",
    "TENNESSEE": "TN",
    "TEXAS": "TX",
    "UTAH": "UT",
    "VERMONT": "VT",
    "VIRGINIA": "VA",
    "WASHINGTON": "WA",
    "WEST VIRGINIA": "WV",
    "WISCONSIN": "WI",
    "WYOMING": "WY",
    "PUERTO RICO": "PR",
    "GUAM": "GU",
    "US VIRGIN ISLANDS": "VI",
    "AMERICAN SAMOA": "AS",
    "NORTHERN MARIANA ISLANDS": "MP",
}
US_STATE_CODES: frozenset[str] = frozenset(US_STATE_NAME_TO_CODE.values())

COUNTRY_ALIASES: dict[str, str] = {
    "US": "US",
    "USA": "US",
    "U.S.": "US",
    "U.S.A.": "US",
    "UNITED STATES": "US",
    "UNITED STATES OF AMERICA": "US",
    "CN": "CN",
    "CHN": "CN",
    "CHINA": "CN",
    "CA": "CA",
    "CAN": "CA",
    "CANADA": "CA",
    "MX": "MX",
    "MEX": "MX",
    "MEXICO": "MX",
    "GB": "GB",
    "GBR": "GB",
    "UK": "GB",
    "UNITED KINGDOM": "GB",
}

ENTITY_TYPE_ALIASES: dict[str, str] = {
    "LLC": "LLC",
    "L.L.C.": "LLC",
    "LIMITED LIABILITY COMPANY": "LLC",
    "SINGLE MEMBER LLC": "LLC",
    "INC": "INC",
    "INC.": "INC",
    "INCORPORATED": "INC",
    "CORP": "CORP",
    "CORP.": "CORP",
    "CORPORATION": "CORP",
    "LP": "PARTNERSHIP",
    "LLP": "PARTNERSHIP",
    "PARTNERSHIP": "PARTNERSHIP",
    "GENERAL PARTNERSHIP": "PARTNERSHIP",
    "LIMITED PARTNERSHIP": "PARTNERSHIP",
    "SOLE PROPRIETOR": "SOLE_PROPRIETOR",
    "SOLE PROPRIETORSHIP": "SOLE_PROPRIETOR",
    "INDIVIDUAL": "INDIVIDUAL",
    "OTHER": "OTHER",
}

_MONTH_NAMES: dict[str, int] = {
    "JAN": 1,
    "JANUARY": 1,
    "FEB": 2,
    "FEBRUARY": 2,
    "MAR": 3,
    "MARCH": 3,
    "APR": 4,
    "APRIL": 4,
    "MAY": 5,
    "JUN": 6,
    "JUNE": 6,
    "JUL": 7,
    "JULY": 7,
    "AUG": 8,
    "AUGUST": 8,
    "SEP": 9,
    "SEPT": 9,
    "SEPTEMBER": 9,
    "OCT": 10,
    "OCTOBER": 10,
    "NOV": 11,
    "NOVEMBER": 11,
    "DEC": 12,
    "DECEMBER": 12,
}

_EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")
_ZIP_RE = re.compile(r"^(\d{5})(?:-(\d{4}))?$")
_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")
_SLASH_DATE_RE = re.compile(r"^(\d{1,2})[/-](\d{1,2})[/-](\d{4})$")
_NAMED_DATE_DMY_RE = re.compile(r"^(\d{1,2})\s+([A-Za-z]{3,9})\s+(\d{4})$")
_NAMED_DATE_MDY_RE = re.compile(r"^([A-Za-z]{3,9})\s+(\d{1,2}),?\s+(\d{4})$")
_CREDENTIAL_TAIL_RE = re.compile(r"(?:----+|password\s*[:=]|passcode\s*[:=]|token\s*[:=]).*$", re.I)


@dataclass(frozen=True)
class NormalizedResult:
    """Result of deterministic field normalization and soft validation."""

    normalized_value: str | None
    valid: bool
    trace: tuple[str, ...] = ()
    ambiguous_alternatives: tuple[str, ...] = ()


def normalize_whitespace(text: str) -> str:
    """Apply Unicode NFKC and collapse internal whitespace runs."""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text)).strip()


def strip_credential_tail(text: str) -> str:
    """Defensively strip any trailing credential separator segment."""
    cleaned = _CREDENTIAL_TAIL_RE.sub("", text)
    return normalize_whitespace(cleaned)


def normalize_legal_name_for_match(name: str) -> str:
    """Normalize company legal name for entity matching (NFKC, casefold, keep legal suffix)."""
    collapsed = normalize_whitespace(name)
    # Remove trailing/redundant punctuation around commas/periods while keeping suffix words
    collapsed = re.sub(r"\s*,\s*", ", ", collapsed)
    return collapsed.casefold()


def normalize_legal_name(name: str) -> NormalizedResult:
    """Normalize a company legal name preserving legal suffixes."""
    cleaned = normalize_whitespace(name)
    if not cleaned:
        return NormalizedResult(normalized_value=None, valid=False, trace=("empty_legal_name",))
    return NormalizedResult(
        normalized_value=cleaned,
        valid=True,
        trace=("nfkc_collapse_ws_preserve_suffix",),
    )


def normalize_ein(raw: str) -> NormalizedResult:
    """Normalize an EIN to NN-NNNNNNN (exactly 9 ASCII digits after stripping '-' and spaces)."""
    cleaned = unicodedata.normalize("NFKC", raw).strip()
    stripped = re.sub(r"[\s-]+", "", cleaned)
    if not (len(stripped) == 9 and stripped.isascii() and stripped.isdigit()):
        return NormalizedResult(
            normalized_value=None,
            valid=False,
            trace=(f"invalid_ein_digits:{len(stripped)}",),
        )
    formatted = f"{stripped[:2]}-{stripped[2:]}"
    return NormalizedResult(
        normalized_value=formatted,
        valid=True,
        trace=("ein_9_digits_nn_nnnnnnn",),
    )


def normalize_state(raw: str) -> NormalizedResult:
    """Normalize US state name or postal abbreviation to 2-letter uppercase code."""
    cleaned = normalize_whitespace(raw).upper().rstrip(".")
    if cleaned in US_STATE_CODES:
        return NormalizedResult(normalized_value=cleaned, valid=True, trace=("state_code_exact",))
    if cleaned in US_STATE_NAME_TO_CODE:
        return NormalizedResult(
            normalized_value=US_STATE_NAME_TO_CODE[cleaned],
            valid=True,
            trace=("state_name_to_code",),
        )
    return NormalizedResult(normalized_value=None, valid=False, trace=("unknown_state_code",))


def normalize_country(raw: str) -> NormalizedResult:
    """Normalize country name or code to 2-letter uppercase ISO code."""
    cleaned = normalize_whitespace(raw).upper()
    if cleaned in COUNTRY_ALIASES:
        return NormalizedResult(
            normalized_value=COUNTRY_ALIASES[cleaned],
            valid=True,
            trace=("country_alias_map",),
        )
    if len(cleaned) == 2 and cleaned.isalpha():
        return NormalizedResult(normalized_value=cleaned, valid=True, trace=("country_iso2",))
    return NormalizedResult(normalized_value=None, valid=False, trace=("unknown_country",))


def normalize_zip(raw: str) -> NormalizedResult:
    """Normalize US ZIP or ZIP+4 code."""
    cleaned = normalize_whitespace(raw)
    match = _ZIP_RE.fullmatch(cleaned)
    if not match:
        return NormalizedResult(normalized_value=None, valid=False, trace=("invalid_zip_format",))
    base, plus4 = match.group(1), match.group(2)
    normalized = f"{base}-{plus4}" if plus4 else base
    return NormalizedResult(normalized_value=normalized, valid=True, trace=("zip_validated",))


def normalize_entity_type(raw: str) -> NormalizedResult:
    """Normalize business entity type against approved alias dictionary."""
    cleaned = normalize_whitespace(raw).upper()
    if cleaned in ENTITY_TYPE_ALIASES:
        return NormalizedResult(
            normalized_value=ENTITY_TYPE_ALIASES[cleaned],
            valid=True,
            trace=("entity_type_dictionary",),
        )
    for alias, canonical in ENTITY_TYPE_ALIASES.items():
        if alias in cleaned and len(alias) >= 3:
            return NormalizedResult(
                normalized_value=canonical,
                valid=True,
                trace=(f"entity_type_substring:{alias}",),
            )
    return NormalizedResult(
        normalized_value=cleaned or None,
        valid=False,
        trace=("unknown_entity_type",),
    )


def normalize_email(raw: str) -> NormalizedResult:
    """Normalize email address after stripping any trailing credential segments."""
    cleaned = strip_credential_tail(raw).lower()
    if _EMAIL_RE.fullmatch(cleaned):
        return NormalizedResult(normalized_value=cleaned, valid=True, trace=("email_validated",))
    return NormalizedResult(normalized_value=None, valid=False, trace=("invalid_email",))


def normalize_phone(raw: str) -> NormalizedResult:
    """Normalize phone number preserving leading '+' and digits."""
    cleaned = strip_credential_tail(raw)
    digits = re.sub(r"\D+", "", cleaned)
    if len(digits) < 7 or len(digits) > 15:
        return NormalizedResult(normalized_value=None, valid=False, trace=("invalid_phone_digits",))
    if len(digits) == 10:
        formatted = f"+1-{digits[:3]}-{digits[3:6]}-{digits[6:]}"
    elif len(digits) == 11 and digits.startswith("1"):
        formatted = f"+1-{digits[1:4]}-{digits[4:7]}-{digits[7:]}"
    elif cleaned.startswith("+"):
        formatted = f"+{digits}"
    else:
        formatted = digits
    return NormalizedResult(normalized_value=formatted, valid=True, trace=("phone_normalized",))


def normalize_date_str(raw: str) -> NormalizedResult:
    """Parse a date string into ISO YYYY-MM-DD, flagging MM/DD vs DD/MM ambiguity."""
    cleaned = normalize_whitespace(raw)
    iso_m = _ISO_DATE_RE.fullmatch(cleaned)
    if iso_m:
        try:
            parsed = date(int(iso_m.group(1)), int(iso_m.group(2)), int(iso_m.group(3)))
        except ValueError:
            return NormalizedResult(normalized_value=None, valid=False, trace=("invalid_iso_date",))
        return NormalizedResult(
            normalized_value=parsed.isoformat(),
            valid=True,
            trace=("iso_date_exact",),
        )

    dmy_named = _NAMED_DATE_DMY_RE.fullmatch(cleaned)
    if dmy_named:
        month = _MONTH_NAMES.get(dmy_named.group(2).upper())
        if month is not None:
            try:
                parsed = date(int(dmy_named.group(3)), month, int(dmy_named.group(1)))
                return NormalizedResult(
                    normalized_value=parsed.isoformat(),
                    valid=True,
                    trace=("named_dmy_date",),
                )
            except ValueError:
                return NormalizedResult(
                    normalized_value=None, valid=False, trace=("invalid_named_date",)
                )

    mdy_named = _NAMED_DATE_MDY_RE.fullmatch(cleaned)
    if mdy_named:
        month = _MONTH_NAMES.get(mdy_named.group(1).upper())
        if month is not None:
            try:
                parsed = date(int(mdy_named.group(3)), month, int(mdy_named.group(2)))
                return NormalizedResult(
                    normalized_value=parsed.isoformat(),
                    valid=True,
                    trace=("named_mdy_date",),
                )
            except ValueError:
                return NormalizedResult(
                    normalized_value=None, valid=False, trace=("invalid_named_date",)
                )

    slash_m = _SLASH_DATE_RE.fullmatch(cleaned)
    if slash_m:
        first, second, year = int(slash_m.group(1)), int(slash_m.group(2)), int(slash_m.group(3))
        mdy_valid: date | None = None
        dmy_valid: date | None = None
        if 1 <= first <= 12:
            try:
                mdy_valid = date(year, first, second)
            except ValueError:
                mdy_valid = None
        if 1 <= second <= 12:
            try:
                dmy_valid = date(year, second, first)
            except ValueError:
                dmy_valid = None

        if mdy_valid and dmy_valid:
            if mdy_valid == dmy_valid:
                return NormalizedResult(
                    normalized_value=mdy_valid.isoformat(),
                    valid=True,
                    trace=("slash_date_unambiguous_equal",),
                )
            # Both MM/DD and DD/MM are valid and distinct -> ambiguous!
            return NormalizedResult(
                normalized_value=mdy_valid.isoformat(),
                valid=True,
                trace=("slash_date_ambiguous_mdy_vs_dmy",),
                ambiguous_alternatives=(mdy_valid.isoformat(), dmy_valid.isoformat()),
            )
        if mdy_valid:
            return NormalizedResult(
                normalized_value=mdy_valid.isoformat(),
                valid=True,
                trace=("slash_date_mdy_only",),
            )
        if dmy_valid:
            return NormalizedResult(
                normalized_value=dmy_valid.isoformat(),
                valid=True,
                trace=("slash_date_dmy_only",),
            )
    return NormalizedResult(normalized_value=None, valid=False, trace=("unparseable_date",))


def parse_mrz_yymmdd(yymmdd: str, *, reference_year: int, future_ok: bool) -> date | None:
    """Convert 6-digit ICAO 9303 YYMMDD date into a concrete date."""
    if len(yymmdd) != 6 or not yymmdd.isdigit():
        return None
    yy = int(yymmdd[:2])
    mm = int(yymmdd[2:4])
    dd = int(yymmdd[4:6])
    century = (reference_year // 100) * 100
    if future_ok:
        year = century + yy
        if year < reference_year - 30:
            year += 100
    else:
        year = century + yy
        if year > reference_year:
            year -= 100
    try:
        return date(year, mm, dd)
    except ValueError:
        return None


def mrz_check_digit(field: str) -> str:
    """Compute ICAO 9303 Mod-10 weighted check digit for MRZ fields."""
    weights = (7, 3, 1)
    total = 0
    for idx, ch in enumerate(field):
        if ch == "<":
            val = 0
        elif "0" <= ch <= "9":
            val = ord(ch) - ord("0")
        elif "A" <= ch <= "Z":
            val = ord(ch) - ord("A") + 10
        else:
            val = 0
        total += val * weights[idx % 3]
    return str(total % 10)


def normalize_city(raw: str) -> NormalizedResult:
    """Normalize city name with consistent uppercase/title canonicalization."""
    cleaned = normalize_whitespace(raw).upper()
    cleaned = re.sub(r"[^A-Z0-9\s\-'.]", "", cleaned).strip()
    if not cleaned:
        return NormalizedResult(normalized_value=None, valid=False, trace=("empty_city",))
    return NormalizedResult(normalized_value=cleaned, valid=True, trace=("city_upper_nfkc",))


def is_city_spelling_typo(typo_city: str, canonical_city: str) -> bool:
    """Check whether typo_city is a minor orthographic misspelling of canonical_city."""
    a = normalize_city(typo_city).normalized_value or ""
    b = normalize_city(canonical_city).normalized_value or ""
    if not a or not b or a == b:
        return False
    if a[0] != b[0]:
        return False
    ratio = difflib.SequenceMatcher(None, a, b).ratio()
    return ratio >= 0.72 and abs(len(a) - len(b)) <= 3


def normalize_street(raw: str) -> NormalizedResult:
    """Normalize street line collapsing whitespace and standardizing uppercase."""
    cleaned = normalize_whitespace(raw).upper()
    cleaned = re.sub(r"\s*,\s*$", "", cleaned)
    if not cleaned:
        return NormalizedResult(normalized_value=None, valid=False, trace=("empty_street",))
    return NormalizedResult(normalized_value=cleaned, valid=True, trace=("street_upper_nfkc",))


def normalize_person_name(raw: str) -> NormalizedResult:
    """Normalize person name collapsing whitespace."""
    cleaned = normalize_whitespace(raw)
    if not cleaned:
        return NormalizedResult(normalized_value=None, valid=False, trace=("empty_person_name",))
    return NormalizedResult(normalized_value=cleaned, valid=True, trace=("person_name_nfkc",))
