"""Auto entity resolution (EIN exact > normalized legal_name + state -> YELLOW)."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from apd.contracts import (
    AlertLevel,
    ApdContractError,
    BaseProfile,
    CompanyResolution,
    ErrorCode,
    ResolutionMethod,
)
from apd.profiles.normalizer import normalize_ein, normalize_legal_name_for_match, normalize_state


@dataclass(frozen=True)
class CompanyRecord:
    """Stored company identity metadata used for entity resolution."""

    company_id: str
    legal_name: str
    ein: str | None = None
    registration_state: str | None = None
    active_profile_version_id: str | None = None
    latest_version_no: int = 0


@runtime_checkable
class CompanyDirectory(Protocol):
    """Repository port for looking up and creating company entities."""

    def get_by_id(self, company_id: str) -> CompanyRecord | None:
        """Fetch an existing company record by opaque ID."""
        ...

    def find_by_ein(self, normalized_ein: str) -> list[CompanyRecord]:
        """Exact lookup by validated 9-digit EIN (NN-NNNNNNN)."""
        ...

    def find_by_name_state(
        self, normalized_legal_name: str, registration_state: str
    ) -> list[CompanyRecord]:
        """Exact lookup by NFKC-casefolded legal name (with suffix) and 2-letter state."""
        ...

    def create_company(
        self,
        *,
        legal_name: str,
        ein: str | None,
        registration_state: str | None,
    ) -> CompanyRecord:
        """Create and register a new company record."""
        ...


class InMemoryCompanyDirectory:
    """Deterministic in-memory CompanyDirectory for Wave 1 and unit tests."""

    def __init__(self, initial: list[CompanyRecord] | None = None) -> None:
        self._by_id: dict[str, CompanyRecord] = {}
        self._counter = 0
        if initial:
            for rec in initial:
                self.add_record(rec)

    def add_record(self, rec: CompanyRecord) -> None:
        """Register or update a company record in memory."""
        norm_ein = normalize_ein(rec.ein).normalized_value if rec.ein else None
        norm_state = (
            normalize_state(rec.registration_state).normalized_value
            if rec.registration_state
            else None
        )
        canonical = CompanyRecord(
            company_id=rec.company_id,
            legal_name=rec.legal_name,
            ein=norm_ein,
            registration_state=norm_state,
            active_profile_version_id=rec.active_profile_version_id,
            latest_version_no=rec.latest_version_no,
        )
        self._by_id[canonical.company_id] = canonical

    def get_by_id(self, company_id: str) -> CompanyRecord | None:
        return self._by_id.get(company_id)

    def find_by_ein(self, normalized_ein: str) -> list[CompanyRecord]:
        target = normalize_ein(normalized_ein).normalized_value
        if not target:
            return []
        return [rec for rec in self._by_id.values() if rec.ein == target]

    def find_by_name_state(
        self, normalized_legal_name: str, registration_state: str
    ) -> list[CompanyRecord]:
        target_name = normalize_legal_name_for_match(normalized_legal_name)
        target_state = normalize_state(registration_state).normalized_value
        if not target_name or not target_state:
            return []
        return [
            rec
            for rec in self._by_id.values()
            if normalize_legal_name_for_match(rec.legal_name) == target_name
            and rec.registration_state == target_state
        ]

    def create_company(
        self,
        *,
        legal_name: str,
        ein: str | None,
        registration_state: str | None,
    ) -> CompanyRecord:
        self._counter += 1
        norm_ein = normalize_ein(ein).normalized_value if ein else None
        norm_state = (
            normalize_state(registration_state).normalized_value if registration_state else None
        )
        seed = f"{normalize_legal_name_for_match(legal_name)}|{norm_ein or ''}|{norm_state or ''}"
        digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]
        company_id = f"comp-{digest}"
        while company_id in self._by_id:
            self._counter += 1
            company_id = f"comp-{digest}-{self._counter}"
        rec = CompanyRecord(
            company_id=company_id,
            legal_name=legal_name,
            ein=norm_ein,
            registration_state=norm_state,
            latest_version_no=0,
        )
        self._by_id[company_id] = rec
        return rec


def resolve_company_entity(
    *,
    directory: CompanyDirectory,
    explicit_company_id: str | None,
    base_profile: BaseProfile | None,
    extracted_ein: str | None,
    extracted_legal_name: str | None,
    extracted_state: str | None,
    extracted_country: str | None = None,
    ein_conflicted: bool = False,
) -> tuple[CompanyRecord, CompanyResolution]:
    """Resolve target company entity per AI §4.1 and Data §3.3 invariants."""
    norm_ein = normalize_ein(extracted_ein).normalized_value if extracted_ein else None
    norm_state = normalize_state(extracted_state).normalized_value if extracted_state else None

    if explicit_company_id is not None:
        if base_profile is not None and base_profile.company_id != explicit_company_id:
            raise ApdContractError(
                ErrorCode.TASK_STATE_CONFLICT,
                "base_profile.company_id does not match explicit request.company_id",
            )
        existing = directory.get_by_id(explicit_company_id)
        if existing is not None:
            if existing.ein and norm_ein and not ein_conflicted and existing.ein != norm_ein:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "Extracted EIN contradicts explicit company record",
                )
            return existing, CompanyResolution(method=ResolutionMethod.EXPLICIT, alert_level=None)
        record = CompanyRecord(
            company_id=explicit_company_id,
            legal_name=extracted_legal_name or explicit_company_id,
            ein=norm_ein,
            registration_state=norm_state,
            active_profile_version_id=(
                base_profile.profile_version_id if base_profile is not None else None
            ),
            latest_version_no=base_profile.version_no if base_profile is not None else 0,
        )
        return record, CompanyResolution(method=ResolutionMethod.EXPLICIT, alert_level=None)

    # Automatic entity resolution (company_id omitted)
    if ein_conflicted:
        raise ApdContractError(
            ErrorCode.TASK_STATE_CONFLICT,
            "Unresolved conflicting EINs prevent automatic entity resolution",
        )

    if norm_ein:
        ein_matches = directory.find_by_ein(norm_ein)
        if len(ein_matches) == 1:
            matched = ein_matches[0]
            if base_profile is not None and base_profile.company_id != matched.company_id:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "base_profile.company_id does not match EIN-resolved company",
                )
            return matched, CompanyResolution(method=ResolutionMethod.EIN, alert_level=None)
        if len(ein_matches) > 1:
            raise ApdContractError(
                ErrorCode.TASK_STATE_CONFLICT,
                "Multiple companies matched EIN during automatic resolution",
            )

    if extracted_legal_name and norm_state:
        norm_name = normalize_legal_name_for_match(extracted_legal_name)
        ns_matches = directory.find_by_name_state(norm_name, norm_state)
        # Never merge companies that carry distinct valid EINs
        eligible = [
            m for m in ns_matches if not (norm_ein and m.ein and m.ein != norm_ein)
        ]
        if len(eligible) == 1:
            matched = eligible[0]
            if base_profile is not None and base_profile.company_id != matched.company_id:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    "base_profile.company_id does not match name+state-resolved company",
                )
            return matched, CompanyResolution(
                method=ResolutionMethod.NAME_STATE,
                alert_level=AlertLevel.YELLOW,
            )
        if len(eligible) > 1:
            raise ApdContractError(
                ErrorCode.TASK_STATE_CONFLICT,
                "Multiple companies matched normalized legal name and state",
            )

    # Create new company if sufficient identity exists
    has_foreign_country = bool(extracted_country and extracted_country.upper() != "US")
    if extracted_legal_name and (norm_ein or norm_state or has_foreign_country):
        if base_profile is not None:
            raise ApdContractError(
                ErrorCode.TASK_STATE_CONFLICT,
                "Cannot create a new company when base_profile is already attached",
            )
        created = directory.create_company(
            legal_name=extracted_legal_name,
            ein=norm_ein,
            registration_state=norm_state,
        )
        return created, CompanyResolution(method=ResolutionMethod.CREATED, alert_level=None)

    raise ApdContractError(
        ErrorCode.TASK_STATE_CONFLICT,
        "Insufficient or ambiguous company identity for automatic resolution",
    )
