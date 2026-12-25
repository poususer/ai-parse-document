"""FastAPI router for API design §5 (16 Dual Evaluation routes; Wave 3 dashboard excluded)."""

from __future__ import annotations

import json
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, FastAPI, Header, Query, Request
from fastapi.responses import JSONResponse
from starlette.datastructures import UploadFile

from apd.auth.dependencies import AuthenticatedSubject, get_current_subject
from apd.auth.envelope import extract_request_id, register_exception_handlers, success_response
from apd.contracts import ApdContractError, ErrorCode, ErrorItem, ErrorScope
from apd.evaluation.api_service import EvaluationApiService, EvaluationContainer
from apd.evaluation.schemas import (
    CreateEvalDatasetRequest,
    CreateLlmEvalRunRequest,
    CreateParserEvalRunRequest,
    EvalSampleMetadataRequest,
    FreezeDatasetRequest,
    PatchEvalSampleRequest,
    ReleaseSampleRequest,
)

evaluation_router = APIRouter(tags=["evaluation"])


def get_evaluation_container(request: Request) -> EvaluationContainer:
    """Retrieve `EvaluationContainer` from `request.app.state`."""
    container = getattr(request.app.state, "evaluation_container", None)
    if not isinstance(container, EvaluationContainer):
        raise ApdContractError(
            ErrorCode.SYS_UNAVAILABLE,
            "Evaluation container is not configured",
        )
    return container


async def _read_optional_form_bytes(raw: Any) -> bytes | None:
    if raw is None:
        return None
    if isinstance(raw, UploadFile):
        content = await raw.read()
        return content if content else None
    if isinstance(raw, bytes):
        return raw if raw else None
    if isinstance(raw, str):
        stripped = raw.strip()
        return stripped.encode("utf-8") if stripped else None
    return None


async def _read_optional_form_upload(
    raw: Any,
) -> tuple[bytes | None, str | None, str | None]:
    if raw is None:
        return None, None, None
    if isinstance(raw, UploadFile):
        content = await raw.read()
        return (content if content else b""), raw.filename, raw.content_type
    if isinstance(raw, bytes):
        return (raw if raw else b""), None, None
    if isinstance(raw, str):
        stripped = raw.strip()
        return (stripped.encode("utf-8") if stripped else b""), None, "text/plain"
    return None, None, None


async def _extract_input_file_parts(
    form: Any,
) -> tuple[bytes | None, str | None, str | None, bool]:
    raw_redacted = form.get("redacted_file")
    if raw_redacted is not None:
        data, filename, content_type = await _read_optional_form_upload(raw_redacted)
        return data, filename, content_type, True
    raw_input = form.get("input_file")
    if raw_input is not None:
        data, filename, content_type = await _read_optional_form_upload(raw_input)
        return data, filename, content_type, False
    return None, None, None, False


# ---------------------------------------------------------------------------
# §5.1 Datasets (6 routes)
# ---------------------------------------------------------------------------


@evaluation_router.post("/eval/datasets")
def create_eval_dataset(
    request: Request,
    payload: CreateEvalDatasetRequest,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    container: Annotated[EvaluationContainer, Depends(get_evaluation_container)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """`POST /eval/datasets` — create a new DRAFT evaluation dataset version."""
    req_id = extract_request_id(request)
    summary = EvaluationApiService(container).create_dataset(
        request_id=req_id,
        subject=subject,
        payload=payload,
        idempotency_key=idempotency_key,
        actual_path=request.url.path,
    )
    return success_response(
        request_id=req_id,
        status_code=201,
        data=summary.model_dump(mode="json"),
    )


@evaluation_router.get("/eval/datasets")
def list_eval_datasets(
    request: Request,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    container: Annotated[EvaluationContainer, Depends(get_evaluation_container)],
    kind: Annotated[str | None, Query()] = None,
    status: Annotated[str | None, Query()] = None,
    created_from: Annotated[str | None, Query()] = None,
    created_to: Annotated[str | None, Query()] = None,
    sort: Annotated[str | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query()] = 20,
) -> JSONResponse:
    """`GET /eval/datasets` — paginated evaluation dataset catalog."""
    req_id = extract_request_id(request)
    items, meta = EvaluationApiService(container).list_datasets(
        request_id=req_id,
        subject=subject,
        kind=kind,
        status=status,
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


@evaluation_router.get("/eval/release-queue")
def list_eval_release_queue(
    request: Request,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    container: Annotated[EvaluationContainer, Depends(get_evaluation_container)],
    dataset_id: Annotated[str | None, Query()] = None,
    status: Annotated[str | None, Query()] = None,
    sort: Annotated[str | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query()] = 20,
) -> JSONResponse:
    """`GET /eval/release-queue` — list redacted_copy samples for REVIEWER release workflow."""
    req_id = extract_request_id(request)
    items, meta = EvaluationApiService(container).list_release_queue(
        request_id=req_id,
        subject=subject,
        dataset_id=dataset_id,
        status=status,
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


@evaluation_router.post("/eval/datasets/{dataset_id}/samples")
async def add_eval_sample(
    dataset_id: str,
    request: Request,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    container: Annotated[EvaluationContainer, Depends(get_evaluation_container)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """`POST /eval/datasets/{dataset_id}/samples` — upload sample metadata, file, and gold."""
    req_id = extract_request_id(request)
    form = await request.form()
    raw_meta = form.get("metadata")
    meta_bytes = await _read_optional_form_bytes(raw_meta)
    if meta_bytes is None:
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            "Multipart field 'metadata' is required",
            errors=[
                ErrorItem(
                    scope=ErrorScope.REQUEST,
                    ref_id="metadata",
                    code=ErrorCode.REQ_INVALID,
                    retryable=False,
                )
            ],
        )
    try:
        metadata = EvalSampleMetadataRequest.model_validate(json.loads(meta_bytes.decode("utf-8")))
    except Exception as exc:
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            f"Invalid sample metadata JSON: {exc}",
            errors=[
                ErrorItem(
                    scope=ErrorScope.REQUEST,
                    ref_id="metadata",
                    code=ErrorCode.REQ_INVALID,
                    retryable=False,
                )
            ],
        ) from exc

    gold_bytes = await _read_optional_form_bytes(form.get("gold"))
    gold_pdf_bytes = await _read_optional_form_bytes(form.get("gold_pdf"))
    in_bytes, in_name, in_mt, is_redacted_upload = await _extract_input_file_parts(form)

    created = EvaluationApiService(container).add_sample(
        request_id=req_id,
        subject=subject,
        dataset_id=dataset_id,
        metadata=metadata,
        gold_bytes=gold_bytes,
        gold_pdf_bytes=gold_pdf_bytes,
        input_file_bytes=in_bytes,
        input_filename=in_name,
        input_media_type=in_mt,
        redacted_file_uploaded=is_redacted_upload,
        idempotency_key=idempotency_key,
        actual_path=request.url.path,
    )
    return success_response(
        request_id=req_id,
        status_code=201,
        data=created.model_dump(mode="json"),
    )


@evaluation_router.patch("/eval/datasets/{dataset_id}/samples/{sample_id}")
async def patch_eval_sample(
    dataset_id: str,
    sample_id: str,
    request: Request,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    container: Annotated[EvaluationContainer, Depends(get_evaluation_container)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """`PATCH /eval/datasets/{dataset_id}/samples/{sample_id}` — update draft sample or file."""
    req_id = extract_request_id(request)
    content_type = request.headers.get("content-type", "").lower()
    gold_bytes: bytes | None = None
    gold_pdf_bytes: bytes | None = None
    in_bytes: bytes | None = None
    in_name: str | None = None
    in_mt: str | None = None
    is_redacted_upload = False

    if "multipart/form-data" in content_type:
        form = await request.form()
        meta_bytes = await _read_optional_form_bytes(form.get("metadata"))
        if meta_bytes is not None:
            try:
                patch = PatchEvalSampleRequest.model_validate(
                    json.loads(meta_bytes.decode("utf-8"))
                )
            except Exception as exc:
                raise ApdContractError(
                    ErrorCode.REQ_INVALID,
                    f"Invalid sample patch metadata JSON: {exc}",
                ) from exc
        else:
            patch = PatchEvalSampleRequest()
        gold_bytes = await _read_optional_form_bytes(form.get("gold"))
        gold_pdf_bytes = await _read_optional_form_bytes(form.get("gold_pdf"))
        in_bytes, in_name, in_mt, is_redacted_upload = await _extract_input_file_parts(form)
    else:
        raw_body = await request.body()
        if not raw_body:
            raise ApdContractError(ErrorCode.REQ_INVALID, "Request body is required")
        try:
            patch = PatchEvalSampleRequest.model_validate(json.loads(raw_body.decode("utf-8")))
        except Exception as exc:
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                f"Invalid JSON patch payload: {exc}",
            ) from exc

    updated = EvaluationApiService(container).update_sample(
        request_id=req_id,
        subject=subject,
        dataset_id=dataset_id,
        sample_id=sample_id,
        patch=patch,
        gold_bytes=gold_bytes,
        gold_pdf_bytes=gold_pdf_bytes,
        input_file_bytes=in_bytes,
        input_filename=in_name,
        input_media_type=in_mt,
        redacted_file_uploaded=is_redacted_upload,
        idempotency_key=idempotency_key,
        actual_path=request.url.path,
    )
    return success_response(
        request_id=req_id,
        status_code=200,
        data=updated.model_dump(mode="json"),
    )


@evaluation_router.put("/eval/datasets/{dataset_id}/samples/{sample_id}")
async def replace_eval_sample(
    dataset_id: str,
    sample_id: str,
    request: Request,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    container: Annotated[EvaluationContainer, Depends(get_evaluation_container)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """`PUT /eval/datasets/{dataset_id}/samples/{sample_id}` — replace a draft/rejected sample."""
    req_id = extract_request_id(request)
    form = await request.form()
    meta_bytes = await _read_optional_form_bytes(form.get("metadata"))
    if meta_bytes is None:
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            "Multipart field 'metadata' is required",
            errors=[
                ErrorItem(
                    scope=ErrorScope.REQUEST,
                    ref_id="metadata",
                    code=ErrorCode.REQ_INVALID,
                    retryable=False,
                )
            ],
        )
    try:
        metadata = EvalSampleMetadataRequest.model_validate(json.loads(meta_bytes.decode("utf-8")))
    except Exception as exc:
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            f"Invalid sample metadata JSON: {exc}",
        ) from exc

    gold_bytes = await _read_optional_form_bytes(form.get("gold"))
    gold_pdf_bytes = await _read_optional_form_bytes(form.get("gold_pdf"))
    in_bytes, in_name, in_mt, is_redacted_upload = await _extract_input_file_parts(form)

    replaced = EvaluationApiService(container).replace_sample(
        request_id=req_id,
        subject=subject,
        dataset_id=dataset_id,
        sample_id=sample_id,
        metadata=metadata,
        gold_bytes=gold_bytes,
        gold_pdf_bytes=gold_pdf_bytes,
        input_file_bytes=in_bytes,
        input_filename=in_name,
        input_media_type=in_mt,
        redacted_file_uploaded=is_redacted_upload,
        idempotency_key=idempotency_key,
        actual_path=request.url.path,
    )
    return success_response(
        request_id=req_id,
        status_code=200,
        data=replaced.model_dump(mode="json"),
    )


@evaluation_router.delete("/eval/datasets/{dataset_id}/samples/{sample_id}")
def delete_eval_sample(
    dataset_id: str,
    sample_id: str,
    request: Request,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    container: Annotated[EvaluationContainer, Depends(get_evaluation_container)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """`DELETE /eval/datasets/{dataset_id}/samples/{sample_id}` — remove a draft/rejected sample."""
    req_id = extract_request_id(request)
    deleted = EvaluationApiService(container).delete_sample(
        request_id=req_id,
        subject=subject,
        dataset_id=dataset_id,
        sample_id=sample_id,
        idempotency_key=idempotency_key,
        actual_path=request.url.path,
    )
    return success_response(
        request_id=req_id,
        status_code=200,
        data=deleted.model_dump(mode="json"),
    )


@evaluation_router.get("/eval/datasets/{dataset_id}/samples")
def list_eval_samples(
    dataset_id: str,
    request: Request,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    container: Annotated[EvaluationContainer, Depends(get_evaluation_container)],
    split: Annotated[str | None, Query()] = None,
    created_from: Annotated[str | None, Query()] = None,
    created_to: Annotated[str | None, Query()] = None,
    sort: Annotated[str | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query()] = 20,
) -> JSONResponse:
    """`GET /eval/datasets/{dataset_id}/samples` — list samples without exposing gold answers."""
    req_id = extract_request_id(request)
    items, meta = EvaluationApiService(container).list_samples(
        request_id=req_id,
        subject=subject,
        dataset_id=dataset_id,
        split=split,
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


@evaluation_router.post("/eval/datasets/{dataset_id}/samples/{sample_id}/release")
def release_eval_sample(
    dataset_id: str,
    sample_id: str,
    request: Request,
    payload: ReleaseSampleRequest,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    container: Annotated[EvaluationContainer, Depends(get_evaluation_container)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """`POST /eval/datasets/{dataset_id}/samples/{sample_id}/release` — independent REVIEWER."""
    req_id = extract_request_id(request)
    res = EvaluationApiService(container).release_sample(
        request_id=req_id,
        subject=subject,
        dataset_id=dataset_id,
        sample_id=sample_id,
        payload=payload,
        idempotency_key=idempotency_key,
        actual_path=request.url.path,
    )
    return success_response(
        request_id=req_id,
        status_code=200,
        data=res.model_dump(mode="json"),
    )


@evaluation_router.post("/eval/datasets/{dataset_id}/freeze")
def freeze_eval_dataset_route(
    dataset_id: str,
    request: Request,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    container: Annotated[EvaluationContainer, Depends(get_evaluation_container)],
    payload: Annotated[FreezeDatasetRequest | None, Body()] = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """`POST /eval/datasets/{dataset_id}/freeze` — validate and freeze immutable manifest."""
    req_id = extract_request_id(request)
    effective_payload = payload or FreezeDatasetRequest()
    res = EvaluationApiService(container).freeze_dataset(
        request_id=req_id,
        subject=subject,
        dataset_id=dataset_id,
        payload=effective_payload,
        idempotency_key=idempotency_key,
        actual_path=request.url.path,
    )
    return success_response(
        request_id=req_id,
        status_code=200,
        data=res.model_dump(mode="json"),
    )


# ---------------------------------------------------------------------------
# §5.2 Parser Evaluation (5 routes)
# ---------------------------------------------------------------------------


@evaluation_router.post("/eval/parser-runs")
def create_parser_eval_run(
    request: Request,
    payload: CreateParserEvalRunRequest,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    container: Annotated[EvaluationContainer, Depends(get_evaluation_container)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """`POST /eval/parser-runs` — enqueue a Wave 2 BENCHMARK parser evaluation run."""
    req_id = extract_request_id(request)
    created = EvaluationApiService(container).create_parser_run(
        request_id=req_id,
        subject=subject,
        payload=payload,
        idempotency_key=idempotency_key,
        actual_path=request.url.path,
    )
    return success_response(
        request_id=req_id,
        status_code=202,
        code="ACCEPTED",
        message="已受理",
        data=created.model_dump(mode="json"),
        headers={"Location": f"/api/v1/tasks/{created.task_id}"},
    )


@evaluation_router.get("/eval/parser-runs")
def list_parser_eval_runs(
    request: Request,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    container: Annotated[EvaluationContainer, Depends(get_evaluation_container)],
    mode: Annotated[str | None, Query()] = None,
    dataset_id: Annotated[str | None, Query()] = None,
    status: Annotated[str | None, Query()] = None,
    created_from: Annotated[str | None, Query()] = None,
    created_to: Annotated[str | None, Query()] = None,
    sort: Annotated[str | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query()] = 20,
) -> JSONResponse:
    """`GET /eval/parser-runs` — paginated list of parser evaluation runs."""
    req_id = extract_request_id(request)
    items, meta = EvaluationApiService(container).list_parser_runs(
        request_id=req_id,
        subject=subject,
        mode=mode,
        dataset_id=dataset_id,
        status=status,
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


@evaluation_router.get("/eval/parser-runs/{task_id}")
def get_parser_eval_run(
    task_id: str,
    request: Request,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    container: Annotated[EvaluationContainer, Depends(get_evaluation_container)],
) -> JSONResponse:
    """`GET /eval/parser-runs/{task_id}` — parser evaluation run status & progress."""
    req_id = extract_request_id(request)
    detail = EvaluationApiService(container).get_parser_run(
        request_id=req_id,
        subject=subject,
        task_id=task_id,
    )
    return success_response(
        request_id=req_id,
        status_code=200,
        data=detail.model_dump(mode="json"),
    )


@evaluation_router.get("/eval/parser-runs/{task_id}/report")
def get_parser_eval_report(
    task_id: str,
    request: Request,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    container: Annotated[EvaluationContainer, Depends(get_evaluation_container)],
    parser_version: Annotated[str | None, Query()] = None,
    tag: Annotated[str | None, Query()] = None,
    sort: Annotated[str | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query()] = 20,
) -> JSONResponse:
    """`GET /eval/parser-runs/{task_id}/report` — stratified metrics and paired deltas."""
    req_id = extract_request_id(request)
    data, meta = EvaluationApiService(container).get_parser_report(
        request_id=req_id,
        subject=subject,
        task_id=task_id,
        parser_version=parser_version,
        tag=tag,
        sort=sort,
        cursor=cursor,
        limit=limit,
    )
    return success_response(
        request_id=req_id,
        status_code=200,
        data=data,
        meta=meta,
    )


@evaluation_router.get("/eval/parser-runs/{task_id}/metrics")
def list_parser_eval_metrics(
    task_id: str,
    request: Request,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    container: Annotated[EvaluationContainer, Depends(get_evaluation_container)],
    sample_id: Annotated[str | None, Query()] = None,
    parser_version: Annotated[str | None, Query()] = None,
    created_from: Annotated[str | None, Query()] = None,
    created_to: Annotated[str | None, Query()] = None,
    sort: Annotated[str | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query()] = 20,
    include_traces: Annotated[bool, Query()] = False,
) -> JSONResponse:
    """`GET /eval/parser-runs/{task_id}/metrics` — per-sample parser metrics & latency."""
    req_id = extract_request_id(request)
    items, meta = EvaluationApiService(container).list_parser_metrics(
        request_id=req_id,
        subject=subject,
        task_id=task_id,
        sample_id=sample_id,
        parser_version=parser_version,
        created_from=created_from,
        created_to=created_to,
        sort=sort,
        cursor=cursor,
        limit=limit,
        include_traces=include_traces,
    )
    return success_response(
        request_id=req_id,
        status_code=200,
        data={"items": items},
        meta=meta,
    )


# ---------------------------------------------------------------------------
# §5.3 LLM Regression Evaluation (5 Wave 2 routes; dashboard is Wave 3)
# ---------------------------------------------------------------------------


@evaluation_router.post("/eval/llm-runs")
def create_llm_eval_run(
    request: Request,
    payload: CreateLlmEvalRunRequest,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    container: Annotated[EvaluationContainer, Depends(get_evaluation_container)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """`POST /eval/llm-runs` — enqueue a REGRESSION evaluation run (`REPORT_ONLY`)."""
    req_id = extract_request_id(request)
    created = EvaluationApiService(container).create_llm_run(
        request_id=req_id,
        subject=subject,
        payload=payload,
        idempotency_key=idempotency_key,
        actual_path=request.url.path,
    )
    return success_response(
        request_id=req_id,
        status_code=202,
        code="ACCEPTED",
        message="已受理",
        data=created.model_dump(mode="json"),
        headers={"Location": f"/api/v1/tasks/{created.task_id}"},
    )


@evaluation_router.get("/eval/llm-runs")
def list_llm_eval_runs(
    request: Request,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    container: Annotated[EvaluationContainer, Depends(get_evaluation_container)],
    mode: Annotated[str | None, Query()] = None,
    gate_status: Annotated[str | None, Query()] = None,
    dataset_id: Annotated[str | None, Query()] = None,
    created_from: Annotated[str | None, Query()] = None,
    created_to: Annotated[str | None, Query()] = None,
    sort: Annotated[str | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query()] = 20,
) -> JSONResponse:
    """`GET /eval/llm-runs` — paginated list of LLM evaluation runs."""
    req_id = extract_request_id(request)
    items, meta = EvaluationApiService(container).list_llm_runs(
        request_id=req_id,
        subject=subject,
        mode=mode,
        gate_status=gate_status,
        dataset_id=dataset_id,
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


@evaluation_router.get("/eval/llm-runs/{task_id}")
def get_llm_eval_run(
    task_id: str,
    request: Request,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    container: Annotated[EvaluationContainer, Depends(get_evaluation_container)],
) -> JSONResponse:
    """`GET /eval/llm-runs/{task_id}` — LLM evaluation run snapshot and matrix details."""
    req_id = extract_request_id(request)
    detail = EvaluationApiService(container).get_llm_run(
        request_id=req_id,
        subject=subject,
        task_id=task_id,
    )
    return success_response(
        request_id=req_id,
        status_code=200,
        data=detail.model_dump(mode="json"),
    )


@evaluation_router.get("/eval/llm-runs/{task_id}/report")
def get_llm_eval_report(
    task_id: str,
    request: Request,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    container: Annotated[EvaluationContainer, Depends(get_evaluation_container)],
    combination_key: Annotated[str | None, Query()] = None,
    sort: Annotated[str | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query()] = 20,
) -> JSONResponse:
    """`GET /eval/llm-runs/{task_id}/report` — layered scores, baseline diff & costs."""
    req_id = extract_request_id(request)
    data, meta = EvaluationApiService(container).get_llm_report(
        request_id=req_id,
        subject=subject,
        task_id=task_id,
        combination_key=combination_key,
        sort=sort,
        cursor=cursor,
        limit=limit,
    )
    return success_response(
        request_id=req_id,
        status_code=200,
        data=data,
        meta=meta,
    )


@evaluation_router.get("/eval/llm-runs/{task_id}/scores")
def list_llm_eval_scores(
    task_id: str,
    request: Request,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    container: Annotated[EvaluationContainer, Depends(get_evaluation_container)],
    sample_id: Annotated[str | None, Query()] = None,
    combination_key: Annotated[str | None, Query()] = None,
    purpose: Annotated[str | None, Query()] = None,
    created_from: Annotated[str | None, Query()] = None,
    created_to: Annotated[str | None, Query()] = None,
    sort: Annotated[str | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query()] = 20,
    include_traces: Annotated[bool, Query()] = False,
) -> JSONResponse:
    """`GET /eval/llm-runs/{task_id}/scores` — per-call scores (desensitized by default)."""
    req_id = extract_request_id(request)
    items, meta = EvaluationApiService(container).list_llm_scores(
        request_id=req_id,
        subject=subject,
        task_id=task_id,
        sample_id=sample_id,
        combination_key=combination_key,
        purpose=purpose,
        created_from=created_from,
        created_to=created_to,
        sort=sort,
        cursor=cursor,
        limit=limit,
        include_traces=include_traces,
    )
    return success_response(
        request_id=req_id,
        status_code=200,
        data={"items": items},
        meta=meta,
    )


def create_evaluation_app(container: EvaluationContainer) -> FastAPI:
    """Build standalone FastAPI app mounting the 16 API §5 Wave 2 evaluation routes."""
    app = FastAPI(title="APD Evaluation API §5", version="1.1.0")
    app.state.auth_container = container.auth_container
    app.state.evaluation_container = container
    register_exception_handlers(app)
    app.include_router(evaluation_router, prefix="/api/v1")
    return app


__all__ = [
    "create_evaluation_app",
    "evaluation_router",
    "get_evaluation_container",
]
