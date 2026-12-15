"""Isolated external model gateway egress proxy (`uvicorn apd.runtime.model_gateway:app`)."""

from __future__ import annotations

import threading
import time
import uuid
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from apd.contracts import (
    ApdContractError,
    ApiEnvelope,
    ContractModel,
    ErrorCode,
    ErrorItem,
    ErrorScope,
)
from apd.policy import scan_credentials
from apd.runtime.config import RuntimeSettings, get_runtime_settings


class ModelCompleteRequest(ContractModel):
    """Inbound payload sent by `HttpModelTransport.complete`."""

    task_id: str
    call_id: str
    model_alias: str
    prompt: dict[str, Any]
    output_schema: dict[str, Any]
    temperature: float = 0.0
    max_output_tokens: int = 1024


def _resolve_request_id(request: Request) -> str:
    raw = request.headers.get("X-Request-ID")
    if raw:
        try:
            return str(uuid.UUID(raw))
        except ValueError:
            pass
    return str(uuid.uuid4())


def _iter_strings(obj: Any) -> list[str]:
    out: list[str] = []
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            out.extend(_iter_strings(v))
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            out.extend(_iter_strings(item))
    return out


def _validate_target_url(settings: RuntimeSettings) -> str:
    url = settings.external_model_url.strip()
    if not url:
        raise ApdContractError(
            ErrorCode.UPSTREAM_CIRCUIT_OPEN,
            "External model endpoint is not configured",
            errors=[
                ErrorItem(
                    scope=ErrorScope.PROVIDER,
                    ref_id="model-gateway",
                    code=ErrorCode.UPSTREAM_CIRCUIT_OPEN,
                    retryable=False,
                )
            ],
        )
    parsed = urlparse(url)
    if parsed.scheme not in {"https", "http"} or not parsed.hostname:
        raise ApdContractError(
            ErrorCode.POLICY_EGRESS_DENIED,
            "External model URL is invalid",
            errors=[
                ErrorItem(
                    scope=ErrorScope.PROVIDER,
                    ref_id="model-gateway",
                    code=ErrorCode.POLICY_EGRESS_DENIED,
                    retryable=False,
                )
            ],
        )
    allowed = {host.lower() for host in settings.allowed_model_hosts}
    if parsed.hostname.lower() not in allowed:
        raise ApdContractError(
            ErrorCode.POLICY_EGRESS_DENIED,
            "External model host is not in allowlist",
            errors=[
                ErrorItem(
                    scope=ErrorScope.PROVIDER,
                    ref_id="model-gateway",
                    code=ErrorCode.POLICY_EGRESS_DENIED,
                    retryable=False,
                )
            ],
        )
    return url


def create_model_gateway_app(
    settings: RuntimeSettings | None = None,
    *,
    transport: httpx.BaseTransport | None = None,
) -> FastAPI:
    """Build standalone FastAPI egress proxy app for external model completions."""
    effective = settings or get_runtime_settings()
    inflight_sem = threading.BoundedSemaphore(effective.gateway_max_inflight)

    app = FastAPI(title="APD Model Gateway Egress Proxy", version="1.1.0")

    @app.exception_handler(ApdContractError)
    def _handle_contract_error(request: Request, exc: ApdContractError) -> JSONResponse:
        req_id = _resolve_request_id(request)
        envelope = ApiEnvelope[None](
            request_id=req_id,
            code=exc.code.value,
            message=exc.message,
            data=None,
            errors=exc.errors,
            meta={},
        )
        return JSONResponse(
            status_code=exc.http_status,
            content=envelope.model_dump(mode="json"),
            headers={"X-Request-ID": req_id, "Cache-Control": "no-store"},
        )

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/complete")
    def complete_model(payload: ModelCompleteRequest) -> JSONResponse:
        # Defense-in-depth: reject any outbound request carrying raw credentials.
        for txt in _iter_strings(payload.prompt):
            if scan_credentials(txt).has_credentials:
                raise ApdContractError(
                    ErrorCode.POLICY_EGRESS_DENIED,
                    "Credential pattern detected in model gateway outbound payload",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.PROVIDER,
                            ref_id=payload.model_alias,
                            code=ErrorCode.POLICY_EGRESS_DENIED,
                            retryable=False,
                        )
                    ],
                )

        target_url = _validate_target_url(effective)
        acquired = inflight_sem.acquire(timeout=0.5)
        if not acquired:
            raise ApdContractError(
                ErrorCode.SYS_OVERLOADED,
                "Model gateway in-flight limit reached",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.PROVIDER,
                        ref_id="model-gateway",
                        code=ErrorCode.SYS_OVERLOADED,
                        retryable=True,
                        retry_after_seconds=2,
                    )
                ],
            )
        try:
            api_key = effective.external_model_api_key.get_secret_value().strip()
            headers: dict[str, str] = {"Content-Type": "application/json"}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"

            timeout = httpx.Timeout(
                connect=effective.gateway_connect_timeout_seconds,
                read=effective.gateway_read_timeout_seconds,
                write=effective.gateway_read_timeout_seconds,
                pool=effective.gateway_connect_timeout_seconds,
            )
            started = time.monotonic()
            try:
                with httpx.Client(
                    follow_redirects=False,
                    timeout=timeout,
                    transport=transport,
                ) as client:
                    resp = client.post(
                        target_url,
                        json=payload.model_dump(mode="json"),
                        headers=headers,
                    )
            except httpx.TimeoutException as exc:
                raise ApdContractError(
                    ErrorCode.UPSTREAM_TIMEOUT,
                    "External model vendor timed out",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.PROVIDER,
                            ref_id=payload.model_alias,
                            code=ErrorCode.UPSTREAM_TIMEOUT,
                            retryable=True,
                        )
                    ],
                ) from exc
            except httpx.HTTPError as exc:
                raise ApdContractError(
                    ErrorCode.UPSTREAM_INVALID_RESPONSE,
                    f"External model transport error: {type(exc).__name__}",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.PROVIDER,
                            ref_id=payload.model_alias,
                            code=ErrorCode.UPSTREAM_INVALID_RESPONSE,
                            retryable=True,
                        )
                    ],
                ) from exc

            elapsed_ms = max(0, int((time.monotonic() - started) * 1000))
            if resp.status_code == 429:
                retry_raw = resp.headers.get("Retry-After")
                retry_sec = int(retry_raw) if retry_raw and retry_raw.isdigit() else 2
                raise ApdContractError(
                    ErrorCode.UPSTREAM_RATE_LIMITED,
                    "External model vendor rate limited",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.PROVIDER,
                            ref_id=payload.model_alias,
                            code=ErrorCode.UPSTREAM_RATE_LIMITED,
                            retryable=True,
                            retry_after_seconds=retry_sec,
                        )
                    ],
                )
            if resp.status_code in (301, 302, 303, 307, 308) or resp.status_code >= 400:
                raise ApdContractError(
                    ErrorCode.UPSTREAM_INVALID_RESPONSE,
                    f"External model vendor returned status {resp.status_code}",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.PROVIDER,
                            ref_id=payload.model_alias,
                            code=ErrorCode.UPSTREAM_INVALID_RESPONSE,
                            retryable=resp.status_code >= 500,
                        )
                    ],
                )

            try:
                data = resp.json()
            except ValueError as exc:
                raise ApdContractError(
                    ErrorCode.UPSTREAM_INVALID_RESPONSE,
                    "External model vendor returned non-JSON payload",
                ) from exc

            if not isinstance(data, dict) or not isinstance(data.get("raw_text"), str):
                raise ApdContractError(
                    ErrorCode.UPSTREAM_INVALID_RESPONSE,
                    "External model vendor response missing raw_text",
                )

            out = {
                "raw_text": data["raw_text"],
                "model_name": str(data.get("model_name") or payload.model_alias),
                "model_revision": str(data.get("model_revision") or "rev-1"),
                "input_tokens": int(data.get("input_tokens") or 0),
                "output_tokens": int(data.get("output_tokens") or 0),
                "cost": str(data.get("cost") or "0.000000"),
                "currency": str(data.get("currency") or "USD"),
                "duration_ms": int(data.get("duration_ms") or elapsed_ms),
            }
            return JSONResponse(
                status_code=200,
                content=out,
                headers={"Cache-Control": "no-store"},
            )
        finally:
            inflight_sem.release()

    return app


app = create_model_gateway_app()
