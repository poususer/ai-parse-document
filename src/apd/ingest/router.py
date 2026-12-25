"""FastAPI router and app factory implementing API §3 (all 11 ingest/parsing routes)."""

import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from apd.contracts import (
    ApdContractError,
    ApiEnvelope,
    BatchStatus,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    PaginatedItems,
    SensitivityLevel,
)
from apd.ingest.schemas import (
    BatchCreatedData,
    BatchDetailData,
    BatchListItem,
    CompanyCreatedData,
    CompanyListItem,
    CompleteDocumentData,
    CompleteDocumentRequest,
    CreateBatchRequest,
    CreateCompanyBatchRequest,
    CreateCompanyRequest,
    DocumentParseDetailData,
    PartUploadData,
    ResolveCompanyData,
    ResolveCompanyRequest,
    SealBatchData,
    SealBatchRequest,
    TriggerParseJobData,
    TriggerParseJobRequest,
)
from apd.ingest.service import IngestService, ServiceResult
from apd.policy.rbac import ActorPrincipal


def _resolve_request_id(request: Request) -> str:
    raw = request.headers.get("X-Request-ID")
    if raw:
        try:
            return str(uuid.UUID(raw))
        except ValueError:
            pass
    return str(uuid.uuid4())


def _envelope_response(
    *,
    request_id: str,
    status_code: int,
    code: str,
    message: str,
    result: ServiceResult[Any],
    meta: dict[str, Any] | None = None,
) -> JSONResponse:
    raw_data = (
        result.data.model_dump(mode="json")
        if hasattr(result.data, "model_dump")
        else result.data
    )
    envelope = ApiEnvelope[Any](
        request_id=request_id,
        code=code,
        message=message,
        data=raw_data,
        errors=[],
        meta=meta or {},
    )
    headers: dict[str, str] = {"X-Request-ID": request_id}
    if result.sensitive:
        headers["Cache-Control"] = "no-store"
    if result.location:
        headers["Location"] = result.location
    return JSONResponse(
        status_code=status_code,
        content=envelope.model_dump(mode="json"),
        headers=headers,
    )


def create_ingest_router(
    service_provider: Callable[[], IngestService],
    principal_provider: Callable[..., ActorPrincipal],
) -> APIRouter:
    """Build `/api/v1` FastAPI router covering all 11 routes in API design §3."""
    router = APIRouter(prefix="/api/v1", tags=["ingest"])
    actor_dep = Annotated[ActorPrincipal, Depends(principal_provider)]
    service_dep = Annotated[IngestService, Depends(service_provider)]

    @router.post("/companies")
    def post_companies(
        payload: CreateCompanyRequest,
        request: Request,
        idempotency_key: Annotated[str, Header(..., alias="Idempotency-Key")],
        actor: actor_dep,
        service: service_dep,
    ) -> JSONResponse:
        req_id = _resolve_request_id(request)
        res: ServiceResult[CompanyCreatedData] = service.create_company(
            actor,
            payload,
            idempotency_key=idempotency_key,
            request_id=req_id,
        )
        return _envelope_response(
            request_id=req_id,
            status_code=201,
            code="OK",
            message="成功",
            result=res,
        )

    @router.get("/companies")
    def get_companies(
        request: Request,
        actor: actor_dep,
        service: service_dep,
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        cursor: Annotated[str | None, Query()] = None,
        sort: Annotated[str | None, Query()] = None,
        created_from: Annotated[datetime | None, Query()] = None,
        created_to: Annotated[datetime | None, Query()] = None,
    ) -> JSONResponse:
        req_id = _resolve_request_id(request)
        items, meta = service.list_companies(
            actor,
            limit=limit,
            cursor=cursor,
            sort=sort,
            created_from=created_from,
            created_to=created_to,
        )
        envelope = ApiEnvelope[PaginatedItems[CompanyListItem]](
            request_id=req_id,
            code="OK",
            message="成功",
            data=PaginatedItems[CompanyListItem](items=items),
            errors=[],
            meta=meta.model_dump(mode="json"),
        )
        return JSONResponse(
            status_code=200,
            content=envelope.model_dump(mode="json"),
            headers={"X-Request-ID": req_id},
        )

    @router.post("/batches")
    def post_batches(
        payload: CreateBatchRequest,
        request: Request,
        idempotency_key: Annotated[str, Header(..., alias="Idempotency-Key")],
        actor: actor_dep,
        service: service_dep,
    ) -> JSONResponse:
        req_id = _resolve_request_id(request)
        res: ServiceResult[BatchCreatedData] = service.create_batch(
            actor,
            payload,
            route_path="/api/v1/batches",
            idempotency_key=idempotency_key,
            request_id=req_id,
        )
        return _envelope_response(
            request_id=req_id,
            status_code=201,
            code="OK",
            message="成功",
            result=res,
        )

    @router.post("/companies/{company_id}/batches")
    def post_company_batches(
        company_id: str,
        payload: CreateCompanyBatchRequest,
        request: Request,
        idempotency_key: Annotated[str, Header(..., alias="Idempotency-Key")],
        actor: actor_dep,
        service: service_dep,
    ) -> JSONResponse:
        req_id = _resolve_request_id(request)
        merged = CreateBatchRequest(
            company_id=company_id,
            sensitivity_level=payload.sensitivity_level,
            documents=payload.documents,
        )
        res = service.create_batch(
            actor,
            merged,
            route_path=f"/api/v1/companies/{company_id}/batches",
            idempotency_key=idempotency_key,
            request_id=req_id,
        )
        return _envelope_response(
            request_id=req_id,
            status_code=201,
            code="OK",
            message="成功",
            result=res,
        )

    @router.get("/batches")
    def get_batches(
        request: Request,
        actor: actor_dep,
        service: service_dep,
        company_id: Annotated[str | None, Query()] = None,
        status: Annotated[BatchStatus | None, Query()] = None,
        sensitivity_level: Annotated[SensitivityLevel | None, Query()] = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        cursor: Annotated[str | None, Query()] = None,
        sort: Annotated[str | None, Query()] = None,
        created_from: Annotated[datetime | None, Query()] = None,
        created_to: Annotated[datetime | None, Query()] = None,
    ) -> JSONResponse:
        req_id = _resolve_request_id(request)
        items, meta = service.list_batches(
            actor,
            company_id=company_id,
            status=status,
            sensitivity_level=sensitivity_level,
            limit=limit,
            cursor=cursor,
            sort=sort,
            created_from=created_from,
            created_to=created_to,
        )
        envelope = ApiEnvelope[PaginatedItems[BatchListItem]](
            request_id=req_id,
            code="OK",
            message="成功",
            data=PaginatedItems[BatchListItem](items=items),
            errors=[],
            meta=meta.model_dump(mode="json"),
        )
        return JSONResponse(
            status_code=200,
            content=envelope.model_dump(mode="json"),
            headers={"X-Request-ID": req_id, "Cache-Control": "no-store"},
        )

    @router.get("/batches/{batch_id}")
    def get_batch(
        batch_id: str,
        request: Request,
        actor: actor_dep,
        service: service_dep,
    ) -> JSONResponse:
        req_id = _resolve_request_id(request)
        res: ServiceResult[BatchDetailData] = service.get_batch(actor, batch_id)
        return _envelope_response(
            request_id=req_id,
            status_code=200,
            code="OK",
            message="成功",
            result=res,
        )

    @router.post("/batches/{batch_id}/resolve-company")
    def post_resolve_company(
        batch_id: str,
        payload: ResolveCompanyRequest,
        request: Request,
        idempotency_key: Annotated[str, Header(..., alias="Idempotency-Key")],
        actor: actor_dep,
        service: service_dep,
    ) -> JSONResponse:
        req_id = _resolve_request_id(request)
        res: ServiceResult[ResolveCompanyData] = service.resolve_company(
            actor,
            batch_id,
            payload,
            idempotency_key=idempotency_key,
            request_id=req_id,
        )
        return _envelope_response(
            request_id=req_id,
            status_code=200,
            code="OK",
            message="成功",
            result=res,
        )

    @router.put("/batches/{batch_id}/documents/{doc_id}/parts/{part_no}")
    async def put_document_part(
        batch_id: str,
        doc_id: str,
        part_no: int,
        request: Request,
        actor: actor_dep,
        service: service_dep,
        content_range: Annotated[str | None, Header(alias="Content-Range")] = None,
        part_sha256: Annotated[str | None, Header(alias="X-Part-SHA256")] = None,
    ) -> JSONResponse:
        req_id = _resolve_request_id(request)
        body = await request.body()
        res: ServiceResult[PartUploadData] = service.upload_part(
            actor,
            batch_id=batch_id,
            doc_id=doc_id,
            part_no=part_no,
            data=body,
            content_range=content_range,
            part_sha256=part_sha256,
        )
        return _envelope_response(
            request_id=req_id,
            status_code=200,
            code="OK",
            message="成功",
            result=res,
        )

    @router.post("/batches/{batch_id}/documents/{doc_id}/complete")
    def post_complete_document(
        batch_id: str,
        doc_id: str,
        payload: CompleteDocumentRequest,
        request: Request,
        idempotency_key: Annotated[str, Header(..., alias="Idempotency-Key")],
        actor: actor_dep,
        service: service_dep,
    ) -> JSONResponse:
        req_id = _resolve_request_id(request)
        res: ServiceResult[CompleteDocumentData] = service.complete_document(
            actor,
            batch_id=batch_id,
            doc_id=doc_id,
            req=payload,
            idempotency_key=idempotency_key,
        )
        return _envelope_response(
            request_id=req_id,
            status_code=200,
            code="OK",
            message="成功",
            result=res,
        )

    @router.post("/batches/{batch_id}/seal")
    def post_seal_batch(
        batch_id: str,
        request: Request,
        idempotency_key: Annotated[str, Header(..., alias="Idempotency-Key")],
        actor: actor_dep,
        service: service_dep,
        payload: Annotated[SealBatchRequest | None, Body()] = None,
    ) -> JSONResponse:
        req_id = _resolve_request_id(request)
        res: ServiceResult[SealBatchData] = service.seal_batch(
            actor,
            batch_id,
            payload or SealBatchRequest(),
            idempotency_key=idempotency_key,
            request_id=req_id,
        )
        return _envelope_response(
            request_id=req_id,
            status_code=202,
            code="ACCEPTED",
            message="已受理",
            result=res,
        )

    @router.get("/documents/{doc_id}/parse")
    def get_document_parse(
        doc_id: str,
        request: Request,
        actor: actor_dep,
        service: service_dep,
        task_id: Annotated[str | None, Query()] = None,
    ) -> JSONResponse:
        req_id = _resolve_request_id(request)
        res: ServiceResult[DocumentParseDetailData] = service.get_document_parse(
            actor,
            doc_id,
            task_id=task_id,
        )
        return _envelope_response(
            request_id=req_id,
            status_code=200,
            code="OK",
            message="成功",
            result=res,
        )

    @router.post("/documents/{doc_id}/parse-jobs")
    def post_document_parse_job(
        doc_id: str,
        payload: TriggerParseJobRequest,
        request: Request,
        idempotency_key: Annotated[str, Header(..., alias="Idempotency-Key")],
        actor: actor_dep,
        service: service_dep,
    ) -> JSONResponse:
        req_id = _resolve_request_id(request)
        res: ServiceResult[TriggerParseJobData] = service.trigger_parse_job(
            actor,
            doc_id,
            payload,
            idempotency_key=idempotency_key,
            request_id=req_id,
        )
        return _envelope_response(
            request_id=req_id,
            status_code=202,
            code="ACCEPTED",
            message="已受理",
            result=res,
        )

    return router


def create_ingest_app(
    service: IngestService,
    principal_provider: Callable[..., ActorPrincipal],
) -> FastAPI:
    """Create a FastAPI app mounting the 11 API §3 routes with standard error envelopes."""
    app = FastAPI(title="APD Ingest API §3", version="1.1.0")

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

    @app.exception_handler(RequestValidationError)
    def _handle_validation_error(request: Request, _exc: RequestValidationError) -> JSONResponse:
        req_id = _resolve_request_id(request)
        envelope = ApiEnvelope[None](
            request_id=req_id,
            code=ErrorCode.REQ_INVALID.value,
            message="请求参数无效",
            data=None,
            errors=[
                ErrorItem(
                    scope=ErrorScope.REQUEST,
                    ref_id="request",
                    code=ErrorCode.REQ_INVALID,
                    retryable=False,
                )
            ],
            meta={},
        )
        return JSONResponse(
            status_code=400,
            content=envelope.model_dump(mode="json"),
            headers={"X-Request-ID": req_id},
        )

    app.include_router(create_ingest_router(lambda: service, principal_provider))
    return app
