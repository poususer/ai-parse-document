"""Deterministic extraction from Canonical Parse IR (ir.v1) with strict isolation."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date

from apd.contracts import (
    CATEGORY_AUTHORITY,
    VISUAL_EVIDENCE_CATEGORIES,
    AuthorityLevel,
    DocumentCategory,
    ElementKind,
    EvidenceRef,
    IRPage,
    IRRef,
    MatchMethod,
    PageKind,
    ParseIR,
)
from apd.profiles.normalizer import (
    mrz_check_digit,
    normalize_city,
    normalize_country,
    normalize_date_str,
    normalize_ein,
    normalize_email,
    normalize_entity_type,
    normalize_legal_name,
    normalize_person_name,
    normalize_phone,
    normalize_state,
    normalize_street,
    normalize_whitespace,
    normalize_zip,
    parse_mrz_yymmdd,
    strip_credential_tail,
)

# Labels that belong strictly to per-task dynamic application context (NEVER BaseProfile)
_DYNAMIC_APPLICATION_LABEL_RE = re.compile(
    r"^(?:service\s*requested|bond\s*coverage|activity\s*code|requested\s*bond\s*limit|"
    r"bond\s*amount|aggregated\s*bond\s*amount|effective\s*date\s*requested|"
    r"requested\s*effective\s*date|cbp\s*insufficiency|existing\s*bond\s*number|"
    r"current\s*surety|current\s*bond\s*amount|reason\s*for\s*replacement|"
    r"credit\s*requested|credit\s*limit|5106\s*filing|cbp\s*form\s*5106|"
    r"申请服务|申请保额|期望生效日期|更换原因|是否申请账期)\b",
    re.I,
)

_KEY_VALUE_RE = re.compile(r"^\s*([A-Za-z0-9\u4e00-\u9fff /.#&()'-]{2,60}?)\s*[:：]\s*(.+?)\s*$")
_EIN_INLINE_RE = re.compile(r"\b(\d{2}[-\s]?\d{7})\b")
_EMAIL_INLINE_RE = re.compile(
    r"\b([A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)\b"
)
_PHONE_INLINE_RE = re.compile(r"(\+?\d[\d\-\s().]{6,18}\d)")
_SSN_INLINE_RE = re.compile(r"\b(\d{3}-\d{2}-\d{4})\b")
_DOB_INLINE_RE = re.compile(
    r"(?:DOB|Date\s+of\s+Birth|Birth\s*Date)\s*[:：]?\s*"
    r"(\d{4}-\d{1,2}-\d{1,2}|\d{1,2}[/-]\d{1,2}[/-]\d{4}"
    r"|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}|[A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4})",
    re.I,
)
_DATE_ANY_RE = re.compile(
    r"\b(\d{4}-\d{1,2}-\d{1,2}|\d{1,2}[/-]\d{1,2}[/-]\d{4}"
    r"|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})\b"
)
_CITY_STATE_ZIP_RE = re.compile(
    r"^([A-Za-z0-9\s.'-]+?),\s*([A-Za-z]{2}|[A-Za-z ]{4,25})\s+(\d{5}(?:-\d{4})?)"
    r"(?:,\s*([A-Za-z .]{2,30}))?$"
)
_CITY_STATE_ZIP_SEARCH_RE = re.compile(
    r"([A-Za-z0-9\s.'-]+?),\s*([A-Za-z]{2}|[A-Za-z ]{4,25})\s+(\d{5}(?:-\d{4})?)"
    r"(?:,\s*([A-Za-z .]{2,30}))?$"
)
_UNIT_RE = re.compile(
    r"^(?:STE|SUITE|UNIT|APT|APARTMENT|FL|FLOOR|RM|ROOM|#)\s*[A-Za-z0-9-]+$",
    re.I,
)
_MRZ_LINE1_RE = re.compile(r"^(P<[A-Z<]{42})$")
_MRZ_LINE2_RE = re.compile(r"^([A-Z0-9<]{9}\d[A-Z<]{3}\d{6}\d[MF<]\d{6}\d[A-Z0-9<]{14}[\d<]\d)$")


@dataclass(frozen=True)
class ExtractedCandidate:
    """Intermediate grounded candidate extracted from a single IR document."""

    field_path: str
    raw_value: str
    normalized_value: str
    authority_level: AuthorityLevel | None
    doc_category: DocumentCategory | None
    doc_id: str
    doc_sha256: str
    page: int
    evidence: EvidenceRef
    recognition_quality: float
    soft_validation_passed: bool
    normalization_trace: tuple[str, ...] = ()
    person_id: str | None = None
    person_name_hint: str | None = None
    hard_check_failed: bool = False
    hard_check_reason: str | None = None
    mrz_verified: bool = False
    from_ambiguous_date: bool = False
    amendment_order: int = 0


@dataclass
class ExtractionResult:
    """All static candidates and isolated dynamic observations from a batch of IRs."""

    candidates: list[ExtractedCandidate] = field(default_factory=list)
    ignored_dynamic_labels: list[str] = field(default_factory=list)
    classifications_by_doc: dict[str, list[DocumentCategory]] = field(default_factory=dict)


@dataclass(frozen=True)
class _LineSource:
    page: IRPage
    text: str
    element_id: str | None
    bbox: tuple[float, float, float, float] | None
    recognition_quality: float
    match_method: MatchMethod


def _page_recognition_quality(page: IRPage, element_confidence: float | None) -> float:
    if element_confidence is not None:
        return float(element_confidence)
    has_ocr_warning = any("OCR" in w.upper() for w in page.warnings)
    if page.page_kind == PageKind.LOGICAL or not has_ocr_warning:
        return 1.0
    return 0.5


def _iter_element_lines(text: str, *, is_table: bool) -> list[str]:
    """Split an IR element into clean text lines, stripping markdown table pipes."""
    if not is_table:
        return text.splitlines()
    out: list[str] = []
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if "|" in stripped:
            for cell in stripped.strip("|").split("|"):
                cell_text = cell.strip()
                if cell_text and not set(cell_text) <= {"-", ":"}:
                    out.append(cell_text)
        elif stripped:
            out.append(stripped)
    return out


def _collect_line_sources(ir: ParseIR, failed_set: set[int]) -> list[_LineSource]:
    lines: list[_LineSource] = []
    for page in ir.pages:
        if page.page in failed_set:
            continue
        if page.elements:
            for elem in sorted(page.elements, key=lambda e: e.order):
                q = _page_recognition_quality(page, elem.confidence)
                for raw_line in _iter_element_lines(
                    elem.text, is_table=elem.kind == ElementKind.TABLE
                ):
                    cleaned = strip_credential_tail(raw_line)
                    if cleaned:
                        lines.append(
                            _LineSource(
                                page=page,
                                text=cleaned,
                                element_id=elem.element_id,
                                bbox=elem.bbox,
                                recognition_quality=q,
                                match_method=MatchMethod.EXACT,
                            )
                        )
        elif page.markdown:
            q = _page_recognition_quality(page, None)
            for raw_line in page.markdown.splitlines():
                cleaned = strip_credential_tail(raw_line)
                if cleaned:
                    lines.append(
                        _LineSource(
                            page=page,
                            text=cleaned,
                            element_id=None,
                            bbox=None,
                            recognition_quality=q,
                            match_method=MatchMethod.NORMALIZED,
                        )
                    )
    return lines


def _build_evidence(ir_ref: IRRef, src: _LineSource, snippet: str) -> EvidenceRef:
    cleaned_snippet = strip_credential_tail(snippet) or src.text[:160]
    return EvidenceRef(
        artifact_id=ir_ref.artifact_id,
        doc_id=ir_ref.doc_id,
        page=src.page.page,
        element_id=src.element_id,
        evidence_snippet=cleaned_snippet[:240],
        bbox=src.bbox,
        match_method=src.match_method,
    )


def _page_categories(ir: ParseIR) -> dict[int, DocumentCategory | None]:
    mapping: dict[int, DocumentCategory | None] = {}
    for cls_item in ir.classifications:
        for p in cls_item.pages:
            mapping[p] = cls_item.category
    return mapping


def _parse_address_parts(raw_addr: str) -> dict[str, str]:
    """Parse common US address strings into street, unit, city, state, zip, country."""
    cleaned = normalize_whitespace(raw_addr)
    if not cleaned:
        return {}
    parts = [p.strip() for p in cleaned.split(",") if p.strip()]
    result: dict[str, str] = {}

    if len(parts) >= 3:
        # Check if last part is country
        tail_country = normalize_country(parts[-1])
        if tail_country.valid and len(parts) >= 4:
            result["country"] = tail_country.normalized_value or "US"
            parts = parts[:-1]

        state_zip_part = parts[-1]
        city_part = parts[-2]
        m = _CITY_STATE_ZIP_RE.fullmatch(f"{city_part}, {state_zip_part}")
        if m:
            city_norm = normalize_city(m.group(1))
            state_norm = normalize_state(m.group(2))
            zip_norm = normalize_zip(m.group(3))
            if city_norm.normalized_value:
                result["city"] = city_norm.normalized_value
            if state_norm.normalized_value:
                result["state"] = state_norm.normalized_value
            if zip_norm.normalized_value:
                result["zip"] = zip_norm.normalized_value
            if m.group(4):
                c_norm = normalize_country(m.group(4))
                if c_norm.normalized_value:
                    result["country"] = c_norm.normalized_value
            street_parts = parts[:-2]
            if len(street_parts) >= 2 and _UNIT_RE.fullmatch(street_parts[-1]):
                result["unit"] = normalize_whitespace(street_parts[-1]).upper()
                street_parts = street_parts[:-1]
            if street_parts:
                st_norm = normalize_street(", ".join(street_parts))
                if st_norm.normalized_value:
                    result["street"] = st_norm.normalized_value
            if "country" not in result and "state" in result:
                result["country"] = "US"
            return result

    # Fallback: try matching city, state zip at end of comma-separated text
    m = _CITY_STATE_ZIP_SEARCH_RE.search(cleaned)
    if m:
        city_norm = normalize_city(m.group(1))
        state_norm = normalize_state(m.group(2))
        zip_norm = normalize_zip(m.group(3))
        if city_norm.normalized_value:
            result["city"] = city_norm.normalized_value
        if state_norm.normalized_value:
            result["state"] = state_norm.normalized_value
        if zip_norm.normalized_value:
            result["zip"] = zip_norm.normalized_value
        result["country"] = "US"
    return result


def _emit_address_candidates(
    *,
    prefix: str,
    raw_addr: str,
    src: _LineSource,
    ir: ParseIR,
    ir_ref: IRRef,
    category: DocumentCategory | None,
    authority: AuthorityLevel | None,
    person_id: str | None = None,
    person_name_hint: str | None = None,
) -> list[ExtractedCandidate]:
    parts = _parse_address_parts(raw_addr)
    emitted: list[ExtractedCandidate] = []
    ev = _build_evidence(ir_ref, src, src.text)
    for sub_key, norm_val in parts.items():
        emitted.append(
            ExtractedCandidate(
                field_path=f"{prefix}.{sub_key}",
                raw_value=raw_addr,
                normalized_value=norm_val,
                authority_level=authority,
                doc_category=category,
                doc_id=ir.doc_id,
                doc_sha256=ir.sha256,
                page=src.page.page,
                evidence=ev,
                recognition_quality=src.recognition_quality,
                soft_validation_passed=True,
                normalization_trace=(f"address_parsed:{prefix}.{sub_key}",),
                person_id=person_id,
                person_name_hint=person_name_hint,
            )
        )
    return emitted


def _canonical_person_tokens(name: str) -> frozenset[str]:
    cleaned = re.sub(r"[^A-Za-z0-9\s]", " ", normalize_whitespace(name)).upper()
    return frozenset(tok for tok in cleaned.split() if tok)


class _PersonLinker:
    """Assigns deterministic person_id across documents in one batch."""

    def __init__(self) -> None:
        self._counter = 0
        self._entries: list[tuple[str, frozenset[str]]] = []

    def resolve_person_id(self, name_hint: str | None) -> str:
        if name_hint:
            tokens = _canonical_person_tokens(name_hint)
            if tokens:
                for pid, existing_tokens in self._entries:
                    if tokens == existing_tokens or (
                        len(tokens) >= 2
                        and len(existing_tokens) >= 2
                        and (tokens.issubset(existing_tokens) or existing_tokens.issubset(tokens))
                    ):
                        return pid
                self._counter += 1
                pid = f"person_{self._counter}"
                self._entries.append((pid, tokens))
                return pid
        if self._entries:
            return self._entries[0][0]
        self._counter += 1
        pid = f"person_{self._counter}"
        self._entries.append((pid, frozenset()))
        return pid


def _extract_mrz_candidates(
    lines: list[_LineSource],
    ir: ParseIR,
    ir_ref: IRRef,
    category: DocumentCategory | None,
    authority: AuthorityLevel | None,
    as_of_date: date,
    linker: _PersonLinker,
) -> list[ExtractedCandidate]:
    out: list[ExtractedCandidate] = []
    line1_src: _LineSource | None = None
    line1_val: str | None = None
    for src in lines:
        compact = re.sub(r"\s+", "", src.text.upper())
        if _MRZ_LINE1_RE.fullmatch(compact):
            line1_src = src
            line1_val = compact
            continue
        m2 = _MRZ_LINE2_RE.fullmatch(compact)
        if m2:
            raw_mrz = m2.group(1)
            passport_no_raw = raw_mrz[0:9]
            passport_cd = raw_mrz[9]
            nationality_raw = raw_mrz[10:13]
            dob_raw = raw_mrz[13:19]
            dob_cd = raw_mrz[19]
            exp_raw = raw_mrz[21:27]
            exp_cd = raw_mrz[27]

            p_ok = mrz_check_digit(passport_no_raw) == passport_cd
            dob_ok = mrz_check_digit(dob_raw) == dob_cd
            exp_ok = mrz_check_digit(exp_raw) == exp_cd

            person_name: str | None = None
            if line1_val is not None:
                name_part = line1_val[5:]
                if "<<" in name_part:
                    surname, given = name_part.split("<<", 1)
                    surname_clean = surname.replace("<", " ").strip()
                    given_clean = given.replace("<", " ").strip()
                    person_name = normalize_whitespace(f"{given_clean} {surname_clean}")
                else:
                    person_name = normalize_whitespace(name_part.replace("<", " "))

            pid = linker.resolve_person_id(person_name)
            ev = _build_evidence(ir_ref, src, compact)
            if person_name:
                norm_name = normalize_person_name(person_name)
                if norm_name.normalized_value:
                    out.append(
                        ExtractedCandidate(
                            field_path=f"people.{pid}.name",
                            raw_value=line1_val or person_name,
                            normalized_value=norm_name.normalized_value,
                            authority_level=authority,
                            doc_category=category,
                            doc_id=ir.doc_id,
                            doc_sha256=ir.sha256,
                            page=src.page.page,
                            evidence=_build_evidence(
                                ir_ref, line1_src or src, line1_val or compact
                            ),
                            recognition_quality=1.0 if p_ok else src.recognition_quality,
                            soft_validation_passed=True,
                            normalization_trace=("mrz_td3_name",),
                            person_id=pid,
                            person_name_hint=person_name,
                            mrz_verified=True,
                        )
                    )
            if p_ok:
                p_num = passport_no_raw.replace("<", "")
                if p_num:
                    out.append(
                        ExtractedCandidate(
                            field_path=f"people.{pid}.passport_number",
                            raw_value=passport_no_raw,
                            normalized_value=p_num,
                            authority_level=authority,
                            doc_category=category,
                            doc_id=ir.doc_id,
                            doc_sha256=ir.sha256,
                            page=src.page.page,
                            evidence=ev,
                            recognition_quality=1.0,
                            soft_validation_passed=True,
                            normalization_trace=("mrz_td3_passport_number_cd_ok",),
                            person_id=pid,
                            person_name_hint=person_name,
                            mrz_verified=True,
                        )
                    )
            nat_norm = normalize_country(nationality_raw.replace("<", ""))
            if nat_norm.normalized_value:
                out.append(
                    ExtractedCandidate(
                        field_path=f"people.{pid}.nationality",
                        raw_value=nationality_raw,
                        normalized_value=nat_norm.normalized_value,
                        authority_level=authority,
                        doc_category=category,
                        doc_id=ir.doc_id,
                        doc_sha256=ir.sha256,
                        page=src.page.page,
                        evidence=ev,
                        recognition_quality=1.0,
                        soft_validation_passed=nat_norm.valid,
                        normalization_trace=("mrz_td3_nationality",),
                        person_id=pid,
                        person_name_hint=person_name,
                        mrz_verified=True,
                    )
                )
            if dob_ok:
                dob_dt = parse_mrz_yymmdd(dob_raw, reference_year=as_of_date.year, future_ok=False)
                if dob_dt is not None:
                    out.append(
                        ExtractedCandidate(
                            field_path=f"people.{pid}.birth_date",
                            raw_value=dob_raw,
                            normalized_value=dob_dt.isoformat(),
                            authority_level=authority,
                            doc_category=category,
                            doc_id=ir.doc_id,
                            doc_sha256=ir.sha256,
                            page=src.page.page,
                            evidence=ev,
                            recognition_quality=1.0,
                            soft_validation_passed=True,
                            normalization_trace=("mrz_td3_dob_cd_ok",),
                            person_id=pid,
                            person_name_hint=person_name,
                            mrz_verified=True,
                        )
                    )
            if exp_ok:
                exp_dt = parse_mrz_yymmdd(exp_raw, reference_year=as_of_date.year, future_ok=True)
                if exp_dt is not None:
                    expired = exp_dt < as_of_date
                    out.append(
                        ExtractedCandidate(
                            field_path=f"people.{pid}.id_expiry_date",
                            raw_value=exp_raw,
                            normalized_value=exp_dt.isoformat(),
                            authority_level=authority,
                            doc_category=category,
                            doc_id=ir.doc_id,
                            doc_sha256=ir.sha256,
                            page=src.page.page,
                            evidence=ev,
                            recognition_quality=1.0,
                            soft_validation_passed=not expired,
                            normalization_trace=("mrz_td3_expiry_cd_ok",),
                            person_id=pid,
                            person_name_hint=person_name,
                            hard_check_failed=expired,
                            hard_check_reason="ID_EXPIRED" if expired else None,
                            mrz_verified=True,
                        )
                    )
    return out


def _extract_date_candidates_for_field(
    *,
    field_path: str,
    raw_date: str,
    src: _LineSource,
    ir: ParseIR,
    ir_ref: IRRef,
    category: DocumentCategory | None,
    authority: AuthorityLevel | None,
    person_id: str | None = None,
    person_name_hint: str | None = None,
    check_expired_as_of: date | None = None,
) -> list[ExtractedCandidate]:
    norm = normalize_date_str(raw_date)
    if not norm.valid or not norm.normalized_value:
        return []
    ev = _build_evidence(ir_ref, src, src.text)
    if norm.ambiguous_alternatives:
        results: list[ExtractedCandidate] = []
        for idx, alt in enumerate(norm.ambiguous_alternatives):
            results.append(
                ExtractedCandidate(
                    field_path=field_path,
                    raw_value=raw_date,
                    normalized_value=alt,
                    authority_level=authority,
                    doc_category=category,
                    doc_id=ir.doc_id,
                    doc_sha256=ir.sha256,
                    page=src.page.page,
                    evidence=ev,
                    recognition_quality=src.recognition_quality,
                    soft_validation_passed=True,
                    normalization_trace=(*norm.trace, f"ambiguous_alt_{idx}"),
                    person_id=person_id,
                    person_name_hint=person_name_hint,
                    from_ambiguous_date=True,
                )
            )
        return results

    expired = False
    if check_expired_as_of is not None:
        parsed_dt = date.fromisoformat(norm.normalized_value)
        expired = parsed_dt < check_expired_as_of
    return [
        ExtractedCandidate(
            field_path=field_path,
            raw_value=raw_date,
            normalized_value=norm.normalized_value,
            authority_level=authority,
            doc_category=category,
            doc_id=ir.doc_id,
            doc_sha256=ir.sha256,
            page=src.page.page,
            evidence=ev,
            recognition_quality=src.recognition_quality,
            soft_validation_passed=not expired,
            normalization_trace=norm.trace,
            person_id=person_id,
            person_name_hint=person_name_hint,
            hard_check_failed=expired,
            hard_check_reason="ID_EXPIRED" if expired else None,
        )
    ]


def _extract_document_candidates(
    ir: ParseIR,
    ir_ref: IRRef,
    as_of_date: date,
    linker: _PersonLinker,
    result: ExtractionResult,
) -> None:
    failed_set = {fp.page for fp in ir.failed_pages} | set(ir_ref.failed_pages)
    page_cats = _page_categories(ir)
    doc_cats = [c.category for c in ir.classifications if c.category is not None]
    if doc_cats:
        result.classifications_by_doc[ir.doc_id] = doc_cats

    # Skip visual evidence entirely (AI design §2.1)
    if all(c in VISUAL_EVIDENCE_CATEGORIES for c in doc_cats) and doc_cats:
        return

    all_lines = _collect_line_sources(ir, failed_set)
    # Filter out lines on visual evidence pages
    lines = [
        src
        for src in all_lines
        if page_cats.get(src.page.page) not in VISUAL_EVIDENCE_CATEGORIES
    ]
    if not lines:
        return

    default_cat = doc_cats[0] if doc_cats else None

    # Pre-scan person name hint in personal/PII documents for consistent person linking
    doc_person_hint: str | None = None
    for src in lines:
        kv = _KEY_VALUE_RE.match(src.text)
        if kv:
            lbl = kv.group(1).strip().lower()
            val = kv.group(2).strip()
            if any(
                k in lbl
                for k in (
                    "shareholder",
                    "owner",
                    "sole member",
                    "holder",
                    "applicant",
                    "full legal name",
                    "name",
                )
            ) and "company" not in lbl and "legal entity" not in lbl and "address" not in lbl:
                doc_person_hint = val
                break

    # 1. MRZ extraction for Passport documents
    if default_cat == DocumentCategory.PERSONAL_ID_PASSPORT or any(
        _MRZ_LINE2_RE.fullmatch(re.sub(r"\s+", "", s.text.upper())) for s in lines
    ):
        mrz_cands = _extract_mrz_candidates(
            lines,
            ir,
            ir_ref,
            DocumentCategory.PERSONAL_ID_PASSPORT,
            CATEGORY_AUTHORITY[DocumentCategory.PERSONAL_ID_PASSPORT],
            as_of_date,
            linker,
        )
        result.candidates.extend(mrz_cands)

    # Track context within document
    current_person_id: str | None = None
    if doc_person_hint and default_cat in {
        DocumentCategory.CLIENT_TEXT_NOTE_PII,
        DocumentCategory.PERSONAL_ID_PASSPORT,
        DocumentCategory.PERSONAL_ID_DL_BACK,
    }:
        current_person_id = linker.resolve_person_id(doc_person_hint)

    for src in lines:
        cat = page_cats.get(src.page.page) or default_cat
        authority = CATEGORY_AUTHORITY.get(cat) if cat is not None else AuthorityLevel.LEVEL_4

        # Never extract anything from visual evidence
        if cat in VISUAL_EVIDENCE_CATEGORIES:
            continue

        # Skip MRZ lines already processed
        compact_upper = re.sub(r"\s+", "", src.text.upper())
        if _MRZ_LINE1_RE.fullmatch(compact_upper) or _MRZ_LINE2_RE.fullmatch(compact_upper):
            continue

        kv = _KEY_VALUE_RE.match(src.text)
        if kv:
            label_raw = kv.group(1).strip()
            label = label_raw.lower()
            value = strip_credential_tail(kv.group(2).strip())
            if not value:
                continue

            # Strict static vs dynamic isolation (CR-01 / AI §2.2)
            if _DYNAMIC_APPLICATION_LABEL_RE.search(label):
                result.ignored_dynamic_labels.append(label_raw)
                continue

            # DL Back: NEVER extract any address (suppress return address like Harrisburg, PA)
            if cat == DocumentCategory.PERSONAL_ID_DL_BACK and (
                "address" in label or "return" in label or "mail to" in label
            ):
                continue

            # Contact-only documents: ONLY contact fields (AI §2.1)
            if cat == DocumentCategory.CLIENT_TEXT_CONTACT:
                if "email" in label or "e-mail" in label or "@" in value:
                    em = normalize_email(value)
                    if em.valid and em.normalized_value:
                        result.candidates.append(
                            ExtractedCandidate(
                                field_path="contact.email",
                                raw_value=value,
                                normalized_value=em.normalized_value,
                                authority_level=authority,
                                doc_category=cat,
                                doc_id=ir.doc_id,
                                doc_sha256=ir.sha256,
                                page=src.page.page,
                                evidence=_build_evidence(ir_ref, src, src.text),
                                recognition_quality=src.recognition_quality,
                                soft_validation_passed=True,
                                normalization_trace=em.trace,
                            )
                        )
                    continue
                if "phone" in label or "tel" in label or "mobile" in label:
                    ph = normalize_phone(value)
                    if ph.valid and ph.normalized_value:
                        result.candidates.append(
                            ExtractedCandidate(
                                field_path="contact.phone",
                                raw_value=value,
                                normalized_value=ph.normalized_value,
                                authority_level=authority,
                                doc_category=cat,
                                doc_id=ir.doc_id,
                                doc_sha256=ir.sha256,
                                page=src.page.page,
                                evidence=_build_evidence(ir_ref, src, src.text),
                                recognition_quality=src.recognition_quality,
                                soft_validation_passed=True,
                                normalization_trace=ph.trace,
                            )
                        )
                    continue
                # Any non-contact fields in CLIENT_TEXT_CONTACT are skipped per §2.1
                continue

            ev = _build_evidence(ir_ref, src, src.text)

            # Company legal name
            if any(
                k in label
                for k in (
                    "legal name",
                    "exact legal entity",
                    "company name",
                    "entity name",
                    "法律名称",
                )
            ):
                ln = normalize_legal_name(value)
                if ln.valid and ln.normalized_value:
                    result.candidates.append(
                        ExtractedCandidate(
                            field_path="company.legal_name",
                            raw_value=value,
                            normalized_value=ln.normalized_value,
                            authority_level=authority,
                            doc_category=cat,
                            doc_id=ir.doc_id,
                            doc_sha256=ir.sha256,
                            page=src.page.page,
                            evidence=ev,
                            recognition_quality=src.recognition_quality,
                            soft_validation_passed=True,
                            normalization_trace=ln.trace,
                        )
                    )
                continue

            # DBA / trade name
            if "dba" in label or "trade name" in label:
                if value.lower() not in {"none", "n/a"}:
                    result.candidates.append(
                        ExtractedCandidate(
                            field_path="company.dba_name",
                            raw_value=value,
                            normalized_value=normalize_whitespace(value),
                            authority_level=authority,
                            doc_category=cat,
                            doc_id=ir.doc_id,
                            doc_sha256=ir.sha256,
                            page=src.page.page,
                            evidence=ev,
                            recognition_quality=src.recognition_quality,
                            soft_validation_passed=True,
                            normalization_trace=("dba_nfkc",),
                        )
                    )
                continue

            # EIN / FEIN (only from eligible documents; unrelated personal IDs not eligible)
            if (
                label in {"ein", "fein", "employer identification number"}
                or "ein" in label
                or "fein" in label
            ):
                if cat in {
                    DocumentCategory.PERSONAL_ID_PASSPORT,
                    DocumentCategory.PERSONAL_ID_DL_BACK,
                    DocumentCategory.ADDRESS_VERIFICATION,
                }:
                    continue
                ein_norm = normalize_ein(value)
                if ein_norm.valid and ein_norm.normalized_value:
                    result.candidates.append(
                        ExtractedCandidate(
                            field_path="company.ein",
                            raw_value=value,
                            normalized_value=ein_norm.normalized_value,
                            authority_level=authority,
                            doc_category=cat,
                            doc_id=ir.doc_id,
                            doc_sha256=ir.sha256,
                            page=src.page.page,
                            evidence=ev,
                            recognition_quality=src.recognition_quality,
                            soft_validation_passed=True,
                            normalization_trace=ein_norm.trace,
                        )
                    )
                continue

            # Explicit CBP Importer Number (if directly stated in a document)
            if "cbp importer" in label or "importer number" in label:
                cleaned_imp = re.sub(r"\s+", "", value)
                if cleaned_imp:
                    result.candidates.append(
                        ExtractedCandidate(
                            field_path="importer.cbp_number",
                            raw_value=value,
                            normalized_value=cleaned_imp,
                            authority_level=authority,
                            doc_category=cat,
                            doc_id=ir.doc_id,
                            doc_sha256=ir.sha256,
                            page=src.page.page,
                            evidence=ev,
                            recognition_quality=src.recognition_quality,
                            soft_validation_passed=True,
                            normalization_trace=("cbp_importer_extracted",),
                        )
                    )
                continue

            # Entity type
            if "entity type" in label or "company type" in label or "organization type" in label:
                et = normalize_entity_type(value)
                if et.normalized_value:
                    result.candidates.append(
                        ExtractedCandidate(
                            field_path="company.entity_type",
                            raw_value=value,
                            normalized_value=et.normalized_value,
                            authority_level=authority,
                            doc_category=cat,
                            doc_id=ir.doc_id,
                            doc_sha256=ir.sha256,
                            page=src.page.page,
                            evidence=ev,
                            recognition_quality=src.recognition_quality,
                            soft_validation_passed=et.valid,
                            normalization_trace=et.trace,
                        )
                    )
                continue

            # State / registration number
            if any(
                k in label
                for k in (
                    "file no",
                    "file number",
                    "registration number",
                    "state registration",
                    "control number",
                    "entity id",
                    "filing number",
                )
            ):
                reg_no = normalize_whitespace(value).upper()
                if reg_no:
                    result.candidates.append(
                        ExtractedCandidate(
                            field_path="company.registration_number",
                            raw_value=value,
                            normalized_value=reg_no,
                            authority_level=authority,
                            doc_category=cat,
                            doc_id=ir.doc_id,
                            doc_sha256=ir.sha256,
                            page=src.page.page,
                            evidence=ev,
                            recognition_quality=src.recognition_quality,
                            soft_validation_passed=True,
                            normalization_trace=("registration_number_upper",),
                        )
                    )
                continue

            # Formation / incorporation / filing date
            if any(
                k in label
                for k in (
                    "formation date",
                    "date of formation",
                    "incorporation date",
                    "date organized",
                    "filing date",
                    "date filed",
                    "file date",
                    "成立日期",
                )
            ):
                result.candidates.extend(
                    _extract_date_candidates_for_field(
                        field_path="company.formation_date",
                        raw_date=value,
                        src=src,
                        ir=ir,
                        ir_ref=ir_ref,
                        category=cat,
                        authority=authority,
                    )
                )
                continue

            # Combined state / country of formation
            if (
                "state" in label
                and "country" in label
                and ("formation" in label or "registration" in label or "organization" in label)
            ):
                tokens = [t.strip() for t in re.split(r"[,/]", value) if t.strip()]
                for tok in tokens:
                    st = normalize_state(tok)
                    if st.valid and st.normalized_value:
                        result.candidates.append(
                            ExtractedCandidate(
                                field_path="company.registration_state",
                                raw_value=value,
                                normalized_value=st.normalized_value,
                                authority_level=authority,
                                doc_category=cat,
                                doc_id=ir.doc_id,
                                doc_sha256=ir.sha256,
                                page=src.page.page,
                                evidence=ev,
                                recognition_quality=src.recognition_quality,
                                soft_validation_passed=True,
                                normalization_trace=st.trace,
                            )
                        )
                        continue
                    cn = normalize_country(tok)
                    if cn.valid and cn.normalized_value:
                        result.candidates.append(
                            ExtractedCandidate(
                                field_path="company.registration_country",
                                raw_value=value,
                                normalized_value=cn.normalized_value,
                                authority_level=authority,
                                doc_category=cat,
                                doc_id=ir.doc_id,
                                doc_sha256=ir.sha256,
                                page=src.page.page,
                                evidence=ev,
                                recognition_quality=src.recognition_quality,
                                soft_validation_passed=True,
                                normalization_trace=cn.trace,
                            )
                        )
                continue

            # Registration state / jurisdiction
            if any(
                k in label
                for k in (
                    "registration state",
                    "state of formation",
                    "state of organization",
                    "jurisdiction",
                    "state",
                )
            ) and "address" not in label and "country" not in label:
                st = normalize_state(value)
                if st.valid and st.normalized_value:
                    result.candidates.append(
                        ExtractedCandidate(
                            field_path="company.registration_state",
                            raw_value=value,
                            normalized_value=st.normalized_value,
                            authority_level=authority,
                            doc_category=cat,
                            doc_id=ir.doc_id,
                            doc_sha256=ir.sha256,
                            page=src.page.page,
                            evidence=ev,
                            recognition_quality=src.recognition_quality,
                            soft_validation_passed=True,
                            normalization_trace=st.trace,
                        )
                    )
                    if cat in {
                        DocumentCategory.ARTICLES_OF_ORG,
                        DocumentCategory.SOS_FILING_APPROVAL,
                    }:
                        result.candidates.append(
                            ExtractedCandidate(
                                field_path="company.registration_country",
                                raw_value=value,
                                normalized_value="US",
                                authority_level=authority,
                                doc_category=cat,
                                doc_id=ir.doc_id,
                                doc_sha256=ir.sha256,
                                page=src.page.page,
                                evidence=ev,
                                recognition_quality=src.recognition_quality,
                                soft_validation_passed=True,
                                normalization_trace=("us_state_implies_us_country",),
                            )
                        )
                continue

            # Registration country
            if "registration country" in label or "country of formation" in label:
                cn = normalize_country(value)
                if cn.valid and cn.normalized_value:
                    result.candidates.append(
                        ExtractedCandidate(
                            field_path="company.registration_country",
                            raw_value=value,
                            normalized_value=cn.normalized_value,
                            authority_level=authority,
                            doc_category=cat,
                            doc_id=ir.doc_id,
                            doc_sha256=ir.sha256,
                            page=src.page.page,
                            evidence=ev,
                            recognition_quality=src.recognition_quality,
                            soft_validation_passed=True,
                            normalization_trace=cn.trace,
                        )
                    )
                continue

            # Operating country
            if "operating country" in label or "country where company actually operates" in label:
                cn = normalize_country(value)
                if cn.valid and cn.normalized_value:
                    result.candidates.append(
                        ExtractedCandidate(
                            field_path="company.operating_country",
                            raw_value=value,
                            normalized_value=cn.normalized_value,
                            authority_level=authority,
                            doc_category=cat,
                            doc_id=ir.doc_id,
                            doc_sha256=ir.sha256,
                            page=src.page.page,
                            evidence=ev,
                            recognition_quality=src.recognition_quality,
                            soft_validation_passed=True,
                            normalization_trace=cn.trace,
                        )
                    )
                continue

            # Person name / role in PII notes or corporate filings
            if any(
                k in label
                for k in (
                    "shareholder",
                    "owner",
                    "sole member",
                    "managing member",
                    "authorized signer",
                    "member",
                    "officer",
                    "holder",
                )
            ) and "address" not in label and "dob" not in label:
                pn = normalize_person_name(value)
                if pn.valid and pn.normalized_value:
                    current_person_id = linker.resolve_person_id(pn.normalized_value)
                    role_val = (
                        "SOLE_MEMBER"
                        if "sole member" in label
                        else "AUTHORIZED_SIGNER"
                        if "signer" in label
                        else "SHAREHOLDER"
                        if ("shareholder" in label or "owner" in label)
                        else "OFFICER"
                    )
                    result.candidates.append(
                        ExtractedCandidate(
                            field_path=f"people.{current_person_id}.name",
                            raw_value=value,
                            normalized_value=pn.normalized_value,
                            authority_level=authority,
                            doc_category=cat,
                            doc_id=ir.doc_id,
                            doc_sha256=ir.sha256,
                            page=src.page.page,
                            evidence=ev,
                            recognition_quality=src.recognition_quality,
                            soft_validation_passed=True,
                            normalization_trace=pn.trace,
                            person_id=current_person_id,
                            person_name_hint=pn.normalized_value,
                        )
                    )
                    result.candidates.append(
                        ExtractedCandidate(
                            field_path=f"people.{current_person_id}.role",
                            raw_value=label_raw,
                            normalized_value=role_val,
                            authority_level=authority,
                            doc_category=cat,
                            doc_id=ir.doc_id,
                            doc_sha256=ir.sha256,
                            page=src.page.page,
                            evidence=ev,
                            recognition_quality=src.recognition_quality,
                            soft_validation_passed=True,
                            normalization_trace=("role_mapped",),
                            person_id=current_person_id,
                            person_name_hint=pn.normalized_value,
                        )
                    )
                continue

            # DOB / Birth Date
            if label in {"dob", "birth date", "date of birth"} or "birth" in label:
                pid = current_person_id or linker.resolve_person_id(doc_person_hint)
                current_person_id = pid
                result.candidates.extend(
                    _extract_date_candidates_for_field(
                        field_path=f"people.{pid}.birth_date",
                        raw_date=value,
                        src=src,
                        ir=ir,
                        ir_ref=ir_ref,
                        category=cat,
                        authority=authority,
                        person_id=pid,
                        person_name_hint=doc_person_hint,
                    )
                )
                continue

            # Passport / ID Expiration Date
            if any(k in label for k in ("expiration", "expiry", "exp date", "valid until")):
                pid = current_person_id or linker.resolve_person_id(doc_person_hint)
                current_person_id = pid
                result.candidates.extend(
                    _extract_date_candidates_for_field(
                        field_path=f"people.{pid}.id_expiry_date",
                        raw_date=value,
                        src=src,
                        ir=ir,
                        ir_ref=ir_ref,
                        category=cat,
                        authority=authority,
                        person_id=pid,
                        person_name_hint=doc_person_hint,
                        check_expired_as_of=as_of_date,
                    )
                )
                continue

            # Address routing: strict slot separation between company & personal residential
            if "address" in label:
                if (
                    cat == DocumentCategory.CLIENT_TEXT_NOTE_PII
                    or "residential" in label
                    or "home" in label
                    or "shareholder" in label
                    or "personal" in label
                ):
                    pid = current_person_id or linker.resolve_person_id(doc_person_hint)
                    current_person_id = pid
                    result.candidates.extend(
                        _emit_address_candidates(
                            prefix=f"people.{pid}.residential",
                            raw_addr=value,
                            src=src,
                            ir=ir,
                            ir_ref=ir_ref,
                            category=cat,
                            authority=authority,
                            person_id=pid,
                            person_name_hint=doc_person_hint,
                        )
                    )
                elif "registered" in label or "agent" in label:
                    result.candidates.extend(
                        _emit_address_candidates(
                            prefix="address.registered",
                            raw_addr=value,
                            src=src,
                            ir=ir,
                            ir_ref=ir_ref,
                            category=cat,
                            authority=authority,
                        )
                    )
                elif "mailing" in label:
                    result.candidates.extend(
                        _emit_address_candidates(
                            prefix="address.mailing",
                            raw_addr=value,
                            src=src,
                            ir=ir,
                            ir_ref=ir_ref,
                            category=cat,
                            authority=authority,
                        )
                    )
                else:
                    result.candidates.extend(
                        _emit_address_candidates(
                            prefix="address.physical",
                            raw_addr=value,
                            src=src,
                            ir=ir,
                            ir_ref=ir_ref,
                            category=cat,
                            authority=authority,
                        )
                    )
                continue

            # Contact email / phone on non-CLIENT_TEXT_CONTACT documents
            if "email" in label or "e-mail" in label:
                em = normalize_email(value)
                if em.valid and em.normalized_value:
                    result.candidates.append(
                        ExtractedCandidate(
                            field_path="contact.email",
                            raw_value=value,
                            normalized_value=em.normalized_value,
                            authority_level=authority,
                            doc_category=cat,
                            doc_id=ir.doc_id,
                            doc_sha256=ir.sha256,
                            page=src.page.page,
                            evidence=ev,
                            recognition_quality=src.recognition_quality,
                            soft_validation_passed=True,
                            normalization_trace=em.trace,
                        )
                    )
                continue
            if "phone" in label or "tel" in label:
                ph = normalize_phone(value)
                if ph.valid and ph.normalized_value:
                    result.candidates.append(
                        ExtractedCandidate(
                            field_path="contact.phone",
                            raw_value=value,
                            normalized_value=ph.normalized_value,
                            authority_level=authority,
                            doc_category=cat,
                            doc_id=ir.doc_id,
                            doc_sha256=ir.sha256,
                            page=src.page.page,
                            evidence=ev,
                            recognition_quality=src.recognition_quality,
                            soft_validation_passed=True,
                            normalization_trace=ph.trace,
                        )
                    )
                continue
            if "primary contact" in label:
                pn = normalize_person_name(value)
                if pn.valid and pn.normalized_value:
                    result.candidates.append(
                        ExtractedCandidate(
                            field_path="contact.primary_name",
                            raw_value=value,
                            normalized_value=pn.normalized_value,
                            authority_level=authority,
                            doc_category=cat,
                            doc_id=ir.doc_id,
                            doc_sha256=ir.sha256,
                            page=src.page.page,
                            evidence=ev,
                            recognition_quality=src.recognition_quality,
                            soft_validation_passed=True,
                            normalization_trace=pn.trace,
                        )
                    )
                continue
        else:
            # Unkeyed lines (bare dates in PII note, contact info, or USPS address lines)
            if cat == DocumentCategory.CLIENT_TEXT_NOTE_PII:
                for dm in _DATE_ANY_RE.finditer(src.text):
                    pid = current_person_id or linker.resolve_person_id(doc_person_hint)
                    current_person_id = pid
                    result.candidates.extend(
                        _extract_date_candidates_for_field(
                            field_path=f"people.{pid}.birth_date",
                            raw_date=dm.group(1),
                            src=src,
                            ir=ir,
                            ir_ref=ir_ref,
                            category=cat,
                            authority=authority,
                            person_id=pid,
                            person_name_hint=doc_person_hint,
                        )
                    )
            elif cat == DocumentCategory.CLIENT_TEXT_CONTACT:
                em_m = _EMAIL_INLINE_RE.search(src.text)
                if em_m:
                    em = normalize_email(em_m.group(1))
                    if em.valid and em.normalized_value:
                        result.candidates.append(
                            ExtractedCandidate(
                                field_path="contact.email",
                                raw_value=em_m.group(1),
                                normalized_value=em.normalized_value,
                                authority_level=authority,
                                doc_category=cat,
                                doc_id=ir.doc_id,
                                doc_sha256=ir.sha256,
                                page=src.page.page,
                                evidence=_build_evidence(ir_ref, src, em_m.group(1)),
                                recognition_quality=src.recognition_quality,
                                soft_validation_passed=True,
                                normalization_trace=em.trace,
                            )
                        )
                elif _PHONE_INLINE_RE.search(src.text):
                    ph_m = _PHONE_INLINE_RE.search(src.text)
                    if ph_m:
                        ph = normalize_phone(ph_m.group(1))
                        if ph.valid and ph.normalized_value:
                            result.candidates.append(
                                ExtractedCandidate(
                                    field_path="contact.phone",
                                    raw_value=ph_m.group(1),
                                    normalized_value=ph.normalized_value,
                                    authority_level=authority,
                                    doc_category=cat,
                                    doc_id=ir.doc_id,
                                    doc_sha256=ir.sha256,
                                    page=src.page.page,
                                    evidence=_build_evidence(ir_ref, src, ph_m.group(1)),
                                    recognition_quality=src.recognition_quality,
                                    soft_validation_passed=True,
                                    normalization_trace=ph.trace,
                                )
                            )
            elif cat == DocumentCategory.ADDRESS_VERIFICATION:
                if _CITY_STATE_ZIP_SEARCH_RE.search(src.text):
                    # Combine with preceding unkeyed street line on the same page if available
                    combined_addr = src.text
                    idx = lines.index(src)
                    if idx > 0 and not _CITY_STATE_ZIP_RE.fullmatch(src.text):
                        combined_addr = src.text
                    elif idx > 0:
                        prev = lines[idx - 1]
                        if (
                            prev.page.page == src.page.page
                            and not _KEY_VALUE_RE.match(prev.text)
                            and not _CITY_STATE_ZIP_SEARCH_RE.search(prev.text)
                            and re.match(r"^\d+\s+\S+", prev.text)
                        ):
                            combined_addr = f"{prev.text}, {src.text}"
                    result.candidates.extend(
                        _emit_address_candidates(
                            prefix="address.physical",
                            raw_addr=combined_addr,
                            src=src,
                            ir=ir,
                            ir_ref=ir_ref,
                            category=cat,
                            authority=authority,
                        )
                    )
            elif cat == DocumentCategory.IRS_CP575_EIN:
                upper_text = src.text.upper()
                if any(k in upper_text for k in ("EIN", "EMPLOYER ID", "EMPLOYER IDENTIFICATION")):
                    ein_m = _EIN_INLINE_RE.search(src.text)
                    if ein_m:
                        ein_norm = normalize_ein(ein_m.group(1))
                        if ein_norm.valid and ein_norm.normalized_value:
                            result.candidates.append(
                                ExtractedCandidate(
                                    field_path="company.ein",
                                    raw_value=ein_m.group(1),
                                    normalized_value=ein_norm.normalized_value,
                                    authority_level=authority,
                                    doc_category=cat,
                                    doc_id=ir.doc_id,
                                    doc_sha256=ir.sha256,
                                    page=src.page.page,
                                    evidence=_build_evidence(ir_ref, src, src.text),
                                    recognition_quality=src.recognition_quality,
                                    soft_validation_passed=True,
                                    normalization_trace=ein_norm.trace,
                                )
                            )
                elif (
                    _CITY_STATE_ZIP_SEARCH_RE.search(src.text)
                    and "PHILADELPHIA" not in upper_text
                ):
                    idx = lines.index(src)
                    combined_addr = src.text
                    street_idx = idx - 1
                    if (
                        street_idx >= 0
                        and lines[street_idx].page.page == src.page.page
                        and re.match(r"^\d+\s+\S+", lines[street_idx].text)
                    ):
                        combined_addr = f"{lines[street_idx].text}, {src.text}"
                    result.candidates.extend(
                        _emit_address_candidates(
                            prefix="address.physical",
                            raw_addr=combined_addr,
                            src=src,
                            ir=ir,
                            ir_ref=ir_ref,
                            category=cat,
                            authority=authority,
                        )
                    )
                    # Scan up to 4 preceding lines in the same recipient address block
                    for back in range(max(0, idx - 4), idx):
                        prev_src = lines[back]
                        if prev_src.page.page != src.page.page:
                            continue
                        prev_txt = prev_src.text.strip()
                        if prev_txt.startswith("%"):
                            continue
                        if prev_txt.upper().endswith(" SOLE MBR"):
                            person_raw = prev_txt[: -len(" SOLE MBR")].strip()
                            pn = normalize_person_name(person_raw)
                            if pn.valid and pn.normalized_value:
                                pid = linker.resolve_person_id(pn.normalized_value)
                                prev_ev = _build_evidence(ir_ref, prev_src, prev_txt)
                                result.candidates.append(
                                    ExtractedCandidate(
                                        field_path=f"people.{pid}.name",
                                        raw_value=person_raw,
                                        normalized_value=pn.normalized_value,
                                        authority_level=authority,
                                        doc_category=cat,
                                        doc_id=ir.doc_id,
                                        doc_sha256=ir.sha256,
                                        page=prev_src.page.page,
                                        evidence=prev_ev,
                                        recognition_quality=prev_src.recognition_quality,
                                        soft_validation_passed=True,
                                        normalization_trace=pn.trace,
                                        person_id=pid,
                                        person_name_hint=pn.normalized_value,
                                    )
                                )
                                result.candidates.append(
                                    ExtractedCandidate(
                                        field_path=f"people.{pid}.role",
                                        raw_value="SOLE MBR",
                                        normalized_value="SOLE_MEMBER",
                                        authority_level=authority,
                                        doc_category=cat,
                                        doc_id=ir.doc_id,
                                        doc_sha256=ir.sha256,
                                        page=prev_src.page.page,
                                        evidence=prev_ev,
                                        recognition_quality=prev_src.recognition_quality,
                                        soft_validation_passed=True,
                                        normalization_trace=("cp575_sole_mbr",),
                                        person_id=pid,
                                        person_name_hint=pn.normalized_value,
                                    )
                                )
                        elif re.search(
                            r"\b(?:LLC|L\.L\.C\.|INC\.?|CORP\.?|CORPORATION|LTD\.?|LP|LLP)\b",
                            prev_txt,
                            re.I,
                        ):
                            ln = normalize_legal_name(prev_txt)
                            if ln.valid and ln.normalized_value:
                                result.candidates.append(
                                    ExtractedCandidate(
                                        field_path="company.legal_name",
                                        raw_value=prev_txt,
                                        normalized_value=ln.normalized_value,
                                        authority_level=authority,
                                        doc_category=cat,
                                        doc_id=ir.doc_id,
                                        doc_sha256=ir.sha256,
                                        page=prev_src.page.page,
                                        evidence=_build_evidence(ir_ref, prev_src, prev_txt),
                                        recognition_quality=prev_src.recognition_quality,
                                        soft_validation_passed=True,
                                        normalization_trace=ln.trace,
                                    )
                                )
            elif cat in {
                DocumentCategory.ARTICLES_OF_ORG,
                DocumentCategory.SOS_FILING_APPROVAL,
            }:
                idx = lines.index(src)
                txt = src.text.strip()
                ev = _build_evidence(ir_ref, src, txt)
                # Jurisdiction/entity banners ("Limited Liability Company - CA", etc.)
                m_banner = re.match(
                    r"^(?:Limited\s+Liability\s+Company\s*-\s*([A-Z]{2})|([A-Z]{2})\s+LIMITED\s+LIABILITY\s+COMPANY)$",
                    txt,
                    re.I,
                )
                if m_banner:
                    st_raw = m_banner.group(1) or m_banner.group(2)
                    st = normalize_state(st_raw)
                    result.candidates.append(
                        ExtractedCandidate(
                            field_path="company.entity_type",
                            raw_value=txt,
                            normalized_value="LLC",
                            authority_level=authority,
                            doc_category=cat,
                            doc_id=ir.doc_id,
                            doc_sha256=ir.sha256,
                            page=src.page.page,
                            evidence=ev,
                            recognition_quality=src.recognition_quality,
                            soft_validation_passed=True,
                            normalization_trace=("corporate_banner_llc",),
                        )
                    )
                    if st.valid and st.normalized_value:
                        for fp, nv, tr in (
                            ("company.registration_state", st.normalized_value, st.trace),
                            (
                                "company.registration_country",
                                "US",
                                ("us_state_implies_us_country",),
                            ),
                        ):
                            result.candidates.append(
                                ExtractedCandidate(
                                    field_path=fp,
                                    raw_value=txt,
                                    normalized_value=nv,
                                    authority_level=authority,
                                    doc_category=cat,
                                    doc_id=ir.doc_id,
                                    doc_sha256=ir.sha256,
                                    page=src.page.page,
                                    evidence=ev,
                                    recognition_quality=src.recognition_quality,
                                    soft_validation_passed=True,
                                    normalization_trace=tr,
                                )
                            )
                    continue

                # Uncoloned inline label-value lines in corporate forms
                m_name = re.match(
                    r"^(?:Limited\s+Liability\s+Company\s+Name|Entity\s+Name)\s+(.+)$",
                    txt,
                    re.I,
                )
                if (
                    m_name
                    and m_name.group(1).strip().lower() not in {"limited liability company name"}
                    and not re.match(
                        r"^(?:or|and|in|on|of|the|as)\b",
                        m_name.group(1).strip(),
                        re.I,
                    )
                    and not m_name.group(1).strip().endswith(".")
                ):
                    val = m_name.group(1).strip()
                    ln = normalize_legal_name(val)
                    if ln.valid and ln.normalized_value:
                        result.candidates.append(
                            ExtractedCandidate(
                                field_path="company.legal_name",
                                raw_value=val,
                                normalized_value=ln.normalized_value,
                                authority_level=authority,
                                doc_category=cat,
                                doc_id=ir.doc_id,
                                doc_sha256=ir.sha256,
                                page=src.page.page,
                                evidence=ev,
                                recognition_quality=src.recognition_quality,
                                soft_validation_passed=True,
                                normalization_trace=ln.trace,
                            )
                        )
                    continue

                m_agent = re.match(r"^Agent\s+Name\s+(.+)$", txt, re.I)
                if m_agent:
                    val = normalize_whitespace(m_agent.group(1))
                    if val:
                        result.candidates.append(
                            ExtractedCandidate(
                                field_path="address.registered.agent",
                                raw_value=val,
                                normalized_value=val,
                                authority_level=authority,
                                doc_category=cat,
                                doc_id=ir.doc_id,
                                doc_sha256=ir.sha256,
                                page=src.page.page,
                                evidence=ev,
                                recognition_quality=src.recognition_quality,
                                soft_validation_passed=True,
                                normalization_trace=("agent_name_inline",),
                            )
                        )
                    continue

                m_addr = re.match(
                    r"^(Principal\s+Address|Mailing\s+Address|Agent\s+Address)\s+(.+)$",
                    txt,
                    re.I,
                )
                if m_addr:
                    kind_lbl = m_addr.group(1).lower()
                    street_part = m_addr.group(2).strip()
                    combined_addr = street_part
                    if idx + 1 < len(lines) and lines[idx + 1].page.page == src.page.page:
                        nxt = lines[idx + 1].text.strip()
                        if _CITY_STATE_ZIP_SEARCH_RE.search(nxt):
                            combined_addr = f"{street_part}, {nxt}"
                    prefix = (
                        "address.registered"
                        if "agent" in kind_lbl
                        else "address.mailing"
                        if "mailing" in kind_lbl
                        else "address.physical"
                    )
                    result.candidates.extend(
                        _emit_address_candidates(
                            prefix=prefix,
                            raw_addr=combined_addr,
                            src=src,
                            ir=ir,
                            ir_ref=ir_ref,
                            category=cat,
                            authority=authority,
                        )
                    )
                    if prefix == "address.mailing":
                        result.candidates.append(
                            ExtractedCandidate(
                                field_path="address.mailing.full",
                                raw_value=combined_addr,
                                normalized_value=normalize_whitespace(combined_addr),
                                authority_level=authority,
                                doc_category=cat,
                                doc_id=ir.doc_id,
                                doc_sha256=ir.sha256,
                                page=src.page.page,
                                evidence=ev,
                                recognition_quality=src.recognition_quality,
                                soft_validation_passed=True,
                                normalization_trace=("address_mailing_full",),
                            )
                        )
                    continue

                # Stacked colon-ended labels (e.g. bizfile approval) -> match value lines
                if cat == DocumentCategory.SOS_FILING_APPROVAL:
                    if re.fullmatch(r"\d{2}/\d{2}/\d{4}", txt) and any(
                        "file date:" in lines[b].text.lower()
                        for b in range(max(0, idx - 8), idx)
                    ):
                        result.candidates.extend(
                            _extract_date_candidates_for_field(
                                field_path="company.formation_date",
                                raw_date=txt,
                                src=src,
                                ir=ir,
                                ir_ref=ir_ref,
                                category=cat,
                                authority=authority,
                            )
                        )
                    elif re.fullmatch(r"[A-Z]?\d{8,14}", txt) and any(
                        "entity no.:" in lines[b].text.lower()
                        for b in range(max(0, idx - 6), idx)
                    ):
                        result.candidates.append(
                            ExtractedCandidate(
                                field_path="company.registration_number",
                                raw_value=txt,
                                normalized_value=txt.upper(),
                                authority_level=authority,
                                doc_category=cat,
                                doc_id=ir.doc_id,
                                doc_sha256=ir.sha256,
                                page=src.page.page,
                                evidence=ev,
                                recognition_quality=src.recognition_quality,
                                soft_validation_passed=True,
                                normalization_trace=("sos_entity_no_stacked",),
                            )
                        )
                    elif re.search(
                        r"\b(?:LLC|L\.L\.C\.|INC\.?|CORP\.?|CORPORATION|LTD\.?|LP|LLP)\b",
                        txt,
                        re.I,
                    ) and any(
                        "entity name:" in lines[b].text.lower()
                        for b in range(max(0, idx - 6), idx)
                    ):
                        ln = normalize_legal_name(txt)
                        if ln.valid and ln.normalized_value:
                            result.candidates.append(
                                ExtractedCandidate(
                                    field_path="company.legal_name",
                                    raw_value=txt,
                                    normalized_value=ln.normalized_value,
                                    authority_level=authority,
                                    doc_category=cat,
                                    doc_id=ir.doc_id,
                                    doc_sha256=ir.sha256,
                                    page=src.page.page,
                                    evidence=ev,
                                    recognition_quality=src.recognition_quality,
                                    soft_validation_passed=True,
                                    normalization_trace=ln.trace,
                                )
                            )


def evidence_snippet_priority_key(
    snippet: str | None,
) -> tuple[int, int, int, int, int, str]:
    """Rank evidence snippets: prefer clean, labeled, compact text without address noise."""
    cleaned = (snippet or "").strip()
    is_empty = 0 if cleaned else 1
    has_noise_sep = 1 if ("|" in cleaned or "\n" in cleaned) else 0
    kv = _KEY_VALUE_RE.match(cleaned)
    has_kv_label = 0 if kv else 1
    digit_prefix_label = 1 if (kv and re.match(r"^\d+\s+", kv.group(1).strip())) else 0
    return (is_empty, has_noise_sep, has_kv_label, digit_prefix_label, len(cleaned), cleaned)


def deduplicate_evidence_refs(refs: Iterable[EvidenceRef]) -> list[EvidenceRef]:
    """Deduplicate EvidenceRefs sharing (doc_id, page, element_id), keeping cleanest snippet."""
    deduped: list[EvidenceRef] = []
    index_by_key: dict[tuple[object, ...], int] = {}
    for ev in refs:
        elem_id = ev.element_id
        key: tuple[object, ...] = (
            (ev.doc_id, ev.page, elem_id)
            if elem_id
            else (ev.doc_id, ev.page, None, ev.evidence_snippet)
        )
        existing_idx = index_by_key.get(key)
        if existing_idx is None:
            index_by_key[key] = len(deduped)
            deduped.append(ev)
        elif evidence_snippet_priority_key(ev.evidence_snippet) < evidence_snippet_priority_key(
            deduped[existing_idx].evidence_snippet
        ):
            deduped[existing_idx] = ev
    return deduped


def _candidate_dedup_priority(cand: ExtractedCandidate) -> tuple[object, ...]:
    return (
        0 if cand.mrz_verified else 1,
        0 if cand.soft_validation_passed else 1,
        0 if not cand.hard_check_failed else 1,
        -cand.recognition_quality,
        -cand.amendment_order,
        0 if cand.evidence.match_method == MatchMethod.EXACT else 1,
        evidence_snippet_priority_key(cand.evidence.evidence_snippet),
    )


def _deduplicate_candidates(candidates: list[ExtractedCandidate]) -> list[ExtractedCandidate]:
    """Deduplicate same-element candidates for the same field_path and normalized_value."""
    deduped: list[ExtractedCandidate] = []
    index_by_key: dict[tuple[object, ...], int] = {}
    for cand in candidates:
        elem_id = cand.evidence.element_id
        key: tuple[object, ...] = (
            (cand.field_path, cand.doc_id, cand.page, elem_id, cand.normalized_value)
            if elem_id
            else (
                cand.field_path,
                cand.doc_id,
                cand.page,
                None,
                cand.normalized_value,
                cand.evidence.evidence_snippet,
            )
        )
        existing_idx = index_by_key.get(key)
        if existing_idx is None:
            index_by_key[key] = len(deduped)
            deduped.append(cand)
        elif _candidate_dedup_priority(cand) < _candidate_dedup_priority(deduped[existing_idx]):
            deduped[existing_idx] = cand
    return deduped


def extract_batch_candidates(
    ir_pairs: list[tuple[IRRef, ParseIR]],
    as_of_date: date,
) -> ExtractionResult:
    """Extract grounded static candidates from all ParseIR documents in a batch."""
    result = ExtractionResult()
    linker = _PersonLinker()
    for ir_ref, ir in ir_pairs:
        _extract_document_candidates(ir, ir_ref, as_of_date, linker, result)
    result.candidates = _deduplicate_candidates(result.candidates)
    return result
