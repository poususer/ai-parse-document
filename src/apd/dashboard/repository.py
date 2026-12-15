"""PostgreSQL + ObjectStore reader converting persisted LLM eval runs into dashboard points."""

from __future__ import annotations

import json
import math
import uuid
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session, sessionmaker

from apd.contracts import (
    CoverageStrategy,
    GateMode,
    GateStatus,
    LlmDashboardPoint,
    LlmDashboardQuery,
    LlmEvalMode,
    ModelPurpose,
    ObjectStore,
    SensitivityLevel,
    SourceRef,
)
from apd.dashboard.service import infer_coverage_strategy
from apd.evaluation.schemas import LlmEvalReportData
from apd.storage import bytes32_to_hex, session_scope
from apd.storage.models import (
    LlmEvalRunModel,
    LlmEvalScoreModel,
    ModelCallModel,
    ObjectModel,
    PromptVersionModel,
)


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _compute_p95(durations_ms: Sequence[float]) -> float | None:
    if not durations_ms:
        return None
    ordered = sorted(durations_ms)
    idx = max(0, min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1))
    return round(ordered[idx], 3)


def _parse_optional_coverage_strategy(raw: Any) -> CoverageStrategy | None:
    if not isinstance(raw, str):
        return None
    try:
        return CoverageStrategy(raw)
    except ValueError:
        return None


def _parse_combo_key_parts(
    combination_key: str,
) -> tuple[str | None, str | None, str | None, str | None]:
    parts = combination_key.split("|")
    if len(parts) == 4:
        return parts[0] or None, parts[1] or None, parts[2] or None, parts[3] or None
    return None, None, None, None


def _index_matrix_items(
    matrix: Sequence[dict[str, Any]] | None,
) -> dict[str, dict[str, Any]]:
    indexed: dict[str, dict[str, Any]] = {}
    for entry in matrix or ():
        parser_v = str(entry.get("parser_version") or "").strip()
        prompt_v = str(entry.get("prompt_version") or "").strip()
        model_n = str(entry.get("model_name") or "").strip()
        purpose_v = str(entry.get("purpose") or "").strip()
        if parser_v and prompt_v and model_n and purpose_v:
            combo_key = f"{parser_v}|{prompt_v}|{model_n}|{purpose_v}"
            indexed[combo_key] = dict(entry)
    return indexed


class PostgresDashboardReader:
    """Loads persisted REGRESSION and ONLINE LLM evaluation runs as `LlmDashboardPoint`s."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        object_store: ObjectStore | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._object_store = object_store

    def __call__(self, query: LlmDashboardQuery) -> list[LlmDashboardPoint]:
        """Load candidate dashboard points matching SQL-pushable query filters."""
        return self.load_points(query)

    def load_points(self, query: LlmDashboardQuery) -> list[LlmDashboardPoint]:
        """Read `llm_eval_runs` (plus reports/scores) into normalized `LlmDashboardPoint`s."""
        ds_uuid: uuid.UUID | None = None
        if query.dataset_id is not None:
            try:
                ds_uuid = uuid.UUID(query.dataset_id)
            except ValueError:
                return []

        with session_scope(self._session_factory) as session:
            stmt = sa.select(LlmEvalRunModel)
            if ds_uuid is not None:
                stmt = stmt.where(LlmEvalRunModel.dataset_id == ds_uuid)
            if query.eval_mode is not None:
                stmt = stmt.where(LlmEvalRunModel.mode == query.eval_mode.value)
            if query.created_from is not None:
                stmt = stmt.where(LlmEvalRunModel.created_at >= _as_utc(query.created_from))
            if query.created_to is not None:
                stmt = stmt.where(LlmEvalRunModel.created_at < _as_utc(query.created_to))

            runs = list(session.execute(stmt).scalars().all())
            if not runs:
                return []

            run_ids = [r.task_id for r in runs]
            score_rows = session.execute(
                sa.select(LlmEvalScoreModel, ModelCallModel, PromptVersionModel.prompt_version)
                .join(ModelCallModel, LlmEvalScoreModel.call_id == ModelCallModel.id)
                .outerjoin(PromptVersionModel, ModelCallModel.prompt_id == PromptVersionModel.id)
                .where(LlmEvalScoreModel.run_id.in_(run_ids))
            ).all()

            scores_by_run: dict[
                uuid.UUID,
                list[tuple[LlmEvalScoreModel, ModelCallModel, str | None]],
            ] = defaultdict(list)
            for score, call, prompt_ver in score_rows:
                scores_by_run[score.run_id].append((score, call, prompt_ver))

            report_obj_ids = [r.report_object_id for r in runs if r.report_object_id is not None]
            objects_by_id: dict[uuid.UUID, ObjectModel] = {}
            if report_obj_ids and self._object_store is not None:
                obj_rows = session.execute(
                    sa.select(ObjectModel).where(ObjectModel.id.in_(report_obj_ids))
                ).scalars().all()
                objects_by_id = {obj.id: obj for obj in obj_rows}

            points: list[LlmDashboardPoint] = []
            for run in runs:
                points.extend(
                    self._build_points_for_run(
                        run=run,
                        score_entries=scores_by_run.get(run.task_id, ()),
                        report_object=(
                            objects_by_id.get(run.report_object_id)
                            if run.report_object_id is not None
                            else None
                        ),
                    )
                )
            return points

    def _build_points_for_run(
        self,
        *,
        run: LlmEvalRunModel,
        score_entries: Sequence[tuple[LlmEvalScoreModel, ModelCallModel, str | None]],
        report_object: ObjectModel | None,
    ) -> list[LlmDashboardPoint]:
        policy = dict(run.gate_policy or {})
        gate_mode = GateMode(policy.get("mode", GateMode.REPORT_ONLY.value))
        run_gate_status = GateStatus(run.gate_status)
        eval_mode = LlmEvalMode(run.mode)
        explicit_strategy = _parse_optional_coverage_strategy(policy.get("coverage_strategy"))
        matrix_by_combo = _index_matrix_items(run.matrix)
        created_at = _as_utc(run.created_at)
        dataset_id = str(run.dataset_id) if run.dataset_id is not None else None

        revisions_by_combo: dict[str, str] = {}
        for score, call, _ in score_entries:
            if call.model_revision and score.combination_key not in revisions_by_combo:
                revisions_by_combo[score.combination_key] = call.model_revision

        if report_object is not None and self._object_store is not None:
            report_points = self._points_from_report_object(
                run=run,
                report_object=report_object,
                eval_mode=eval_mode,
                gate_mode=gate_mode,
                run_gate_status=run_gate_status,
                explicit_strategy=explicit_strategy,
                matrix_by_combo=matrix_by_combo,
                revisions_by_combo=revisions_by_combo,
                created_at=created_at,
                dataset_id=dataset_id,
            )
            if report_points is not None:
                return report_points

        if score_entries:
            return self._points_from_score_rows(
                run=run,
                score_entries=score_entries,
                eval_mode=eval_mode,
                gate_mode=gate_mode,
                run_gate_status=run_gate_status,
                explicit_strategy=explicit_strategy,
                matrix_by_combo=matrix_by_combo,
                created_at=created_at,
                dataset_id=dataset_id,
            )

        return self._points_from_matrix_only(
            run=run,
            eval_mode=eval_mode,
            gate_mode=gate_mode,
            run_gate_status=run_gate_status,
            explicit_strategy=explicit_strategy,
            matrix_by_combo=matrix_by_combo,
            created_at=created_at,
            dataset_id=dataset_id,
        )

    def _points_from_report_object(
        self,
        *,
        run: LlmEvalRunModel,
        report_object: ObjectModel,
        eval_mode: LlmEvalMode,
        gate_mode: GateMode,
        run_gate_status: GateStatus,
        explicit_strategy: CoverageStrategy | None,
        matrix_by_combo: dict[str, dict[str, Any]],
        revisions_by_combo: dict[str, str],
        created_at: datetime,
        dataset_id: str | None,
    ) -> list[LlmDashboardPoint] | None:
        assert self._object_store is not None
        ref = SourceRef(
            object_id=str(report_object.id),
            version_id=report_object.version_id,
            sha256=bytes32_to_hex(report_object.sha256),
            media_type=report_object.media_type,
            sensitivity_level=SensitivityLevel(report_object.sensitivity_level),
            size_bytes=report_object.size_bytes,
        )
        try:
            raw = self._object_store.open_version(ref)
            report = LlmEvalReportData.model_validate(json.loads(raw.decode("utf-8")))
        except Exception:
            return None

        points: list[LlmDashboardPoint] = []
        for item in report.items:
            matrix_entry = matrix_by_combo.get(item.combination_key, {})
            model_revision = revisions_by_combo.get(item.combination_key) or (
                str(matrix_entry["model_revision"])
                if matrix_entry.get("model_revision") is not None
                else None
            )
            strategy = infer_coverage_strategy(
                rule_score=item.rule_score,
                golden_score=item.golden_score,
                judge_score=item.judge_score,
                explicit=explicit_strategy,
            )
            item_gate_status = (
                item.gate_status
                if item.gate_status != GateStatus.NOT_APPLICABLE
                else run_gate_status
            )
            points.append(
                LlmDashboardPoint(
                    task_id=str(run.task_id),
                    combination_key=item.combination_key,
                    created_at=created_at,
                    dataset_id=dataset_id,
                    eval_mode=eval_mode,
                    purpose=item.purpose,
                    parser_version=item.parser_version,
                    prompt_version=item.prompt_version,
                    model_name=item.model_name,
                    model_revision=model_revision,
                    coverage_strategy=strategy,
                    gate_mode=gate_mode,
                    gate_status=item_gate_status,
                    rule_score=item.rule_score,
                    golden_score=item.golden_score,
                    judge_score=item.judge_score,
                    total_score=item.total_score,
                    input_tokens=item.input_tokens,
                    output_tokens=item.output_tokens,
                    p95_ms=item.p95_ms,
                    cost=item.cost,
                    currency=item.currency,
                )
            )
        return points

    def _points_from_score_rows(
        self,
        *,
        run: LlmEvalRunModel,
        score_entries: Sequence[tuple[LlmEvalScoreModel, ModelCallModel, str | None]],
        eval_mode: LlmEvalMode,
        gate_mode: GateMode,
        run_gate_status: GateStatus,
        explicit_strategy: CoverageStrategy | None,
        matrix_by_combo: dict[str, dict[str, Any]],
        created_at: datetime,
        dataset_id: str | None,
    ) -> list[LlmDashboardPoint]:
        grouped: dict[str, list[tuple[LlmEvalScoreModel, ModelCallModel, str | None]]] = (
            defaultdict(list)
        )
        for entry in score_entries:
            grouped[entry[0].combination_key].append(entry)

        points: list[LlmDashboardPoint] = []
        for combo_key in sorted(grouped):
            rows = grouped[combo_key]
            first_score, first_call, first_prompt_ver = rows[0]
            details = dict(first_score.details or {})
            matrix_entry = matrix_by_combo.get(combo_key, {})
            k_parser, k_prompt, k_model, k_purpose = _parse_combo_key_parts(combo_key)

            parser_version = (
                str(details.get("parser_version") or "")
                or str(matrix_entry.get("parser_version") or "")
                or first_call.parser_version
                or k_parser
                or "local-cpu@1"
            )
            prompt_version = (
                str(details.get("prompt_version") or "")
                or str(matrix_entry.get("prompt_version") or "")
                or first_prompt_ver
                or k_prompt
                or "unknown@1"
            )
            model_name = (
                str(details.get("model_name") or "")
                or str(matrix_entry.get("model_name") or "")
                or first_call.model_name
                or k_model
                or "unknown-model"
            )
            model_revision = (
                first_call.model_revision
                or (
                    str(details["model_revision"])
                    if details.get("model_revision") is not None
                    else None
                )
                or (
                    str(matrix_entry["model_revision"])
                    if matrix_entry.get("model_revision") is not None
                    else None
                )
            )
            purpose_raw = (
                details.get("purpose")
                or matrix_entry.get("purpose")
                or first_call.purpose
                or k_purpose
            )
            purpose = ModelPurpose(str(purpose_raw))

            rule_vals = [float(s.rule_score) for s, _, _ in rows]
            gold_vals = [float(s.golden_score) for s, _, _ in rows if s.golden_score is not None]
            judge_vals = [float(s.judge_score) for s, _, _ in rows if s.judge_score is not None]
            total_vals = [float(s.total_score) for s, _, _ in rows if s.total_score is not None]

            rule_avg = round(sum(rule_vals) / len(rule_vals), 5) if rule_vals else None
            gold_avg = round(sum(gold_vals) / len(gold_vals), 5) if gold_vals else None
            judge_avg = round(sum(judge_vals) / len(judge_vals), 5) if judge_vals else None
            if total_vals:
                total_avg: float | None = round(sum(total_vals) / len(total_vals), 3)
            elif len(grouped) == 1 and run.total_score is not None:
                total_avg = float(run.total_score)
            else:
                total_avg = None

            strategy = infer_coverage_strategy(
                rule_score=rule_avg,
                golden_score=gold_avg,
                judge_score=judge_avg,
                explicit=explicit_strategy,
            )

            input_tokens = sum(c.input_tokens or 0 for _, c, _ in rows)
            output_tokens = sum(c.output_tokens or 0 for _, c, _ in rows)
            p95_ms = _compute_p95([float(c.duration_ms) for _, c, _ in rows])
            total_cost = sum(
                (c.cost if c.cost is not None else Decimal("0.000000") for _, c, _ in rows),
                start=Decimal("0.000000"),
            )
            currency = next((c.currency for _, c, _ in rows if c.currency), "USD")

            points.append(
                LlmDashboardPoint(
                    task_id=str(run.task_id),
                    combination_key=combo_key,
                    created_at=created_at,
                    dataset_id=dataset_id,
                    eval_mode=eval_mode,
                    purpose=purpose,
                    parser_version=parser_version,
                    prompt_version=prompt_version,
                    model_name=model_name,
                    model_revision=model_revision,
                    coverage_strategy=strategy,
                    gate_mode=gate_mode,
                    gate_status=run_gate_status,
                    rule_score=rule_avg,
                    golden_score=gold_avg,
                    judge_score=judge_avg,
                    total_score=total_avg,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    p95_ms=p95_ms,
                    cost=total_cost,
                    currency=currency,
                )
            )
        return points

    def _points_from_matrix_only(
        self,
        *,
        run: LlmEvalRunModel,
        eval_mode: LlmEvalMode,
        gate_mode: GateMode,
        run_gate_status: GateStatus,
        explicit_strategy: CoverageStrategy | None,
        matrix_by_combo: dict[str, dict[str, Any]],
        created_at: datetime,
        dataset_id: str | None,
    ) -> list[LlmDashboardPoint]:
        points: list[LlmDashboardPoint] = []
        strategy = infer_coverage_strategy(
            rule_score=None,
            golden_score=None,
            judge_score=None,
            explicit=explicit_strategy,
        )
        single_combo = len(matrix_by_combo) == 1
        for combo_key in sorted(matrix_by_combo):
            entry = matrix_by_combo[combo_key]
            points.append(
                LlmDashboardPoint(
                    task_id=str(run.task_id),
                    combination_key=combo_key,
                    created_at=created_at,
                    dataset_id=dataset_id,
                    eval_mode=eval_mode,
                    purpose=ModelPurpose(str(entry["purpose"])),
                    parser_version=str(entry["parser_version"]),
                    prompt_version=str(entry["prompt_version"]),
                    model_name=str(entry["model_name"]),
                    model_revision=(
                        str(entry["model_revision"])
                        if entry.get("model_revision") is not None
                        else None
                    ),
                    coverage_strategy=strategy,
                    gate_mode=gate_mode,
                    gate_status=run_gate_status,
                    rule_score=None,
                    golden_score=None,
                    judge_score=None,
                    total_score=(
                        float(run.total_score)
                        if single_combo and run.total_score is not None
                        else None
                    ),
                )
            )
        return points


__all__ = ["PostgresDashboardReader"]
