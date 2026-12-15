"""Canonical 35 error codes, HTTP status mapping, and desensitized error items."""

from __future__ import annotations

from enum import StrEnum

from pydantic import Field

from apd.contracts.base import ContractModel
from apd.contracts.enums import ErrorScope


class ErrorCode(StrEnum):
    """All 35 stable API & domain error codes (API design §7)."""

    # Request & Upload (6)
    REQ_INVALID = "REQ_INVALID"
    UPLOAD_LIMIT = "UPLOAD_LIMIT"
    UPLOAD_FORMAT = "UPLOAD_FORMAT"
    UPLOAD_CHECKSUM = "UPLOAD_CHECKSUM"
    UPLOAD_INCOMPLETE = "UPLOAD_INCOMPLETE"
    UPLOAD_EXPIRED = "UPLOAD_EXPIRED"

    # Idempotency & Concurrency (5)
    REQ_IN_PROGRESS = "REQ_IN_PROGRESS"
    REQ_IDEMPOTENCY_CONFLICT = "REQ_IDEMPOTENCY_CONFLICT"
    TASK_STATE_CONFLICT = "TASK_STATE_CONFLICT"
    REQ_PRECONDITION = "REQ_PRECONDITION"
    REQ_VERSION_CONFLICT = "REQ_VERSION_CONFLICT"

    # Identity & Policy (5)
    AUTH_REQUIRED = "AUTH_REQUIRED"
    AUTH_FORBIDDEN = "AUTH_FORBIDDEN"
    POLICY_SENSITIVE_EXTERNAL_PARSE = "POLICY_SENSITIVE_EXTERNAL_PARSE"
    POLICY_EGRESS_DENIED = "POLICY_EGRESS_DENIED"
    RESOURCE_NOT_FOUND = "RESOURCE_NOT_FOUND"

    # Business & Evidence (7)
    PARSE_INVALID_IR = "PARSE_INVALID_IR"
    PARSE_PAGE_FAILED = "PARSE_PAGE_FAILED"
    FIELD_REQUIRED_MISSING = "FIELD_REQUIRED_MISSING"
    FIELD_EVIDENCE_INVALID = "FIELD_EVIDENCE_INVALID"
    TEMPLATE_UNSUPPORTED = "TEMPLATE_UNSUPPORTED"
    TEMPLATE_MAPPING_INVALID = "TEMPLATE_MAPPING_INVALID"
    PDF_VERIFY_FAILED = "PDF_VERIFY_FAILED"

    # Evaluation & Model (3)
    EVAL_DATASET_INVALID = "EVAL_DATASET_INVALID"
    EVAL_BUDGET_EXCEEDED = "EVAL_BUDGET_EXCEEDED"
    MODEL_SCHEMA_INVALID = "MODEL_SCHEMA_INVALID"

    # Stream & Capacity (3)
    EVENT_CURSOR_EXPIRED = "EVENT_CURSOR_EXPIRED"
    SYS_RATE_LIMITED = "SYS_RATE_LIMITED"
    SYS_OVERLOADED = "SYS_OVERLOADED"

    # Upstream Dependencies (4)
    UPSTREAM_RATE_LIMITED = "UPSTREAM_RATE_LIMITED"
    UPSTREAM_TIMEOUT = "UPSTREAM_TIMEOUT"
    UPSTREAM_CIRCUIT_OPEN = "UPSTREAM_CIRCUIT_OPEN"
    UPSTREAM_INVALID_RESPONSE = "UPSTREAM_INVALID_RESPONSE"

    # Infrastructure (2)
    SYS_UNAVAILABLE = "SYS_UNAVAILABLE"
    SYS_INTERNAL = "SYS_INTERNAL"


ERROR_HTTP_STATUS: dict[ErrorCode, int] = {
    ErrorCode.REQ_INVALID: 400,
    ErrorCode.UPLOAD_LIMIT: 413,
    ErrorCode.UPLOAD_FORMAT: 415,
    ErrorCode.UPLOAD_CHECKSUM: 422,
    ErrorCode.UPLOAD_INCOMPLETE: 409,
    ErrorCode.UPLOAD_EXPIRED: 410,
    ErrorCode.REQ_IN_PROGRESS: 409,
    ErrorCode.REQ_IDEMPOTENCY_CONFLICT: 409,
    ErrorCode.TASK_STATE_CONFLICT: 409,
    ErrorCode.REQ_PRECONDITION: 428,
    ErrorCode.REQ_VERSION_CONFLICT: 412,
    ErrorCode.AUTH_REQUIRED: 401,
    ErrorCode.AUTH_FORBIDDEN: 403,
    ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE: 403,
    ErrorCode.POLICY_EGRESS_DENIED: 403,
    ErrorCode.RESOURCE_NOT_FOUND: 404,
    ErrorCode.PARSE_INVALID_IR: 422,
    ErrorCode.PARSE_PAGE_FAILED: 422,
    ErrorCode.FIELD_REQUIRED_MISSING: 422,
    ErrorCode.FIELD_EVIDENCE_INVALID: 422,
    ErrorCode.TEMPLATE_UNSUPPORTED: 422,
    ErrorCode.TEMPLATE_MAPPING_INVALID: 422,
    ErrorCode.PDF_VERIFY_FAILED: 422,
    ErrorCode.EVAL_DATASET_INVALID: 422,
    ErrorCode.EVAL_BUDGET_EXCEEDED: 422,
    ErrorCode.MODEL_SCHEMA_INVALID: 422,
    ErrorCode.EVENT_CURSOR_EXPIRED: 410,
    ErrorCode.SYS_RATE_LIMITED: 429,
    ErrorCode.SYS_OVERLOADED: 503,
    ErrorCode.UPSTREAM_RATE_LIMITED: 429,
    ErrorCode.UPSTREAM_TIMEOUT: 504,
    ErrorCode.UPSTREAM_CIRCUIT_OPEN: 503,
    ErrorCode.UPSTREAM_INVALID_RESPONSE: 502,
    ErrorCode.SYS_UNAVAILABLE: 503,
    ErrorCode.SYS_INTERNAL: 500,
}


class ErrorItem(ContractModel):
    """Structured error item without echoing raw client values."""

    scope: ErrorScope
    ref_id: str = Field(min_length=1)
    code: ErrorCode
    retryable: bool
    page: int | None = Field(default=None, ge=1)
    field_path: str | None = None
    retry_after_seconds: int | None = Field(default=None, ge=0)


class ApdContractError(Exception):
    """Domain exception carrying a canonical ErrorCode and desensitized items."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        errors: list[ErrorItem] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = ERROR_HTTP_STATUS[code]
        self.errors = errors or []
