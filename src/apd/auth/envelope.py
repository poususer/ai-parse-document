"""Standard `/api/v1` envelope, desensitized error handlers, signed cursors, and ETag helpers."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import uuid
from datetime import datetime
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from apd.contracts import (
    ERROR_HTTP_STATUS,
    ApdContractError,
    ApiEnvelope,
    ErrorCode,
    ErrorItem,
    ErrorScope,
)

_SENSITIVE_AUDIT_KEYS: frozenset[str] = frozenset(
    {
        "password",
        "credential",
        "secret",
        "token",
        "access_token",
        "refresh_token",
        "authorization",
        "cookie",
        "raw_value",
        "plaintext",
        "evidence_snippet",
        "signed_url",
        "query_string",
        "body",
        "payload",
    }
)


def extract_request_id(request: Request) -> uuid.UUID:
    """Resolve X-Request-ID as a UUID or generate a fresh UUIDv4."""
    existing = getattr(request.state, "request_id", None)
    if isinstance(existing, uuid.UUID):
        return existing

    raw = request.headers.get("X-Request-ID")
    if raw:
        try:
            parsed = uuid.UUID(raw.strip())
            request.state.request_id = parsed
            return parsed
        except ValueError:
            pass
    generated = uuid.uuid4()
    request.state.request_id = generated
    return generated


def success_response(
    *,
    request_id: uuid.UUID | str,
    data: Any,
    status_code: int = 200,
    code: str = "OK",
    message: str = "成功",
    meta: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    no_store: bool = True,
) -> JSONResponse:
    """Build a standard `/api/v1` JSONResponse envelope with `X-Request-ID`."""
    req_str = str(request_id)
    envelope = ApiEnvelope[Any](
        request_id=req_str,
        code=code,
        message=message,
        data=data,
        errors=[],
        meta=meta or {},
    )
    resp_headers: dict[str, str] = {"X-Request-ID": req_str}
    if no_store:
        resp_headers["Cache-Control"] = "no-store"
    if headers:
        resp_headers.update(headers)
    return JSONResponse(
        status_code=status_code,
        content=envelope.model_dump(mode="json"),
        headers=resp_headers,
    )


def error_response(
    *,
    request_id: uuid.UUID | str,
    exc: ApdContractError,
    retry_after_seconds: int | None = None,
) -> JSONResponse:
    """Build a desensitized `/api/v1` error JSONResponse (`data=null`)."""
    req_str = str(request_id)
    envelope = ApiEnvelope[None](
        request_id=req_str,
        code=exc.code.value,
        message=exc.message,
        data=None,
        errors=exc.errors,
        meta={},
    )
    headers: dict[str, str] = {
        "X-Request-ID": req_str,
        "Cache-Control": "no-store",
    }
    effective_retry = retry_after_seconds
    if effective_retry is None:
        for item in exc.errors:
            if item.retry_after_seconds is not None:
                effective_retry = item.retry_after_seconds
                break
    if effective_retry is None and exc.code in {
        ErrorCode.REQ_IN_PROGRESS,
        ErrorCode.SYS_RATE_LIMITED,
        ErrorCode.SYS_OVERLOADED,
        ErrorCode.UPSTREAM_RATE_LIMITED,
    }:
        effective_retry = 2
    if effective_retry is not None:
        headers["Retry-After"] = str(effective_retry)

    return JSONResponse(
        status_code=exc.http_status,
        content=envelope.model_dump(mode="json"),
        headers=headers,
    )


def register_exception_handlers(app: FastAPI) -> None:
    """Install canonical APD v1.1 exception handlers on a FastAPI app."""

    @app.exception_handler(ApdContractError)
    async def _handle_contract_error(request: Request, exc: ApdContractError) -> JSONResponse:
        req_id = extract_request_id(request)
        return error_response(request_id=req_id, exc=exc)

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        req_id = extract_request_id(request)
        items: list[ErrorItem] = []
        for err in exc.errors()[:10]:
            loc = err.get("loc", ())
            loc_str = ".".join(str(part) for part in loc if part != "body") or "request"
            items.append(
                ErrorItem(
                    scope=ErrorScope.REQUEST,
                    ref_id=loc_str[:128],
                    code=ErrorCode.REQ_INVALID,
                    retryable=False,
                )
            )
        contract_exc = ApdContractError(
            ErrorCode.REQ_INVALID,
            "Invalid request parameters",
            errors=items,
        )
        return error_response(request_id=req_id, exc=contract_exc)

    @app.exception_handler(Exception)
    async def _handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        req_id = extract_request_id(request)
        contract_exc = ApdContractError(
            ErrorCode.SYS_INTERNAL,
            "Internal server error",
            errors=[
                ErrorItem(
                    scope=ErrorScope.REQUEST,
                    ref_id=str(req_id),
                    code=ErrorCode.SYS_INTERNAL,
                    retryable=False,
                )
            ],
        )
        return error_response(request_id=req_id, exc=contract_exc)


def sanitize_audit_context(context: dict[str, Any] | None) -> dict[str, Any]:
    """Strip disallowed sensitive keys before writing to `audit_logs.context`."""
    if not context:
        return {}
    cleaned: dict[str, Any] = {}
    for key, val in context.items():
        if key.lower() in _SENSITIVE_AUDIT_KEYS:
            continue
        if isinstance(val, dict):
            cleaned[key] = sanitize_audit_context(val)
        elif isinstance(val, list):
            cleaned[key] = [
                sanitize_audit_context(item) if isinstance(item, dict) else item for item in val
            ]
        else:
            cleaned[key] = val
    return cleaned


def encode_signed_cursor(
    *,
    secret: str,
    user_id: str,
    permission_fingerprint: str,
    filters: dict[str, Any],
    sort_field: str,
    descending: bool,
    last_values: list[Any],
) -> str:
    """Encode an HMAC-signed cursor bound to subject, permissions, filters, sort, and tuple."""
    payload = {
        "u": user_id,
        "p": permission_fingerprint,
        "f": hashlib.sha256(
            json.dumps(filters, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
        ).hexdigest(),
        "s": sort_field,
        "d": descending,
        "v": last_values,
    }
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True, default=str).encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).digest()
    token_body = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    token_sig = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
    return f"{token_body}.{token_sig}"


def decode_signed_cursor(
    cursor: str,
    *,
    secret: str,
    user_id: str,
    permission_fingerprint: str,
    filters: dict[str, Any],
    sort_field: str,
    descending: bool,
) -> list[Any]:
    """Decode and validate an HMAC-signed pagination cursor; raise REQ_INVALID on mismatch."""
    try:
        body_b64, sig_b64 = cursor.split(".", 1)
        body_padded = body_b64 + "=" * (-len(body_b64) % 4)
        sig_padded = sig_b64 + "=" * (-len(sig_b64) % 4)
        raw = base64.urlsafe_b64decode(body_padded.encode("ascii"))
        provided_sig = base64.urlsafe_b64decode(sig_padded.encode("ascii"))
    except Exception as exc:
        raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid pagination cursor") from exc

    expected_sig = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).digest()
    if not hmac.compare_digest(provided_sig, expected_sig):
        raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid pagination cursor signature")

    try:
        parsed = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ApdContractError(ErrorCode.REQ_INVALID, "Corrupt pagination cursor") from exc

    expected_filter_hash = hashlib.sha256(
        json.dumps(filters, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()

    if (
        not isinstance(parsed, dict)
        or parsed.get("u") != user_id
        or parsed.get("p") != permission_fingerprint
        or parsed.get("f") != expected_filter_hash
        or parsed.get("s") != sort_field
        or parsed.get("d") != descending
        or not isinstance(parsed.get("v"), list)
    ):
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            "Pagination cursor is no longer valid for this principal or query",
        )
    return list(parsed["v"])


def format_etag(revision: int) -> str:
    """Format strong integer revision ETag header."""
    return f'"{revision}"'


def parse_if_match(if_match: str | None) -> int:
    """Parse strong integer ETag from If-Match; raise 428 if missing, 400 if malformed."""
    if if_match is None or not if_match.strip():
        raise ApdContractError(
            ErrorCode.REQ_PRECONDITION,
            "If-Match header is required",
            errors=[
                ErrorItem(
                    scope=ErrorScope.REQUEST,
                    ref_id="If-Match",
                    code=ErrorCode.REQ_PRECONDITION,
                    retryable=False,
                )
            ],
        )
    cleaned = if_match.strip()
    if cleaned.startswith("W/"):
        raise ApdContractError(ErrorCode.REQ_INVALID, "Weak ETag is not accepted for If-Match")
    if cleaned.startswith('"') and cleaned.endswith('"') and len(cleaned) >= 3:
        cleaned = cleaned[1:-1]
    if not cleaned.isdigit():
        raise ApdContractError(ErrorCode.REQ_INVALID, "Malformed If-Match ETag")
    return int(cleaned)


def parse_iso_datetime(value: str | None, *, param_name: str) -> datetime | None:
    """Parse optional ISO-8601 UTC timestamp query parameter."""
    if value is None:
        return None
    normalized = value.strip()
    if not normalized:
        raise ApdContractError(ErrorCode.REQ_INVALID, f"{param_name} must not be empty")
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            f"Invalid timestamp format for {param_name}",
        ) from exc
    if dt.tzinfo is None:
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            f"{param_name} must include a timezone offset",
        )
    return dt


__all__ = [
    "ERROR_HTTP_STATUS",
    "decode_signed_cursor",
    "encode_signed_cursor",
    "error_response",
    "extract_request_id",
    "format_etag",
    "parse_if_match",
    "parse_iso_datetime",
    "register_exception_handlers",
    "sanitize_audit_context",
    "success_response",
]
