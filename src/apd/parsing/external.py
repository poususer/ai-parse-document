"""ParserAdapter bridge delegating EXTERNAL parse requests to parser_proxy."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import httpx

from apd.contracts import (
    ApdContractError,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    ParseIR,
    ParseRequest,
    ParseRoute,
    SensitivityLevel,
)

if TYPE_CHECKING:
    from apd.parser_proxy.service import ParserProxyService


class ProxyExternalParserAdapter:
    """Implements `ParserAdapter` by delegating to `ParserProxyService` or HTTP proxy."""

    def __init__(
        self,
        *,
        proxy_service: ParserProxyService | None = None,
        proxy_base_url: str | None = None,
        transport: httpx.BaseTransport | None = None,
        timeout_seconds: float = 65.0,
    ) -> None:
        if proxy_service is None and not proxy_base_url:
            raise ValueError("Provide either proxy_service or proxy_base_url")
        self._proxy_service = proxy_service
        self._proxy_base_url = proxy_base_url.rstrip("/") if proxy_base_url else None
        self._transport = transport
        self._timeout_seconds = timeout_seconds

    def parse(self, request: ParseRequest) -> ParseIR:
        """Execute external parse via proxy while preserving sensitivity hard blocks."""
        if request.source_ref.sensitivity_level != SensitivityLevel.NON_SENSITIVE:
            raise ApdContractError(
                ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE,
                "SENSITIVE input is forbidden from external parsing adapter",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.DOCUMENT,
                        ref_id=request.doc_id,
                        code=ErrorCode.POLICY_SENSITIVE_EXTERNAL_PARSE,
                        retryable=False,
                    )
                ],
            )
        if request.route != ParseRoute.EXTERNAL:
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                "ProxyExternalParserAdapter requires ParseRoute.EXTERNAL",
            )

        if self._proxy_service is not None:
            return self._proxy_service.parse(request)

        assert self._proxy_base_url is not None
        try:
            with httpx.Client(
                follow_redirects=False,
                timeout=self._timeout_seconds,
                transport=self._transport,
            ) as client:
                resp = client.post(
                    f"{self._proxy_base_url}/internal/v1/parse",
                    json=request.model_dump(mode="json"),
                )
        except httpx.TimeoutException as exc:
            raise ApdContractError(
                ErrorCode.UPSTREAM_TIMEOUT,
                "Parser proxy timed out",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.PROVIDER,
                        ref_id="parser-proxy",
                        code=ErrorCode.UPSTREAM_TIMEOUT,
                        retryable=True,
                    )
                ],
            ) from exc
        except httpx.HTTPError as exc:
            raise ApdContractError(
                ErrorCode.SYS_UNAVAILABLE,
                "Parser proxy unavailable",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.PROVIDER,
                        ref_id="parser-proxy",
                        code=ErrorCode.SYS_UNAVAILABLE,
                        retryable=True,
                    )
                ],
            ) from exc

        body: dict[str, Any] = resp.json()
        if resp.status_code >= 400:
            code_str = str(body.get("code") or ErrorCode.UPSTREAM_INVALID_RESPONSE.value)
            try:
                code = ErrorCode(code_str)
            except ValueError:
                code = ErrorCode.UPSTREAM_INVALID_RESPONSE
            err_items = [ErrorItem.model_validate(item) for item in (body.get("errors") or [])]
            raise ApdContractError(
                code,
                str(body.get("message") or "Parser proxy rejected request"),
                errors=err_items,
            )

        return ParseIR.model_validate(body["data"])
