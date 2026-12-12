"""FastAPI router for API design §6 (Task List, Snapshot, Cancel, and SSE Events)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from apd.auth.dependencies import AuthenticatedSubject, get_current_subject
from apd.auth.envelope import extract_request_id, success_response
from apd.tasks.service import CancelTaskRequest, TaskQueryService, TasksContainer

tasks_router = APIRouter(tags=["tasks"])


def get_tasks_container(request: Request) -> TasksContainer:
    """Retrieve `TasksContainer` from `request.app.state`."""
    from apd.contracts import ApdContractError, ErrorCode

    container = getattr(request.app.state, "tasks_container", None)
    if not isinstance(container, TasksContainer):
        raise ApdContractError(ErrorCode.SYS_UNAVAILABLE, "Tasks container is not configured")
    return container


@tasks_router.get("/tasks")
def list_tasks(
    request: Request,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    container: Annotated[TasksContainer, Depends(get_tasks_container)],
    kind: Annotated[str | None, Query()] = None,
    status: Annotated[str | None, Query()] = None,
    company_id: Annotated[str | None, Query()] = None,
    created_from: Annotated[str | None, Query()] = None,
    created_to: Annotated[str | None, Query()] = None,
    sort: Annotated[str | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query()] = 20,
) -> JSONResponse:
    """`GET /tasks` — permission-filtered, cursor-paginated task list."""
    req_id = extract_request_id(request)
    items, meta = TaskQueryService(container).list_tasks(
        subject=subject,
        kind=kind,
        status=status,
        company_id=company_id,
        created_from=created_from,
        created_to=created_to,
        sort=sort,
        cursor=cursor,
        limit=limit,
    )
    return success_response(
        request_id=req_id,
        status_code=200,
        data={"items": items},
        meta=meta,
    )


@tasks_router.get("/tasks/{task_id}")
def get_task_snapshot(
    task_id: str,
    request: Request,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    container: Annotated[TasksContainer, Depends(get_tasks_container)],
) -> JSONResponse:
    """`GET /tasks/{task_id}` — authoritative polling snapshot."""
    req_id = extract_request_id(request)
    snap = TaskQueryService(container).get_task(subject=subject, task_id=task_id)
    return success_response(
        request_id=req_id,
        status_code=200,
        data=snap.model_dump(mode="json"),
    )


@tasks_router.post("/tasks/{task_id}/cancel")
def cancel_task(
    task_id: str,
    request: Request,
    payload: CancelTaskRequest,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    container: Annotated[TasksContainer, Depends(get_tasks_container)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """`POST /tasks/{task_id}/cancel` — 200 if QUEUED->CANCELLED, 202 if RUNNING."""
    req_id = extract_request_id(request)
    http_status, snap = TaskQueryService(container).cancel_task(
        request_id=req_id,
        subject=subject,
        task_id=task_id,
        payload=payload,
        idempotency_key=idempotency_key,
        actual_path=request.url.path,
    )
    headers = {"Location": request.url.path.removesuffix("/cancel")} if http_status == 202 else None
    return success_response(
        request_id=req_id,
        status_code=http_status,
        code="ACCEPTED" if http_status == 202 else "OK",
        data=snap.model_dump(mode="json"),
        headers=headers,
    )


@tasks_router.get("/tasks/{task_id}/events")
async def stream_task_events(
    task_id: str,
    request: Request,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    container: Annotated[TasksContainer, Depends(get_tasks_container)],
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
) -> Response:
    """`GET /tasks/{task_id}/events` — ordered SSE stream with `Last-Event-ID` & 410 handling."""
    req_id = extract_request_id(request)
    service = TaskQueryService(container)
    validation = service.prepare_sse_stream(
        subject=subject,
        task_id=task_id,
        last_event_id_header=last_event_id,
    )
    if validation.already_completed:
        return Response(
            status_code=204,
            headers={
                "X-Request-ID": str(req_id),
                "Cache-Control": "no-store",
            },
        )

    assert container.sse_streamer is not None
    recheck_auth = service.build_sse_auth_rechecker(subject=subject, task_id=task_id)
    stream_gen = container.sse_streamer.stream(
        task_id=validation.task_id,
        after_event_id=validation.after_event_id,
        recheck_auth=recheck_auth,
    )
    return StreamingResponse(
        stream_gen,
        media_type="text/event-stream; charset=utf-8",
        headers={
            "X-Request-ID": str(req_id),
            "Cache-Control": "no-cache, no-store",
            "X-Accel-Buffering": "no",
        },
    )
