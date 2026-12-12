"""Zero-egress policy guards for sensitive parsing, external models, and LLM-as-a-Judge."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from apd.contracts import (
    ApdContractError,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    MaskingMode,
    ModelPurpose,
    ModelRequest,
    ParseRequest,
    ParseRoute,
    SensitivityLevel,
)
from apd.policy.redaction import scan_credentials, scan_residual_pii

# AI design §3.1 whitelist for SENSITIVE external EXTRACT calls.
WHITELIST_EXTRACT_FIELDS: frozenset[str] = frozenset(
    {
        "company.legal_name",
        "company.ein",
        "company.registration_number",
        "company.formation_date",
        "company.registration_country",
        "company.registration_state",
    }
)

_FORBIDDEN_PAYLOAD_KEYS: frozenset[str] = frozenset(
    {
        "raw_ir",
        "ir",
        "attachments",
        "raw_bytes",
        "pdf_bytes",
        "presigned_url",
        "url",
        "gold",
        "gold_answers",
    }
)


def resolve_effective_sensitivity(
    declared: SensitivityLevel | None,
    *others: SensitivityLevel | None,
) -> SensitivityLevel:
    """Resolve effective sensitivity conservatively; unknown or any SENSITIVE yields SENSITIVE."""
    levels = [declared, *others]
    if any(lvl is None or lvl == SensitivityLevel.SENSITIVE for lvl in levels):
        return SensitivityLevel.SENSITIVE
    return SensitivityLevel.NON_SENSITIVE


def enforce_parse_egress(
    request: ParseRequest,
    *,
    extra_sensitivity_levels: Sequence[SensitivityLevel | None] = (),
    raw_text_preview: str | None = None,
) -> None:
    """Enforce zero external egress for SENSITIVE parsing and pre-flight credential checks."""
    effective = resolve_effective_sensitivity(
        request.source_ref.sensitivity_level,
        *extra_sensitivity_levels,
    )
    if request.route != ParseRoute.EXTERNAL:
        return

    if effective == SensitivityLevel.SENSITIVE:
        raise ApdContractError(
            ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE,
            "SENSITIVE documents must never use external parsing",
            errors=[
                ErrorItem(
                    scope=ErrorScope.DOCUMENT,
                    ref_id=request.doc_id,
                    code=ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE,
                    retryable=False,
                )
            ],
        )

    if raw_text_preview is not None and scan_credentials(raw_text_preview).has_credentials:
        raise ApdContractError(
            ErrorCode.POLICY_EGRESS_DENIED,
            "External parsing blocked because credential pattern was detected in pre-flight scan",
            errors=[
                ErrorItem(
                    scope=ErrorScope.DOCUMENT,
                    ref_id=request.doc_id,
                    code=ErrorCode.POLICY_EGRESS_DENIED,
                    retryable=False,
                )
            ],
        )


def _iter_strings(obj: Any) -> list[str]:
    strings: list[str] = []
    if isinstance(obj, str):
        strings.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            strings.extend(_iter_strings(v))
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            strings.extend(_iter_strings(item))
    return strings


def _extract_field_paths_from_payload(payload: dict[str, Any]) -> set[str]:
    paths: set[str] = set()
    raw_paths = payload.get("field_paths")
    if isinstance(raw_paths, list):
        for p in raw_paths:
            if isinstance(p, str):
                paths.add(p)
    for key in ("candidates", "fields", "items"):
        items = payload.get(key)
        if isinstance(items, list):
            for entry in items:
                if isinstance(entry, dict) and isinstance(entry.get("field_path"), str):
                    paths.add(entry["field_path"])
    return paths


def enforce_model_egress(
    request: ModelRequest,
    *,
    extra_sensitivity_levels: Sequence[SensitivityLevel | None] = (),
) -> None:
    """Enforce ModelGateway outbound policy: no sensitive Judge, mandatory masking & whitelist."""
    effective = resolve_effective_sensitivity(
        request.sensitivity_level,
        *(ref.sensitivity_level for ref in request.source_refs),
        *extra_sensitivity_levels,
    )

    if not request.allow_external_egress:
        return

    if effective == SensitivityLevel.SENSITIVE and request.purpose == ModelPurpose.JUDGE:
        raise ApdContractError(
            ErrorCode.POLICY_EGRESS_DENIED,
            "External LLM-as-a-Judge is strictly forbidden for SENSITIVE data",
            errors=[
                ErrorItem(
                    scope=ErrorScope.TASK,
                    ref_id=request.task_id,
                    code=ErrorCode.POLICY_EGRESS_DENIED,
                    retryable=False,
                )
            ],
        )

    if effective == SensitivityLevel.SENSITIVE and request.masking_mode != MaskingMode.PII_MASKED:
        raise ApdContractError(
            ErrorCode.POLICY_EGRESS_DENIED,
            "External model egress for SENSITIVE data requires masking_mode=PII_MASKED",
            errors=[
                ErrorItem(
                    scope=ErrorScope.TASK,
                    ref_id=request.task_id,
                    code=ErrorCode.POLICY_EGRESS_DENIED,
                    retryable=False,
                )
            ],
        )

    for forbidden_key in _FORBIDDEN_PAYLOAD_KEYS:
        if forbidden_key in request.payload:
            raise ApdContractError(
                ErrorCode.POLICY_EGRESS_DENIED,
                f"Forbidden payload key {forbidden_key!r} cannot leave the internal boundary",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.TASK,
                        ref_id=request.task_id,
                        code=ErrorCode.POLICY_EGRESS_DENIED,
                        retryable=False,
                    )
                ],
            )

    if effective == SensitivityLevel.SENSITIVE:
        if request.purpose == ModelPurpose.EXTRACT:
            payload_paths = _extract_field_paths_from_payload(request.payload)
            disallowed = payload_paths - WHITELIST_EXTRACT_FIELDS
            if disallowed:
                raise ApdContractError(
                    ErrorCode.POLICY_EGRESS_DENIED,
                    "Non-whitelisted field_paths cannot be sent externally for SENSITIVE inputs",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.TASK,
                            ref_id=request.task_id,
                            code=ErrorCode.POLICY_EGRESS_DENIED,
                            retryable=False,
                            field_path=sorted(disallowed)[0],
                        )
                    ],
                )

        for text in _iter_strings(request.payload):
            if scan_credentials(text).has_credentials or scan_residual_pii(text):
                raise ApdContractError(
                    ErrorCode.POLICY_EGRESS_DENIED,
                    "Residual PII or credentials detected in SENSITIVE external model payload",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.TASK,
                            ref_id=request.task_id,
                            code=ErrorCode.POLICY_EGRESS_DENIED,
                            retryable=False,
                        )
                    ],
                )


def enforce_eval_judge_egress(
    sensitivity_level: SensitivityLevel | None,
    *,
    allow_external_judge: bool,
    ref_id: str,
) -> None:
    """Block external LLM-as-a-Judge invocation on SENSITIVE or unknown-sensitivity data."""
    effective = resolve_effective_sensitivity(sensitivity_level)
    if allow_external_judge and effective == SensitivityLevel.SENSITIVE:
        raise ApdContractError(
            ErrorCode.POLICY_EGRESS_DENIED,
            "External LLM-as-a-Judge is forbidden for SENSITIVE evaluation data",
            errors=[
                ErrorItem(
                    scope=ErrorScope.TASK,
                    ref_id=ref_id,
                    code=ErrorCode.POLICY_EGRESS_DENIED,
                    retryable=False,
                )
            ],
        )


__all__ = [
    "WHITELIST_EXTRACT_FIELDS",
    "enforce_eval_judge_egress",
    "enforce_model_egress",
    "enforce_parse_egress",
    "resolve_effective_sensitivity",
]
