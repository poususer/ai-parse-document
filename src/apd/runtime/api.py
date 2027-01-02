"""Main API FastAPI application mounting all 75 Wave 2/3 `/api/v1` routes & timers."""

from __future__ import annotations

import contextlib
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from typing import Annotated, cast

import sqlalchemy as sa
from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, Response

from apd.auth import (
    AuthenticatedSubject,
    auth_router,
    get_current_subject,
    register_exception_handlers,
)
from apd.contracts import ApdContractError, ErrorCode
from apd.dashboard import dashboard_router
from apd.evaluation import evaluation_router
from apd.filling import FillingService, create_filling_router
from apd.ingest import IngestService, create_ingest_router
from apd.maintenance import (
    run_orphan_cleanup_once,
    run_outbox_rescan_once,
    should_run_daily_cleanup,
)
from apd.policy import ActorPrincipal
from apd.quality import quality_router
from apd.runtime.container import RuntimeContainer
from apd.tasks import tasks_router
from apd.templates import TemplateService, create_templates_router


class RuntimeTimers:
    """Daemon background timers for 15s outbox rescan and 02:00 UTC orphan cleanup."""

    def __init__(self, container: RuntimeContainer) -> None:
        self._container = container
        self._stop_event = threading.Event()
        self._threads: list[threading.Thread] = []
        self._last_cleanup_at: datetime | None = None

    def start(self) -> None:
        """Start daemon timer threads for outbox recovery and daily orphan cleanup."""
        if self._threads:
            return
        outbox_thread = threading.Thread(
            target=self._outbox_loop,
            name="apd-outbox-rescan",
            daemon=True,
        )
        cleanup_thread = threading.Thread(
            target=self._cleanup_loop,
            name="apd-daily-cleanup",
            daemon=True,
        )
        self._threads = [outbox_thread, cleanup_thread]
        for th in self._threads:
            th.start()

    def stop(self, timeout: float = 2.0) -> None:
        """Signal timer threads to exit and join briefly."""
        self._stop_event.set()
        for th in self._threads:
            th.join(timeout=timeout)
        self._threads.clear()

    def _outbox_loop(self) -> None:
        interval = self._container.runtime_settings.outbox_rescan_interval_seconds
        while not self._stop_event.wait(timeout=interval):
            with contextlib.suppress(Exception):
                run_outbox_rescan_once(self._container.outbox_coordinator)

    def _cleanup_loop(self) -> None:
        hour_utc = self._container.runtime_settings.daily_cleanup_hour_utc
        min_age = self._container.runtime_settings.cleanup_min_age_hours
        while not self._stop_event.wait(timeout=60.0):
            now = datetime.now(UTC)
            if should_run_daily_cleanup(
                now,
                last_run_date=self._last_cleanup_at,
                target_hour_utc=hour_utc,
            ):
                with contextlib.suppress(Exception):
                    summary = run_orphan_cleanup_once(
                        self._container.cleanup_service,
                        min_age_hours=min_age,
                    )
                    if summary.lock_acquired:
                        self._last_cleanup_at = now


def _get_runtime_container(request: Request) -> RuntimeContainer:
    container = getattr(request.app.state, "runtime_container", None)
    if not isinstance(container, RuntimeContainer):
        raise ApdContractError(
            ErrorCode.SYS_UNAVAILABLE,
            "Runtime container is not initialized",
        )
    return container


_SECURITY_HEADERS: dict[str, str] = {
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; "
        "connect-src 'self'; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "geolocation=(), microphone=(), camera=()",
}


def _get_ingest_actor(
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
) -> ActorPrincipal:
    return subject.actor


def create_api_app(
    container: RuntimeContainer | None = None,
    *,
    enable_timers: bool | None = None,
    bootstrap_on_startup: bool = True,
) -> FastAPI:
    """Create the FastAPI application mounting all 75 Wave 2/3 `/api/v1` routes."""

    @contextlib.asynccontextmanager
    async def lifespan(app_instance: FastAPI) -> AsyncIterator[None]:
        active = getattr(app_instance.state, "runtime_container", None)
        created_here = False
        if not isinstance(active, RuntimeContainer):
            active = RuntimeContainer.build()
            app_instance.state.runtime_container = active
            created_here = True

        app_instance.state.auth_container = active.auth_container
        app_instance.state.tasks_container = active.tasks_container
        app_instance.state.evaluation_container = active.evaluation_container
        app_instance.state.dashboard_container = active.dashboard_container
        app_instance.state.shadow_eval_service = active.shadow_eval_service
        app_instance.state.quality_gate_service = active.quality_gate_service
        app_instance.state.feedback_service = active.feedback_service
        app_instance.state.allowed_origins = active.auth_settings.allowed_origins

        if bootstrap_on_startup:
            active.bootstrap()

        should_run_timers = (
            active.runtime_settings.enable_background_timers
            if enable_timers is None
            else enable_timers
        )
        timers: RuntimeTimers | None = None
        if should_run_timers:
            timers = RuntimeTimers(active)
            timers.start()
            app_instance.state.runtime_timers = timers

        try:
            yield
        finally:
            if timers is not None:
                timers.stop()
            if created_here:
                active.dispose()

    app = FastAPI(
        title="AI Parse Document (v1.1) Wave 3 API",
        version="1.1.0",
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def apply_security_headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await call_next(request)
        for name, value in _SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        forwarded_proto = request.headers.get("x-forwarded-proto", "")
        scheme = (forwarded_proto or request.url.scheme).lower()
        if scheme == "https":
            response.headers.setdefault(
                "Strict-Transport-Security",
                "max-age=31536000; includeSubDomains",
            )
        return response

    @app.middleware("http")
    async def apply_cors_whitelist(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        allowed_origins: tuple[str, ...] = getattr(
            request.app.state, "allowed_origins", ()
        )
        origin = request.headers.get("origin")
        if not origin or origin not in allowed_origins:
            return await call_next(request)
        if request.method == "OPTIONS":
            response = Response(status_code=204)
            response.headers["Access-Control-Allow-Methods"] = (
                "GET, POST, PATCH, PUT, DELETE, OPTIONS"
            )
            request_headers = request.headers.get("access-control-request-headers")
            response.headers["Access-Control-Allow-Headers"] = request_headers or "*"
            response.headers["Access-Control-Max-Age"] = "600"
        else:
            response = await call_next(request)
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Credentials"] = "true"
        response.headers["Vary"] = "Origin"
        return response

    if container is not None:
        app.state.runtime_container = container
        app.state.auth_container = container.auth_container
        app.state.tasks_container = container.tasks_container
        app.state.evaluation_container = container.evaluation_container
        app.state.dashboard_container = container.dashboard_container
        app.state.shadow_eval_service = container.shadow_eval_service
        app.state.quality_gate_service = container.quality_gate_service
        app.state.feedback_service = container.feedback_service
        app.state.allowed_origins = container.auth_settings.allowed_origins

    register_exception_handlers(app)

    @app.get("/healthz")
    def healthz(request: Request) -> JSONResponse:
        active = getattr(request.app.state, "runtime_container", None)
        if not isinstance(active, RuntimeContainer):
            return JSONResponse(status_code=503, content={"status": "uninitialized"})
        try:
            with active.engine.connect() as conn:
                conn.execute(sa.text("SELECT 1"))
            redis_ok = active.redis_store.ping()
        except Exception as exc:
            return JSONResponse(
                status_code=503,
                content={"status": "degraded", "error": type(exc).__name__},
            )
        return JSONResponse(
            status_code=200,
            content={"status": "ok", "redis": redis_ok},
        )

    def _ingest_service(request: Request) -> IngestService:
        return _get_runtime_container(request).ingest_service

    def _template_service(request: Request) -> TemplateService:
        return _get_runtime_container(request).template_service

    def _filling_service(request: Request) -> FillingService:
        return _get_runtime_container(request).filling_service

    # Mount all 75 Wave 2/3 `/api/v1` routes
    app.include_router(auth_router, prefix="/api/v1")
    app.include_router(
        create_ingest_router(
            cast(Callable[[], IngestService], _ingest_service),
            _get_ingest_actor,
        )
    )
    app.include_router(
        create_templates_router(cast(Callable[[], TemplateService], _template_service)),
        prefix="/api/v1",
    )
    app.include_router(
        create_filling_router(cast(Callable[[], FillingService], _filling_service)),
        prefix="/api/v1",
    )
    app.include_router(evaluation_router, prefix="/api/v1")
    app.include_router(dashboard_router, prefix="/api/v1")
    app.include_router(quality_router, prefix="/api/v1")
    app.include_router(tasks_router, prefix="/api/v1")

    return app


app = create_api_app()
