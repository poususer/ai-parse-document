"""Tests for ModelGateway: zero-PII egress, Redis expiry, Judge block, prompts, strict JSON."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy.orm import Session, sessionmaker

from apd.contracts import (
    ApdContractError,
    ErrorCode,
    MaskingMode,
    ModelBudget,
    ModelPurpose,
    ModelRequest,
    SensitivityLevel,
    SourceRef,
)
from apd.gateway import (
    CallableModelTransport,
    GovernedModelGateway,
    HttpModelTransport,
    InMemoryModelCallRecorder,
    InMemoryPromptRegistry,
    PostgresPromptRegistry,
    PromptDefinition,
)
from apd.policy import MaskingItemInput, PiiMasker, RedisEncryptedMaskStore
from apd.storage import RedisCoordinationStore


def _source_ref(
    *,
    doc_id: str = "doc-gw-1",
    sha256: str = "a" * 64,
    sensitivity: SensitivityLevel = SensitivityLevel.SENSITIVE,
    company_id: str | None = "comp-gw-1",
) -> SourceRef:
    return SourceRef(
        object_id=f"obj-{doc_id}",
        version_id="v1",
        sha256=sha256,
        media_type="application/pdf",
        sensitivity_level=sensitivity,
        doc_id=doc_id,
        batch_id="batch-gw-1",
        company_id=company_id,
    )


def _extract_schema() -> dict[str, Any]:
    return InMemoryPromptRegistry(load_defaults=True).get(
        ModelPurpose.EXTRACT, "extract@1"
    ).output_schema


def test_sensitive_outbound_payload_has_zero_raw_pii_and_restores_locally(
    redis_store: RedisCoordinationStore,
) -> None:
    captured_wire_bodies: list[dict[str, Any]] = []

    def _mock_http_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_wire_bodies.append(body)
        # Ensure zero raw PII or persistent IDs appear anywhere on the wire!
        wire_text = json.dumps(body)
        assert "SYNTHETIC ACME LOGISTICS LLC" not in wire_text
        assert "12-3456789" not in wire_text
        assert "doc-gw-1" not in wire_text
        assert "el-gw-1" not in wire_text

        masked_items = body["prompt"]["sections"][4]["payload"]["masked_items"]
        fields_out = [
            {
                "field_path": item["field_path"],
                "value": item["placeholder"],
                "value_source_tier": "DOCUMENT_EXTRACTED",
                "evidence": [
                    {
                        "doc_id": item["doc_alias"],
                        "page": item["page"],
                        "element_id": item["element_alias"],
                        "evidence_snippet": item["snippet_placeholder"],
                    }
                ],
                "reason": None,
            }
            for item in masked_items
        ]
        return httpx.Response(
            200,
            json={
                "raw_text": json.dumps({"fields": fields_out}),
                "model_name": "isolated-mock-llm",
                "model_revision": "mock-rev-1",
                "input_tokens": 120,
                "output_tokens": 45,
                "cost": "0.000250",
                "currency": "USD",
            },
        )

    http_client = httpx.Client(transport=httpx.MockTransport(_mock_http_handler))
    transport = HttpModelTransport("http://isolated-gateway.local", client=http_client)
    mask_store = RedisEncryptedMaskStore(redis_store._client)
    masker = PiiMasker(store=mask_store)
    recorder = InMemoryModelCallRecorder()
    gw = GovernedModelGateway(
        transport,
        pii_masker=masker,
        call_recorder=recorder,
        is_external_provider=True,
    )

    sha = "b" * 64
    ref = _source_ref(doc_id="doc-gw-1", sha256=sha, sensitivity=SensitivityLevel.SENSITIVE)
    req = ModelRequest(
        task_id="task-pii-1",
        purpose=ModelPurpose.EXTRACT,
        source_refs=[ref],
        sensitivity_level=SensitivityLevel.SENSITIVE,
        prompt_version="extract@1",
        model_alias="ext-extract",
        output_schema=_extract_schema(),
        payload={
            "expected_field_paths": ["company.legal_name", "company.ein"],
            "masking_items": [
                MaskingItemInput(
                    field_path="company.legal_name",
                    value="SYNTHETIC ACME LOGISTICS LLC",
                    doc_id="doc-gw-1",
                    page=1,
                    element_id="el-gw-1",
                    span_start=0,
                    span_end=28,
                    source_sha256=sha,
                    evidence_snippet="Legal Name: SYNTHETIC ACME LOGISTICS LLC",
                ).model_dump(),
                MaskingItemInput(
                    field_path="company.ein",
                    value="12-3456789",
                    doc_id="doc-gw-1",
                    page=1,
                    element_id="el-gw-2",
                    span_start=30,
                    span_end=40,
                    source_sha256=sha,
                    evidence_snippet="EIN: 12-3456789",
                ).model_dump(),
            ],
        },
        budget=ModelBudget(max_input_tokens=4096, max_output_tokens=1024),
        masking_mode=MaskingMode.PII_MASKED,
        allow_external_egress=True,
    )

    res = gw.invoke(req)
    assert len(captured_wire_bodies) == 1
    assert res.masking_mode == MaskingMode.PII_MASKED
    by_path = {c.field_path: c for c in res.candidates}
    assert by_path["company.legal_name"].value == "SYNTHETIC ACME LOGISTICS LLC"
    assert by_path["company.legal_name"].evidence[0].doc_id == "doc-gw-1"
    assert by_path["company.ein"].value == "12-3456789"
    # Mask key is consumed & deleted from Redis immediately after restoration
    assert not mask_store.has_key(res.call_id)
    # Recorded call trace contains masked payload only (no plaintext PII)
    calls = recorder.list_calls("task-pii-1")
    assert len(calls) == 1
    assert "SYNTHETIC ACME LOGISTICS LLC" not in json.dumps(calls[0].outbound_payload_masked)
    assert "12-3456789" not in (calls[0].raw_output_masked or "")


def test_redis_mapping_expired_during_call_refuses_restoration(
    redis_store: RedisCoordinationStore,
) -> None:
    clock = [datetime(2026, 12, 12, 12, 0, tzinfo=UTC)]
    mask_store = RedisEncryptedMaskStore(redis_store._client, now_fn=lambda: clock[0])
    masker = PiiMasker(store=mask_store, now_fn=lambda: clock[0])

    def _expiring_transport(req_view: dict[str, Any]) -> str:
        call_id = req_view["call_id"]
        # Simulate Redis key expiration / clock overrun before response returns
        redis_store._client.delete(f"apd:v1:mask:{call_id}")
        clock[0] = clock[0] + timedelta(minutes=11)
        masked_items = req_view["prompt"]["sections"][4]["payload"]["masked_items"]
        it = masked_items[0]
        return json.dumps(
            {
                "fields": [
                    {
                        "field_path": it["field_path"],
                        "value": it["placeholder"],
                        "value_source_tier": "DOCUMENT_EXTRACTED",
                        "evidence": [
                            {
                                "doc_id": it["doc_alias"],
                                "page": it["page"],
                                "element_id": it["element_alias"],
                                "evidence_snippet": it["snippet_placeholder"],
                            }
                        ],
                        "reason": None,
                    }
                ]
            }
        )

    gw = GovernedModelGateway(
        CallableModelTransport(_expiring_transport),
        pii_masker=masker,
        is_external_provider=True,
    )
    sha = "c" * 64
    req = ModelRequest(
        task_id="task-expired-mask",
        purpose=ModelPurpose.EXTRACT,
        source_refs=[_source_ref(sha256=sha)],
        sensitivity_level=SensitivityLevel.SENSITIVE,
        prompt_version="extract@1",
        model_alias="ext-extract",
        output_schema=_extract_schema(),
        payload={
            "masking_items": [
                MaskingItemInput(
                    field_path="company.ein",
                    value="99-8877665",
                    doc_id="doc-gw-1",
                    page=1,
                    element_id="el-1",
                    span_start=0,
                    span_end=10,
                    source_sha256=sha,
                    evidence_snippet="EIN: 99-8877665",
                ).model_dump()
            ]
        },
        budget=ModelBudget(max_input_tokens=4096, max_output_tokens=1024),
        masking_mode=MaskingMode.PII_MASKED,
        allow_external_egress=True,
    )

    with pytest.raises(ApdContractError) as exc_info:
        gw.invoke(req)
    assert exc_info.value.code == ErrorCode.POLICY_EGRESS_DENIED


def test_sensitive_external_judge_is_strictly_blocked() -> None:
    transport_calls = 0

    def _never_called(_req: dict[str, Any]) -> str:
        nonlocal transport_calls
        transport_calls += 1
        return "{}"

    recorder = InMemoryModelCallRecorder()
    gw = GovernedModelGateway(
        CallableModelTransport(_never_called),
        call_recorder=recorder,
        is_external_provider=True,
    )
    judge_schema = InMemoryPromptRegistry(load_defaults=True).get(
        ModelPurpose.JUDGE, "judge@1"
    ).output_schema
    sens_ref = _source_ref(sensitivity=SensitivityLevel.SENSITIVE)
    # Construct via model_construct to bypass Pydantic and verify gateway runtime enforcement
    bad_judge_req = ModelRequest.model_construct(
        call_id="call-judge-block",
        task_id="task-judge-sens",
        purpose=ModelPurpose.JUDGE,
        source_refs=[sens_ref],
        sensitivity_level=SensitivityLevel.SENSITIVE,
        prompt_version="judge@1",
        model_alias="ext-judge",
        output_schema=judge_schema,
        payload={"candidate_output": {"placeholder": "<<PH_1>>"}},
        budget=ModelBudget(max_input_tokens=2048, max_output_tokens=512),
        masking_mode=MaskingMode.PII_MASKED,
        allow_external_egress=True,
        temperature=0.0,
    )

    with pytest.raises(ApdContractError) as exc_info:
        gw.invoke(bad_judge_req)
    assert exc_info.value.code == ErrorCode.POLICY_EGRESS_DENIED
    assert transport_calls == 0
    denials = recorder.list_calls("task-judge-sens")
    assert len(denials) == 1
    assert denials[0].error_code == ErrorCode.POLICY_EGRESS_DENIED

    # NON_SENSITIVE Judge succeeds
    non_sens_gw = GovernedModelGateway(
        CallableModelTransport(
            lambda _r: json.dumps(
                {
                    "faithfulness": 4,
                    "coverage": 3,
                    "conflict_handling": 4,
                    "clarity": 4,
                    "deductions": [],
                }
            )
        ),
        is_external_provider=True,
    )
    ok_res = non_sens_gw.invoke(
        ModelRequest(
            task_id="task-judge-ok",
            purpose=ModelPurpose.JUDGE,
            source_refs=[_source_ref(sensitivity=SensitivityLevel.NON_SENSITIVE)],
            sensitivity_level=SensitivityLevel.NON_SENSITIVE,
            prompt_version="judge@1",
            model_alias="ext-judge",
            output_schema=judge_schema,
            payload={"rubric": "standard"},
            budget=ModelBudget(max_input_tokens=2048, max_output_tokens=512),
            masking_mode=MaskingMode.NONE,
            allow_external_egress=True,
        )
    )
    assert ok_res.structured_output["faithfulness"] == 4


def test_prompt_registry_immutability_and_strict_json_schema_single_retry(
    pg_session_factory: sessionmaker[Session],
) -> None:
    pg_reg = PostgresPromptRegistry(pg_session_factory)
    ver = f"extract-test@{uuid.uuid4().hex[:8]}"
    prompt_v1 = PromptDefinition(
        purpose=ModelPurpose.EXTRACT,
        prompt_version=ver,
        system_text="Extract facts strictly.",
        output_schema=_extract_schema(),
    )
    registered = pg_reg.register(prompt_v1, publish=True)
    assert registered.published_at is not None

    # Mutating a published prompt version must be rejected with REQ_VERSION_CONFLICT
    mutated = PromptDefinition(
        purpose=ModelPurpose.EXTRACT,
        prompt_version=ver,
        system_text="Changed system prompt text.",
        output_schema=_extract_schema(),
    )
    with pytest.raises(ApdContractError) as exc_conflict:
        pg_reg.register(mutated, publish=True)
    assert exc_conflict.value.code == ErrorCode.REQ_VERSION_CONFLICT

    # Unregistered prompt version rejected
    mem_reg = InMemoryPromptRegistry(load_defaults=True)
    gw_missing_prompt = GovernedModelGateway(
        CallableModelTransport(lambda _r: "{}"),
        prompt_registry=mem_reg,
    )
    with pytest.raises(ApdContractError) as exc_missing:
        gw_missing_prompt.invoke(
            ModelRequest(
                task_id="task-no-prompt",
                purpose=ModelPurpose.EXTRACT,
                source_refs=[_source_ref(sensitivity=SensitivityLevel.NON_SENSITIVE)],
                sensitivity_level=SensitivityLevel.NON_SENSITIVE,
                prompt_version="nonexistent@99",
                model_alias="local",
                output_schema=_extract_schema(),
                budget=ModelBudget(max_input_tokens=2048, max_output_tokens=512),
            )
        )
    assert exc_missing.value.code == ErrorCode.RESOURCE_NOT_FOUND

    # Strict schema failure -> single repair retry succeeds, saving both attempts
    attempts_seen: list[dict[str, Any]] = []

    def _repairing_transport(req_view: dict[str, Any]) -> str:
        attempts_seen.append(req_view)
        if len(attempts_seen) == 1:
            # Attempt 1 violates schema (markdown fence + unknown key)
            return '```json\n{"fields": [], "extra_bad": 1}\n```'
        # Attempt 2 receives repair_feedback and returns valid strict JSON
        assert "repair_feedback" in req_view["prompt"]
        return json.dumps(
            {
                "fields": [
                    {
                        "field_path": "company.legal_name",
                        "value": None,
                        "value_source_tier": "ABSTAIN_NULL",
                        "evidence": [],
                        "reason": "NO_CURRENT_EVIDENCE",
                    }
                ]
            }
        )

    recorder = InMemoryModelCallRecorder()
    gw_repair = GovernedModelGateway(
        CallableModelTransport(_repairing_transport),
        prompt_registry=mem_reg,
        call_recorder=recorder,
        max_page_by_doc={"doc-gw-1": 2},
    )
    res_repair = gw_repair.invoke(
        ModelRequest(
            task_id="task-repair-1",
            purpose=ModelPurpose.EXTRACT,
            source_refs=[_source_ref(sensitivity=SensitivityLevel.NON_SENSITIVE)],
            sensitivity_level=SensitivityLevel.NON_SENSITIVE,
            prompt_version="extract@1",
            model_alias="local",
            output_schema=_extract_schema(),
            payload={"expected_field_paths": ["company.legal_name"]},
            budget=ModelBudget(max_input_tokens=4096, max_output_tokens=1024),
        )
    )
    assert res_repair.attempt == 2
    recorded = recorder.list_calls("task-repair-1")
    assert [c.attempt for c in recorded] == [1, 2]
    assert recorded[0].error_code == ErrorCode.MODEL_SCHEMA_INVALID
    assert recorded[1].error_code is None

    # Unauthorized evidence page (> max_page_by_doc) or duplicate JSON keys rejected after 1 retry
    bad_attempts = 0

    def _always_bad_transport(_req: dict[str, Any]) -> str:
        nonlocal bad_attempts
        bad_attempts += 1
        if bad_attempts == 1:
            return '{"fields": [], "fields": []}'  # duplicate key
        return json.dumps(
            {
                "fields": [
                    {
                        "field_path": "company.legal_name",
                        "value": "SYNTHETIC CO",
                        "value_source_tier": "DOCUMENT_EXTRACTED",
                        "evidence": [
                            {
                                "doc_id": "doc-gw-1",
                                "page": 99,  # exceeds max_page_by_doc=2!
                                "evidence_snippet": "SYNTHETIC CO",
                            }
                        ],
                        "reason": None,
                    }
                ]
            }
        )

    gw_bad = GovernedModelGateway(
        CallableModelTransport(_always_bad_transport),
        prompt_registry=mem_reg,
        max_page_by_doc={"doc-gw-1": 2},
    )
    with pytest.raises(ApdContractError) as exc_bad_schema:
        gw_bad.invoke(
            ModelRequest(
                task_id="task-bad-schema",
                purpose=ModelPurpose.EXTRACT,
                source_refs=[_source_ref(sensitivity=SensitivityLevel.NON_SENSITIVE)],
                sensitivity_level=SensitivityLevel.NON_SENSITIVE,
                prompt_version="extract@1",
                model_alias="local",
                output_schema=_extract_schema(),
                payload={"expected_field_paths": ["company.legal_name"]},
                budget=ModelBudget(max_input_tokens=4096, max_output_tokens=1024),
            )
        )
    assert exc_bad_schema.value.code == ErrorCode.MODEL_SCHEMA_INVALID
    assert bad_attempts == 2


def test_budget_and_circuit_breaker_enforcement(
    redis_store: RedisCoordinationStore,
) -> None:
    provider = f"mock-provider-{uuid.uuid4().hex[:6]}"
    gw = GovernedModelGateway(
        CallableModelTransport(lambda _r: "{}"),
        redis_store=redis_store,
        provider_name=provider,
    )
    # Input token budget exceeded
    with pytest.raises(ApdContractError) as exc_budget:
        gw.invoke(
            ModelRequest(
                task_id="task-budget",
                purpose=ModelPurpose.EXTRACT,
                source_refs=[_source_ref(sensitivity=SensitivityLevel.NON_SENSITIVE)],
                sensitivity_level=SensitivityLevel.NON_SENSITIVE,
                prompt_version="extract@1",
                model_alias="local",
                output_schema=_extract_schema(),
                payload={"text": "x" * 2000},
                budget=ModelBudget(
                    max_input_tokens=10,
                    max_output_tokens=100,
                    max_cost=Decimal("0.010000"),
                ),
            )
        )
    assert exc_budget.value.code == ErrorCode.EVAL_BUDGET_EXCEEDED

    # Open circuit breaker in Redis blocks call immediately
    for _ in range(5):
        redis_store.record_circuit_failure(provider, threshold=5)
    with pytest.raises(ApdContractError) as exc_circuit:
        gw.invoke(
            ModelRequest(
                task_id="task-circuit",
                purpose=ModelPurpose.EXTRACT,
                source_refs=[_source_ref(sensitivity=SensitivityLevel.NON_SENSITIVE)],
                sensitivity_level=SensitivityLevel.NON_SENSITIVE,
                prompt_version="extract@1",
                model_alias="local",
                output_schema=_extract_schema(),
                budget=ModelBudget(max_input_tokens=4096, max_output_tokens=512),
            )
        )
    assert exc_circuit.value.code == ErrorCode.UPSTREAM_CIRCUIT_OPEN
