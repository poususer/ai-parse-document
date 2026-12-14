"""FastAPI router and dependency container for Route #58 `GET /api/v1/eval/llm-dashboard`."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Query, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy.orm import Session, sessionmaker

from apd.auth.dependencies import (
    AuthContainer,
    AuthenticatedSubject,
    authorize_and_audit,
    get_current_subject,
)
from apd.auth.envelope import (
    extract_request_id,
    parse_iso_datetime,
    register_exception_handlers,
    success_response,
)
from apd.contracts import (
    ApdContractError,
    CoverageStrategy,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    GateMode,
    LlmDashboardPoint,
    LlmDashboardQuery,
    LlmEvalMode,
    ModelPurpose,
    ObjectStore,
)
from apd.dashboard.repository import PostgresDashboardReader
from apd.dashboard.service import (
    DASHBOARD_ROUTE_PATH,
    DashboardPointSource,
    LocalLlmDashboardService,
)
from apd.policy import AccessContext, Permission
from apd.storage import session_scope

_ALLOWED_DASHBOARD_QUERY_PARAMS: frozenset[str] = frozenset(
    {
        "dataset_id",
        "purpose",
        "eval_mode",
        "parser_version",
        "prompt_version",
        "model_name",
        "gate_mode",
        "coverage_strategy",
        "created_from",
        "created_to",
        "sort",
        "cursor",
        "limit",
    }
)

dashboard_router = APIRouter(tags=["evaluation"])


@dataclass
class DashboardContainer:
    """Dependency container attached to `app.state.dashboard_container`."""

    session_factory: sessionmaker[Session]
    auth_container: AuthContainer
    object_store: ObjectStore | None = None
    point_source: DashboardPointSource | None = None

    @classmethod
    def build(
        cls,
        *,
        session_factory: sessionmaker[Session],
        auth_container: AuthContainer,
        object_store: ObjectStore | None = None,
        point_source: DashboardPointSource | None = None,
    ) -> DashboardContainer:
        """Construct a DashboardContainer wired to DB, auth, and optional ObjectStore."""
        return cls(
            session_factory=session_factory,
            auth_container=auth_container,
            object_store=object_store,
            point_source=point_source,
        )

    def resolve_point_source(self) -> DashboardPointSource:
        """Return configured point_source or default PostgreSQL+ObjectStore reader."""
        if self.point_source is not None:
            return self.point_source
        return PostgresDashboardReader(self.session_factory, self.object_store)


def get_dashboard_container(request: Request) -> DashboardContainer:
    """Retrieve `DashboardContainer` from `app.state` (falling back to `evaluation_container`)."""
    container = getattr(request.app.state, "dashboard_container", None)
    if isinstance(container, DashboardContainer):
        return container

    eval_container = getattr(request.app.state, "evaluation_container", None)
    if (
        eval_container is not None
        and hasattr(eval_container, "session_factory")
        and hasattr(eval_container, "auth_container")
    ):
        return DashboardContainer(
            session_factory=eval_container.session_factory,
            auth_container=eval_container.auth_container,
            object_store=getattr(eval_container, "object_store", None),
        )

    raise ApdContractError(
        ErrorCode.SYS_UNAVAILABLE,
        "Dashboard container is not configured",
    )


def _req_invalid(param_name: str, message: str) -> ApdContractError:
    return ApdContractError(
        ErrorCode.REQ_INVALID,
        message,
        errors=[
            ErrorItem(
                scope=ErrorScope.REQUEST,
                ref_id=param_name,
                code=ErrorCode.REQ_INVALID,
                retryable=False,
            )
        ],
    )


def _validate_raw_query_keys(query_items: Sequence[tuple[str, str]]) -> None:
    seen: set[str] = set()
    for key, _ in query_items:
        if key not in _ALLOWED_DASHBOARD_QUERY_PARAMS:
            raise _req_invalid(key[:128] or "query", f"Unknown query parameter: {key!r}")
        if key in seen:
            raise _req_invalid(key[:128], f"Duplicate query parameter: {key!r}")
        seen.add(key)


def _parse_optional_enum[E](enum_cls: type[E], raw: str | None, *, param_name: str) -> E | None:
    if raw is None:
        return None
    try:
        return enum_cls(raw)  # type: ignore[call-arg]
    except ValueError as exc:
        raise _req_invalid(param_name, f"Invalid {param_name}: {raw!r}") from exc


def _normalize_optional_nonempty(raw: str | None, *, param_name: str) -> str | None:
    if raw is None:
        return None
    stripped = raw.strip()
    if not stripped:
        raise _req_invalid(param_name, f"{param_name} must not be empty")
    return stripped


def _build_dashboard_query(
    *,
    dataset_id: str | None,
    purpose: str | None,
    eval_mode: str | None,
    parser_version: str | None,
    prompt_version: str | None,
    model_name: str | None,
    gate_mode: str | None,
    coverage_strategy: str | None,
    created_from: str | None,
    created_to: str | None,
    sort: str | None,
    cursor: str | None,
    limit: int,
) -> LlmDashboardQuery:
    dt_from = parse_iso_datetime(created_from, param_name="created_from")
    dt_to = parse_iso_datetime(created_to, param_name="created_to")
    if limit < 1 or limit > 100:
        raise _req_invalid("limit", "limit must be between 1 and 100")

    parsed_purpose = _parse_optional_enum(ModelPurpose, purpose, param_name="purpose")
    parsed_mode = _parse_optional_enum(LlmEvalMode, eval_mode, param_name="eval_mode")
    parsed_gate_mode = _parse_optional_enum(GateMode, gate_mode, param_name="gate_mode")
    parsed_strategy = _parse_optional_enum(
        CoverageStrategy, coverage_strategy, param_name="coverage_strategy"
    )
    norm_dataset_id = _normalize_optional_nonempty(dataset_id, param_name="dataset_id")
    norm_parser = _normalize_optional_nonempty(parser_version, param_name="parser_version")
    norm_prompt = _normalize_optional_nonempty(prompt_version, param_name="prompt_version")
    norm_model = _normalize_optional_nonempty(model_name, param_name="model_name")
    norm_cursor = _normalize_optional_nonempty(cursor, param_name="cursor")

    try:
        return LlmDashboardQuery(
            dataset_id=norm_dataset_id,
            purpose=parsed_purpose,
            eval_mode=parsed_mode,
            parser_version=norm_parser,
            prompt_version=norm_prompt,
            model_name=norm_model,
            gate_mode=parsed_gate_mode,
            coverage_strategy=parsed_strategy,
            created_from=dt_from,
            created_to=dt_to,
            sort=sort,
            cursor=norm_cursor,
            limit=limit,
        )
    except ValidationError as exc:
        if exc.errors():
            first_err = exc.errors()[0]
            loc = first_err["loc"]
            ref = ".".join(str(p) for p in loc) if loc else "request"
            msg = str(first_err["msg"])
        else:
            ref = "request"
            msg = "Invalid dashboard query parameters"
        raise _req_invalid(ref[:128], msg) from exc


@dashboard_router.get(DASHBOARD_ROUTE_PATH)
def get_llm_dashboard(
    request: Request,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    container: Annotated[DashboardContainer, Depends(get_dashboard_container)],
    dataset_id: Annotated[str | None, Query()] = None,
    purpose: Annotated[str | None, Query()] = None,
    eval_mode: Annotated[str | None, Query()] = None,
    parser_version: Annotated[str | None, Query()] = None,
    prompt_version: Annotated[str | None, Query()] = None,
    model_name: Annotated[str | None, Query()] = None,
    gate_mode: Annotated[str | None, Query()] = None,
    coverage_strategy: Annotated[str | None, Query()] = None,
    created_from: Annotated[str | None, Query()] = None,
    created_to: Annotated[str | None, Query()] = None,
    sort: Annotated[str | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query()] = 20,
) -> JSONResponse:
    """`GET /api/v1/eval/llm-dashboard` — grouped LLM trend dashboard (Route #58)."""
    req_id = extract_request_id(request)
    with session_scope(container.session_factory) as session:
        authorize_and_audit(
            session,
            container=container.auth_container,
            request_id=req_id,
            subject=subject,
            context=AccessContext(
                permission=Permission.EVAL_MANAGE,
                resource_id="eval-llm-dashboard",
            ),
            audit_action="LLM_EVAL_DASHBOARD",
            resource_type="LLM_EVAL_RUN",
        )

    _validate_raw_query_keys(request.query_params.multi_items())
    query = _build_dashboard_query(
        dataset_id=dataset_id,
        purpose=purpose,
        eval_mode=eval_mode,
        parser_version=parser_version,
        prompt_version=prompt_version,
        model_name=model_name,
        gate_mode=gate_mode,
        coverage_strategy=coverage_strategy,
        created_from=created_from,
        created_to=created_to,
        sort=sort,
        cursor=cursor,
        limit=limit,
    )

    service = LocalLlmDashboardService(
        container.resolve_point_source(),
        hmac_key=container.auth_container.storage_settings.hmac_key,
    )
    dashboard_resp, meta = service.query_dashboard_page(
        subject.principal,
        query,
        permission_fingerprint=subject.permission_fingerprint,
        skip_principal_rbac=True,
    )
    return success_response(
        request_id=req_id,
        status_code=200,
        data=dashboard_resp.model_dump(mode="json"),
        meta=meta.model_dump(mode="json"),
    )


def create_dashboard_app(
    container: DashboardContainer,
    *,
    static_points: Sequence[LlmDashboardPoint] | None = None,
) -> FastAPI:
    """Build standalone FastAPI app mounting Route #58 `/api/v1/eval/llm-dashboard`."""
    if static_points is not None:
        container = DashboardContainer(
            session_factory=container.session_factory,
            auth_container=container.auth_container,
            object_store=container.object_store,
            point_source=list(static_points),
        )
    app = FastAPI(title="APD LLM Dashboard API (Route #58)", version="1.1.0")
    app.state.auth_container = container.auth_container
    app.state.dashboard_container = container
    register_exception_handlers(app)
    app.include_router(dashboard_router, prefix="/api/v1")
    return app


__all__ = [
    "DashboardContainer",
    "create_dashboard_app",
    "dashboard_router",
    "get_dashboard_container",
]
