"""CLI entrypoints for `python -m apd.feedback review` and `python -m apd.feedback export`."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from apd.contracts import (
    ApdContractError,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    EvidenceRef,
    FeedbackReviewRequest,
    FeedbackReviewResult,
    FeedbackTargetKind,
    ReviewStatus,
)
from apd.feedback.service import ExportStats, LocalFeedbackService
from apd.feedback.store import (
    CorrectionExportContext,
    PendingCorrectionRecord,
    PostgresFeedbackRepository,
    TrainHighScoreCandidate,
)
from apd.storage.db import create_db_engine, create_session_factory


def _build_postgres_repo(database_url: str | None) -> PostgresFeedbackRepository | None:
    if not database_url:
        return None
    engine = create_db_engine(database_url)
    return PostgresFeedbackRepository(create_session_factory(engine))


def _load_json_file(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json_file(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _parse_review_payload(
    args: argparse.Namespace,
) -> tuple[FeedbackReviewRequest, CorrectionExportContext | None]:
    context_obj: CorrectionExportContext | None = None
    if args.context:
        context_obj = CorrectionExportContext.model_validate(_load_json_file(Path(args.context)))

    if args.input:
        raw = _load_json_file(Path(args.input))
        if isinstance(raw, dict) and "request" in raw:
            req = FeedbackReviewRequest.model_validate(raw["request"])
            if raw.get("context") is not None and context_obj is None:
                context_obj = CorrectionExportContext.model_validate(raw["context"])
            return req, context_obj
        return FeedbackReviewRequest.model_validate(raw), context_obj

    missing = [
        flag
        for flag, val in (
            ("--correction-id", args.correction_id),
            ("--target-kind", args.target_kind),
            ("--actor-id", args.actor_id),
            ("--reviewer-id", args.reviewer_id),
            ("--decision", args.decision),
            ("--reason", args.reason),
            ("--source-digest", args.source_digest),
        )
        if not val
    ]
    if missing:
        raise ValueError(f"Missing required review arguments: {', '.join(missing)}")

    evidence: list[EvidenceRef]
    if args.evidence_json:
        ev_path = Path(args.evidence_json)
        raw_ev = _load_json_file(ev_path) if ev_path.is_file() else json.loads(args.evidence_json)
        if isinstance(raw_ev, dict):
            evidence = [EvidenceRef.model_validate(raw_ev)]
        elif isinstance(raw_ev, list):
            evidence = [EvidenceRef.model_validate(item) for item in raw_ev]
        else:
            raise ValueError("--evidence-json must decode to an object or array")
    else:
        if not args.doc_id:
            raise ValueError("Provide --evidence-json or --doc-id/--evidence-snippet")
        evidence = [
            EvidenceRef(
                doc_id=args.doc_id,
                page=args.page,
                evidence_snippet=args.evidence_snippet,
            )
        ]

    req = FeedbackReviewRequest(
        correction_id=args.correction_id,
        target_kind=FeedbackTargetKind(args.target_kind),
        profile_field_id=args.profile_field_id,
        template_field_id=args.template_field_id,
        result_version_id=args.result_version_id,
        result_template_id=args.result_template_id,
        actor_id=args.actor_id,
        reviewer_id=args.reviewer_id,
        decision=ReviewStatus(args.decision),  # type: ignore[arg-type]
        reason=args.reason,
        evidence_verified=bool(args.evidence_verified),
        scope_verified=bool(args.scope_verified),
        source_digest=args.source_digest,
        evidence=evidence,
    )
    return req, context_obj


def _ingest_export_input(service: LocalFeedbackService, input_path: Path) -> None:
    raw = _load_json_file(input_path)
    if not isinstance(raw, dict):
        raise ValueError("--input JSON for export must be an object")

    for ctx_raw in raw.get("contexts", []):
        service.register_context(CorrectionExportContext.model_validate(ctx_raw))

    for pending_raw in raw.get("pending_corrections", []):
        pending = PendingCorrectionRecord.model_validate(pending_raw)
        existing_pending = service.state.corrections.get(pending.correction_id)
        already_verified = (
            existing_pending is not None
            and existing_pending.review_status == ReviewStatus.APPROVED
            and existing_pending.evidence_verified
            and existing_pending.scope_verified
            and existing_pending.reviewed_by is not None
            and existing_pending.reviewed_by != existing_pending.actor_id
            and existing_pending.review_result is not None
            and existing_pending.review_result == pending.review_result
        )
        if pending.review_status == ReviewStatus.APPROVED and not already_verified:
            # Require explicit review() path rather than trusting un-audited raw status.
            pending = pending.model_copy(
                update={
                    "review_status": ReviewStatus.PENDING,
                    "reviewed_by": None,
                    "review_audit_id": None,
                    "review_result": None,
                }
            )
        service.register_pending_correction(pending)

    for rev_raw in raw.get("reviews", []):
        if isinstance(rev_raw, dict) and "decision" in rev_raw:
            req = FeedbackReviewRequest.model_validate(rev_raw)
            service.review(req)
        else:
            rev = FeedbackReviewResult.model_validate(rev_raw)
            verified_pending = service.state.corrections.get(rev.correction_id)
            if verified_pending is None:
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    f"Standalone review {rev.correction_id!r} without verified "
                    "PendingCorrectionRecord is forbidden",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.SAMPLE,
                            ref_id=rev.correction_id,
                            code=ErrorCode.TASK_STATE_CONFLICT,
                            retryable=False,
                        )
                    ],
                )
            if (
                verified_pending.actor_id == rev.reviewed_by
                or verified_pending.reviewed_by != rev.reviewed_by
            ):
                raise ApdContractError(
                    ErrorCode.AUTH_FORBIDDEN,
                    f"Standalone review {rev.correction_id!r} failed independent reviewer check",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.SAMPLE,
                            ref_id=rev.correction_id,
                            code=ErrorCode.AUTH_FORBIDDEN,
                            retryable=False,
                        )
                    ],
                )
            if not verified_pending.evidence_verified or not verified_pending.scope_verified:
                raise ApdContractError(
                    ErrorCode.FIELD_EVIDENCE_INVALID,
                    f"Review {rev.correction_id!r} lacks verified evidence or scope",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.SAMPLE,
                            ref_id=rev.correction_id,
                            code=ErrorCode.FIELD_EVIDENCE_INVALID,
                            retryable=False,
                        )
                    ],
                )
            if (
                verified_pending.review_status != rev.review_status
                or verified_pending.review_result != rev
            ):
                raise ApdContractError(
                    ErrorCode.TASK_STATE_CONFLICT,
                    f"Standalone review {rev.correction_id!r} was not issued via review()",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.SAMPLE,
                            ref_id=rev.correction_id,
                            code=ErrorCode.TASK_STATE_CONFLICT,
                            retryable=False,
                        )
                    ],
                )

    for cand_raw in raw.get("high_score_candidates", []):
        service.register_high_score_candidate(TrainHighScoreCandidate.model_validate(cand_raw))

    service.save_state()


def _cmd_review(args: argparse.Namespace) -> int:
    repo = _build_postgres_repo(args.database_url)
    service = LocalFeedbackService.from_state_file(Path(args.state_file), postgres_repo=repo)
    req, ctx = _parse_review_payload(args)
    result = service.review(req, context=ctx)
    print(json.dumps(result.model_dump(mode="json"), indent=2, sort_keys=True, ensure_ascii=False))
    return 0


def _cmd_export(args: argparse.Namespace) -> int:
    repo = _build_postgres_repo(args.database_url)
    service = LocalFeedbackService.from_state_file(Path(args.state_file), postgres_repo=repo)
    if args.input:
        _ingest_export_input(service, Path(args.input))

    holdout_ids: list[str] = list(args.holdout_company_id or [])
    if args.holdout_company_ids:
        holdout_ids.extend(
            part.strip() for part in args.holdout_company_ids.split(",") if part.strip()
        )
    holdout_ids = sorted(set(holdout_ids))

    batch, stats = service.export_approved_from_state(
        holdout_company_ids=holdout_ids,
        base_rule_version=args.base_rule_version,
        dataset_key=args.dataset_key,
    )
    sft_outcome = service.prepare_sft_export(
        holdout_company_ids=holdout_ids,
        export_filter_policy=args.export_filter_policy,
        min_high_score=args.min_high_score,
        jsonl_object_id=args.jsonl_object_id,
    )

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    _write_json_file(out_dir / "feedback_export_batch.json", batch.model_dump(mode="json"))
    _write_json_file(
        out_dir / "rule_drafts.json",
        [d.model_dump(mode="json") for d in batch.rule_drafts],
    )
    _write_json_file(
        out_dir / "golden_drafts.json",
        [d.model_dump(mode="json") for d in batch.golden_sample_drafts],
    )
    (out_dir / "sft_train.jsonl").write_bytes(sft_outcome.jsonl_text.encode("utf-8"))
    (out_dir / "sft_high_score.jsonl").write_bytes(
        sft_outcome.high_score_jsonl_text.encode("utf-8")
    )
    (out_dir / "sft_approved_corrections.jsonl").write_bytes(
        sft_outcome.approved_correction_jsonl_text.encode("utf-8")
    )
    _write_json_file(out_dir / "sft_manifest.json", sft_outcome.manifest.model_dump(mode="json"))

    combined_stats = ExportStats(
        approved_review_count=stats.approved_review_count,
        skipped_unreviewed_count=stats.skipped_unreviewed_count,
        skipped_rejected_count=stats.skipped_rejected_count,
        skipped_self_review_count=stats.skipped_self_review_count,
        rule_draft_count=len(batch.rule_drafts),
        golden_draft_count=len(batch.golden_sample_drafts),
        sft_total_count=len(sft_outcome.records),
        sft_high_score_count=sft_outcome.high_score_count,
        sft_approved_correction_count=sft_outcome.approved_correction_count,
        sft_excluded_holdout_count=sft_outcome.excluded_holdout_count,
        sft_excluded_unapproved_count=sft_outcome.excluded_unapproved_count,
        sft_deduplicated_count=sft_outcome.deduplicated_count,
        auto_published=batch.auto_published,
        training_executed=sft_outcome.manifest.training_executed,
        deployed=sft_outcome.manifest.deployed,
    )
    summary_payload = {
        "export_id": batch.export_id,
        "manifest_id": sft_outcome.manifest.manifest_id,
        "holdout_company_ids": holdout_ids,
        "stats": combined_stats.model_dump(mode="json"),
    }
    _write_json_file(out_dir / "export_summary.json", summary_payload)
    print(json.dumps(summary_payload, indent=2, sort_keys=True, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build argument parser for `python -m apd.feedback`."""
    parser = argparse.ArgumentParser(
        prog="python -m apd.feedback",
        description="Wave 3 offline human-correction review and SFT/LoRA draft export CLI.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    review_p = subparsers.add_parser(
        "review",
        help="Record an independent REVIEWER decision for a human correction.",
    )
    review_p.add_argument("--state-file", default=".apd-feedback-state.json")
    review_p.add_argument("--input", help="Path to FeedbackReviewRequest JSON file.")
    review_p.add_argument("--context", help="Optional CorrectionExportContext JSON file.")
    review_p.add_argument("--correction-id")
    review_p.add_argument("--target-kind", choices=[k.value for k in FeedbackTargetKind])
    review_p.add_argument("--profile-field-id")
    review_p.add_argument("--template-field-id")
    review_p.add_argument("--result-version-id")
    review_p.add_argument("--result-template-id")
    review_p.add_argument("--actor-id")
    review_p.add_argument("--reviewer-id")
    review_p.add_argument(
        "--decision",
        choices=[ReviewStatus.APPROVED.value, ReviewStatus.REJECTED.value],
    )
    review_p.add_argument("--reason")
    review_p.add_argument("--source-digest")
    review_p.add_argument(
        "--evidence-verified",
        action=argparse.BooleanOptionalAction,
        default=False,
    )
    review_p.add_argument(
        "--scope-verified",
        action=argparse.BooleanOptionalAction,
        default=False,
    )
    review_p.add_argument("--evidence-json", help="Evidence JSON string or path.")
    review_p.add_argument("--doc-id")
    review_p.add_argument("--page", type=int, default=1)
    review_p.add_argument("--evidence-snippet")
    review_p.add_argument("--database-url", help="Optional PostgreSQL DSN.")
    review_p.set_defaults(handler=_cmd_review)

    export_p = subparsers.add_parser(
        "export",
        help="Idempotently export de-valued rule drafts, GOLDEN drafts, and SFT/LoRA JSONL.",
    )
    export_p.add_argument("--state-file", default=".apd-feedback-state.json")
    export_p.add_argument("--output-dir", default="feedback_export")
    export_p.add_argument(
        "--input",
        help="Optional JSON bundle of pending/reviewed items & SFT candidates.",
    )
    export_p.add_argument("--base-rule-version", default="rules@1")
    export_p.add_argument("--dataset-key", default="golden-feedback-draft")
    export_p.add_argument("--holdout-company-id", action="append", default=[])
    export_p.add_argument("--holdout-company-ids", default="")
    export_p.add_argument("--export-filter-policy", default="train-high-score-or-approved@1")
    export_p.add_argument("--min-high-score", type=float, default=0.90)
    export_p.add_argument("--jsonl-object-id", default="obj-sft-train-jsonl")
    export_p.add_argument("--database-url", help="Optional PostgreSQL DSN.")
    export_p.set_defaults(handler=_cmd_export)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint returning process exit code."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        handler = args.handler
        result: int = handler(args)
        return result
    except ApdContractError as exc:
        err_payload = {"error_code": exc.code.value, "message": exc.message}
        print(json.dumps(err_payload, ensure_ascii=False), file=sys.stderr)
        return 2
    except (ValidationError, ValueError) as exc:
        err_payload = {"error_code": "REQ_INVALID", "message": str(exc)}
        print(json.dumps(err_payload, ensure_ascii=False), file=sys.stderr)
        return 2
    except OSError as exc:
        err_payload = {"error_code": "SYS_UNAVAILABLE", "message": str(exc)}
        print(json.dumps(err_payload, ensure_ascii=False), file=sys.stderr)
        return 1


__all__ = ["build_parser", "main"]
