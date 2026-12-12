"""FastAPI router and app factory for the isolated external parser proxy service."""

import uuid
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from apd.contracts import ApdContractError, ApiEnvelope, ParseIR, ParseRequest
from apd.parser_proxy.service import ParserProxyService


def _resolve_request_id(request: Request) -> str:
    raw = request.headers.get("X-Request-ID")
    if raw:
        try:
            return str(uuid.UUID(raw))
        except ValueError:
            pass
    return str(uuid.uuid4())


def create_parser_proxy_router(
    service_provider: Callable[[], ParserProxyService],
) -> APIRouter:
    """Create internal router for `POST /internal/v1/parse`."""
    router = APIRouter(prefix="/internal/v1", tags=["parser-proxy"])
    service_dep = Annotated[ParserProxyService, Depends(service_provider)]

    @router.post("/parse")
    def parse_external(
        payload: ParseRequest,
        request: Request,
        service: service_dep,
    ) -> JSONResponse:
        req_id = _resolve_request_id(request)
        actor_id = request.headers.get("X-Actor-ID")
        ir: ParseIR = service.parse(
            payload,
            actor_id=actor_id,
            request_id=req_id,
        )
        envelope = ApiEnvelope[dict[str, Any]](
            request_id=req_id,
            code="OK",
            message="解析完成",
            data=ir.model_dump(mode="json"),
            errors=[],
            meta={},
        )
        return JSONResponse(
            status_code=200,
            content=envelope.model_dump(mode="json"),
            headers={"X-Request-ID": req_id, "Cache-Control": "no-store"},
        )

    return router


def create_parser_proxy_app(service: ParserProxyService) -> FastAPI:
    """Build a standalone FastAPI app for the parser proxy service."""
    app = FastAPI(title="APD External Parser Proxy", version="1.1.0")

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

    app.include_router(create_parser_proxy_router(lambda: service))
    return app
