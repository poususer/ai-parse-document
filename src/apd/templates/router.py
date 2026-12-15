"""FastAPI router for API §4.1 (all 7 template endpoints)."""

from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Header, Query, Request, UploadFile
from fastapi.responses import JSONResponse

from apd.auth.dependencies import AuthenticatedSubject, get_current_subject
from apd.auth.envelope import extract_request_id, success_response
from apd.templates.schemas import (
    PatchTemplateFieldRequest,
    PublishTemplateRequest,
    TemplateCorrectionRequest,
)
from apd.templates.service import TemplateService


def create_templates_router(
    service_provider: Callable[[], TemplateService],
    subject_provider: Callable[..., AuthenticatedSubject] = get_current_subject,
) -> APIRouter:
    """Create `/api/v1` FastAPI router covering all 7 API §4.1 template routes."""
    router = APIRouter(tags=["templates"])
    subject_dep = Annotated[AuthenticatedSubject, Depends(subject_provider)]
    service_dep = Annotated[TemplateService, Depends(service_provider)]

    @router.post("/templates", status_code=202)
    async def post_template(
        request: Request,
        subject: subject_dep,
        service: service_dep,
        template_key: Annotated[str, Form()],
        sha256: Annotated[str, Form()],
        file: Annotated[UploadFile, File()],
        parent_id: Annotated[str | None, Form()] = None,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> JSONResponse:
        req_id = extract_request_id(request)
        raw_bytes = await file.read()
        res = service.upload_template(
            subject=subject,
            request_id=req_id,
            idempotency_key=idempotency_key,
            template_key=template_key,
            sha256=sha256,
            file_bytes=raw_bytes,
            filename=file.filename or "template.pdf",
            content_type=file.content_type,
            parent_id=parent_id,
        )
        headers = {"Location": res.location} if res.location else None
        return success_response(
            request_id=req_id,
            status_code=res.status_code,
            code="ACCEPTED",
            message="已受理",
            data=res.data.model_dump(mode="json"),
            headers=headers,
        )

    @router.get("/templates")
    def get_templates(
        request: Request,
        subject: subject_dep,
        service: service_dep,
        status: Annotated[str | None, Query()] = None,
        template_key: Annotated[str | None, Query()] = None,
        created_from: Annotated[str | None, Query()] = None,
        created_to: Annotated[str | None, Query()] = None,
        sort: Annotated[str | None, Query()] = None,
        cursor: Annotated[str | None, Query()] = None,
        limit: Annotated[int, Query()] = 20,
    ) -> JSONResponse:
        req_id = extract_request_id(request)
        items, meta = service.list_templates(
            subject=subject,
            request_id=req_id,
            status=status,
            template_key=template_key,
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

    @router.get("/templates/{template_id}")
    def get_template_detail(
        template_id: str,
        request: Request,
        subject: subject_dep,
        service: service_dep,
    ) -> JSONResponse:
        req_id = extract_request_id(request)
        res = service.get_template(
            subject=subject,
            request_id=req_id,
            template_id=template_id,
        )
        headers = {"ETag": res.etag} if res.etag else None
        return success_response(
            request_id=req_id,
            status_code=200,
            data=res.data.model_dump(mode="json"),
            headers=headers,
        )

    @router.get("/templates/{template_id}/fields")
    def get_template_fields(
        template_id: str,
        request: Request,
        subject: subject_dep,
        service: service_dep,
        mapping_status: Annotated[str | None, Query()] = None,
        page: Annotated[int | None, Query()] = None,
        created_from: Annotated[str | None, Query()] = None,
        created_to: Annotated[str | None, Query()] = None,
        sort: Annotated[str | None, Query()] = None,
        cursor: Annotated[str | None, Query()] = None,
        limit: Annotated[int, Query()] = 20,
    ) -> JSONResponse:
        req_id = extract_request_id(request)
        items, meta = service.list_template_fields(
            subject=subject,
            request_id=req_id,
            template_id=template_id,
            mapping_status=mapping_status,
            page=page,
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

    @router.patch("/templates/{template_id}/fields/{template_field_id}")
    def patch_template_field(
        template_id: str,
        template_field_id: str,
        payload: PatchTemplateFieldRequest,
        request: Request,
        subject: subject_dep,
        service: service_dep,
        if_match: Annotated[str | None, Header(alias="If-Match")] = None,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> JSONResponse:
        req_id = extract_request_id(request)
        res = service.patch_template_field(
            subject=subject,
            request_id=req_id,
            template_id=template_id,
            template_field_id=template_field_id,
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

    @router.post("/templates/{template_id}/corrections", status_code=201)
    def post_template_correction(
        template_id: str,
        payload: TemplateCorrectionRequest,
        request: Request,
        subject: subject_dep,
        service: service_dep,
        if_match: Annotated[str | None, Header(alias="If-Match")] = None,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> JSONResponse:
        req_id = extract_request_id(request)
        res = service.create_template_correction(
            subject=subject,
            request_id=req_id,
            template_id=template_id,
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

    @router.post("/templates/{template_id}/publish")
    def post_template_publish(
        template_id: str,
        payload: PublishTemplateRequest,
        request: Request,
        subject: subject_dep,
        service: service_dep,
        if_match: Annotated[str | None, Header(alias="If-Match")] = None,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> JSONResponse:
        req_id = extract_request_id(request)
        res = service.publish_template(
            subject=subject,
            request_id=req_id,
            template_id=template_id,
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
