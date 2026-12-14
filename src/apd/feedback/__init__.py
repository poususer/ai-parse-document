"""Wave 3 W34 offline feedback review, draft export, and SFT/LoRA JSONL package."""

from apd.feedback.cli import build_parser, main
from apd.feedback.sanitization import (
    assert_no_pii_or_credentials,
    build_devalued_rule_payload,
    build_sanitized_sft_record,
    canonical_json_bytes,
    canonical_sha256,
    find_forbidden_rule_key,
    sanitize_payload_for_export,
    sanitize_text_for_export,
)
from apd.feedback.service import (
    ExportStats,
    LocalFeedbackService,
    SftExportOutcome,
    compute_feedback_dedup_key,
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

__all__ = [
    "CorrectionExportContext",
    "ExportStats",
    "FeedbackAuditEntry",
    "FeedbackWorkspaceState",
    "JsonFeedbackStateStore",
    "LocalFeedbackService",
    "PendingCorrectionRecord",
    "PostgresFeedbackRepository",
    "SftExportOutcome",
    "TrainHighScoreCandidate",
    "assert_no_pii_or_credentials",
    "build_devalued_rule_payload",
    "build_parser",
    "build_sanitized_sft_record",
    "canonical_json_bytes",
    "canonical_sha256",
    "compute_feedback_dedup_key",
    "find_forbidden_rule_key",
    "main",
    "sanitize_payload_for_export",
    "sanitize_text_for_export",
]
