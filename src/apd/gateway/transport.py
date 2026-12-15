"""Model transport ports and isolated HTTP / callable local adapters."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from decimal import Decimal
from typing import Any, Protocol, runtime_checkable

import httpx

from apd.contracts import (
    ApdContractError,
    ContractModel,
    CurrencyCode,
    ErrorCode,
    ErrorItem,
    ErrorScope,
)


class ModelTransportResponse(ContractModel):
    """Normalized provider response returned by a ModelTransport."""

    raw_text: str
    model_name: str
    model_revision: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost: Decimal = Decimal("0.000000")
    currency: CurrencyCode = "USD"
    duration_ms: int = 0


@runtime_checkable
class ModelTransport(Protocol):
    """Transport abstraction for local or isolated-endpoint LLM invocations."""

    def complete(
        self,
        *,
        task_id: str,
        call_id: str,
        model_alias: str,
        prompt: dict[str, Any],
        output_schema: dict[str, Any],
        temperature: float,
        max_output_tokens: int,
        timeout_seconds: int,
    ) -> ModelTransportResponse:
        """Execute one completion request against a model backend."""
        ...


class CallableModelTransport:
    """In-process deterministic/test transport delegating to a Python callable."""

    def __init__(
        self,
        fn: Callable[[dict[str, Any]], ModelTransportResponse | str],
        *,
        default_model_name: str = "local-model",
        default_model_revision: str = "rev-1",
    ) -> None:
        self._fn = fn
        self._default_model_name = default_model_name
        self._default_model_revision = default_model_revision

    def complete(
        self,
        *,
        task_id: str,
        call_id: str,
        model_alias: str,
        prompt: dict[str, Any],
        output_schema: dict[str, Any],
        temperature: float,
        max_output_tokens: int,
        timeout_seconds: int,
    ) -> ModelTransportResponse:
        started = time.monotonic()
        req_view = {
            "task_id": task_id,
            "call_id": call_id,
            "model_alias": model_alias,
            "prompt": prompt,
            "output_schema": output_schema,
            "temperature": temperature,
            "max_output_tokens": max_output_tokens,
            "timeout_seconds": timeout_seconds,
        }
        result = self._fn(req_view)
        elapsed_ms = max(0, int((time.monotonic() - started) * 1000))
        if isinstance(result, ModelTransportResponse):
            return result
        return ModelTransportResponse(
            raw_text=result,
            model_name=model_alias or self._default_model_name,
            model_revision=self._default_model_revision,
            input_tokens=max(1, len(json.dumps(prompt)) // 4),
            output_tokens=max(1, len(result) // 4),
            duration_ms=elapsed_ms,
        )


class HttpModelTransport:
    """HTTP transport targeting a configured internal/isolated gateway URL (no redirects)."""

    def __init__(
        self,
        base_url: str,
        *,
        client: httpx.Client | None = None,
        connect_timeout_seconds: float = 3.0,
        api_key: str | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._connect_timeout = connect_timeout_seconds
        self._api_key = api_key
        self._client = client

    def complete(
        self,
        *,
        task_id: str,
        call_id: str,
        model_alias: str,
        prompt: dict[str, Any],
        output_schema: dict[str, Any],
        temperature: float,
        max_output_tokens: int,
        timeout_seconds: int,
    ) -> ModelTransportResponse:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        body = {
            "task_id": task_id,
            "call_id": call_id,
            "model_alias": model_alias,
            "prompt": prompt,
            "output_schema": output_schema,
            "temperature": temperature,
            "max_output_tokens": max_output_tokens,
        }
        started = time.monotonic()
        timeout = httpx.Timeout(timeout=float(timeout_seconds), connect=self._connect_timeout)
        owns_client = self._client is None
        client = self._client or httpx.Client(follow_redirects=False, timeout=timeout)
        try:
            resp = client.post(
                f"{self._base_url}/v1/complete",
                json=body,
                headers=headers,
                timeout=timeout,
            )
        except httpx.TimeoutException as exc:
            raise ApdContractError(
                ErrorCode.UPSTREAM_TIMEOUT,
                f"Model transport timed out after {timeout_seconds}s",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.PROVIDER,
                        ref_id=model_alias,
                        code=ErrorCode.UPSTREAM_TIMEOUT,
                        retryable=True,
                    )
                ],
            ) from exc
        except httpx.HTTPError as exc:
            raise ApdContractError(
                ErrorCode.UPSTREAM_INVALID_RESPONSE,
                f"Model transport HTTP failure: {type(exc).__name__}",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.PROVIDER,
                        ref_id=model_alias,
                        code=ErrorCode.UPSTREAM_INVALID_RESPONSE,
                        retryable=True,
                    )
                ],
            ) from exc
        finally:
            if owns_client:
                client.close()

        elapsed_ms = max(0, int((time.monotonic() - started) * 1000))
        if resp.status_code == 429:
            retry_after_raw = resp.headers.get("Retry-After")
            retry_after = (
                int(retry_after_raw)
                if retry_after_raw and retry_after_raw.isdigit()
                else None
            )
            raise ApdContractError(
                ErrorCode.UPSTREAM_RATE_LIMITED,
                "Model provider rate limited",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.PROVIDER,
                        ref_id=model_alias,
                        code=ErrorCode.UPSTREAM_RATE_LIMITED,
                        retryable=True,
                        retry_after_seconds=retry_after,
                    )
                ],
            )
        if resp.status_code in (301, 302, 303, 307, 308) or resp.status_code >= 400:
            raise ApdContractError(
                ErrorCode.UPSTREAM_INVALID_RESPONSE,
                f"Model provider returned unexpected status {resp.status_code}",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.PROVIDER,
                        ref_id=model_alias,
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
                "Model provider returned non-JSON HTTP envelope",
            ) from exc

        if not isinstance(data, dict) or not isinstance(data.get("raw_text"), str):
            raise ApdContractError(
                ErrorCode.UPSTREAM_INVALID_RESPONSE,
                "Model provider HTTP response missing raw_text",
            )

        return ModelTransportResponse(
            raw_text=data["raw_text"],
            model_name=str(data.get("model_name") or model_alias),
            model_revision=str(data.get("model_revision") or "rev-1"),
            input_tokens=int(data.get("input_tokens") or 0),
            output_tokens=int(data.get("output_tokens") or 0),
            cost=Decimal(str(data.get("cost") or "0.000000")),
            currency=str(data.get("currency") or "USD"),
            duration_ms=int(data.get("duration_ms") or elapsed_ms),
        )


__all__ = [
    "CallableModelTransport",
    "HttpModelTransport",
    "ModelTransport",
    "ModelTransportResponse",
]
