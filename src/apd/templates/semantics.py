"""Pure /TU-driven semantic alignment rules (zero hardcoded PDF field IDs)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from apd.contracts import DefaultRuleSpec, MappingStatus, TemplateFieldMapping


@dataclass(frozen=True)
class SemanticMatchResult:
    """Semantic alignment proposal derived solely from /TU, /FT, and export values."""

    mapping_status: MappingStatus
    mappings: list[TemplateFieldMapping] = field(default_factory=list)
    default_rule: DefaultRuleSpec | None = None
    required: bool = False
    is_dynamic: bool = False
    derived_rule_id: str | None = None
    constraints: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class _SemanticPattern:
    """Internal /TU pattern rule (matches normalized /TU text, never field_id)."""

    include_any: tuple[str, ...]
    exclude_any: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()
    transform_id: str = "identity"
    parameters: dict[str, Any] = field(default_factory=dict)
    required: bool = False
    is_dynamic: bool = False
    derived_rule_id: str | None = None
    default_rule: DefaultRuleSpec | None = None
    ad_hoc_spec: tuple[str, str, str] | None = None  # (field_path, value_type, description)
    confidence: float = 0.92


def _norm_tu(tu: str) -> str:
    lowered = tu.strip().lower()
    return re.sub(r"\s+", " ", lowered)


_SEMANTIC_PATTERNS: tuple[_SemanticPattern, ...] = (
    # --- Dynamic single-application fields (strictly TaskContext.application) ---
    _SemanticPattern(
        include_any=("service requested", "申请服务"),
        paths=("application.service_requested",),
        required=True,
        is_dynamic=True,
    ),
    _SemanticPattern(
        include_any=("bond coverage",),
        paths=("application.bond_coverage",),
        is_dynamic=True,
    ),
    _SemanticPattern(
        include_any=("activity code", "活动类别"),
        paths=("application.activity_code",),
        is_dynamic=True,
    ),
    _SemanticPattern(
        include_any=("requested bond limit", "申请保额"),
        paths=("application.requested_bond_limit",),
        required=True,
        is_dynamic=True,
    ),
    _SemanticPattern(
        include_any=("aggregated bond amount", "合计保额"),
        paths=("application.aggregated_bond_amount",),
        is_dynamic=True,
    ),
    _SemanticPattern(
        include_any=("effective date requested", "期望生效日期"),
        paths=("application.effective_date",),
        transform_id="date_iso",
        is_dynamic=True,
    ),
    _SemanticPattern(
        include_any=("cbp insufficiency notice", "是否收到海关保额不足通知"),
        paths=("application.cbp_insufficiency_notice",),
        is_dynamic=True,
    ),
    _SemanticPattern(
        include_any=("existing bond number", "当前保单编号"),
        paths=("application.existing_bond_number",),
        is_dynamic=True,
    ),
    _SemanticPattern(
        include_any=("current surety company", "当前担保保险公司"),
        paths=("application.current_surety_company",),
        is_dynamic=True,
    ),
    _SemanticPattern(
        include_any=("current bond amount", "现有保额"),
        paths=("application.current_bond_amount",),
        is_dynamic=True,
    ),
    _SemanticPattern(
        include_any=("current bond effective", "当前保单起止日期"),
        paths=("application.current_bond_dates",),
        is_dynamic=True,
    ),
    _SemanticPattern(
        include_any=("reason for replacement or new bond", "新购或更换原因"),
        paths=("application.reason",),
        is_dynamic=True,
    ),
    _SemanticPattern(
        include_any=("cbp form 5106 been filed", "has an importer record"),
        paths=("application.form_5106_filed",),
        is_dynamic=True,
    ),
    _SemanticPattern(
        include_any=("5106 filing or update requested", "5106新备案或变更"),
        paths=("application.form_5106_update_requested",),
        is_dynamic=True,
    ),
    _SemanticPattern(
        include_any=("cbp 5106 trade name", "5106登记商号"),
        paths=("application.form_5106_trade_name",),
        is_dynamic=True,
    ),
    _SemanticPattern(
        include_any=("broker or vendor credit requested", "是否申请账期"),
        paths=("application.credit_requested",),
        transform_id="bool_yn",
        is_dynamic=True,
    ),
    _SemanticPattern(
        include_any=("credit limit requested", "申请信用额度"),
        paths=("application.credit_limit",),
        is_dynamic=True,
    ),
    _SemanticPattern(
        include_any=("name & title of authorized officer", "法定授权人姓名职务"),
        paths=("application.authorized_officer",),
        is_dynamic=True,
    ),
    _SemanticPattern(
        include_any=("date of completion", "填写日期"),
        paths=("application.completion_date",),
        transform_id="date_iso",
        is_dynamic=True,
    ),
    _SemanticPattern(
        include_any=("typed signature", "电子签名"),
        paths=("application.typed_signature",),
        is_dynamic=True,
    ),
    # --- Static Company Profile & Rule-Derived Fields ---
    _SemanticPattern(
        include_any=("exact legal entity", "legal name", "完整法律公司名称"),
        exclude_any=("co-principal", "primary contact", "owner"),
        paths=("company.legal_name",),
        required=True,
    ),
    _SemanticPattern(
        include_any=("dba / trade name", "商号或别名"),
        exclude_any=("5106", "other divisions"),
        paths=("company.trade_name",),
    ),
    _SemanticPattern(
        include_any=("entity type", "公司类型"),
        paths=("company.entity_type",),
    ),
    _SemanticPattern(
        include_any=("state / country of formation", "注册州及国家"),
        paths=("company.registration_state", "company.registration_country"),
        transform_id="format_join",
        parameters={
            "template": "{1}, {2}",
            "separator": ", ",
            "optional_paths": ["company.registration_country"],
        },
    ),
    _SemanticPattern(
        include_any=("state registration", "file number", "州登记编号"),
        paths=("company.registration_number",),
    ),
    _SemanticPattern(
        include_any=("formation date", "注册成立日期"),
        paths=("company.formation_date",),
        transform_id="date_iso",
        required=True,
    ),
    _SemanticPattern(
        include_any=("years in business", "已经营年数"),
        paths=("company.formation_date",),
        derived_rule_id="rule.years_in_business",
    ),
    _SemanticPattern(
        include_any=("business activity or industry", "主要经营业务"),
        paths=("company.business_activity",),
    ),
    _SemanticPattern(
        include_any=("business / import role",),
        paths=("company.business_role",),
    ),
    _SemanticPattern(
        include_any=("ein / fein", "公司联邦税号"),
        exclude_any=("co-principal", "other divisions"),
        paths=("company.ein",),
        transform_id="ein_format",
        required=True,
    ),
    _SemanticPattern(
        include_any=("cbp importer number", "海关进口商编码"),
        exclude_any=("prior",),
        paths=("importer.cbp_number",),
        derived_rule_id="rule.cbp_importer_number",
    ),
    _SemanticPattern(
        include_any=("prior importer number", "旧进口商编码"),
        paths=("importer.prior_number",),
    ),
    _SemanticPattern(
        include_any=("u.s. ssn or cbp-assigned id", "适用时填写其他识别号"),
        paths=("company.ssn_or_cbp_id",),
    ),
    _SemanticPattern(
        include_any=("principal physical street address", "实际街道地址"),
        paths=("address.physical.street",),
        required=True,
    ),
    _SemanticPattern(
        include_any=("suite / unit / floor", "门牌单元"),
        paths=("address.physical.unit",),
    ),
    _SemanticPattern(
        include_any=("city, state, zip, country", "城市、州、邮编、国家"),
        paths=(
            "address.physical.city",
            "address.physical.state",
            "address.physical.zip",
            "address.physical.country",
        ),
        transform_id="format_join",
        parameters={
            "template": "{1}, {2} {3}, {4}",
            "compact_template": "{1}, {2} {3}",
            "optional_paths": ["address.physical.country"],
        },
        required=True,
    ),
    _SemanticPattern(
        include_any=("address type", "地址用途"),
        paths=("address.physical.type",),
    ),
    _SemanticPattern(
        include_any=("mailing address", "邮寄地址"),
        paths=("address.mailing.full",),
    ),
    _SemanticPattern(
        include_any=("country where company actually operates", "实际运营国家"),
        paths=("company.operating_country",),
    ),
    _SemanticPattern(
        include_any=("nonresident importer", "是否为非美国居民进口商"),
        paths=("company.registration_country", "company.registration_state"),
        derived_rule_id="rule.nonresident_importer",
    ),
    _SemanticPattern(
        include_any=("u.s. service of process", "非居民美国送达代理"),
        paths=("address.registered.agent",),
    ),
    _SemanticPattern(
        include_any=("parent company / affiliated", "母公司和关联公司"),
        paths=("company.parent_or_affiliates",),
    ),
    # --- Contacts, Signers, Owners ---
    _SemanticPattern(
        include_any=("primary contact full legal name", "主要联系人全名"),
        paths=("contact.primary_name",),
    ),
    _SemanticPattern(
        include_any=("primary contact title",),
        paths=("contact.primary_title",),
    ),
    _SemanticPattern(
        include_any=("primary contact email",),
        paths=("contact.email",),
    ),
    _SemanticPattern(
        include_any=("primary contact direct phone",),
        paths=("contact.phone",),
    ),
    _SemanticPattern(
        include_any=("company main phone and website", "公司电话及网站"),
        paths=("contact.company_phone", "contact.website"),
        transform_id="format_join",
        parameters={
            "template": "{1} / {2}",
            "separator": " / ",
            "optional_paths": ["contact.website"],
        },
    ),
    _SemanticPattern(
        include_any=("authorized signer name", "授权签字人英文全名"),
        paths=("people.authorized_signer.name",),
        required=True,
    ),
    _SemanticPattern(
        include_any=("authorized signer title",),
        paths=("people.authorized_signer.title",),
    ),
    _SemanticPattern(
        include_any=("signer authority basis", "签字授权依据"),
        paths=("people.authorized_signer.authority_basis",),
    ),
    _SemanticPattern(
        include_any=("owner #1 full legal name", "股东1姓名"),
        paths=("people.owner_1.name", "people.owner_1.title"),
        transform_id="format_join",
        parameters={
            "template": "{1}, {2}",
            "separator": ", ",
            "optional_paths": ["people.owner_1.title"],
        },
    ),
    _SemanticPattern(
        include_any=("owner #1 % ownership and address", "股东1持股比例和住址"),
        paths=("people.owner_1.ownership_pct", "people.owner_1.residential.full"),
        transform_id="format_join",
        parameters={
            "template": "{1} - {2}",
            "separator": " - ",
            "optional_paths": ["people.owner_1.ownership_pct"],
        },
    ),
    _SemanticPattern(
        include_any=("owner #2 full legal name", "股东2姓名"),
        paths=("people.owner_2.name", "people.owner_2.title"),
        transform_id="format_join",
        parameters={
            "template": "{1}, {2}",
            "separator": ", ",
            "optional_paths": ["people.owner_2.title"],
        },
    ),
    _SemanticPattern(
        include_any=("owner #2 % ownership and address", "股东2持股比例和住址"),
        paths=("people.owner_2.ownership_pct", "people.owner_2.residential.full"),
        transform_id="format_join",
        parameters={
            "template": "{1} - {2}",
            "separator": " - ",
            "optional_paths": ["people.owner_2.ownership_pct"],
        },
    ),
    # --- Trade & Commodities ---
    _SemanticPattern(
        include_any=("primary merchandise", "主要进口产品类别"),
        paths=("trade.primary_merchandise",),
    ),
    _SemanticPattern(
        include_any=("commodity 1: detailed description", "商品1具体描述"),
        paths=("trade.commodity_1.description",),
    ),
    _SemanticPattern(
        include_any=("commodity 1: hts", "商品1的hts"),
        paths=("trade.commodity_1.hts_code",),
    ),
    _SemanticPattern(
        include_any=("commodity 1: country of origin", "商品1原产国"),
        paths=("trade.commodity_1.origin_country",),
    ),
    _SemanticPattern(
        include_any=("commodity 1: estimated annual", "商品1预计年货值"),
        paths=("trade.commodity_1.annual_value_usd",),
    ),
    _SemanticPattern(
        include_any=("top 3 countries of origin", "主要三个原产国"),
        paths=("trade.top_countries",),
    ),
    _SemanticPattern(
        include_any=("shipment modes", "运输方式"),
        paths=("trade.shipment_modes",),
    ),
    _SemanticPattern(
        include_any=("usual u.s. port(s) of entry", "常用进口口岸"),
        paths=("trade.ports_of_entry",),
    ),
    _SemanticPattern(
        include_any=("customs broker(s) name", "合作报关行名称"),
        paths=("trade.broker_name",),
    ),
    _SemanticPattern(
        include_any=("broker filer code", "报关行filer code"),
        paths=("trade.broker_filer_code",),
    ),
    # --- Checklist Availability (RULE_DERIVED from checklist_doc_categories) ---
    _SemanticPattern(
        include_any=("articles / formation certificate available", "注册证明"),
        paths=("checklist.articles_available",),
        derived_rule_id="rule.checklist_articles",
    ),
    _SemanticPattern(
        include_any=("irs cp575 / 147c / ein proof available", "ein证明"),
        paths=("checklist.ein_proof_available",),
        derived_rule_id="rule.checklist_ein_proof",
    ),
    _SemanticPattern(
        include_any=("physical address support / lease / utility proof available",),
        paths=("checklist.address_proof_available",),
        derived_rule_id="rule.checklist_address_proof",
    ),
    _SemanticPattern(
        include_any=("prior bond copy and cbp notices available",),
        paths=("checklist.prior_bond_available",),
        derived_rule_id="rule.checklist_prior_bond",
    ),
    # --- Compliance Default Baselines (disabled by default; require explicit apply-defaults) ---
    _SemanticPattern(
        include_any=("deferred excise tax for tobacco, spirits",),
        paths=("compliance.deferred_excise_tax",),
        transform_id="bool_yn",
        default_rule=DefaultRuleSpec(
            enabled=False,
            rule_id="default.no_deferred_excise_tax",
            rule_version="defaults@1",
            conditions={
                "forbid_if_paths_truthy": [
                    "trade.special_category",
                    "compliance.deferred_excise_tax",
                ]
            },
            value="N",
        ),
    ),
    _SemanticPattern(
        include_any=("u.s. virgin islands import rider needed",),
        paths=("compliance.usvi_rider_needed",),
        transform_id="bool_yn",
        default_rule=DefaultRuleSpec(
            enabled=False,
            rule_id="default.no_usvi_rider",
            rule_version="defaults@1",
            conditions={"forbid_if_paths_truthy": ["compliance.usvi_rider_needed"]},
            value="N",
        ),
    ),
    _SemanticPattern(
        include_any=("any other application declined by a surety",),
        paths=("compliance.prior_surety_declined",),
        transform_id="bool_yn",
        default_rule=DefaultRuleSpec(
            enabled=False,
            rule_id="default.no_prior_surety_declined",
            rule_version="defaults@1",
            conditions={"forbid_if_paths_truthy": ["compliance.prior_surety_declined"]},
            value="N",
        ),
    ),
    _SemanticPattern(
        include_any=("previous bond claim(s) or surety-paid losses",),
        paths=("compliance.prior_bond_claims",),
        transform_id="bool_yn",
        default_rule=DefaultRuleSpec(
            enabled=False,
            rule_id="default.no_prior_bond_claims",
            rule_version="defaults@1",
            conditions={"forbid_if_paths_truthy": ["compliance.prior_bond_claims"]},
            value="N",
        ),
    ),
    _SemanticPattern(
        include_any=("cbp immediate delivery suspended or other sanction",),
        paths=("compliance.cbp_sanction",),
        transform_id="bool_yn",
        default_rule=DefaultRuleSpec(
            enabled=False,
            rule_id="default.no_cbp_sanction",
            rule_version="defaults@1",
            conditions={"forbid_if_paths_truthy": ["compliance.cbp_sanction"]},
            value="N",
        ),
    ),
    _SemanticPattern(
        include_any=("cbp fraud/negligence investigation",),
        paths=("compliance.cbp_fraud_investigation",),
        transform_id="bool_yn",
        default_rule=DefaultRuleSpec(
            enabled=False,
            rule_id="default.no_cbp_fraud_investigation",
            rule_version="defaults@1",
            conditions={"forbid_if_paths_truthy": ["compliance.cbp_fraud_investigation"]},
            value="N",
        ),
    ),
    _SemanticPattern(
        include_any=("current or previous business/owner bankruptcy",),
        paths=("compliance.bankruptcy",),
        transform_id="bool_yn",
        default_rule=DefaultRuleSpec(
            enabled=False,
            rule_id="default.no_bankruptcy",
            rule_version="defaults@1",
            conditions={"forbid_if_paths_truthy": ["compliance.bankruptcy"]},
            value="N",
        ),
    ),
    _SemanticPattern(
        include_any=("pending lawsuits, judgments or liens",),
        paths=("compliance.pending_lawsuits",),
        transform_id="bool_yn",
        default_rule=DefaultRuleSpec(
            enabled=False,
            rule_id="default.no_pending_lawsuits",
            rule_version="defaults@1",
            conditions={"forbid_if_paths_truthy": ["compliance.pending_lawsuits"]},
            value="N",
        ),
    ),
    _SemanticPattern(
        include_any=("license suspended / revoked / denied",),
        paths=("compliance.license_suspended",),
        transform_id="bool_yn",
        default_rule=DefaultRuleSpec(
            enabled=False,
            rule_id="default.no_license_suspended",
            rule_version="defaults@1",
            conditions={"forbid_if_paths_truthy": ["compliance.license_suspended"]},
            value="N",
        ),
    ),
    _SemanticPattern(
        include_any=("criminal convictions relevant to underwriting",),
        paths=("compliance.criminal_convictions",),
        transform_id="bool_yn",
        default_rule=DefaultRuleSpec(
            enabled=False,
            rule_id="default.no_criminal_convictions",
            rule_version="defaults@1",
            conditions={"forbid_if_paths_truthy": ["compliance.criminal_convictions"]},
            value="N",
        ),
    ),
    _SemanticPattern(
        include_any=("any outstanding obligations owed to other sureties",),
        paths=("compliance.outstanding_surety_obligations",),
        transform_id="bool_yn",
        default_rule=DefaultRuleSpec(
            enabled=False,
            rule_id="default.no_outstanding_surety_obligations",
            rule_version="defaults@1",
            conditions={"forbid_if_paths_truthy": ["compliance.outstanding_surety_obligations"]},
            value="N",
        ),
    ),
    _SemanticPattern(
        include_any=("are any goods subject to ad/cvd",),
        paths=("compliance.ad_cvd_subject",),
        transform_id="bool_yn",
        default_rule=DefaultRuleSpec(
            enabled=False,
            rule_id="default.no_ad_cvd",
            rule_version="defaults@1",
            conditions={
                "forbid_if_paths_truthy": ["compliance.ad_cvd_subject", "trade.ad_cvd_goods"]
            },
            value="N",
        ),
    ),
    # --- Confirmation / Option Yes/No checkboxes or boolean fields ---
    _SemanticPattern(
        include_any=("applicant confirms answers truthful",),
        paths=("application.truthful_confirmation",),
        transform_id="bool_yes_no",
        is_dynamic=True,
    ),
)


def match_tu_semantics(
    tu: str | None,
    *,
    ft: str | None = None,
    export_values: list[str] | None = None,
) -> SemanticMatchResult:
    """Align a template field to canonical field paths solely via /TU semantics."""
    if not tu or not tu.strip():
        return SemanticMatchResult(mapping_status=MappingStatus.UNMAPPED)

    normalized = _norm_tu(tu)
    for pattern in _SEMANTIC_PATTERNS:
        if pattern.exclude_any and any(ex in normalized for ex in pattern.exclude_any):
            continue
        if not any(inc in normalized for inc in pattern.include_any):
            continue

        transform_id = pattern.transform_id
        # Adapt Y/N vs Yes/No or Checkbox export values based on /FT and /TU hints
        if ft == "/Btn":
            if transform_id in ("identity", "bool_yn", "bool_yes_no"):
                transform_id = "option_map"
        elif "(yes/no)" in normalized and transform_id == "bool_yn":
            transform_id = "bool_yes_no"

        mappings = [
            TemplateFieldMapping(
                position=idx,
                field_path=path,
                transform_id=transform_id if idx == 1 else "identity",
                parameters=dict(pattern.parameters) if idx == 1 else {},
                mapping_source="TU_SEMANTIC",
                confidence=pattern.confidence,
            )
            for idx, path in enumerate(pattern.paths, start=1)
        ]

        constraints: dict[str, Any] = {}
        if pattern.is_dynamic:
            constraints["dynamic"] = True
        if pattern.derived_rule_id:
            constraints["derived_rule_id"] = pattern.derived_rule_id
        if "(y/n)" in normalized:
            constraints["allowed_values"] = ["Y", "N"]
        elif "(yes/no)" in normalized:
            constraints["allowed_values"] = ["Yes", "No"]
        elif "(y/n/unsure)" in normalized:
            constraints["allowed_values"] = ["Y", "N", "Unsure"]
        elif "(y/n/n/a)" in normalized:
            constraints["allowed_values"] = ["Y", "N", "N/A"]

        return SemanticMatchResult(
            mapping_status=MappingStatus.PROPOSED,
            mappings=mappings,
            default_rule=pattern.default_rule.model_copy(deep=True)
            if pattern.default_rule
            else None,
            required=pattern.required,
            is_dynamic=pattern.is_dynamic,
            derived_rule_id=pattern.derived_rule_id,
            constraints=constraints,
        )

    return SemanticMatchResult(mapping_status=MappingStatus.UNMAPPED)
