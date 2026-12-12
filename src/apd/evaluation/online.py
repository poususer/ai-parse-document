"""Online deterministic rule scoring for live ModelGateway calls (API §5.3 ONLINE mode)."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session, sessionmaker

from apd.contracts import (
    GateMode,
    GateStatus,
    LlmEvalMode,
    ModelPurpose,
    ModelRequest,
    ModelResult,
    ObjectPurpose,
    ParseIR,
    SensitivityLevel,
    SseEventType,
    StageChangedEventData,
    StorageBucket,
    TaskKind,
    TaskStage,
    TaskStatus,
)
from apd.evaluation.metrics import (
    LlmSampleOutcome,
    compute_llm_total_score,
    compute_online_rule_breakdown,
    compute_rule_score,
)
from apd.storage import hex_to_bytes32, session_scope
from apd.storage.models import (
    LlmEvalRunModel,
    LlmEvalScoreModel,
    ModelCallModel,
    ObjectModel,
    PromptVersionModel,
    TaskEventModel,
    TaskModel,
)


def _ensure_prompt_row(
    session: Session,
    *,
    purpose: ModelPurpose,
    prompt_version: str,
    output_schema: dict[str, Any],
) -> PromptVersionModel:
    row = session.execute(
        sa.select(PromptVersionModel).where(
            PromptVersionModel.purpose == purpose.value,
            PromptVersionModel.prompt_version == prompt_version,
        )
    ).scalar_one_or_none()
    if row is not None:
        return row
    digest = hashlib.sha256(
        json.dumps(
            {
                "purpose": purpose.value,
                "prompt_version": prompt_version,
                "output_schema": output_schema,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).digest()
    row = PromptVersionModel(
        purpose=purpose.value,
        prompt_version=prompt_version,
        system_text=f"Prompt {purpose.value} {prompt_version}",
        slots={},
        output_schema=output_schema or {"type": "object"},
        examples=[],
        digest=digest,
        published_at=datetime.now(UTC),
    )
    session.add(row)
    session.flush()
    return row


def _ensure_trace_object(
    session: Session,
    *,
    object_id: uuid.UUID,
    task_id: str,
    call_id: str,
    direction: str,
    payload_bytes: bytes,
    sensitivity_level: SensitivityLevel,
    purpose: ObjectPurpose,
) -> ObjectModel:
    existing = session.get(ObjectModel, object_id)
    if existing is not None:
        return existing
    sha_bytes = hashlib.sha256(payload_bytes).digest()
    sha_hex = sha_bytes.hex()
    row = ObjectModel(
        id=object_id,
        bucket=StorageBucket.MODEL_TRACES.value,
        object_key=f"{task_id}/{call_id}/{direction}/{sha_hex}",
        version_id="v1",
        sha256=sha_bytes,
        size_bytes=len(payload_bytes),
        media_type="application/json",
        sensitivity_level=sensitivity_level.value,
        company_id=None,
        purpose=purpose.value,
    )
    session.add(row)
    session.flush()
    return row


class OnlineEvalScorer:
    """Computes Layer 1 deterministic rule scores for online ModelGateway invocations."""

    def __init__(self, session_factory: sessionmaker[Session] | None = None) -> None:
        self._session_factory = session_factory

    def evaluate_call(
        self,
        *,
        request: ModelRequest,
        result: ModelResult,
        parser_version: str = "local-cpu@1",
        ir_by_doc_id: dict[str, ParseIR] | None = None,
    ) -> LlmSampleOutcome:
        """Score a single ModelRequest/ModelResult purely deterministically (zero Judge)."""
        breakdown = compute_online_rule_breakdown(request, result, ir_by_doc_id=ir_by_doc_id)
        combo_key = (
            f"{parser_version}|{request.prompt_version}|"
            f"{result.model_name}|{request.purpose.value}"
        )
        succeeded = result.error_code is None
        return LlmSampleOutcome(
            sample_id=result.call_id,
            combination_key=combo_key,
            succeeded=succeeded,
            error_code=result.error_code,
            input_tokens=result.usage.input_tokens,
            output_tokens=result.usage.output_tokens,
            duration_ms=float(result.usage.duration_ms),
            cost=result.usage.cost,
            currency=result.usage.currency,
            input_integrity=breakdown["input_integrity"],
            schema_validity=breakdown["schema_validity"],
            type_format=breakdown["type_format"],
            cross_field_logic=breakdown["cross_field_logic"],
            evidence_grounding=breakdown["evidence_grounding"],
            predictions={c.field_path: c.value for c in result.candidates},
        )

    def record_online_eval(
        self,
        *,
        actor_user_id: uuid.UUID,
        request: ModelRequest,
        result: ModelResult,
        parser_version: str = "local-cpu@1",
        ir_by_doc_id: dict[str, ParseIR] | None = None,
        call_uuid: uuid.UUID | None = None,
    ) -> dict[str, Any]:
        """Persist an ONLINE LLM evaluation run and score row (NOT_APPLICABLE gate)."""
        outcome = self.evaluate_call(
            request=request,
            result=result,
            parser_version=parser_version,
            ir_by_doc_id=ir_by_doc_id,
        )
        rule_score = compute_rule_score(outcome)
        total_score = compute_llm_total_score(rule_score, None, None)

        summary: dict[str, Any] = {
            "combination_key": outcome.combination_key,
            "rule_score": rule_score,
            "golden_score": None,
            "judge_score": None,
            "total_score": total_score,
            "gate_mode": GateMode.REPORT_ONLY.value,
            "gate_status": GateStatus.NOT_APPLICABLE.value,
            "details": {
                "input_integrity": outcome.input_integrity,
                "schema_validity": outcome.schema_validity,
                "type_format": outcome.type_format,
                "cross_field_logic": outcome.cross_field_logic,
                "evidence_grounding": outcome.evidence_grounding,
                "sensitivity_level": request.sensitivity_level.value,
                "masking_mode": result.masking_mode.value,
                "judge_executed": False,
            },
        }
        if self._session_factory is None:
            return summary

        now_utc = datetime.now(UTC)
        eval_task_uuid = uuid.uuid4()
        try:
            source_task_uuid = uuid.UUID(request.task_id)
        except ValueError:
            source_task_uuid = eval_task_uuid

        resolved_call_uuid = call_uuid
        if resolved_call_uuid is None:
            try:
                resolved_call_uuid = uuid.UUID(result.call_id)
            except ValueError:
                resolved_call_uuid = uuid.uuid4()

        with session_scope(self._session_factory) as session:
            status = (
                TaskStatus.SUCCEEDED
                if outcome.succeeded
                else TaskStatus.PARTIAL_SUCCESS
            )
            task_row = TaskModel(
                id=eval_task_uuid,
                kind=TaskKind.LLM_EVAL.value,
                company_id=None,
                created_by=actor_user_id,
                status=status.value,
                stage=TaskStage.REPORT.value,
                completed_units=1,
                total_units=1,
                revision=1,
                attempt=1,
                next_attempt_at=now_utc,
                started_at=now_utc,
                finished_at=now_utc,
                cancel_requested=False,
                error_code=result.error_code.value if result.error_code else None,
                errors=[],
                snapshot={
                    "mode": LlmEvalMode.ONLINE.value,
                    "source_task_id": request.task_id,
                    "call_id": result.call_id,
                },
            )
            session.add(task_row)
            session.flush()

            event_data = StageChangedEventData(
                task_id=str(eval_task_uuid),
                revision=1,
                status=status,
                stage=TaskStage.REPORT,
                completed_units=1,
                total_units=1,
            )
            session.add(
                TaskEventModel(
                    task_id=eval_task_uuid,
                    seq=1,
                    event_type=SseEventType.STAGE_CHANGED.value,
                    payload=event_data.model_dump(mode="json"),
                )
            )

            # Ensure ModelCallModel exists if caller hasn't inserted one yet.
            call_row = session.get(ModelCallModel, resolved_call_uuid)
            if call_row is None:
                prompt_row = _ensure_prompt_row(
                    session,
                    purpose=request.purpose,
                    prompt_version=request.prompt_version,
                    output_schema=request.output_schema,
                )
                # Ensure source_task_uuid exists in tasks if distinct
                if source_task_uuid != eval_task_uuid and session.get(
                    TaskModel, source_task_uuid
                ) is None:
                    source_task_uuid = eval_task_uuid
                in_bytes = json.dumps(
                    {"task_id": request.task_id, "purpose": request.purpose.value},
                    sort_keys=True,
                ).encode("utf-8")
                in_obj = _ensure_trace_object(
                    session,
                    object_id=uuid.uuid4(),
                    task_id=str(source_task_uuid),
                    call_id=str(resolved_call_uuid),
                    direction="input",
                    payload_bytes=in_bytes,
                    sensitivity_level=request.sensitivity_level,
                    purpose=ObjectPurpose.MODEL_INPUT,
                )
                out_bytes = json.dumps(
                    {"candidate_count": len(result.candidates)},
                    sort_keys=True,
                ).encode("utf-8")
                out_obj = _ensure_trace_object(
                    session,
                    object_id=uuid.uuid4(),
                    task_id=str(source_task_uuid),
                    call_id=str(resolved_call_uuid),
                    direction="output",
                    payload_bytes=out_bytes,
                    sensitivity_level=request.sensitivity_level,
                    purpose=ObjectPurpose.MODEL_OUTPUT,
                )
                call_row = ModelCallModel(
                    id=resolved_call_uuid,
                    task_id=source_task_uuid,
                    purpose=request.purpose.value,
                    prompt_id=prompt_row.id,
                    parser_version=parser_version,
                    model_name=result.model_name,
                    model_revision=result.model_revision,
                    attempt=result.attempt,
                    input_object_id=in_obj.id,
                    output_object_id=out_obj.id,
                    input_hash=hex_to_bytes32(hashlib.sha256(in_bytes).hexdigest()),
                    output_hash=hex_to_bytes32(hashlib.sha256(out_bytes).hexdigest()),
                    masking_mode=result.masking_mode.value,
                    input_tokens=result.usage.input_tokens,
                    output_tokens=result.usage.output_tokens,
                    duration_ms=result.usage.duration_ms,
                    cost=result.usage.cost,
                    currency=result.usage.currency,
                    error_code=result.error_code.value if result.error_code else None,
                    parameters={"temperature": request.temperature},
                )
                session.add(call_row)
                session.flush()

            matrix_item = {
                "parser_version": parser_version,
                "prompt_version": request.prompt_version,
                "model_name": result.model_name,
                "model_revision": result.model_revision,
                "purpose": request.purpose.value,
                "parameters": {"temperature": request.temperature},
            }
            run_row = LlmEvalRunModel(
                task_id=eval_task_uuid,
                dataset_id=None,
                mode=LlmEvalMode.ONLINE.value,
                baseline_run_id=None,
                matrix=[matrix_item],
                gate_policy={"version": "wave2-report-only@1", "mode": GateMode.REPORT_ONLY.value},
                gate_status=GateStatus.NOT_APPLICABLE.value,
                total_score=(
                    Decimal(str(total_score)) if total_score is not None else None
                ),
                report_object_id=None,
            )
            session.add(run_row)
            session.flush()

            score_row = LlmEvalScoreModel(
                run_id=eval_task_uuid,
                sample_id=None,
                call_id=call_row.id,
                judge_call_id=None,
                combination_key=outcome.combination_key,
                rule_score=Decimal(str(rule_score)),
                golden_score=None,
                judge_score=None,
                total_score=(
                    Decimal(str(total_score)) if total_score is not None else None
                ),
                details=summary["details"],
                error_code=result.error_code.value if result.error_code else None,
            )
            session.add(score_row)
            session.flush()

            summary["task_id"] = str(eval_task_uuid)
            summary["score_id"] = str(score_row.id)
            summary["call_id"] = str(call_row.id)

        return summary


__all__ = ["OnlineEvalScorer"]
