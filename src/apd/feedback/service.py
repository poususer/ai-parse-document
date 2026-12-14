"""Wave 3 W34 LocalFeedbackService implementing FeedbackService and SFT/LoRA export."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import Field

from apd.contracts import (
    ApdContractError,
    AuditAction,
    ContractModel,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    EvalSplit,
    EvidenceRef,
    FeedbackExportBatch,
    FeedbackReviewRequest,
    FeedbackReviewResult,
    FeedbackTargetKind,
    GoldenSampleDraftExport,
    OpaqueId,
    ReviewStatus,
    RuleDraftExport,
    SensitivityLevel,
    SftExportManifest,
    SftJsonlRecord,
    SftSampleProvenance,
)
from apd.feedback.sanitization import (
    assert_no_pii_or_credentials,
    build_devalued_rule_payload,
    build_sanitized_sft_record,
    canonical_sha256,
    sanitize_payload_for_export,
    sanitize_text_for_export,
)
from apd.feedback.store import (
    CorrectionExportContext,
    FeedbackAuditEntry,
    FeedbackWorkspaceState,
    JsonFeedbackStateStore,
    PendingCorrectionRecord,
    PostgresFeedbackRepository,
    TrainHighScoreCandidate,
)
from apd.policy import ActorPrincipal, Permission, require_authorized, scan_credentials


class ExportStats(ContractModel):
    """Counts summarizing approved exports and blocked unreviewed/rejected/holdout items."""

    approved_review_count: int = 0
    skipped_unreviewed_count: int = 0
    skipped_rejected_count: int = 0
    skipped_self_review_count: int = 0
    rule_draft_count: int = 0
    golden_draft_count: int = 0
    sft_total_count: int = 0
    sft_high_score_count: int = 0
    sft_approved_correction_count: int = 0
    sft_excluded_holdout_count: int = 0
    sft_excluded_unapproved_count: int = 0
    sft_deduplicated_count: int = 0
    auto_published: bool = False
    training_executed: bool = False
    deployed: bool = False


class SftExportOutcome(ContractModel):
    """In-memory and serialized result of preparing an SFT/LoRA JSONL export."""

    records: list[SftJsonlRecord] = Field(default_factory=list)
    manifest: SftExportManifest
    jsonl_text: str = ""
    high_score_jsonl_text: str = ""
    approved_correction_jsonl_text: str = ""
    high_score_count: int = 0
    approved_correction_count: int = 0
    excluded_holdout_count: int = 0
    excluded_unapproved_count: int = 0
    deduplicated_count: int = 0


def _feedback_error(
    code: ErrorCode,
    message: str,
    *,
    ref_id: str,
    scope: ErrorScope = ErrorScope.SAMPLE,
) -> ApdContractError:
    return ApdContractError(
        code,
        message,
        errors=[
            ErrorItem(
                scope=scope,
                ref_id=ref_id,
                code=code,
                retryable=False,
            )
        ],
    )


def compute_feedback_dedup_key(
    *,
    correction_id: str,
    target_kind: FeedbackTargetKind,
    source_digest: str,
) -> str:
    """Compute deterministic 64-hex deduplication key for a correction review."""
    return canonical_sha256(
        {
            "correction_id": correction_id,
            "target_kind": target_kind.value,
            "source_digest": source_digest,
        }
    )


def _default_field_path_for_request(request: FeedbackReviewRequest) -> str:
    if request.target_kind == FeedbackTargetKind.PROFILE_FIELD:
        return f"profile.{request.profile_field_id}"
    return f"template.{request.template_field_id}"


def _review_matches_pending_record(
    pending: PendingCorrectionRecord,
    review: FeedbackReviewResult,
) -> bool:
    """Return True iff `review` strictly matches `pending` fields and deterministic dedup key."""
    expected_dedup = compute_feedback_dedup_key(
        correction_id=pending.correction_id,
        target_kind=pending.target_kind,
        source_digest=pending.source_digest,
    )
    return (
        review.correction_id == pending.correction_id
        and review.target_kind == pending.target_kind
        and review.review_status == pending.review_status
        and pending.reviewed_by is not None
        and review.reviewed_by == pending.reviewed_by
        and pending.review_audit_id is not None
        and review.review_audit_id == pending.review_audit_id
        and review.source_digest == pending.source_digest
        and review.dedup_key == expected_dedup
    )


class LocalFeedbackService:
    """Wave 3 W34 implementation of `FeedbackService` for offline review and export."""

    def __init__(
        self,
        *,
        state_store: JsonFeedbackStateStore | None = None,
        state: FeedbackWorkspaceState | None = None,
        postgres_repo: PostgresFeedbackRepository | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._state_store = state_store
        if state is not None:
            self._state = state
        elif state_store is not None:
            self._state = state_store.load()
        else:
            self._state = FeedbackWorkspaceState()
        self._postgres_repo = postgres_repo
        self._now_fn = now_fn or (lambda: datetime.now(UTC))

    @classmethod
    def from_state_file(
        cls,
        path: Path,
        *,
        postgres_repo: PostgresFeedbackRepository | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> LocalFeedbackService:
        """Create a service backed by a persistent JSON state file."""
        return cls(
            state_store=JsonFeedbackStateStore(path),
            postgres_repo=postgres_repo,
            now_fn=now_fn,
        )

    @property
    def state(self) -> FeedbackWorkspaceState:
        """Return current workspace state."""
        return self._state

    @property
    def audit_entries(self) -> list[FeedbackAuditEntry]:
        """Return desensitized feedback audit entries."""
        return list(self._state.audit_entries)

    def save_state(self) -> None:
        """Persist workspace state to JSON store if configured."""
        if self._state_store is not None:
            self._state_store.save(self._state)

    def _record_audit(
        self,
        *,
        action: AuditAction,
        resource_type: str,
        resource_id: str,
        actor_id: str | None,
        decision: str,
        reason_code: str | None = None,
        context: dict[str, Any] | None = None,
        audit_id: str | None = None,
    ) -> FeedbackAuditEntry:
        now = self._now_fn()
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        audit_digest = canonical_sha256(
            {
                "action": action.value,
                "id": resource_id,
                "seq": len(self._state.audit_entries),
            }
        )
        resolved_id = audit_id or f"faudit-{audit_digest[:12]}"
        entry = FeedbackAuditEntry(
            audit_id=resolved_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            actor_id=actor_id,
            decision=decision,
            reason_code=reason_code,
            context=context or {},
            created_at=now,
        )
        self._state.audit_entries.append(entry)
        return entry

    def register_pending_correction(self, record: PendingCorrectionRecord) -> None:
        """Register an unreviewed/pending correction without triggering export."""
        if record.review_result is not None:
            recorded = self._state.reviews.get(record.correction_id)
            if (
                record.actor_id == record.review_result.reviewed_by
                or not _review_matches_pending_record(record, record.review_result)
                or recorded != record.review_result
            ):
                raise _feedback_error(
                    ErrorCode.TASK_STATE_CONFLICT,
                    f"PendingCorrectionRecord {record.correction_id!r} has forged or "
                    "mismatched review_result",
                    ref_id=record.correction_id,
                )
        self._state.corrections[record.correction_id] = record
        if record.context is not None:
            self._state.contexts[record.correction_id] = record.context
        self.save_state()

    def register_context(self, context: CorrectionExportContext) -> None:
        """Register desensitized correction export metadata for a correction_id."""
        self._state.contexts[context.correction_id] = context
        if context.correction_id in self._state.corrections:
            self._state.corrections[context.correction_id].context = context
        self.save_state()

    def register_high_score_candidate(self, candidate: TrainHighScoreCandidate) -> None:
        """Register an offline high-score TRAIN candidate for SFT/LoRA JSONL export."""
        existing_ids = {c.sample_id for c in self._state.high_score_candidates}
        if candidate.sample_id not in existing_ids:
            self._state.high_score_candidates.append(candidate)
            self.save_state()

    def review(
        self,
        request: FeedbackReviewRequest,
        *,
        reviewer_principal: ActorPrincipal | None = None,
        context: CorrectionExportContext | None = None,
    ) -> FeedbackReviewResult:
        """Record an independent REVIEWER decision (reviewer != actor) with audit linkage."""
        if request.reviewer_id == request.actor_id:
            raise _feedback_error(
                ErrorCode.AUTH_FORBIDDEN,
                "Self-review is forbidden: reviewer_id must differ from actor_id",
                ref_id=request.correction_id,
                scope=ErrorScope.REQUEST,
            )

        if reviewer_principal is not None:
            if reviewer_principal.user_id != request.reviewer_id:
                raise _feedback_error(
                    ErrorCode.AUTH_FORBIDDEN,
                    "reviewer_principal.user_id does not match request.reviewer_id",
                    ref_id=request.correction_id,
                    scope=ErrorScope.REQUEST,
                )
            require_authorized(
                reviewer_principal,
                AccessContextFactory.for_feedback_review(
                    actor_id=request.actor_id,
                    correction_id=request.correction_id,
                    now=self._now_fn(),
                ),
            )

        if scan_credentials(request.reason).has_credentials:
            raise _feedback_error(
                ErrorCode.POLICY_EGRESS_DENIED,
                "Credential pattern forbidden in feedback review reason",
                ref_id=request.correction_id,
            )
        for ev in request.evidence:
            if ev.evidence_snippet and scan_credentials(ev.evidence_snippet).has_credentials:
                raise _feedback_error(
                    ErrorCode.POLICY_EGRESS_DENIED,
                    "Credential pattern forbidden in feedback review evidence",
                    ref_id=request.correction_id,
                )

        dedup_key = compute_feedback_dedup_key(
            correction_id=request.correction_id,
            target_kind=request.target_kind,
            source_digest=request.source_digest,
        )

        existing = self._state.reviews.get(request.correction_id)
        if existing is not None:
            if (
                existing.review_status == request.decision
                and existing.reviewed_by == request.reviewer_id
                and existing.source_digest == request.source_digest
                and existing.dedup_key == dedup_key
            ):
                if context is not None:
                    self.register_context(context)
                return existing
            raise _feedback_error(
                ErrorCode.TASK_STATE_CONFLICT,
                f"Correction {request.correction_id!r} already reviewed with "
                "conflicting parameters",
                ref_id=request.correction_id,
                scope=ErrorScope.REQUEST,
            )

        now = self._now_fn()
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)

        review_audit_id = f"audit-rev-{dedup_key[:12]}"
        result = FeedbackReviewResult(
            correction_id=request.correction_id,
            target_kind=request.target_kind,
            review_status=request.decision,
            reviewed_by=request.reviewer_id,
            review_audit_id=review_audit_id,
            source_digest=request.source_digest,
            dedup_key=dedup_key,
            reviewed_at=now,
        )

        self._state.reviews[request.correction_id] = result
        resolved_context = context or self._state.contexts.get(request.correction_id)
        if resolved_context is None:
            resolved_context = CorrectionExportContext(
                correction_id=request.correction_id,
                target_kind=request.target_kind,
                actor_id=request.actor_id,
                field_path=_default_field_path_for_request(request),
                source_company_id=f"comp-{request.actor_id}",
                source_digest=request.source_digest,
                evidence=list(request.evidence),
                reason=request.reason,
            )
        self._state.contexts[request.correction_id] = resolved_context

        self._state.corrections[request.correction_id] = PendingCorrectionRecord(
            correction_id=request.correction_id,
            target_kind=request.target_kind,
            profile_field_id=request.profile_field_id,
            template_field_id=request.template_field_id,
            result_version_id=request.result_version_id,
            result_template_id=request.result_template_id,
            actor_id=request.actor_id,
            review_status=request.decision,
            reviewed_by=request.reviewer_id,
            review_audit_id=review_audit_id,
            evidence_verified=request.evidence_verified,
            scope_verified=request.scope_verified,
            reason=request.reason,
            source_digest=request.source_digest,
            evidence=list(request.evidence),
            context=resolved_context,
            review_result=result,
        )

        self._record_audit(
            action=AuditAction.FEEDBACK_REVIEWED,
            resource_type="human_correction",
            resource_id=request.correction_id,
            actor_id=request.reviewer_id,
            decision="ALLOW",
            reason_code=request.decision.value,
            context={
                "target_kind": request.target_kind.value,
                "source_digest": request.source_digest,
                "dedup_key": dedup_key,
                "review_status": request.decision.value,
            },
            audit_id=review_audit_id,
        )

        if self._postgres_repo is not None:
            self._postgres_repo.record_review(
                correction_id=request.correction_id,
                reviewer_id=request.reviewer_id,
                decision=request.decision,
                source_digest=request.source_digest,
                dedup_key=dedup_key,
            )

        self.save_state()
        return result

    def _build_desensitized_evidence(
        self,
        *,
        correction_id: str,
        raw_evidence: Sequence[EvidenceRef],
        forbidden_literals: Sequence[str],
        sanitize_golden: bool,
    ) -> list[EvidenceRef]:
        clean_evidence: list[EvidenceRef] = []
        for ev in raw_evidence:
            snippet = ev.evidence_snippet
            if snippet is not None:
                if sanitize_golden:
                    snippet, _ = sanitize_text_for_export(
                        snippet,
                        doc_id=ev.doc_id,
                        forbidden_literals=forbidden_literals,
                    )
                assert_no_pii_or_credentials(
                    snippet,
                    ref_id=correction_id,
                    context_label="GoldenSampleDraftExport.evidence",
                    forbidden_literals=forbidden_literals,
                )
            clean_evidence.append(
                EvidenceRef(
                    artifact_id=ev.artifact_id,
                    doc_id=ev.doc_id,
                    page=ev.page,
                    element_id=ev.element_id,
                    evidence_snippet=snippet,
                    bbox=ev.bbox,
                    match_method=ev.match_method,
                )
            )
        return clean_evidence

    def _build_desensitized_expected_fields(
        self,
        *,
        correction_id: str,
        field_path: str,
        raw_expected: dict[str, Any],
        new_value: Any,
        forbidden_literals: Sequence[str],
        sanitize_golden: bool,
    ) -> dict[str, Any]:
        payload = (
            dict(raw_expected)
            if raw_expected
            else {field_path: new_value if new_value is not None else "VERIFIED_CORRECTION"}
        )
        if sanitize_golden:
            sanitized, _ = sanitize_payload_for_export(
                payload,
                doc_id=correction_id,
                forbidden_literals=forbidden_literals,
            )
            payload = dict(sanitized)
        assert_no_pii_or_credentials(
            payload,
            ref_id=correction_id,
            context_label="GoldenSampleDraftExport.expected_fields",
            forbidden_literals=forbidden_literals,
            field_path=field_path,
        )
        return payload

    def _validate_verified_correction_for_review(
        self,
        review: FeedbackReviewResult,
        *,
        context: CorrectionExportContext | None = None,
    ) -> PendingCorrectionRecord:
        if review.review_status != ReviewStatus.APPROVED:
            raise _feedback_error(
                ErrorCode.TASK_STATE_CONFLICT,
                f"Cannot export non-approved review {review.correction_id!r} "
                f"(status={review.review_status.value})",
                ref_id=review.correction_id,
            )
        ctx = context or self._state.contexts.get(review.correction_id)
        if ctx is not None and ctx.actor_id == review.reviewed_by:
            raise _feedback_error(
                ErrorCode.AUTH_FORBIDDEN,
                f"Self-reviewed correction {review.correction_id!r} cannot be exported",
                ref_id=review.correction_id,
            )
        pending = self._state.corrections.get(review.correction_id)
        if pending is None:
            raise _feedback_error(
                ErrorCode.TASK_STATE_CONFLICT,
                f"Standalone review {review.correction_id!r} without verified "
                "PendingCorrectionRecord cannot be exported",
                ref_id=review.correction_id,
            )
        if (
            pending.actor_id == review.reviewed_by
            or pending.reviewed_by is None
            or pending.reviewed_by != review.reviewed_by
            or pending.actor_id == pending.reviewed_by
        ):
            raise _feedback_error(
                ErrorCode.AUTH_FORBIDDEN,
                f"Self-reviewed correction {review.correction_id!r} cannot be exported",
                ref_id=review.correction_id,
            )
        if not pending.evidence_verified or not pending.scope_verified:
            raise _feedback_error(
                ErrorCode.FIELD_EVIDENCE_INVALID,
                f"Unverified correction {review.correction_id!r} cannot be exported",
                ref_id=review.correction_id,
            )
        if pending.review_status != ReviewStatus.APPROVED:
            raise _feedback_error(
                ErrorCode.TASK_STATE_CONFLICT,
                f"Pending correction {review.correction_id!r} is not APPROVED",
                ref_id=review.correction_id,
            )
        if (
            pending.review_result is None
            or pending.review_result != review
            or not _review_matches_pending_record(pending, review)
            or self._state.reviews.get(pending.correction_id) != review
        ):
            raise _feedback_error(
                ErrorCode.TASK_STATE_CONFLICT,
                f"Review {review.correction_id!r} does not match verified "
                "PendingCorrectionRecord.review_result",
                ref_id=review.correction_id,
            )
        return pending

    def export_feedback(
        self,
        approved_reviews: list[FeedbackReviewResult],
        *,
        holdout_company_ids: list[str],
        base_rule_version: str,
        dataset_key: str,
        contexts_by_correction: Mapping[str, CorrectionExportContext] | None = None,
        sanitize_golden: bool = True,
    ) -> FeedbackExportBatch:
        """Idempotently emit de-valued rule drafts & GOLDEN sample drafts without publishing."""
        for review in approved_reviews:
            ctx = (
                contexts_by_correction.get(review.correction_id)
                if contexts_by_correction is not None
                else None
            )
            self._validate_verified_correction_for_review(review, context=ctx)

        if not approved_reviews:
            empty_digest = canonical_sha256(
                {"empty": True, "base": base_rule_version, "ds": dataset_key}
            )
            export_id = f"exp-{empty_digest[:12]}"
            empty_batch = FeedbackExportBatch(
                export_id=export_id,
                approved_reviews=[],
                rule_drafts=[],
                golden_sample_drafts=[],
                dedup_keys=[],
                holdout_company_ids=sorted(set(holdout_company_ids)),
                auto_published=False,
            )
            self._state.export_batches[export_id] = empty_batch
            self.save_state()
            return empty_batch

        holdout_set = set(holdout_company_ids)
        unique_reviews: list[FeedbackReviewResult] = []
        seen_dedups: set[str] = set()
        for review in sorted(approved_reviews, key=lambda r: (r.dedup_key, r.correction_id)):
            if review.dedup_key in seen_dedups:
                continue
            seen_dedups.add(review.dedup_key)
            unique_reviews.append(review)

        rule_drafts: list[RuleDraftExport] = []
        golden_drafts: list[GoldenSampleDraftExport] = []
        dedup_keys: list[str] = []

        for review in unique_reviews:
            dedup_key = review.dedup_key
            dedup_keys.append(dedup_key)

            ctx = (
                contexts_by_correction.get(review.correction_id)
                if contexts_by_correction is not None
                else None
            ) or self._state.contexts.get(review.correction_id)

            if ctx is not None and ctx.actor_id == review.reviewed_by:
                raise _feedback_error(
                    ErrorCode.AUTH_FORBIDDEN,
                    f"Self-reviewed correction {review.correction_id!r} cannot be exported",
                    ref_id=review.correction_id,
                )

            field_path = (
                ctx.field_path
                if ctx is not None
                else f"feedback.{review.target_kind.value.lower()}"
            )
            reason = ctx.reason if ctx is not None else "APPROVED_OFFLINE_FEEDBACK"
            source_company_id = (
                ctx.source_company_id if ctx is not None else f"comp-{review.correction_id}"
            )
            forbidden_literals = list(ctx.forbidden_literals) if ctx is not None else []

            existing_rule = self._state.rule_drafts_by_dedup.get(dedup_key)
            if existing_rule is not None and existing_rule.base_rule_version == base_rule_version:
                rule_draft = existing_rule
            else:
                devalued_cond, normalizer_spec, anti_example = build_devalued_rule_payload(
                    correction_id=review.correction_id,
                    target_kind=review.target_kind,
                    field_path=field_path,
                    reason=reason,
                    old_value=ctx.old_value if ctx is not None else None,
                    new_value=ctx.new_value if ctx is not None else None,
                    custom_condition=ctx.devalued_condition if ctx is not None else None,
                    custom_normalizer=ctx.normalizer_spec if ctx is not None else None,
                    custom_anti_example=ctx.anti_example_pattern if ctx is not None else None,
                    forbidden_literals=forbidden_literals,
                )
                rule_draft = RuleDraftExport(
                    draft_id=f"rule-draft-{dedup_key[:12]}",
                    base_rule_version=base_rule_version,
                    draft_rule_version=f"{base_rule_version}-draft-{dedup_key[:8]}",
                    rollback_rule_version=base_rule_version,
                    source_correction_ids=[review.correction_id],
                    review_audit_ids=[review.review_audit_id],
                    dedup_key=dedup_key,
                    devalued_condition=devalued_cond,
                    normalizer_spec=normalizer_spec,
                    anti_example_pattern=anti_example,
                    published=False,
                )
                self._state.rule_drafts_by_dedup[dedup_key] = rule_draft
            rule_drafts.append(rule_draft)

            existing_golden = self._state.golden_drafts_by_dedup.get(dedup_key)
            if existing_golden is not None and existing_golden.dataset_key == dataset_key:
                # Re-validate holdout isolation in case holdout_company_ids expanded.
                if (
                    existing_golden.split != EvalSplit.HOLDOUT
                    and existing_golden.source_company_id in holdout_set
                ):
                    golden_draft = existing_golden.model_copy(update={"split": EvalSplit.HOLDOUT})
                    self._state.golden_drafts_by_dedup[dedup_key] = golden_draft
                else:
                    golden_draft = existing_golden
            else:
                raw_evidence = (
                    ctx.evidence
                    if ctx is not None
                    else [
                        EvidenceRef(
                            doc_id=f"doc-{dedup_key[:12]}",
                            page=1,
                            evidence_snippet="VERIFIED_CORRECTION_EVIDENCE",
                        )
                    ]
                )
                clean_evidence = self._build_desensitized_evidence(
                    correction_id=review.correction_id,
                    raw_evidence=raw_evidence,
                    forbidden_literals=forbidden_literals,
                    sanitize_golden=sanitize_golden,
                )
                expected_fields = self._build_desensitized_expected_fields(
                    correction_id=review.correction_id,
                    field_path=field_path,
                    raw_expected=ctx.expected_fields if ctx is not None else {},
                    new_value=ctx.new_value if ctx is not None else None,
                    forbidden_literals=forbidden_literals,
                    sanitize_golden=sanitize_golden,
                )
                target_split = (
                    EvalSplit.HOLDOUT
                    if source_company_id in holdout_set
                    else (ctx.split if ctx is not None else EvalSplit.TRAIN)
                )
                desensitized_obj_id = (
                    ctx.desensitized_input_object_id
                    if ctx is not None and ctx.desensitized_input_object_id is not None
                    else f"obj-desens-{dedup_key[:12]}"
                )
                release_audit_id = (
                    ctx.release_audit_id
                    if ctx is not None and ctx.release_audit_id is not None
                    else f"audit-rel-{dedup_key[:12]}"
                )
                input_sha256 = (
                    ctx.input_sha256
                    if ctx is not None and ctx.input_sha256 is not None
                    else canonical_sha256(
                        {
                            "desensitized_input_object_id": desensitized_obj_id,
                            "expected_fields": expected_fields,
                            "dedup_key": dedup_key,
                        }
                    )
                )
                golden_draft = GoldenSampleDraftExport(
                    draft_id=f"gold-draft-{dedup_key[:12]}",
                    dataset_key=dataset_key,
                    source_correction_id=review.correction_id,
                    review_audit_id=review.review_audit_id,
                    release_audit_id=release_audit_id,
                    dedup_key=dedup_key,
                    source_company_id=source_company_id,
                    split=target_split,
                    sensitivity_level=SensitivityLevel.NON_SENSITIVE,
                    desensitized_input_object_id=desensitized_obj_id,
                    input_sha256=input_sha256,
                    evidence=clean_evidence,
                    expected_fields=expected_fields,
                    auto_frozen=False,
                )
                self._state.golden_drafts_by_dedup[dedup_key] = golden_draft
            golden_drafts.append(golden_draft)

        export_digest = canonical_sha256(
            {"dedup_keys": dedup_keys, "base": base_rule_version, "ds": dataset_key}
        )
        export_id = f"exp-{export_digest[:12]}"
        batch = FeedbackExportBatch(
            export_id=export_id,
            approved_reviews=unique_reviews,
            rule_drafts=rule_drafts,
            golden_sample_drafts=golden_drafts,
            dedup_keys=dedup_keys,
            holdout_company_ids=sorted(holdout_set),
            auto_published=False,
        )
        is_new_batch = export_id not in self._state.export_batches
        self._state.export_batches[export_id] = batch
        if is_new_batch:
            self._record_audit(
                action=AuditAction.FEEDBACK_EXPORTED,
                resource_type="feedback_export_batch",
                resource_id=export_id,
                actor_id=unique_reviews[0].reviewed_by,
                decision="ALLOW",
                context={
                    "rule_draft_count": len(rule_drafts),
                    "golden_draft_count": len(golden_drafts),
                    "dedup_keys": dedup_keys,
                    "auto_published": False,
                },
            )
            if self._postgres_repo is not None:
                self._postgres_repo.persist_export_drafts(
                    batch,
                    actor_id=unique_reviews[0].reviewed_by,
                )
        self.save_state()
        return batch

    def export_approved_from_state(
        self,
        *,
        holdout_company_ids: list[str],
        base_rule_version: str,
        dataset_key: str,
        sanitize_golden: bool = True,
    ) -> tuple[FeedbackExportBatch, ExportStats]:
        """Export only independently approved reviews from state (zero backflow otherwise)."""
        eligible_reviews: list[FeedbackReviewResult] = []
        skipped_unreviewed = 0
        skipped_rejected = 0
        skipped_self_review = 0

        for corr_id in sorted(self._state.corrections):
            corr = self._state.corrections[corr_id]
            if corr.reviewed_by is not None and corr.actor_id == corr.reviewed_by:
                skipped_self_review += 1
                continue
            if corr.review_status == ReviewStatus.PENDING:
                if corr.review_result is not None:
                    raise _feedback_error(
                        ErrorCode.TASK_STATE_CONFLICT,
                        f"Pending correction {corr_id!r} carries unexpected review_result",
                        ref_id=corr_id,
                    )
                skipped_unreviewed += 1
                continue
            if corr.review_status == ReviewStatus.REJECTED:
                if (
                    corr.review_result is not None
                    and not _review_matches_pending_record(corr, corr.review_result)
                ):
                    raise _feedback_error(
                        ErrorCode.TASK_STATE_CONFLICT,
                        f"Rejected correction {corr_id!r} has mismatched review_result",
                        ref_id=corr_id,
                    )
                skipped_rejected += 1
                continue
            if not corr.evidence_verified or not corr.scope_verified or corr.reviewed_by is None:
                skipped_unreviewed += 1
                continue
            review_obj = corr.review_result
            if review_obj is None or review_obj.review_status != ReviewStatus.APPROVED:
                skipped_unreviewed += 1
                continue
            if review_obj.reviewed_by == corr.actor_id:
                skipped_self_review += 1
                continue
            if (
                not _review_matches_pending_record(corr, review_obj)
                or self._state.reviews.get(corr_id) != review_obj
            ):
                raise _feedback_error(
                    ErrorCode.TASK_STATE_CONFLICT,
                    f"Correction {corr_id!r} review_result does not match "
                    "PendingCorrectionRecord",
                    ref_id=corr_id,
                )
            ctx = self._state.contexts.get(corr_id)
            if ctx is not None and ctx.actor_id == review_obj.reviewed_by:
                skipped_self_review += 1
                continue
            eligible_reviews.append(review_obj)

        # Standalone reviews without a verified PendingCorrectionRecord are strictly forbidden.
        for corr_id in sorted(self._state.reviews):
            if corr_id not in self._state.corrections:
                raise _feedback_error(
                    ErrorCode.TASK_STATE_CONFLICT,
                    f"Standalone review {corr_id!r} without verified "
                    "PendingCorrectionRecord is forbidden",
                    ref_id=corr_id,
                )

        batch = self.export_feedback(
            eligible_reviews,
            holdout_company_ids=holdout_company_ids,
            base_rule_version=base_rule_version,
            dataset_key=dataset_key,
            sanitize_golden=sanitize_golden,
        )
        stats = ExportStats(
            approved_review_count=len(batch.approved_reviews),
            skipped_unreviewed_count=skipped_unreviewed,
            skipped_rejected_count=skipped_rejected,
            skipped_self_review_count=skipped_self_review,
            rule_draft_count=len(batch.rule_drafts),
            golden_draft_count=len(batch.golden_sample_drafts),
            auto_published=False,
            training_executed=False,
            deployed=False,
        )
        return batch, stats

    def build_sft_manifest(
        self,
        records: list[SftJsonlRecord],
        provenance: list[SftSampleProvenance],
        *,
        holdout_company_ids: list[str],
        export_filter_policy: str,
        jsonl_object_id: str,
        jsonl_sha256: str,
    ) -> SftExportManifest:
        """Validate holdout isolation and emit controlled SFT/LoRA JSONL manifest metadata."""
        if len(records) != len(provenance):
            raise _feedback_error(
                ErrorCode.REQ_INVALID,
                f"SFT records count ({len(records)}) must match "
                f"provenance count ({len(provenance)})",
                ref_id=jsonl_object_id,
                scope=ErrorScope.REQUEST,
            )

        holdout_set = set(holdout_company_ids)
        seen_hashes: set[str] = set()
        for idx, (rec, prov) in enumerate(zip(records, provenance, strict=True)):
            if prov.source_company_id in holdout_set:
                raise _feedback_error(
                    ErrorCode.EVAL_DATASET_INVALID,
                    "SFT manifest violates holdout isolation for company "
                    f"{prov.source_company_id!r}",
                    ref_id=prov.sample_id,
                )
            if prov.sample_hash in seen_hashes:
                raise _feedback_error(
                    ErrorCode.EVAL_DATASET_INVALID,
                    f"Duplicate sample_hash in SFT manifest: {prov.sample_hash}",
                    ref_id=prov.sample_id,
                )
            seen_hashes.add(prov.sample_hash)

            for msg in rec.messages:
                assert_no_pii_or_credentials(
                    msg.content,
                    ref_id=prov.sample_id,
                    context_label=f"SFT record[{idx}].{msg.role}",
                )

        manifest_digest = canonical_sha256(
            {
                "jsonl_sha256": jsonl_sha256,
                "policy": export_filter_policy,
                "count": len(records),
            }
        )
        manifest_id = f"sft-manifest-{manifest_digest[:12]}"
        manifest = SftExportManifest(
            manifest_id=manifest_id,
            export_filter_policy=export_filter_policy,
            jsonl_object_id=jsonl_object_id,
            jsonl_sha256=jsonl_sha256,
            holdout_company_ids=sorted(holdout_set),
            entries=list(provenance),
            credentials_checked=True,
            training_executed=False,
            deployed=False,
        )
        self._state.sft_manifests[manifest_id] = manifest
        self.save_state()
        return manifest

    def prepare_sft_export(
        self,
        *,
        high_score_candidates: Sequence[TrainHighScoreCandidate] | None = None,
        approved_reviews: Sequence[FeedbackReviewResult] | None = None,
        holdout_company_ids: Sequence[str] = (),
        export_filter_policy: str = "train-high-score-or-approved@1",
        min_high_score: float = 0.90,
        jsonl_object_id: str = "obj-sft-train-jsonl",
    ) -> SftExportOutcome:
        """Filter, sanitize, deduplicate, and format SFT/LoRA JSONL outputs."""
        holdout_set = set(holdout_company_ids)
        records: list[SftJsonlRecord] = []
        provenance: list[SftSampleProvenance] = []
        seen_hashes: set[str] = set()

        high_score_count = 0
        approved_corr_count = 0
        excluded_holdout_count = 0
        excluded_unapproved_count = 0
        deduplicated_count = 0

        candidates = (
            list(high_score_candidates)
            if high_score_candidates is not None
            else list(self._state.high_score_candidates)
        )
        for cand in sorted(candidates, key=lambda c: c.sample_id):
            if cand.source_company_id in holdout_set or cand.split == EvalSplit.HOLDOUT:
                excluded_holdout_count += 1
                continue
            if cand.split != EvalSplit.TRAIN:
                excluded_unapproved_count += 1
                continue
            if (
                cand.score < min_high_score
                or not cand.human_verified_truth
                or not cand.matches_filter_policy
            ):
                excluded_unapproved_count += 1
                continue

            record, _ = build_sanitized_sft_record(
                system_prompt=cand.system_prompt,
                ir_payload=cand.ir_payload,
                truth_payload=cand.truth_payload,
                doc_id=cand.sample_id,
                forbidden_literals=cand.forbidden_literals,
            )
            record_dict = record.model_dump(mode="json")
            record_sha = canonical_sha256(record_dict)
            sample_hash = canonical_sha256(
                {
                    "kind": "TRAIN_HIGH_SCORE",
                    "prompt_version": cand.prompt_version,
                    "record_sha256": record_sha,
                }
            )
            if sample_hash in seen_hashes:
                deduplicated_count += 1
                continue
            seen_hashes.add(sample_hash)

            records.append(record)
            provenance.append(
                SftSampleProvenance(
                    sample_id=f"sft-hs-{cand.sample_id}",
                    sample_hash=sample_hash,
                    prompt_version=cand.prompt_version,
                    source_kind="TRAIN_HIGH_SCORE",
                    source_company_id=cand.source_company_id,
                    split=EvalSplit.TRAIN,
                    sensitivity_level=SensitivityLevel.NON_SENSITIVE,
                    approval_audit_id=cand.approval_audit_id,
                    release_audit_id=cand.release_audit_id,
                    record_sha256=record_sha,
                )
            )
            high_score_count += 1

        review_pool = (
            list(approved_reviews)
            if approved_reviews is not None
            else list(self._state.reviews.values())
        )
        for rev in sorted(review_pool, key=lambda r: (r.dedup_key, r.correction_id)):
            pending = self._state.corrections.get(rev.correction_id)
            if rev.review_status != ReviewStatus.APPROVED:
                excluded_unapproved_count += 1
                continue
            if (
                pending is None
                or pending.review_status != ReviewStatus.APPROVED
                or pending.actor_id == rev.reviewed_by
                or pending.reviewed_by is None
                or pending.reviewed_by != rev.reviewed_by
                or not pending.evidence_verified
                or not pending.scope_verified
                or pending.review_result is None
                or pending.review_result != rev
                or not _review_matches_pending_record(pending, rev)
                or self._state.reviews.get(rev.correction_id) != rev
            ):
                excluded_unapproved_count += 1
                continue

            ctx = self._state.contexts.get(rev.correction_id)
            if ctx is None:
                continue
            if ctx.actor_id == rev.reviewed_by:
                excluded_unapproved_count += 1
                continue
            if ctx.source_company_id in holdout_set or ctx.split == EvalSplit.HOLDOUT:
                excluded_holdout_count += 1
                continue

            ir_payload = (
                ctx.ir_payload
                if ctx.ir_payload is not None
                else {
                    "schema_version": "ir.v1",
                    "doc_id": ctx.evidence[0].doc_id,
                    "pages": [
                        {
                            "page": ev.page,
                            "markdown": ev.evidence_snippet or "",
                        }
                        for ev in ctx.evidence
                    ],
                }
            )
            truth_payload = (
                ctx.truth_payload
                if ctx.truth_payload is not None
                else (
                    {"fields": ctx.expected_fields}
                    if ctx.expected_fields
                    else {
                        "fields": {
                            ctx.field_path: (
                                ctx.new_value
                                if ctx.new_value is not None
                                else "VERIFIED_CORRECTION"
                            )
                        }
                    }
                )
            )

            record, _ = build_sanitized_sft_record(
                system_prompt=ctx.system_prompt,
                ir_payload=ir_payload,
                truth_payload=truth_payload,
                doc_id=rev.correction_id,
                forbidden_literals=ctx.forbidden_literals,
            )
            record_dict = record.model_dump(mode="json")
            record_sha = canonical_sha256(record_dict)
            sample_hash = canonical_sha256(
                {
                    "kind": "APPROVED_CORRECTION",
                    "dedup_key": rev.dedup_key,
                    "prompt_version": ctx.prompt_version,
                    "record_sha256": record_sha,
                }
            )
            if sample_hash in seen_hashes:
                deduplicated_count += 1
                continue
            seen_hashes.add(sample_hash)

            release_audit_id = ctx.release_audit_id or f"audit-rel-{rev.dedup_key[:12]}"
            records.append(record)
            provenance.append(
                SftSampleProvenance(
                    sample_id=f"sft-corr-{rev.correction_id}",
                    sample_hash=sample_hash,
                    prompt_version=ctx.prompt_version,
                    source_kind="APPROVED_CORRECTION",
                    source_company_id=ctx.source_company_id,
                    split=EvalSplit.TRAIN,
                    sensitivity_level=SensitivityLevel.NON_SENSITIVE,
                    approval_audit_id=rev.review_audit_id,
                    release_audit_id=release_audit_id,
                    record_sha256=record_sha,
                )
            )
            approved_corr_count += 1

        jsonl_lines = [rec.model_dump_json() for rec in records]
        jsonl_text = ("\n".join(jsonl_lines) + "\n") if jsonl_lines else ""
        hs_lines = [
            rec.model_dump_json()
            for rec, prov in zip(records, provenance, strict=True)
            if prov.source_kind == "TRAIN_HIGH_SCORE"
        ]
        corr_lines = [
            rec.model_dump_json()
            for rec, prov in zip(records, provenance, strict=True)
            if prov.source_kind == "APPROVED_CORRECTION"
        ]
        high_score_jsonl_text = ("\n".join(hs_lines) + "\n") if hs_lines else ""
        approved_correction_jsonl_text = ("\n".join(corr_lines) + "\n") if corr_lines else ""
        import hashlib

        jsonl_sha256 = hashlib.sha256(jsonl_text.encode("utf-8")).hexdigest()
        manifest = self.build_sft_manifest(
            records,
            provenance,
            holdout_company_ids=list(holdout_set),
            export_filter_policy=export_filter_policy,
            jsonl_object_id=jsonl_object_id,
            jsonl_sha256=jsonl_sha256,
        )
        return SftExportOutcome(
            records=records,
            manifest=manifest,
            jsonl_text=jsonl_text,
            high_score_jsonl_text=high_score_jsonl_text,
            approved_correction_jsonl_text=approved_correction_jsonl_text,
            high_score_count=high_score_count,
            approved_correction_count=approved_corr_count,
            excluded_holdout_count=excluded_holdout_count,
            excluded_unapproved_count=excluded_unapproved_count,
            deduplicated_count=deduplicated_count,
        )


class AccessContextFactory:
    """Factory helpers for RBAC AccessContext construction."""

    @staticmethod
    def for_feedback_review(
        *,
        actor_id: OpaqueId,
        correction_id: OpaqueId,
        now: datetime,
    ) -> Any:
        from apd.policy import AccessContext

        return AccessContext(
            permission=Permission.FEEDBACK_REVIEW,
            resource_author_id=actor_id,
            resource_id=correction_id,
            now=now,
        )


__all__ = [
    "ExportStats",
    "LocalFeedbackService",
    "SftExportOutcome",
    "compute_feedback_dedup_key",
]
