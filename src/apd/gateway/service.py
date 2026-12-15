"""Governed ModelGateway implementation with PII masking, budgets, and call tracing."""

from __future__ import annotations

import hashlib
import json
import secrets
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Protocol, runtime_checkable

from pydantic import Field
from sqlalchemy.orm import Session, sessionmaker

from apd.contracts import (
    ApdContractError,
    ConflictDecision,
    ConflictResolutionDecision,
    ContractModel,
    CurrencyCode,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    EvidenceRef,
    ExtractedFieldCandidate,
    MaskingMode,
    ModelPurpose,
    ModelRequest,
    ModelResult,
    ModelUsage,
    SensitivityLevel,
    ValueSourceTier,
)
from apd.gateway.prompts import (
    InMemoryPromptRegistry,
    PromptDefinition,
    PromptRegistry,
    assemble_structured_prompt,
)
from apd.gateway.schema import ModelSchemaValidationError, parse_and_validate_model_output
from apd.gateway.transport import ModelTransport, ModelTransportResponse
from apd.policy import (
    WHITELIST_EXTRACT_FIELDS,
    MaskedOutboundBundle,
    MaskingItemInput,
    OutboundResponseItem,
    PiiMasker,
    enforce_model_egress,
    resolve_effective_sensitivity,
    scan_credentials,
    scan_residual_pii,
)
from apd.storage.crypto import hex_to_bytes32
from apd.storage.db import session_scope
from apd.storage.models import ModelCallModel
from apd.storage.redis_store import RedisCoordinationStore


class ModelCallRecord(ContractModel):
    """Desensitized trace record matching `model_calls` semantics (Data design §3.6)."""

    call_id: str
    task_id: str
    purpose: ModelPurpose
    prompt_id: str | None = None
    prompt_version: str
    parser_version: str
    model_name: str
    model_revision: str
    attempt: int = Field(ge=1)
    input_hash: str
    output_hash: str | None = None
    masking_mode: MaskingMode
    input_tokens: int | None = None
    output_tokens: int | None = None
    duration_ms: int = Field(ge=0)
    cost: Decimal = Decimal("0.000000")
    currency: CurrencyCode = "USD"
    error_code: ErrorCode | None = None
    outbound_payload_masked: dict[str, Any] = Field(default_factory=dict)
    raw_output_masked: str | None = None
    parameters: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


@runtime_checkable
class ModelCallRecorder(Protocol):
    """Port for persisting desensitized model call traces and metrics."""

    def record(self, entry: ModelCallRecord) -> None:
        """Persist a single model call attempt record."""
        ...

    def list_calls(self, task_id: str | None = None) -> list[ModelCallRecord]:
        """Return recorded model call attempts optionally filtered by task_id."""
        ...


class InMemoryModelCallRecorder:
    """In-memory ModelCallRecorder for unit tests and local evaluation."""

    def __init__(self) -> None:
        self._records: list[ModelCallRecord] = []

    def record(self, entry: ModelCallRecord) -> None:
        self._records.append(entry)

    def list_calls(self, task_id: str | None = None) -> list[ModelCallRecord]:
        if task_id is None:
            return list(self._records)
        return [r for r in self._records if r.task_id == task_id]


class PostgresModelCallRecorder:
    """PostgreSQL `model_calls` recorder (stores masked I/O digests & metrics only)."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        resolve_object_ids: Callable[
            [ModelCallRecord], tuple[uuid.UUID, uuid.UUID | None]
        ]
        | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._resolve_object_ids = resolve_object_ids
        self._memory_fallback: list[ModelCallRecord] = []

    def record(self, entry: ModelCallRecord) -> None:
        self._memory_fallback.append(entry)
        if self._resolve_object_ids is None or entry.prompt_id is None:
            return
        try:
            task_uuid = uuid.UUID(entry.task_id)
            prompt_uuid = uuid.UUID(entry.prompt_id)
        except ValueError:
            return
        input_obj_id, output_obj_id = self._resolve_object_ids(entry)
        with session_scope(self._session_factory) as session:
            session.add(
                ModelCallModel(
                    task_id=task_uuid,
                    purpose=entry.purpose.value,
                    prompt_id=prompt_uuid,
                    parser_version=entry.parser_version,
                    model_name=entry.model_name,
                    model_revision=entry.model_revision,
                    attempt=entry.attempt,
                    input_object_id=input_obj_id,
                    output_object_id=output_obj_id,
                    input_hash=hex_to_bytes32(entry.input_hash),
                    output_hash=(
                        hex_to_bytes32(entry.output_hash) if entry.output_hash else None
                    ),
                    masking_mode=entry.masking_mode.value,
                    input_tokens=entry.input_tokens,
                    output_tokens=entry.output_tokens,
                    duration_ms=entry.duration_ms,
                    cost=entry.cost,
                    currency=entry.currency,
                    error_code=entry.error_code.value if entry.error_code else None,
                    parameters=entry.parameters,
                )
            )

    def list_calls(self, task_id: str | None = None) -> list[ModelCallRecord]:
        if task_id is None:
            return list(self._memory_fallback)
        return [r for r in self._memory_fallback if r.task_id == task_id]


def _sha256_json(data: Any) -> str:
    encoded = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


def _estimate_tokens(data: Any) -> int:
    serialized = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return max(1, (len(serialized) + 3) // 4)


def _extract_masking_items(
    request: ModelRequest,
) -> tuple[list[MaskingItemInput], dict[str, Any]]:
    """Build MaskingItemInput list from explicit masking_items or raw candidate dicts."""
    payload = dict(request.payload)
    raw_masking_items = payload.pop("masking_items", None)
    if isinstance(raw_masking_items, list) and raw_masking_items:
        items = [
            it if isinstance(it, MaskingItemInput) else MaskingItemInput.model_validate(it)
            for it in raw_masking_items
        ]
        return items, payload

    raw_candidates = payload.get("candidates")
    if not isinstance(raw_candidates, list):
        return [], payload

    source_sha_by_doc = {
        ref.doc_id: ref.sha256 for ref in request.source_refs if ref.doc_id is not None
    }
    default_sha = request.source_refs[0].sha256
    items_out: list[MaskingItemInput] = []
    for idx, cand in enumerate(raw_candidates, start=1):
        if not isinstance(cand, dict):
            continue
        # Already masked placeholder candidate (e.g., OPT_1 / <<PH_...>>)
        if "placeholder" in cand and "value" not in cand and "raw_value" not in cand:
            continue
        raw_val = cand.get("value", cand.get("normalized_value", cand.get("raw_value")))
        if raw_val is None:
            continue
        f_path = str(cand.get("field_path") or payload.get("field_path") or "")
        if not f_path:
            continue
        doc_id = str(cand.get("doc_id") or request.source_refs[0].doc_id or "doc-1")
        page = int(cand.get("page") or 1)
        element_id = str(cand.get("element_id") or f"el-{idx}")
        snippet = cand.get("evidence_snippet")
        sha = str(cand.get("source_sha256") or source_sha_by_doc.get(doc_id, default_sha))
        span_start = int(cand.get("span_start") or 0)
        val_str = str(raw_val)
        span_end = int(cand.get("span_end") or (span_start + len(val_str)))
        items_out.append(
            MaskingItemInput(
                field_path=f_path,
                value=val_str,
                doc_id=doc_id,
                page=page,
                element_id=element_id,
                span_start=span_start,
                span_end=span_end,
                source_sha256=sha,
                evidence_snippet=str(snippet) if snippet is not None else None,
            )
        )
    if items_out:
        payload.pop("candidates", None)
    return items_out, payload


def _build_outbound_from_bundle(
    base_payload: dict[str, Any],
    bundle: MaskedOutboundBundle,
) -> dict[str, Any]:
    """Construct a zero-PII outbound payload containing only call-scoped placeholders."""
    outbound = dict(base_payload)
    outbound.pop("mask_binding", None)
    outbound["masked_items"] = [
        {
            "field_path": it.field_path,
            "placeholder": it.placeholder,
            "doc_alias": it.doc_alias,
            "page": it.page,
            "element_alias": it.element_alias,
            "snippet_placeholder": it.snippet_placeholder,
        }
        for it in bundle.items
    ]
    return outbound


def _collect_response_placeholders(
    parsed_output: dict[str, Any],
    bundle: MaskedOutboundBundle,
) -> list[OutboundResponseItem]:
    """Map model output placeholder references back to OutboundResponseItem for restoration."""
    by_placeholder = {item.placeholder: item for item in bundle.items}
    by_snippet_ph = {
        item.snippet_placeholder: item
        for item in bundle.items
        if item.snippet_placeholder is not None
    }
    collected: list[OutboundResponseItem] = []

    fields = parsed_output.get("fields")
    if isinstance(fields, list):
        for entry in fields:
            if not isinstance(entry, dict):
                continue
            if entry.get("value_source_tier") == ValueSourceTier.ABSTAIN_NULL.value:
                continue
            val = entry.get("value")
            if not isinstance(val, str):
                continue
            f_path = str(entry.get("field_path") or "")
            ev_list = entry.get("evidence") or []
            first_ev = ev_list[0] if isinstance(ev_list, list) and ev_list else {}
            doc_alias = str(first_ev.get("doc_id") or "")
            page = int(first_ev.get("page") or 1)
            elem_alias = str(first_ev.get("element_id") or "")
            snip_ph = first_ev.get("evidence_snippet")
            if not doc_alias and val in by_placeholder:
                doc_alias = by_placeholder[val].doc_alias
            if not elem_alias and val in by_placeholder:
                elem_alias = by_placeholder[val].element_alias
            if snip_ph is None and val in by_placeholder:
                snip_ph = by_placeholder[val].snippet_placeholder
            collected.append(
                OutboundResponseItem(
                    field_path=f_path,
                    placeholder=val,
                    doc_alias=doc_alias or "doc_missing",
                    page=page,
                    element_alias=elem_alias or "el_missing",
                    snippet_placeholder=str(snip_ph) if snip_ph is not None else None,
                )
            )
    elif "selected_placeholder" in parsed_output:
        ph = str(parsed_output["selected_placeholder"])
        matched = by_placeholder.get(ph)
        f_path = str(
            parsed_output.get("field_path")
            or (matched.field_path if matched else "unknown.field")
        )
        collected.append(
            OutboundResponseItem(
                field_path=f_path,
                placeholder=ph,
                doc_alias=matched.doc_alias if matched else "doc_missing",
                page=matched.page if matched else 1,
                element_alias=matched.element_alias if matched else "el_missing",
                snippet_placeholder=matched.snippet_placeholder if matched else None,
            )
        )
    elif by_snippet_ph:
        # Fallback scan if response returned masked snippet directly
        for item in bundle.items:
            collected.append(
                OutboundResponseItem(
                    field_path=item.field_path,
                    placeholder=item.placeholder,
                    doc_alias=item.doc_alias,
                    page=item.page,
                    element_alias=item.element_alias,
                    snippet_placeholder=item.snippet_placeholder,
                )
            )

    return collected


def _rehydrate_output_with_restored(
    parsed_output: dict[str, Any],
    resp_items: Sequence[OutboundResponseItem],
    restored_items: Sequence[Any],
    bundle: MaskedOutboundBundle,
) -> dict[str, Any]:
    """Replace placeholders in validated output with locally restored PII and real IDs."""
    by_placeholder = {item.placeholder: item for item in bundle.items}
    restored_by_placeholder = {
        resp.placeholder: restored
        for resp, restored in zip(resp_items, restored_items, strict=True)
    }

    rehydrated = json.loads(json.dumps(parsed_output))
    fields = rehydrated.get("fields")
    if isinstance(fields, list):
        for entry in fields:
            if not isinstance(entry, dict):
                continue
            val = entry.get("value")
            if isinstance(val, str) and val in restored_by_placeholder:
                r_match = restored_by_placeholder[val]
                entry["value"] = r_match.value
                ev_list = entry.get("evidence") or []
                if isinstance(ev_list, list):
                    for ev in ev_list:
                        if isinstance(ev, dict):
                            ev["doc_id"] = r_match.doc_id
                            ev["element_id"] = r_match.element_id
                            if r_match.evidence_snippet is not None:
                                ev["evidence_snippet"] = r_match.evidence_snippet
    if "selected_placeholder" in rehydrated:
        ph = str(rehydrated["selected_placeholder"])
        if ph in restored_by_placeholder and ph in by_placeholder:
            rehydrated["selected_value"] = restored_by_placeholder[ph].value
    return dict(rehydrated)


class GovernedModelGateway:
    """Governed ModelGateway enforcing PII masking, prompt versioning, strict JSON, and budgets."""

    def __init__(
        self,
        transport: ModelTransport,
        *,
        prompt_registry: PromptRegistry | None = None,
        pii_masker: PiiMasker | None = None,
        call_recorder: ModelCallRecorder | None = None,
        redis_store: RedisCoordinationStore | None = None,
        require_registered_prompt: bool = True,
        is_external_provider: bool = False,
        max_repair_attempts: int = 1,
        provider_name: str = "model-gateway",
        parser_version: str = "local-cpu@1",
        max_page_by_doc: Mapping[str, int] | None = None,
        ir_text_verifier: Callable[[str, int, str, str], bool] | None = None,
    ) -> None:
        self._transport = transport
        self._prompt_registry = prompt_registry or InMemoryPromptRegistry(load_defaults=True)
        self._pii_masker = pii_masker or PiiMasker()
        self._call_recorder = call_recorder or InMemoryModelCallRecorder()
        self._redis_store = redis_store
        self._require_registered_prompt = require_registered_prompt
        self._is_external_provider = is_external_provider
        self._max_repair_attempts = max(0, max_repair_attempts)
        self._provider_name = provider_name
        self._parser_version = parser_version
        self._max_page_by_doc = dict(max_page_by_doc or {})
        self._ir_text_verifier = ir_text_verifier

    @property
    def prompt_registry(self) -> PromptRegistry:
        return self._prompt_registry

    @property
    def call_recorder(self) -> ModelCallRecorder:
        return self._call_recorder

    def _resolve_prompt(self, request: ModelRequest) -> PromptDefinition | None:
        try:
            return self._prompt_registry.get(request.purpose, request.prompt_version)
        except ApdContractError:
            if self._require_registered_prompt:
                raise
            return None

    def _record_denial(
        self,
        *,
        call_id: str,
        request: ModelRequest,
        prompt_def: PromptDefinition | None,
        error_code: ErrorCode,
    ) -> None:
        self._call_recorder.record(
            ModelCallRecord(
                call_id=call_id,
                task_id=request.task_id,
                purpose=request.purpose,
                prompt_id=prompt_def.prompt_id if prompt_def else None,
                prompt_version=request.prompt_version,
                parser_version=self._parser_version,
                model_name=request.model_alias,
                model_revision="denied",
                attempt=1,
                input_hash=_sha256_json(
                    {"task_id": request.task_id, "purpose": request.purpose.value}
                ),
                masking_mode=request.masking_mode,
                duration_ms=0,
                error_code=error_code,
                parameters={"denied": True},
            )
        )

    def invoke(self, request: ModelRequest) -> ModelResult:
        """Invoke an authorized model under egress, PII masking, strict schema, and budget."""
        effective_sensitivity = resolve_effective_sensitivity(
            request.sensitivity_level,
            *(ref.sensitivity_level for ref in request.source_refs),
        )
        prompt_def = self._resolve_prompt(request)
        init_call_id = request.call_id or f"call-{secrets.token_hex(12)}"

        # 1. Hard Judge zero-egress check for SENSITIVE inputs
        if (
            effective_sensitivity == SensitivityLevel.SENSITIVE
            and request.purpose == ModelPurpose.JUDGE
            and (request.allow_external_egress or self._is_external_provider)
        ):
            self._record_denial(
                call_id=init_call_id,
                request=request,
                prompt_def=prompt_def,
                error_code=ErrorCode.POLICY_EGRESS_DENIED,
            )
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

        # 2. Check credential scan across request payload
        for text_val in _iter_strings(request.payload):
            if scan_credentials(text_val).has_credentials:
                self._record_denial(
                    call_id=init_call_id,
                    request=request,
                    prompt_def=prompt_def,
                    error_code=ErrorCode.POLICY_EGRESS_DENIED,
                )
                raise ApdContractError(
                    ErrorCode.POLICY_EGRESS_DENIED,
                    "Credential pattern detected in model request payload",
                )

        # 3. Mask outbound PII if SENSITIVE external egress (or if masking_items provided)
        outbound_effective = request.allow_external_egress or self._is_external_provider
        bundle: MaskedOutboundBundle | None = None
        masking_items, remaining_payload = _extract_masking_items(request)
        outbound_payload = dict(request.payload)

        mask_binding = dict(remaining_payload.get("mask_binding") or {})
        company_id = mask_binding.get("company_id") or request.source_refs[0].company_id
        uploaded_by = mask_binding.get("uploaded_by")
        batch_id = mask_binding.get("batch_id") or request.source_refs[0].batch_id
        binding_revision = mask_binding.get("binding_revision")
        if (
            company_id is None
            and batch_id is not None
            and (uploaded_by is None or binding_revision is None)
        ):
            # Default pending binding metadata when batch_id is present on SourceRef
            uploaded_by = uploaded_by or "system-gateway"
            binding_revision = 0 if binding_revision is None else int(binding_revision)

        if masking_items:
            if (
                effective_sensitivity == SensitivityLevel.SENSITIVE
                and request.masking_mode != MaskingMode.PII_MASKED
            ):
                self._record_denial(
                    call_id=init_call_id,
                    request=request,
                    prompt_def=prompt_def,
                    error_code=ErrorCode.POLICY_EGRESS_DENIED,
                )
                raise ApdContractError(
                    ErrorCode.POLICY_EGRESS_DENIED,
                    "SENSITIVE external egress requires masking_mode=PII_MASKED",
                )
            bundle = self._pii_masker.mask(
                task_id=request.task_id,
                purpose=request.purpose,
                sensitivity_level=effective_sensitivity,
                items=masking_items,
                company_id=company_id,
                uploaded_by=uploaded_by,
                batch_id=batch_id,
                binding_revision=binding_revision,
            )
            outbound_payload = _build_outbound_from_bundle(remaining_payload, bundle)
        elif (
            effective_sensitivity == SensitivityLevel.SENSITIVE
            and outbound_effective
        ):
            # Enforce whitelist & zero residual PII even without explicit masking_items
            if request.purpose == ModelPurpose.EXTRACT:
                paths = _extract_paths(outbound_payload)
                disallowed = paths - WHITELIST_EXTRACT_FIELDS
                if disallowed:
                    self._record_denial(
                        call_id=init_call_id,
                        request=request,
                        prompt_def=prompt_def,
                        error_code=ErrorCode.POLICY_EGRESS_DENIED,
                    )
                    raise ApdContractError(
                        ErrorCode.POLICY_EGRESS_DENIED,
                        "Non-whitelisted field_paths forbidden for SENSITIVE external EXTRACT",
                    )
            for txt in _iter_strings(outbound_payload):
                if scan_residual_pii(txt):
                    self._record_denial(
                        call_id=init_call_id,
                        request=request,
                        prompt_def=prompt_def,
                        error_code=ErrorCode.POLICY_EGRESS_DENIED,
                    )
                    raise ApdContractError(
                        ErrorCode.POLICY_EGRESS_DENIED,
                        "Unmasked PII detected in SENSITIVE outbound payload",
                    )

        call_id = bundle.call_id if bundle is not None else init_call_id
        outbound_request = request.model_copy(
            update={
                "call_id": call_id,
                "payload": outbound_payload,
                "allow_external_egress": outbound_effective,
            }
        )
        try:
            enforce_model_egress(outbound_request)
        except ApdContractError as exc:
            self._record_denial(
                call_id=call_id,
                request=request,
                prompt_def=prompt_def,
                error_code=exc.code,
            )
            raise

        # 4. Assemble prompt & check input token budget + circuit breaker
        if prompt_def is not None:
            assembled_prompt = assemble_structured_prompt(
                prompt_def,
                payload=outbound_payload,
            )
        else:
            assembled_prompt = {"payload": outbound_payload}

        est_input_tokens = _estimate_tokens(assembled_prompt)
        if est_input_tokens > request.budget.max_input_tokens:
            self._record_denial(
                call_id=call_id,
                request=request,
                prompt_def=prompt_def,
                error_code=ErrorCode.EVAL_BUDGET_EXCEEDED,
            )
            raise ApdContractError(
                ErrorCode.EVAL_BUDGET_EXCEEDED,
                f"Estimated input tokens {est_input_tokens} exceed budget "
                f"{request.budget.max_input_tokens}",
            )

        if self._redis_store is not None and self._redis_store.is_circuit_open(
            self._provider_name
        ):
            self._record_denial(
                call_id=call_id,
                request=request,
                prompt_def=prompt_def,
                error_code=ErrorCode.UPSTREAM_CIRCUIT_OPEN,
            )
            raise ApdContractError(
                ErrorCode.UPSTREAM_CIRCUIT_OPEN,
                f"Circuit breaker open for provider {self._provider_name}",
            )

        # 5. Evidence authorization bounds (either doc_aliases when masked, or real doc_ids)
        allowed_doc_ids: set[str] | None
        if bundle is not None:
            allowed_doc_ids = {item.doc_alias for item in bundle.items}
            max_page_map: dict[str, int] = {}
            for raw_item, masked_item in zip(masking_items, bundle.items, strict=True):
                if raw_item.doc_id in self._max_page_by_doc:
                    max_page_map[masked_item.doc_alias] = self._max_page_by_doc[raw_item.doc_id]
        else:
            allowed_doc_ids = {ref.doc_id for ref in request.source_refs if ref.doc_id} or None
            max_page_map = dict(self._max_page_by_doc)

        expected_paths_raw = outbound_payload.get("expected_field_paths")
        expected_paths = (
            [str(p) for p in expected_paths_raw]
            if isinstance(expected_paths_raw, list)
            else None
        )

        # 6. Execute model call with at most 1 repair retry on MODEL_SCHEMA_INVALID
        total_input_tokens = 0
        total_output_tokens = 0
        total_duration_ms = 0
        total_cost = Decimal("0.000000")
        last_schema_error: ModelSchemaValidationError | None = None
        parsed_output: dict[str, Any] | None = None
        last_transport_resp: ModelTransportResponse | None = None
        final_attempt = 1

        max_attempts = 1 + self._max_repair_attempts
        for attempt in range(1, max_attempts + 1):
            final_attempt = attempt
            if last_schema_error is not None and prompt_def is not None:
                attempt_prompt = assemble_structured_prompt(
                    prompt_def,
                    payload=outbound_payload,
                    repair_error={
                        "json_path": last_schema_error.json_path,
                        "reason": last_schema_error.reason,
                    },
                )
            elif last_schema_error is not None:
                attempt_prompt = {
                    "payload": outbound_payload,
                    "repair_feedback": {
                        "json_path": last_schema_error.json_path,
                        "reason": last_schema_error.reason,
                    },
                }
            else:
                attempt_prompt = assembled_prompt

            try:
                transport_resp = self._transport.complete(
                    task_id=request.task_id,
                    call_id=call_id,
                    model_alias=request.model_alias,
                    prompt=attempt_prompt,
                    output_schema=request.output_schema,
                    temperature=request.temperature,
                    max_output_tokens=request.budget.max_output_tokens,
                    timeout_seconds=request.budget.timeout_seconds,
                )
            except ApdContractError as exc:
                if self._redis_store is not None and exc.code in {
                    ErrorCode.UPSTREAM_TIMEOUT,
                    ErrorCode.UPSTREAM_RATE_LIMITED,
                    ErrorCode.UPSTREAM_INVALID_RESPONSE,
                }:
                    self._redis_store.record_circuit_failure(self._provider_name)
                self._call_recorder.record(
                    ModelCallRecord(
                        call_id=call_id,
                        task_id=request.task_id,
                        purpose=request.purpose,
                        prompt_id=prompt_def.prompt_id if prompt_def else None,
                        prompt_version=request.prompt_version,
                        parser_version=self._parser_version,
                        model_name=request.model_alias,
                        model_revision="error",
                        attempt=attempt,
                        input_hash=_sha256_json(attempt_prompt),
                        masking_mode=request.masking_mode,
                        duration_ms=0,
                        error_code=exc.code,
                        outbound_payload_masked=outbound_payload,
                        parameters={"temperature": request.temperature},
                    )
                )
                raise

            last_transport_resp = transport_resp
            total_input_tokens += transport_resp.input_tokens
            total_output_tokens += transport_resp.output_tokens
            total_duration_ms += transport_resp.duration_ms
            total_cost += transport_resp.cost

            try:
                parsed_output = parse_and_validate_model_output(
                    transport_resp.raw_text,
                    request.output_schema,
                    allowed_doc_ids=allowed_doc_ids,
                    max_page_by_doc=max_page_map or None,
                    expected_field_paths=expected_paths,
                )
            except ModelSchemaValidationError as exc:
                last_schema_error = exc
                self._call_recorder.record(
                    ModelCallRecord(
                        call_id=call_id,
                        task_id=request.task_id,
                        purpose=request.purpose,
                        prompt_id=prompt_def.prompt_id if prompt_def else None,
                        prompt_version=request.prompt_version,
                        parser_version=self._parser_version,
                        model_name=transport_resp.model_name,
                        model_revision=transport_resp.model_revision,
                        attempt=attempt,
                        input_hash=_sha256_json(attempt_prompt),
                        output_hash=hashlib.sha256(
                            transport_resp.raw_text.encode("utf-8")
                        ).hexdigest(),
                        masking_mode=request.masking_mode,
                        input_tokens=transport_resp.input_tokens,
                        output_tokens=transport_resp.output_tokens,
                        duration_ms=transport_resp.duration_ms,
                        cost=transport_resp.cost,
                        currency=transport_resp.currency,
                        error_code=ErrorCode.MODEL_SCHEMA_INVALID,
                        outbound_payload_masked=outbound_payload,
                        raw_output_masked=transport_resp.raw_text,
                        parameters={
                            "temperature": request.temperature,
                            "schema_error_path": exc.json_path,
                            "schema_error_reason": exc.reason,
                        },
                    )
                )
                if attempt < max_attempts:
                    continue
                raise ApdContractError(
                    ErrorCode.MODEL_SCHEMA_INVALID,
                    f"Model output failed strict JSON schema after {attempt} attempt(s): "
                    f"{exc.json_path}: {exc.reason}",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.TASK,
                            ref_id=request.task_id,
                            code=ErrorCode.MODEL_SCHEMA_INVALID,
                            retryable=False,
                        )
                    ],
                ) from exc

            # Valid schema achieved! Record this attempt (masked I/O only).
            self._call_recorder.record(
                ModelCallRecord(
                    call_id=call_id,
                    task_id=request.task_id,
                    purpose=request.purpose,
                    prompt_id=prompt_def.prompt_id if prompt_def else None,
                    prompt_version=request.prompt_version,
                    parser_version=self._parser_version,
                    model_name=transport_resp.model_name,
                    model_revision=transport_resp.model_revision,
                    attempt=attempt,
                    input_hash=_sha256_json(attempt_prompt),
                    output_hash=hashlib.sha256(transport_resp.raw_text.encode("utf-8")).hexdigest(),
                    masking_mode=request.masking_mode,
                    input_tokens=transport_resp.input_tokens,
                    output_tokens=transport_resp.output_tokens,
                    duration_ms=transport_resp.duration_ms,
                    cost=transport_resp.cost,
                    currency=transport_resp.currency,
                    error_code=None,
                    outbound_payload_masked=outbound_payload,
                    raw_output_masked=transport_resp.raw_text,
                    parameters={"temperature": request.temperature},
                )
            )
            break

        assert parsed_output is not None and last_transport_resp is not None

        # 7. Check output token & cost budgets
        if last_transport_resp.output_tokens > request.budget.max_output_tokens:
            raise ApdContractError(
                ErrorCode.EVAL_BUDGET_EXCEEDED,
                f"Output tokens {last_transport_resp.output_tokens} exceed budget "
                f"{request.budget.max_output_tokens}",
            )
        if request.budget.max_cost is not None and total_cost > request.budget.max_cost:
            raise ApdContractError(
                ErrorCode.EVAL_BUDGET_EXCEEDED,
                f"Accumulated cost {total_cost} exceeds max_cost {request.budget.max_cost}",
            )

        # 8. Restore PII placeholders locally (refuse if mapping expired/missing/tampered)
        final_output = parsed_output
        if bundle is not None:
            resp_items = _collect_response_placeholders(parsed_output, bundle)
            current_hashes = {
                ref.doc_id: ref.sha256 for ref in request.source_refs if ref.doc_id is not None
            }
            restored = self._pii_masker.restore(
                call_id=bundle.call_id,
                task_id=request.task_id,
                purpose=request.purpose,
                response_items=resp_items,
                current_source_hashes=current_hashes,
                company_id=company_id,
                uploaded_by=uploaded_by,
                batch_id=batch_id,
                binding_revision=binding_revision,
                ir_text_verifier=self._ir_text_verifier,
            )
            final_output = _rehydrate_output_with_restored(
                parsed_output, resp_items, restored, bundle
            )

        # 9. Extract typed candidates and conflict decisions
        candidates = _extract_typed_candidates(final_output)
        conflict_decisions = _extract_conflict_decisions(final_output, outbound_payload)

        return ModelResult(
            call_id=call_id,
            purpose=request.purpose,
            model_name=last_transport_resp.model_name,
            model_revision=last_transport_resp.model_revision,
            prompt_version=request.prompt_version,
            masking_mode=request.masking_mode,
            structured_output=final_output,
            candidates=candidates,
            conflict_decisions=conflict_decisions,
            usage=ModelUsage(
                input_tokens=total_input_tokens,
                output_tokens=total_output_tokens,
                duration_ms=total_duration_ms,
                cost=total_cost,
                currency=last_transport_resp.currency,
            ),
            attempt=final_attempt,
            error_code=None,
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


def _extract_paths(payload: dict[str, Any]) -> set[str]:
    paths: set[str] = set()
    for key in ("field_paths", "expected_field_paths"):
        raw = payload.get(key)
        if isinstance(raw, list):
            for p in raw:
                if isinstance(p, str):
                    paths.add(p)
    if isinstance(payload.get("field_path"), str):
        paths.add(payload["field_path"])
    for key in ("candidates", "fields", "items", "masked_items"):
        items = payload.get(key)
        if isinstance(items, list):
            for entry in items:
                if isinstance(entry, dict) and isinstance(entry.get("field_path"), str):
                    paths.add(entry["field_path"])
    return paths


def _extract_typed_candidates(output: dict[str, Any]) -> list[ExtractedFieldCandidate]:
    fields = output.get("fields")
    if not isinstance(fields, list):
        return []
    result: list[ExtractedFieldCandidate] = []
    for entry in fields:
        if not isinstance(entry, dict):
            continue
        tier_raw = entry.get("value_source_tier")
        if tier_raw not in {
            ValueSourceTier.DOCUMENT_EXTRACTED.value,
            ValueSourceTier.ABSTAIN_NULL.value,
        }:
            continue
        ev_refs: list[EvidenceRef] = []
        for ev in entry.get("evidence") or []:
            if isinstance(ev, dict):
                ev_refs.append(
                    EvidenceRef(
                        doc_id=str(ev["doc_id"]),
                        page=int(ev["page"]),
                        element_id=str(ev["element_id"]) if ev.get("element_id") else None,
                        evidence_snippet=str(ev["evidence_snippet"]),
                    )
                )
        result.append(
            ExtractedFieldCandidate(
                field_path=str(entry["field_path"]),
                value=entry.get("value"),
                value_source_tier=(
                    ValueSourceTier.DOCUMENT_EXTRACTED
                    if tier_raw == ValueSourceTier.DOCUMENT_EXTRACTED.value
                    else ValueSourceTier.ABSTAIN_NULL
                ),
                evidence=ev_refs,
                reason=str(entry["reason"]) if entry.get("reason") is not None else None,
            )
        )
    return result


def _extract_conflict_decisions(
    output: dict[str, Any],
    outbound_payload: dict[str, Any],
) -> list[ConflictResolutionDecision]:
    if "selected_candidate_id" in output and "reason" in output:
        f_path = str(output.get("field_path") or outbound_payload.get("field_path") or "")
        if f_path:
            return [
                ConflictResolutionDecision(
                    field_path=f_path,
                    selected_candidate_id=str(output["selected_candidate_id"]),
                    decision=ConflictDecision.MODEL,
                    reason=str(output["reason"]),
                )
            ]
    return []


__all__ = [
    "GovernedModelGateway",
    "InMemoryModelCallRecorder",
    "ModelCallRecord",
    "ModelCallRecorder",
    "PostgresModelCallRecorder",
]
