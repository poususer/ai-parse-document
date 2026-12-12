"""Isolated HTTP vendor adapter for approved external document parsers."""

from __future__ import annotations

import base64
import time
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlparse

import httpx
from pydantic import ValidationError

from apd.contracts import (
    ApdContractError,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    ParseIR,
    ParseRequest,
    ParseRoute,
)
from apd.parser_proxy.config import ParserProxySettings


@runtime_checkable
class ExternalParserVendor(Protocol):
    """Port for an isolated external parsing vendor client."""

    def parse_document(
        self,
        raw_bytes: bytes,
        request: ParseRequest,
    ) -> ParseIR:
        """Send verified non-sensitive document bytes to vendor and return raw ParseIR."""
        ...


class HttpExternalParserVendor:
    """Zero-redirect, allowlisted HTTP client for approved commercial parser APIs."""

    def __init__(
        self,
        settings: ParserProxySettings,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._transport = transport

    def _validate_target_url(self) -> str:
        url = self._settings.external_parser_url.strip()
        if not url:
            raise ApdContractError(
                ErrorCode.UPSTREAM_CIRCUIT_OPEN,
                "External parser vendor URL is not configured",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.PROVIDER,
                        ref_id="external-parser",
                        code=ErrorCode.UPSTREAM_CIRCUIT_OPEN,
                        retryable=False,
                    )
                ],
            )
        parsed = urlparse(url)
        if parsed.scheme not in {"https", "http"} or not parsed.hostname:
            raise ApdContractError(
                ErrorCode.POLICY_EGRESS_DENIED,
                "External parser vendor URL is invalid",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.PROVIDER,
                        ref_id="external-parser",
                        code=ErrorCode.POLICY_EGRESS_DENIED,
                        retryable=False,
                    )
                ],
            )
        if parsed.hostname.lower() not in {h.lower() for h in self._settings.allowed_vendor_hosts}:
            raise ApdContractError(
                ErrorCode.POLICY_EGRESS_DENIED,
                "External parser vendor host is not in allowlist",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.PROVIDER,
                        ref_id="external-parser",
                        code=ErrorCode.POLICY_EGRESS_DENIED,
                        retryable=False,
                    )
                ],
            )
        return url

    def parse_document(
        self,
        raw_bytes: bytes,
        request: ParseRequest,
    ) -> ParseIR:
        """Call external parser vendor API with runtime secret injection and bounded retries."""
        target_url = self._validate_target_url()
        api_key = self._settings.external_parser_api_key.get_secret_value().strip()
        headers: dict[str, str] = {
            "Accept": "application/json",
            "X-Parser-Version": request.parser_version,
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        payload: dict[str, Any] = {
            "doc_id": request.doc_id,
            "sha256": request.source_ref.sha256,
            "media_type": request.source_ref.media_type,
            "parser_version": request.parser_version,
            "pages": request.pages,
            "content_base64": base64.b64encode(raw_bytes).decode("ascii"),
        }
        timeout = httpx.Timeout(
            connect=self._settings.connect_timeout_seconds,
            read=self._settings.read_timeout_seconds,
            write=self._settings.read_timeout_seconds,
            pool=self._settings.connect_timeout_seconds,
        )

        last_error: ApdContractError | None = None
        attempts = 1 + self._settings.max_retries
        with httpx.Client(
            follow_redirects=False,
            timeout=timeout,
            transport=self._transport,
        ) as client:
            for attempt_idx in range(attempts):
                try:
                    resp = client.post(target_url, json=payload, headers=headers)
                except httpx.TimeoutException as exc:
                    last_error = ApdContractError(
                        ErrorCode.UPSTREAM_TIMEOUT,
                        "External parser vendor timed out",
                        errors=[
                            ErrorItem(
                                scope=ErrorScope.PROVIDER,
                                ref_id="external-parser",
                                code=ErrorCode.UPSTREAM_TIMEOUT,
                                retryable=True,
                            )
                        ],
                    )
                    if attempt_idx + 1 < attempts:
                        time.sleep(min(0.2 * (2**attempt_idx), 1.0))
                        continue
                    raise last_error from exc
                except httpx.HTTPError as exc:
                    raise ApdContractError(
                        ErrorCode.UPSTREAM_INVALID_RESPONSE,
                        "External parser transport error",
                        errors=[
                            ErrorItem(
                                scope=ErrorScope.PROVIDER,
                                ref_id="external-parser",
                                code=ErrorCode.UPSTREAM_INVALID_RESPONSE,
                                retryable=True,
                            )
                        ],
                    ) from exc

                if 300 <= resp.status_code < 400:
                    raise ApdContractError(
                        ErrorCode.POLICY_EGRESS_DENIED,
                        "External parser redirect blocked by egress policy",
                        errors=[
                            ErrorItem(
                                scope=ErrorScope.PROVIDER,
                                ref_id="external-parser",
                                code=ErrorCode.POLICY_EGRESS_DENIED,
                                retryable=False,
                            )
                        ],
                    )
                if resp.status_code == 429:
                    retry_after = int(resp.headers.get("Retry-After", "1") or "1")
                    last_error = ApdContractError(
                        ErrorCode.UPSTREAM_RATE_LIMITED,
                        "External parser vendor rate limited",
                        errors=[
                            ErrorItem(
                                scope=ErrorScope.PROVIDER,
                                ref_id="external-parser",
                                code=ErrorCode.UPSTREAM_RATE_LIMITED,
                                retryable=True,
                                retry_after_seconds=retry_after,
                            )
                        ],
                    )
                    if attempt_idx + 1 < attempts:
                        time.sleep(min(0.1 * (2**attempt_idx), 1.0))
                        continue
                    raise last_error
                if resp.status_code in {502, 503, 504}:
                    code = (
                        ErrorCode.UPSTREAM_TIMEOUT
                        if resp.status_code == 504
                        else ErrorCode.UPSTREAM_INVALID_RESPONSE
                    )
                    last_error = ApdContractError(
                        code,
                        "External parser vendor unavailable",
                        errors=[
                            ErrorItem(
                                scope=ErrorScope.PROVIDER,
                                ref_id="external-parser",
                                code=code,
                                retryable=True,
                            )
                        ],
                    )
                    if attempt_idx + 1 < attempts:
                        time.sleep(min(0.1 * (2**attempt_idx), 1.0))
                        continue
                    raise last_error
                if resp.status_code >= 400:
                    raise ApdContractError(
                        ErrorCode.UPSTREAM_INVALID_RESPONSE,
                        f"External parser returned HTTP {resp.status_code}",
                        errors=[
                            ErrorItem(
                                scope=ErrorScope.PROVIDER,
                                ref_id="external-parser",
                                code=ErrorCode.UPSTREAM_INVALID_RESPONSE,
                                retryable=False,
                            )
                        ],
                    )

                try:
                    raw_json = resp.json()
                    if (
                        isinstance(raw_json, dict)
                        and "data" in raw_json
                        and "schema_version" not in raw_json
                    ):
                        raw_json = raw_json["data"]
                    ir = ParseIR.model_validate(raw_json)
                    if ir.route != ParseRoute.EXTERNAL:
                        ir = ir.model_copy(update={"route": ParseRoute.EXTERNAL})
                    return ir
                except (ValueError, ValidationError) as exc:
                    raise ApdContractError(
                        ErrorCode.UPSTREAM_INVALID_RESPONSE,
                        "External parser returned invalid IR payload",
                        errors=[
                            ErrorItem(
                                scope=ErrorScope.PROVIDER,
                                ref_id="external-parser",
                                code=ErrorCode.UPSTREAM_INVALID_RESPONSE,
                                retryable=False,
                            )
                        ],
                    ) from exc

        assert last_error is not None
        raise last_error
