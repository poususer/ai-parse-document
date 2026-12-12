"""Pre-extraction 10-class document classification router and page-merging logic."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from apd.contracts import DocumentCategory, DocumentClassification, OpaqueId

_MRZ_LINE1_RE = re.compile(r"\bP[A-Z<][A-Z]{3}[A-Z<]{10,}")
_EIN_LABEL_RE = re.compile(
    r"\b(?:ein|employer identification number|cp\s*575|147c)\b",
    re.IGNORECASE,
)
_ZIP_PLUS_4_RE = re.compile(r"\b\d{5}-\d{4}\b")


@dataclass(frozen=True)
class PageClassificationResult:
    """Deterministic pre-extraction classification outcome for a single page."""

    category: DocumentCategory | None
    confidence: float | None
    anchors: tuple[str, ...] = ()


@dataclass(frozen=True)
class _CategoryRule:
    category: DocumentCategory
    phrases: tuple[tuple[str, float, str], ...]


_CATEGORY_RULES: tuple[_CategoryRule, ...] = (
    _CategoryRule(
        category=DocumentCategory.VISUAL_EVIDENCE_STREETVIEW,
        phrases=(
            ("streetview", 0.95, "anchor:streetview"),
            ("street view", 0.95, "anchor:street_view"),
            ("storefront", 0.85, "anchor:storefront"),
            ("building exterior", 0.85, "anchor:building_exterior"),
            ("街景", 0.95, "anchor:streetview_zh"),
        ),
    ),
    _CategoryRule(
        category=DocumentCategory.VISUAL_EVIDENCE_SELFIE,
        phrases=(
            ("selfie", 0.95, "anchor:selfie"),
            ("kyc photo", 0.95, "anchor:kyc_photo"),
            ("kyc verification photo", 0.95, "anchor:kyc_verification"),
            ("liveness check", 0.90, "anchor:liveness"),
            ("法人照片", 0.95, "anchor:selfie_zh"),
            ("自拍", 0.90, "anchor:selfie_zh"),
        ),
    ),
    _CategoryRule(
        category=DocumentCategory.IRS_CP575_EIN,
        phrases=(
            ("internal revenue service", 0.95, "anchor:irs"),
            ("department of the treasury", 0.80, "anchor:treasury"),
            ("cp 575", 0.95, "anchor:cp575"),
            ("cp575", 0.95, "anchor:cp575"),
            ("letter 147c", 0.92, "anchor:147c"),
            ("employer identification number", 0.85, "anchor:ein_title"),
            ("sole mbr", 0.70, "anchor:sole_mbr"),
        ),
    ),
    _CategoryRule(
        category=DocumentCategory.ARTICLES_OF_ORG,
        phrases=(
            ("articles of organization", 0.95, "anchor:articles_of_org"),
            ("articles of incorporation", 0.95, "anchor:articles_of_inc"),
            ("certificate of formation", 0.92, "anchor:cert_of_formation"),
            ("certificate of organization", 0.92, "anchor:cert_of_org"),
            ("agent for service of process", 0.80, "anchor:registered_agent"),
            ("registered agent", 0.65, "anchor:registered_agent"),
            ("llc-1", 0.90, "anchor:llc1"),
        ),
    ),
    _CategoryRule(
        category=DocumentCategory.SOS_FILING_APPROVAL,
        phrases=(
            ("secretary of state", 0.80, "anchor:sos"),
            ("filing approval", 0.92, "anchor:filing_approval"),
            ("notice of filing", 0.90, "anchor:notice_of_filing"),
            ("statement of information", 0.88, "anchor:statement_of_info"),
            ("certificate of good standing", 0.90, "anchor:good_standing"),
            ("filing confirmation", 0.88, "anchor:filing_confirmation"),
        ),
    ),
    _CategoryRule(
        category=DocumentCategory.PERSONAL_ID_PASSPORT,
        phrases=(
            ("passport", 0.82, "anchor:passport"),
            ("passeport", 0.80, "anchor:passeport"),
            ("date of expiry", 0.60, "anchor:date_of_expiry"),
            ("nationality", 0.55, "anchor:nationality"),
            ("icao 9303", 0.95, "anchor:icao_9303"),
        ),
    ),
    _CategoryRule(
        category=DocumentCategory.PERSONAL_ID_DL_BACK,
        phrases=(
            ("pdf417", 0.92, "anchor:pdf417"),
            ("ansi 636", 0.95, "anchor:aamva_ansi"),
            ("aamva", 0.92, "anchor:aamva"),
            ("driver license back", 0.95, "anchor:dl_back"),
            ("driver's license back", 0.95, "anchor:dl_back"),
            ("dl back", 0.92, "anchor:dl_back"),
            ("endorsements", 0.65, "anchor:endorsements"),
            ("restrictions", 0.60, "anchor:restrictions"),
            ("if found return", 0.80, "anchor:dl_return"),
        ),
    ),
    _CategoryRule(
        category=DocumentCategory.ADDRESS_VERIFICATION,
        phrases=(
            ("usps", 0.88, "anchor:usps"),
            ("united states postal service", 0.92, "anchor:usps_full"),
            ("address verification", 0.92, "anchor:address_verification"),
            ("zip+4", 0.85, "anchor:zip_plus_4"),
            ("zip code lookup", 0.90, "anchor:zip_lookup"),
            ("standardized address", 0.88, "anchor:standardized_address"),
            ("carrier route", 0.80, "anchor:carrier_route"),
        ),
    ),
    _CategoryRule(
        category=DocumentCategory.CLIENT_TEXT_NOTE_PII,
        phrases=(
            ("ssn", 0.90, "anchor:ssn"),
            ("social security", 0.90, "anchor:social_security"),
            ("residential address", 0.85, "anchor:residential_address"),
            ("home address", 0.80, "anchor:home_address"),
            ("date of birth", 0.70, "anchor:dob"),
            ("dob:", 0.82, "anchor:dob"),
            ("shareholder", 0.72, "anchor:shareholder"),
            ("beneficial owner", 0.78, "anchor:beneficial_owner"),
        ),
    ),
    _CategoryRule(
        category=DocumentCategory.CLIENT_TEXT_CONTACT,
        phrases=(
            ("primary contact email", 0.90, "anchor:contact_email"),
            ("contact email", 0.88, "anchor:contact_email"),
            ("email:", 0.72, "anchor:email"),
            ("e-mail:", 0.72, "anchor:email"),
            ("phone:", 0.72, "anchor:phone"),
            ("telephone:", 0.72, "anchor:phone"),
            ("mobile:", 0.70, "anchor:mobile"),
        ),
    ),
)

_CATEGORY_BY_NAME: dict[str, DocumentCategory] = {c.value: c for c in DocumentCategory}


def classify_page_text(
    text: str,
    *,
    media_type: str = "application/pdf",
) -> PageClassificationResult:
    """Classify a single page from extracted or pre-routed text into 10 categories."""
    if not text or not text.strip():
        return PageClassificationResult(category=None, confidence=None, anchors=())

    lowered = text.lower()
    best_category: DocumentCategory | None = None
    best_score = 0.0
    best_anchors: tuple[str, ...] = ()

    for rule in _CATEGORY_RULES:
        matched_scores: list[float] = []
        matched_anchors: list[str] = []
        for phrase, weight, anchor in rule.phrases:
            if phrase in lowered:
                matched_scores.append(weight)
                matched_anchors.append(anchor)

        # Extra deterministic structural cues.
        if rule.category == DocumentCategory.PERSONAL_ID_PASSPORT and _MRZ_LINE1_RE.search(text):
            matched_scores.append(0.96)
            matched_anchors.append("anchor:mrz_td3")
        elif rule.category == DocumentCategory.IRS_CP575_EIN and _EIN_LABEL_RE.search(text):
            if "internal revenue service" in lowered or "cp575" in lowered or "cp 575" in lowered:
                matched_scores.append(0.85)
                matched_anchors.append("anchor:ein_label")
        elif (
            rule.category == DocumentCategory.ADDRESS_VERIFICATION
            and _ZIP_PLUS_4_RE.search(text)
            and ("usps" in lowered or "address" in lowered or "zip" in lowered)
        ):
            matched_scores.append(0.75)
            matched_anchors.append("anchor:zip4_pattern")

        if not matched_scores:
            continue

        # Combine top score with diminishing bonus for corroborating anchors.
        top = max(matched_scores)
        bonus = min(0.08, 0.03 * (len(matched_scores) - 1))
        score = min(0.99, round(top + bonus, 4))

        # Slight tie-break boost for text/plain notes in CLIENT_TEXT_* categories.
        if media_type == "text/plain" and rule.category in (
            DocumentCategory.CLIENT_TEXT_NOTE_PII,
            DocumentCategory.CLIENT_TEXT_CONTACT,
        ):
            score = min(0.99, round(score + 0.03, 4))

        # CLIENT_TEXT_NOTE_PII takes precedence over CLIENT_TEXT_CONTACT when PII markers exist.
        if (
            rule.category == DocumentCategory.CLIENT_TEXT_CONTACT
            and best_category == DocumentCategory.CLIENT_TEXT_NOTE_PII
        ):
            continue

        if score > best_score:
            best_score = score
            best_category = rule.category
            best_anchors = tuple(dict.fromkeys(matched_anchors))

    if best_category is None or best_score < 0.65:
        return PageClassificationResult(category=None, confidence=None, anchors=())

    return PageClassificationResult(
        category=best_category,
        confidence=best_score,
        anchors=best_anchors,
    )


def pre_classify_image_metadata(
    info: Mapping[Any, Any],
    exif: Mapping[Any, Any],
) -> PageClassificationResult | None:
    """Pre-classify an image before OCR using non-pixel container metadata."""
    candidate_strings: list[str] = []
    for mapping in (info, exif):
        for key, value in mapping.items():
            if not isinstance(value, (str, bytes)):
                continue
            key_lower = str(key).lower()
            if key_lower in {
                "apd_category",
                "document_category",
                "category",
                "description",
                "imagedescription",
                "usercomment",
                "comment",
                "title",
                "subject",
            }:
                text_val = (
                    value.decode("utf-8", errors="ignore")
                    if isinstance(value, bytes)
                    else value
                )
                stripped = text_val.strip()
                if stripped in _CATEGORY_BY_NAME:
                    cat = _CATEGORY_BY_NAME[stripped]
                    return PageClassificationResult(
                        category=cat,
                        confidence=0.98,
                        anchors=(f"metadata:{key_lower}",),
                    )
                candidate_strings.append(stripped)

    if candidate_strings:
        res = classify_page_text("\n".join(candidate_strings), media_type="image/png")
        if res.category is not None:
            return res

    # Camera EXIF Make/Model without document markers indicates a real-world photo,
    # which cannot bypass visual evidence review.
    has_camera_exif = any(
        str(k).lower() in {"make", "model", "gpsinfo", "lensmodel"} for k in exif
    )
    if has_camera_exif:
        return PageClassificationResult(
            category=DocumentCategory.VISUAL_EVIDENCE_STREETVIEW,
            confidence=0.70,
            anchors=("exif:camera_photo",),
        )
    return None


def merge_page_classifications(
    doc_id: OpaqueId,
    page_results: Sequence[tuple[int, PageClassificationResult]],
) -> list[DocumentClassification]:
    """Merge contiguous pages sharing the same category into DocumentClassification entries."""
    if not page_results:
        return []

    sorted_items = sorted(page_results, key=lambda item: item[0])
    merged: list[DocumentClassification] = []

    group_pages: list[int] = []
    group_cat: DocumentCategory | None = None
    group_confs: list[float] = []
    group_anchors: list[str] = []

    def _flush() -> None:
        if not group_pages:
            return
        avg_conf: float | None = (
            round(sum(group_confs) / len(group_confs), 4) if group_confs else None
        )
        merged.append(
            DocumentClassification(
                doc_id=doc_id,
                pages=list(group_pages),
                category=group_cat,
                confidence=avg_conf,
                anchors=list(dict.fromkeys(group_anchors)),
            )
        )

    for page_num, result in sorted_items:
        is_contiguous = bool(group_pages) and page_num == group_pages[-1] + 1
        same_category = bool(group_pages) and result.category == group_cat
        if is_contiguous and same_category:
            group_pages.append(page_num)
            if result.confidence is not None:
                group_confs.append(result.confidence)
            group_anchors.extend(result.anchors)
        else:
            _flush()
            group_pages = [page_num]
            group_cat = result.category
            group_confs = [result.confidence] if result.confidence is not None else []
            group_anchors = list(result.anchors)

    _flush()
    return merged
