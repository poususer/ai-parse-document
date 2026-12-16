"""FastAPI router for API §4.2 (fill/download) and §4.3 (profile/pages/corrections)."""

from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Header, Query, Request, Response
from fastapi.responses import JSONResponse

from apd.auth.dependencies import AuthContainer, AuthenticatedSubject, get_current_subject
from apd.auth.envelope import extract_request_id, register_exception_handlers, success_response
from apd.auth.router import auth_router
from apd.filling.schemas import (
    ApplyDefaultsRequest,
    CreateFillTaskRequest,
    CreateProfileCorrectionRequest,
    IssueDownloadRequest,
    UpdateFillApplicationRequest,
)
from apd.filling.service import FillingService
from apd.tasks.router import tasks_router
from apd.tasks.service import TasksContainer
from apd.templates.router import create_templates_router
from apd.templates.service import TemplateService


def create_filling_router(
    service_provider: Callable[[], FillingService],
    subject_provider: Callable[..., AuthenticatedSubject] = get_current_subject,
) -> APIRouter:
    """Create `/api/v1` FastAPI router covering all 12 API §4.2 & §4.3 routes."""
    router = APIRouter(tags=["filling"])
    subject_dep = Annotated[AuthenticatedSubject, Depends(subject_provider)]
    service_dep = Annotated[FillingService, Depends(service_provider)]

    # ------------------------------------------------------------------
    # §4.2 Fill & Download (7 routes)
    # ------------------------------------------------------------------

    @router.post("/fill-tasks", status_code=202)
    def post_fill_task(
        payload: CreateFillTaskRequest,
        request: Request,
        subject: subject_dep,
        service: service_dep,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> JSONResponse:
        req_id = extract_request_id(request)
        res = service.create_fill_task(
            subject=subject,
            request_id=req_id,
            idempotency_key=idempotency_key,
            payload=payload,
        )
        headers = {"Location": res.location} if res.location else None
        return success_response(
            request_id=req_id,
            status_code=res.status_code,
            code=res.code,
            message=res.message,
            data=res.data.model_dump(mode="json"),
            headers=headers,
        )

    @router.post("/fill-tasks/{task_id}/apply-defaults", status_code=202)
    def post_apply_defaults(
        task_id: str,
        payload: ApplyDefaultsRequest,
        request: Request,
        subject: subject_dep,
        service: service_dep,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> JSONResponse:
        req_id = extract_request_id(request)
        res = service.apply_defaults(
            subject=subject,
            request_id=req_id,
            task_id=task_id,
            idempotency_key=idempotency_key,
            payload=payload,
        )
        headers = {"Location": res.location} if res.location else None
        return success_response(
            request_id=req_id,
            status_code=res.status_code,
            code=res.code,
            message=res.message,
            data=res.data.model_dump(mode="json"),
            headers=headers,
        )

    @router.patch("/fill-tasks/{task_id}/application", status_code=202)
    def patch_fill_task_application(
        task_id: str,
        payload: UpdateFillApplicationRequest,
        request: Request,
        subject: subject_dep,
        service: service_dep,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> JSONResponse:
        req_id = extract_request_id(request)
        res = service.update_fill_application(
            subject=subject,
            request_id=req_id,
            task_id=task_id,
            idempotency_key=idempotency_key,
            payload=payload,
        )
        headers = {"Location": res.location} if res.location else None
        return success_response(
            request_id=req_id,
            status_code=res.status_code,
            code=res.code,
            message=res.message,
            data=res.data.model_dump(mode="json"),
            headers=headers,
        )

    @router.get("/fill-tasks/{task_id}")
    def get_fill_task(
        task_id: str,
        request: Request,
        subject: subject_dep,
        service: service_dep,
    ) -> JSONResponse:
        req_id = extract_request_id(request)
        res = service.get_fill_task(
            subject=subject,
            request_id=req_id,
            task_id=task_id,
        )
        from apd.contracts import ApiEnvelope

        envelope = ApiEnvelope[dict[str, object]](
            request_id=str(req_id),
            code=res.code,
            message=res.message,
            data=res.data.model_dump(mode="json"),
            errors=res.errors or [],
            meta={},
        )
        return JSONResponse(
            status_code=res.status_code,
            content=envelope.model_dump(mode="json"),
            headers={"X-Request-ID": str(req_id), "Cache-Control": "no-store"},
        )

    @router.get("/fill-tasks/{task_id}/fields")
    def get_fill_task_fields(
        task_id: str,
        request: Request,
        subject: subject_dep,
        service: service_dep,
        value_source_tier: Annotated[str | None, Query()] = None,
        render_status: Annotated[str | None, Query()] = None,
        alert_level: Annotated[str | None, Query()] = None,
        sort: Annotated[str | None, Query()] = None,
        cursor: Annotated[str | None, Query()] = None,
        limit: Annotated[int, Query()] = 20,
    ) -> JSONResponse:
        req_id = extract_request_id(request)
        items, meta = service.list_fill_fields(
            subject=subject,
            request_id=req_id,
            task_id=task_id,
            value_source_tier=value_source_tier,
            render_status=render_status,
            alert_level=alert_level,
            sort=sort,
            cursor=cursor,
            limit=limit,
        )
        return success_response(
            request_id=req_id,
            status_code=200,
            data={"items": [item.model_dump(mode="json") for item in items]},
            meta=meta,
        )

    @router.get("/fill-tasks/{task_id}/report")
    def get_fill_task_report(
        task_id: str,
        request: Request,
        subject: subject_dep,
        service: service_dep,
        exceptions_only: Annotated[bool, Query()] = False,
        sort: Annotated[str | None, Query()] = None,
        cursor: Annotated[str | None, Query()] = None,
        limit: Annotated[int, Query()] = 20,
    ) -> JSONResponse:
        req_id = extract_request_id(request)
        report, meta = service.get_fill_report(
            subject=subject,
            request_id=req_id,
            task_id=task_id,
            exceptions_only=exceptions_only,
            sort=sort,
            cursor=cursor,
            limit=limit,
        )
        return success_response(
            request_id=req_id,
            status_code=200,
            data=report.model_dump(mode="json"),
            meta=meta,
        )

    @router.post("/fill-tasks/{task_id}/download")
    def post_fill_task_download(
        task_id: str,
        payload: IssueDownloadRequest,
        request: Request,
        subject: subject_dep,
        service: service_dep,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> JSONResponse:
        req_id = extract_request_id(request)
        res = service.issue_download(
            subject=subject,
            request_id=req_id,
            task_id=task_id,
            idempotency_key=idempotency_key,
            payload=payload,
        )
        return success_response(
            request_id=req_id,
            status_code=res.status_code,
            data=res.data.model_dump(mode="json"),
        )

    @router.get("/downloads/{ticket_id}")
    def get_download_stream(
        ticket_id: str,
        request: Request,
        subject: subject_dep,
        service: service_dep,
        exp: Annotated[int | None, Query()] = None,
        sig: Annotated[str | None, Query()] = None,
    ) -> Response:
        req_id = extract_request_id(request)
        stream = service.stream_download(
            subject=subject,
            request_id=req_id,
            ticket_id=ticket_id,
            exp=exp,
            sig=sig,
        )
        return Response(
            content=stream.pdf_bytes,
            status_code=200,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f'attachment; filename="{stream.filename}"',
                "X-Has-Red-Alerts": "true" if stream.has_red_alerts else "false",
                "Cache-Control": "no-store",
                "X-Request-ID": str(req_id),
            },
        )

    @router.get("/fill-tasks/{task_id}/preview")
    def get_fill_task_preview(
        task_id: str,
        request: Request,
        subject: subject_dep,
        service: service_dep,
    ) -> JSONResponse:
        req_id = extract_request_id(request)
        res = service.get_fill_task_preview(
            subject=subject,
            request_id=req_id,
            task_id=task_id,
        )
        return success_response(
            request_id=req_id,
            status_code=res.status_code,
            data=res.data.model_dump(mode="json"),
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @router.get("/fill-tasks/{task_id}/preview/pages/{page}")
    def get_fill_task_preview_page(
        task_id: str,
        page: int,
        request: Request,
        subject: subject_dep,
        service: service_dep,
        dpi: Annotated[int, Query()] = 150,
        format: Annotated[str, Query()] = "png",
    ) -> Response:
        req_id = extract_request_id(request)
        stream = service.render_fill_task_preview_page(
            subject=subject,
            request_id=req_id,
            task_id=task_id,
            page=page,
            dpi=dpi,
            fmt=format,
        )
        headers = {
            "Content-Disposition": "inline",
            "Cache-Control": "no-store, max-age=0",
            "X-Content-Type-Options": "nosniff",
            "X-Request-ID": str(req_id),
            "X-Page-Number": str(stream.page),
            "X-Page-Count": str(stream.page_count),
            "X-Has-Red-Alerts": "true" if stream.has_red_alerts else "false",
        }
        return Response(
            content=stream.image_bytes,
            status_code=200,
            media_type=stream.media_type,
            headers=headers,
        )

    # ------------------------------------------------------------------
    # §4.3 Profile & Corrections (5 routes) + Document Preview (2 routes)
    # ------------------------------------------------------------------

    @router.get("/companies/{company_id}/profile")
    def get_company_profile(
        company_id: str,
        request: Request,
        subject: subject_dep,
        service: service_dep,
    ) -> JSONResponse:
        req_id = extract_request_id(request)
        res = service.get_company_profile(
            subject=subject,
            request_id=req_id,
            company_id=company_id,
        )
        headers = {"ETag": res.etag} if res.etag else None
        return success_response(
            request_id=req_id,
            status_code=res.status_code,
            data=res.data.model_dump(mode="json"),
            headers=headers,
        )

    @router.get("/companies/{company_id}/profile-versions")
    def get_profile_versions(
        company_id: str,
        request: Request,
        subject: subject_dep,
        service: service_dep,
        batch_id: Annotated[str | None, Query()] = None,
        created_from: Annotated[str | None, Query()] = None,
        created_to: Annotated[str | None, Query()] = None,
        sort: Annotated[str | None, Query()] = None,
        cursor: Annotated[str | None, Query()] = None,
        limit: Annotated[int, Query()] = 20,
    ) -> JSONResponse:
        req_id = extract_request_id(request)
        items, meta = service.list_profile_versions(
            subject=subject,
            request_id=req_id,
            company_id=company_id,
            batch_id=batch_id,
            created_from=created_from,
            created_to=created_to,
            sort=sort,
            cursor=cursor,
            limit=limit,
        )
        return success_response(
            request_id=req_id,
            status_code=200,
            data={"items": [item.model_dump(mode="json") for item in items]},
            meta=meta,
        )

    @router.get("/companies/{company_id}/profile-versions/{profile_version_id}/fields")
    def get_profile_version_fields(
        company_id: str,
        profile_version_id: str,
        request: Request,
        subject: subject_dep,
        service: service_dep,
        confirmation_status: Annotated[str | None, Query()] = None,
        exceptions_only: Annotated[bool, Query()] = False,
        created_from: Annotated[str | None, Query()] = None,
        created_to: Annotated[str | None, Query()] = None,
        sort: Annotated[str | None, Query()] = None,
        cursor: Annotated[str | None, Query()] = None,
        limit: Annotated[int, Query()] = 20,
    ) -> JSONResponse:
        req_id = extract_request_id(request)
        items, meta = service.list_profile_fields(
            subject=subject,
            request_id=req_id,
            company_id=company_id,
            profile_version_id=profile_version_id,
            confirmation_status=confirmation_status,
            exceptions_only=exceptions_only,
            created_from=created_from,
            created_to=created_to,
            sort=sort,
            cursor=cursor,
            limit=limit,
        )
        return success_response(
            request_id=req_id,
            status_code=200,
            data={"items": [item.model_dump(mode="json") for item in items]},
            meta=meta,
        )

    @router.get("/documents/{doc_id}/pages/{page}")
    def get_document_page(
        doc_id: str,
        page: int,
        request: Request,
        subject: subject_dep,
        service: service_dep,
        artifact_id: Annotated[str | None, Query()] = None,
    ) -> JSONResponse:
        req_id = extract_request_id(request)
        res = service.get_document_page(
            subject=subject,
            request_id=req_id,
            doc_id=doc_id,
            page=page,
            artifact_id=artifact_id,
        )
        return success_response(
            request_id=req_id,
            status_code=res.status_code,
            data=res.data.model_dump(mode="json"),
        )

    @router.get("/documents/{doc_id}/preview")
    def get_document_preview(
        doc_id: str,
        request: Request,
        subject: subject_dep,
        service: service_dep,
    ) -> JSONResponse:
        req_id = extract_request_id(request)
        res = service.get_document_preview(
            subject=subject,
            request_id=req_id,
            doc_id=doc_id,
        )
        return success_response(
            request_id=req_id,
            status_code=res.status_code,
            data=res.data.model_dump(mode="json"),
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @router.get("/documents/{doc_id}/preview/pages/{page}")
    def get_document_preview_page(
        doc_id: str,
        page: int,
        request: Request,
        subject: subject_dep,
        service: service_dep,
        dpi: Annotated[int, Query()] = 150,
        format: Annotated[str, Query()] = "png",
    ) -> Response:
        req_id = extract_request_id(request)
        stream = service.render_document_preview_page(
            subject=subject,
            request_id=req_id,
            doc_id=doc_id,
            page=page,
            dpi=dpi,
            fmt=format,
        )
        return Response(
            content=stream.image_bytes,
            status_code=200,
            media_type=stream.media_type,
            headers={
                "Content-Disposition": "inline",
                "Cache-Control": "no-store, max-age=0",
                "X-Content-Type-Options": "nosniff",
                "X-Request-ID": str(req_id),
                "X-Page-Number": str(stream.page),
                "X-Page-Count": str(stream.page_count),
            },
        )

    @router.post("/companies/{company_id}/corrections", status_code=201)
    def post_company_correction(
        company_id: str,
        payload: CreateProfileCorrectionRequest,
        request: Request,
        subject: subject_dep,
        service: service_dep,
        if_match: Annotated[str | None, Header(alias="If-Match")] = None,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> JSONResponse:
        req_id = extract_request_id(request)
        res = service.create_profile_correction(
            subject=subject,
            request_id=req_id,
            company_id=company_id,
            if_match=if_match,
            idempotency_key=idempotency_key,
            payload=payload,
        )
        headers = {"ETag": res.etag} if res.etag else None
        return success_response(
            request_id=req_id,
            status_code=res.status_code,
            data=res.data.model_dump(mode="json"),
            headers=headers,
        )

    return router


def create_templates_filling_app(
    *,
    auth_container: AuthContainer,
    tasks_container: TasksContainer,
    template_service: TemplateService,
    filling_service: FillingService,
) -> FastAPI:
    """Assemble a FastAPI app mounting auth, tasks, templates (§4.1), and filling (§4.2-4.3)."""
    app = FastAPI(title="APD Wave 2 Templates & Filling API")
    app.state.auth_container = auth_container
    app.state.tasks_container = tasks_container
    register_exception_handlers(app)
    app.include_router(auth_router, prefix="/api/v1")
    app.include_router(tasks_router, prefix="/api/v1")
    app.include_router(create_templates_router(lambda: template_service), prefix="/api/v1")
    app.include_router(create_filling_router(lambda: filling_service), prefix="/api/v1")
    return app
