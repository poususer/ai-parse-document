"""Tests for v1.1 enums, error codes, HTTP mappings, and state-machine tables."""

from __future__ import annotations

import pytest

from apd.contracts import (
    CATEGORY_AUTHORITY,
    ERROR_HTTP_STATUS,
    TASK_STAGE_SEQUENCE,
    VISUAL_EVIDENCE_CATEGORIES,
    AlertLevel,
    ApdContractError,
    AuthorityLevel,
    ConfirmationStatus,
    DocumentCategory,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    RoleCode,
    SseEventType,
    TaskKind,
    TaskStage,
    TaskStatus,
    ValueSourceTier,
)


def test_document_categories_and_authority_levels() -> None:
    expected_categories = {
        "IRS_CP575_EIN",
        "ARTICLES_OF_ORG",
        "SOS_FILING_APPROVAL",
        "PERSONAL_ID_PASSPORT",
        "ADDRESS_VERIFICATION",
        "CLIENT_TEXT_NOTE_PII",
        "CLIENT_TEXT_CONTACT",
        "PERSONAL_ID_DL_BACK",
        "VISUAL_EVIDENCE_STREETVIEW",
        "VISUAL_EVIDENCE_SELFIE",
    }
    assert {c.value for c in DocumentCategory} == expected_categories
    assert len(DocumentCategory) == 10
    assert set(CATEGORY_AUTHORITY.keys()) == set(DocumentCategory)
    assert CATEGORY_AUTHORITY[DocumentCategory.IRS_CP575_EIN] == AuthorityLevel.LEVEL_1
    assert CATEGORY_AUTHORITY[DocumentCategory.ARTICLES_OF_ORG] == AuthorityLevel.LEVEL_1
    assert CATEGORY_AUTHORITY[DocumentCategory.SOS_FILING_APPROVAL] == AuthorityLevel.LEVEL_2
    assert CATEGORY_AUTHORITY[DocumentCategory.PERSONAL_ID_PASSPORT] == AuthorityLevel.LEVEL_2
    assert CATEGORY_AUTHORITY[DocumentCategory.ADDRESS_VERIFICATION] == AuthorityLevel.LEVEL_3
    assert CATEGORY_AUTHORITY[DocumentCategory.CLIENT_TEXT_NOTE_PII] == AuthorityLevel.LEVEL_4
    assert CATEGORY_AUTHORITY[DocumentCategory.CLIENT_TEXT_CONTACT] == AuthorityLevel.LEVEL_4
    assert CATEGORY_AUTHORITY[DocumentCategory.PERSONAL_ID_DL_BACK] is None
    assert {
        DocumentCategory.VISUAL_EVIDENCE_STREETVIEW,
        DocumentCategory.VISUAL_EVIDENCE_SELFIE,
    } == VISUAL_EVIDENCE_CATEGORIES


def test_task_kinds_statuses_stages_and_sse_events() -> None:
    assert [k.value for k in TaskKind] == [
        "PARSE",
        "TEMPLATE_IMPORT",
        "FILL",
        "PARSER_EVAL",
        "LLM_EVAL",
    ]
    assert [s.value for s in TaskStatus] == [
        "QUEUED",
        "RUNNING",
        "SUCCEEDED",
        "PARTIAL_SUCCESS",
        "FAILED",
        "CANCELLED",
    ]
    assert [c.value for c in ConfirmationStatus] == [
        "AUTO_CONFIRMED",
        "HUMAN_CONFIRMED",
        "LOW_CONFIDENCE",
        "CONFLICT",
        "MISSING",
    ]
    assert [t.value for t in ValueSourceTier] == [
        "DOCUMENT_EXTRACTED",
        "RULE_DERIVED",
        "TEMPLATE_DEFAULT",
        "ABSTAIN_NULL",
    ]
    assert [a.value for a in AlertLevel] == ["GREEN", "YELLOW", "RED"]
    assert [r.value for r in RoleCode] == ["OPERATOR", "REVIEWER", "ADMIN"]
    assert [e.value for e in SseEventType] == [
        "stage_changed",
        "doc_parsed",
        "field_extracted",
        "pdf_ready",
        "eval_progress",
        "error",
    ]
    assert TASK_STAGE_SEQUENCE[TaskKind.FILL] == (
        TaskStage.VALIDATE,
        TaskStage.EXTRACT,
        TaskStage.FUSE,
        TaskStage.MAP,
        TaskStage.RENDER,
        TaskStage.VERIFY,
        TaskStage.STORE,
    )
    assert set(TASK_STAGE_SEQUENCE.keys()) == set(TaskKind)


def test_thirty_five_error_codes_and_http_statuses() -> None:
    assert len(ErrorCode) == 35
    assert set(ERROR_HTTP_STATUS.keys()) == set(ErrorCode)
    assert ERROR_HTTP_STATUS[ErrorCode.REQ_INVALID] == 400
    assert ERROR_HTTP_STATUS[ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE] == 403
    assert ERROR_HTTP_STATUS[ErrorCode.POLICY_EGRESS_DENIED] == 403
    assert ERROR_HTTP_STATUS[ErrorCode.REQ_PRECONDITION] == 428
    assert ERROR_HTTP_STATUS[ErrorCode.REQ_VERSION_CONFLICT] == 412
    assert ERROR_HTTP_STATUS[ErrorCode.PDF_VERIFY_FAILED] == 422

    item = ErrorItem(
        scope=ErrorScope.BATCH,
        ref_id="batch-1",
        code=ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE,
        retryable=False,
    )
    err = ApdContractError(
        ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE,
        "External parse denied for sensitive batch",
        errors=[item],
    )
    assert err.http_status == 403
    assert err.errors == [item]

    with pytest.raises(ValueError):
        ErrorItem(
            scope=ErrorScope.TASK,
            ref_id="task-1",
            code=ErrorCode.REQ_INVALID,
            retryable=False,
            unknown_field="forbidden",  # type: ignore[call-arg]
        )
