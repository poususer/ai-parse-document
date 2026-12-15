"""Pydantic request/response schemas and canonical path validation for API §4.1 templates."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from pydantic import Field, field_validator, model_validator

from apd.contracts import (
    AdHocFieldSpec,
    ApdContractError,
    BusinessFieldPath,
    ContractModel,
    DefaultRuleSpec,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    MappingStatus,
    OpaqueId,
    Sha256Hex,
    TemplateMode,
    TemplateStatus,
    WidgetSpec,
)

ALLOWED_TRANSFORMS: frozenset[str] = frozenset(
    {
        "identity",
        "ein_format",
        "date_iso",
        "bool_yn",
        "bool_yes_no",
        "option_map",
        "format_join",
        "concat",
        "split",
        "extract_part",
    }
)

_FORBIDDEN_SCRIPT_RE = re.compile(
    r"(?:eval\s*\(|exec\s*\(|__import__|lambda\b|<script|javascript:|\$\{)",
    re.IGNORECASE,
)

# Canonical profile.v1 paths & dynamic family patterns
_EXACT_PROFILE_V1_PATHS: frozenset[str] = frozenset(
    {
        # company.*
        "company.legal_name",
        "company.trade_name",
        "company.dba_name",
        "company.entity_type",
        "company.ein",
        "company.registration_number",
        "company.formation_date",
        "company.years_in_business",
        "company.registration_country",
        "company.registration_state",
        "company.operating_country",
        "company.business_activity",
        "company.business_role",
        "company.ssn_or_cbp_id",
        "company.parent_or_affiliates",
        # address.physical.*
        "address.physical.street",
        "address.physical.line1",
        "address.physical.street_address",
        "address.physical.unit",
        "address.physical.suite",
        "address.physical.line2",
        "address.physical.city",
        "address.physical.state",
        "address.physical.zip",
        "address.physical.postal_code",
        "address.physical.country",
        "address.physical.type",
        "address.physical.full",
        # address.mailing.*
        "address.mailing.street",
        "address.mailing.unit",
        "address.mailing.city",
        "address.mailing.state",
        "address.mailing.zip",
        "address.mailing.country",
        "address.mailing.full",
        # address.registered.*
        "address.registered.agent",
        "address.registered.street",
        "address.registered.unit",
        "address.registered.city",
        "address.registered.state",
        "address.registered.zip",
        "address.registered.country",
        "address.registered.full",
        # contact.*
        "contact.primary_name",
        "contact.primary.name",
        "contact.name",
        "contact.primary_title",
        "contact.primary.title",
        "contact.title",
        "contact.email",
        "contact.primary.email",
        "contact.primary_email",
        "contact.phone",
        "contact.primary.phone",
        "contact.primary_phone",
        "contact.company_phone",
        "contact.website",
        # importer.*
        "importer.cbp_number",
        "importer.prior_number",
        "importer.nonresident",
        # trade.*
        "trade.primary_merchandise",
        "trade.top_countries",
        "trade.shipment_modes",
        "trade.ports_of_entry",
        "trade.broker_name",
        "trade.broker_filer_code",
        "trade.special_category",
        "trade.ad_cvd_goods",
        # bond.*
        "bond.prior_surety",
        "bond.prior_bond_number",
        # checklist.*
        "checklist.articles_available",
        "checklist.ein_proof_available",
        "checklist.irs_ein_proof_available",
        "checklist.address_proof_available",
        "checklist.prior_bond_available",
        "checklist.personal_id_available",
        "checklist.client_pii_note_available",
        "checklist.client_contact_available",
        # compliance.*
        "compliance.deferred_excise_tax",
        "compliance.usvi_rider_needed",
        "compliance.prior_surety_declined",
        "compliance.prior_bond_claims",
        "compliance.cbp_sanction",
        "compliance.cbp_fraud_investigation",
        "compliance.bankruptcy",
        "compliance.pending_lawsuits",
        "compliance.license_suspended",
        "compliance.criminal_convictions",
        "compliance.outstanding_surety_obligations",
        "compliance.ad_cvd_subject",
    }
)

_PATTERN_PROFILE_V1_RES: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"^people\.(?:person_\d+|authorized_signer|owner_\d+)\."
        r"(?:role|name|title|authority_basis|ownership_pct|birth_date|id_expiry_date|"
        r"passport_number|nationality|ssn|"
        r"residential\.(?:street|unit|city|state|zip|country|full))$"
    ),
    re.compile(
        r"^trade\.commodity_\d+\."
        r"(?:description|hts_code|origin_country|annual_value_usd)$"
    ),
    re.compile(r"^application\.[a-z][a-z0-9_]*$"),
)


def is_known_canonical_path(path: str, *, schema_version: str = "profile.v1") -> bool:
    """Return True if path is a recognized canonical path for schema_version."""
    if schema_version != "profile.v1":
        return False
    if path in _EXACT_PROFILE_V1_PATHS:
        return True
    return any(pat.fullmatch(path) is not None for pat in _PATTERN_PROFILE_V1_RES)


def _contains_forbidden_script(value: Any) -> bool:
    if isinstance(value, str):
        return bool(_FORBIDDEN_SCRIPT_RE.search(value))
    if isinstance(value, dict):
        return any(
            _contains_forbidden_script(k) or _contains_forbidden_script(v)
            for k, v in value.items()
        )
    if isinstance(value, list):
        return any(_contains_forbidden_script(item) for item in value)
    return False


def validate_template_mapping_payload(
    *,
    field_paths: list[str],
    transform_id: str | None,
    parameters: dict[str, Any],
    default_rule: DefaultRuleSpec | None,
    mapping_status: MappingStatus | None,
    schema_version: str = "profile.v1",
) -> AdHocFieldSpec | None:
    """Validate template mapping update/correction payload against API §4.1 invariants."""
    if _contains_forbidden_script(parameters) or (
        default_rule is not None and _contains_forbidden_script(default_rule.model_dump())
    ):
        raise ApdContractError(
            ErrorCode.TEMPLATE_MAPPING_INVALID,
            "Executable expressions or scripts are forbidden in template mappings",
            errors=[
                ErrorItem(
                    scope=ErrorScope.FIELD,
                    ref_id="parameters",
                    code=ErrorCode.TEMPLATE_MAPPING_INVALID,
                    retryable=False,
                )
            ],
        )

    raw_ad_hoc = parameters.get("ad_hoc")
    if mapping_status == MappingStatus.UNMAPPED:
        if field_paths or raw_ad_hoc is not None:
            raise ApdContractError(
                ErrorCode.TEMPLATE_MAPPING_INVALID,
                "UNMAPPED field cannot carry field_paths or ad_hoc mapping",
            )
        return None

    ad_hoc_spec: AdHocFieldSpec | None = None
    if raw_ad_hoc is not None:
        if field_paths:
            raise ApdContractError(
                ErrorCode.TEMPLATE_MAPPING_INVALID,
                "ad_hoc mapping requires empty field_paths",
            )
        try:
            ad_hoc_spec = AdHocFieldSpec.model_validate(raw_ad_hoc)
        except Exception as exc:
            raise ApdContractError(
                ErrorCode.TEMPLATE_MAPPING_INVALID,
                f"Invalid parameters.ad_hoc descriptor: {exc}",
            ) from exc
    elif not field_paths:
        if mapping_status is not None:
            raise ApdContractError(
                ErrorCode.TEMPLATE_MAPPING_INVALID,
                "PROPOSED or APPROVED field requires field_paths or parameters.ad_hoc",
            )
    else:
        for p in field_paths:
            if not is_known_canonical_path(p, schema_version=schema_version):
                raise ApdContractError(
                    ErrorCode.TEMPLATE_MAPPING_INVALID,
                    f"Unknown or cross-version field_path: {p!r}",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.FIELD,
                            ref_id=p,
                            code=ErrorCode.TEMPLATE_MAPPING_INVALID,
                            retryable=False,
                            field_path=p,
                        )
                    ],
                )

    eff_transform = transform_id or "identity"
    if eff_transform not in ALLOWED_TRANSFORMS:
        raise ApdContractError(
            ErrorCode.TEMPLATE_MAPPING_INVALID,
            f"Unsupported transform_id: {eff_transform!r}",
        )

    if default_rule is not None:
        # Dynamic application.* and ad_hoc fields forbid default rules (API §4.1)
        if ad_hoc_spec is not None or any(
            p.startswith("application.") for p in field_paths
        ):
            raise ApdContractError(
                ErrorCode.TEMPLATE_MAPPING_INVALID,
                "Default rules are forbidden on dynamic or ad-hoc fields",
            )
        # Compliance/static privilege guard: default_rule only valid on compliance.* paths
        if field_paths and not all(p.startswith("compliance.") for p in field_paths):
            raise ApdContractError(
                ErrorCode.TEMPLATE_MAPPING_INVALID,
                "Default rules are restricted to compliance.* fields",
            )

    return ad_hoc_spec


class TemplateImportResponse(ContractModel):
    """`POST /templates` 202 response."""

    template_id: OpaqueId
    task_id: OpaqueId
    status: str


class TemplateListItem(ContractModel):
    """`GET /templates` list item."""

    template_id: OpaqueId
    template_key: str
    version_no: int
    mode: TemplateMode
    status: TemplateStatus
    page_count: int | None = None
    field_count: int = 0
    revision: int = 0
    created_at: datetime


class TemplateDetailResponse(ContractModel):
    """`GET /templates/{template_id}` response."""

    template_id: OpaqueId
    template_key: str
    version_no: int
    parent_id: OpaqueId | None = None
    status: TemplateStatus
    mode: TemplateMode
    page_count: int | None = None
    field_count: int
    schema_version: str
    rule_version: str
    mapping_hash: Sha256Hex | None = None
    font_policy: dict[str, Any] = Field(default_factory=dict)
    revision: int


class TemplateFieldItem(ContractModel):
    """`GET /templates/{template_id}/fields` item."""

    template_field_id: OpaqueId
    field_id: str
    ft: str | None = None
    tu: str | None = None
    page: int
    rect: list[float]
    widgets: list[WidgetSpec]
    required: bool
    constraints: dict[str, Any] = Field(default_factory=dict)
    mapping_status: MappingStatus
    field_paths: list[str] = Field(default_factory=list)
    transform_id: str | None = None
    parameters: dict[str, Any] = Field(default_factory=dict)
    default_rule: DefaultRuleSpec | None = None


class PatchTemplateFieldRequest(ContractModel):
    """`PATCH /templates/{template_id}/fields/{template_field_id}` body."""

    field_paths: list[BusinessFieldPath] = Field(default_factory=list)
    transform_id: str = Field(default="identity", min_length=1)
    parameters: dict[str, Any] = Field(default_factory=dict)
    required: bool | None = None
    mapping_status: MappingStatus = MappingStatus.APPROVED
    default_rule: DefaultRuleSpec | None = None


class PatchTemplateFieldResponse(ContractModel):
    """`PATCH /templates/{template_id}/fields/{template_field_id}` response."""

    template_field_id: OpaqueId
    mapping_status: MappingStatus
    revision: int


class TemplateCorrectionRequest(ContractModel):
    """`POST /templates/{template_id}/corrections` body."""

    template_field_id: OpaqueId
    field_paths: list[BusinessFieldPath] = Field(default_factory=list)
    transform_id: str = Field(default="identity", min_length=1)
    parameters: dict[str, Any] = Field(default_factory=dict)
    default_rule: DefaultRuleSpec | None = None
    required: bool | None = None
    reason: str = Field(min_length=1)

    @field_validator("reason")
    @classmethod
    def _non_blank_reason(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("reason must not be blank")
        return v.strip()


class TemplateCorrectionResponse(ContractModel):
    """`POST /templates/{template_id}/corrections` 201 response."""

    correction_id: OpaqueId
    template_id: OpaqueId
    status: TemplateStatus
    version_no: int
    revision: int


class PublishTemplateRequest(ContractModel):
    """`POST /templates/{template_id}/publish` body."""

    rule_version: str = Field(min_length=1)

    @model_validator(mode="after")
    def _clean_rule_version(self) -> PublishTemplateRequest:
        self.rule_version = self.rule_version.strip()
        if not self.rule_version:
            raise ValueError("rule_version must not be blank")
        return self


class PublishTemplateResponse(ContractModel):
    """`POST /templates/{template_id}/publish` 200 response."""

    template_id: OpaqueId
    status: TemplateStatus
    mapping_hash: Sha256Hex
    revision: int
