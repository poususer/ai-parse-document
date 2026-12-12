"""Unit tests for zero-egress guards on sensitive parsing, models, and external Judge."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from apd.contracts import (
    ApdContractError,
    ErrorCode,
    MaskingMode,
    ModelBudget,
    ModelPurpose,
    ModelRequest,
    ParseRequest,
    ParseRoute,
    SensitivityLevel,
    SourceRef,
)
from apd.policy import (
    enforce_eval_judge_egress,
    enforce_model_egress,
    enforce_parse_egress,
    redact_credentials,
    scan_credentials,
)


def test_sensitive_parse_external_route_strictly_denied(
    synthetic_source_ref_factory: Callable[..., SourceRef],
) -> None:
    sensitive_ref = synthetic_source_ref_factory(sensitivity_level=SensitivityLevel.SENSITIVE)
    req_external = ParseRequest(
        doc_id="doc-sens-1",
        source_ref=sensitive_ref,
        route=ParseRoute.EXTERNAL,
        parser_version="external-api@1",
    )

    with pytest.raises(ApdContractError) as exc_info:
        enforce_parse_egress(req_external)
    assert exc_info.value.code == ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE
    assert exc_info.value.http_status == 403

    # Even if declared NON_SENSITIVE, extra context sensitivity=SENSITIVE blocks external parse
    non_sens_ref = synthetic_source_ref_factory(sensitivity_level=SensitivityLevel.NON_SENSITIVE)
    req_mixed = ParseRequest(
        doc_id="doc-mixed-1",
        source_ref=non_sens_ref,
        route=ParseRoute.EXTERNAL,
        parser_version="external-api@1",
    )
    with pytest.raises(ApdContractError) as exc_mixed:
        enforce_parse_egress(
            req_mixed,
            extra_sensitivity_levels=[SensitivityLevel.SENSITIVE],
        )
    assert exc_mixed.value.code == ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE

    # Local route is permitted for SENSITIVE
    req_local = ParseRequest(
        doc_id="doc-sens-local",
        source_ref=sensitive_ref,
        route=ParseRoute.LOCAL,
        parser_version="local-cpu@1",
    )
    enforce_parse_egress(req_local)

    # Non-sensitive external route with pre-flight credential detection is blocked
    with pytest.raises(ApdContractError) as exc_cred:
        enforce_parse_egress(
            req_mixed,
            raw_text_preview="contact@example.invalid----syntheticSecret99----",
        )
    assert exc_cred.value.code == ErrorCode.POLICY_EGRESS_DENIED


def test_sensitive_external_judge_and_unmasked_egress_denied(
    synthetic_source_ref_factory: Callable[..., SourceRef],
) -> None:
    sens_ref = synthetic_source_ref_factory(sensitivity_level=SensitivityLevel.SENSITIVE)
    budget = ModelBudget(max_input_tokens=4000, max_output_tokens=1000)

    # Bypass contract validator via model_construct to verify runtime egress guard catches it too
    judge_req = ModelRequest.model_construct(
        call_id="call-judge-1",
        task_id="task-1",
        purpose=ModelPurpose.JUDGE,
        source_refs=[sens_ref],
        sensitivity_level=SensitivityLevel.SENSITIVE,
        prompt_version="judge@1",
        model_alias="judge-external",
        output_schema={"type": "object"},
        payload={"prompt": "evaluate"},
        budget=budget,
        masking_mode=MaskingMode.PII_MASKED,
        allow_external_egress=True,
        temperature=0.0,
    )
    with pytest.raises(ApdContractError) as exc_judge:
        enforce_model_egress(judge_req)
    assert exc_judge.value.code == ErrorCode.POLICY_EGRESS_DENIED

    with pytest.raises(ApdContractError) as exc_eval_judge:
        enforce_eval_judge_egress(
            SensitivityLevel.SENSITIVE,
            allow_external_judge=True,
            ref_id="eval-1",
        )
    assert exc_eval_judge.value.code == ErrorCode.POLICY_EGRESS_DENIED

    # Disallowed field_path in SENSITIVE EXTRACT payload must be blocked
    non_whitelist_req = ModelRequest(
        task_id="task-2",
        purpose=ModelPurpose.EXTRACT,
        source_refs=[sens_ref],
        sensitivity_level=SensitivityLevel.SENSITIVE,
        prompt_version="extract@1",
        model_alias="ext-model",
        output_schema={"type": "object"},
        payload={
            "candidates": [
                {"field_path": "people.owner.ssn", "placeholder": "<<PH_abcd1234>>"}
            ]
        },
        budget=budget,
        masking_mode=MaskingMode.PII_MASKED,
        allow_external_egress=True,
    )
    with pytest.raises(ApdContractError) as exc_wl:
        enforce_model_egress(non_whitelist_req)
    assert exc_wl.value.code == ErrorCode.POLICY_EGRESS_DENIED

    # Residual unmasked PII (EIN) in SENSITIVE payload must be blocked
    residual_pii_req = ModelRequest(
        task_id="task-3",
        purpose=ModelPurpose.EXTRACT,
        source_refs=[sens_ref],
        sensitivity_level=SensitivityLevel.SENSITIVE,
        prompt_version="extract@1",
        model_alias="ext-model",
        output_schema={"type": "object"},
        payload={
            "candidates": [
                {"field_path": "company.ein", "placeholder": "00-0000001"}
            ]
        },
        budget=budget,
        masking_mode=MaskingMode.PII_MASKED,
        allow_external_egress=True,
    )
    with pytest.raises(ApdContractError) as exc_pii:
        enforce_model_egress(residual_pii_req)
    assert exc_pii.value.code == ErrorCode.POLICY_EGRESS_DENIED

    # Whitelisted masked SENSITIVE EXTRACT payload is allowed
    safe_req = ModelRequest(
        task_id="task-4",
        purpose=ModelPurpose.EXTRACT,
        source_refs=[sens_ref],
        sensitivity_level=SensitivityLevel.SENSITIVE,
        prompt_version="extract@1",
        model_alias="ext-model",
        output_schema={"type": "object"},
        payload={
            "candidates": [
                {"field_path": "company.legal_name", "placeholder": "<<PH_9f1a2b3c4d5e6f70>>"}
            ]
        },
        budget=budget,
        masking_mode=MaskingMode.PII_MASKED,
        allow_external_egress=True,
    )
    enforce_model_egress(safe_req)

    # NON_SENSITIVE Judge is allowed
    non_sens_ref = synthetic_source_ref_factory(sensitivity_level=SensitivityLevel.NON_SENSITIVE)
    non_sens_judge = ModelRequest(
        task_id="task-5",
        purpose=ModelPurpose.JUDGE,
        source_refs=[non_sens_ref],
        sensitivity_level=SensitivityLevel.NON_SENSITIVE,
        prompt_version="judge@1",
        model_alias="judge-external",
        output_schema={"type": "object"},
        payload={"rubric": "faithfulness"},
        budget=budget,
        masking_mode=MaskingMode.NONE,
        allow_external_egress=True,
    )
    enforce_model_egress(non_sens_judge)
    enforce_eval_judge_egress(
        SensitivityLevel.NON_SENSITIVE,
        allow_external_judge=True,
        ref_id="eval-2",
    )


def test_credential_redaction_emits_desensitized_event() -> None:
    raw_text = "Email: user@example.invalid----placeholderpw----\nPhone: +1-555-0100"
    assert scan_credentials(raw_text).has_credentials
    cleaned, event = redact_credentials(raw_text, doc_id="doc-cred-1", page=1)
    assert event is not None
    assert event.redaction_count == 1
    assert event.doc_id == "doc-cred-1"
    assert "placeholderpw" not in cleaned
    assert not scan_credentials(cleaned).has_credentials
