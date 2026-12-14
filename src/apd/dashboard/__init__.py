"""Wave 3 W33 LLM Evaluation Dashboard module (Route #58 `/api/v1/eval/llm-dashboard`)."""

from apd.dashboard.repository import PostgresDashboardReader
from apd.dashboard.router import (
    DashboardContainer,
    create_dashboard_app,
    dashboard_router,
    get_dashboard_container,
)
from apd.dashboard.service import (
    DASHBOARD_ROUTE_PATH,
    DashboardPointSource,
    LocalLlmDashboardService,
    authorize_dashboard_principal,
    build_dashboard_groups,
    build_principal_permission_fingerprint,
    filter_dashboard_points,
    infer_coverage_strategy,
    paginate_dashboard_points,
)

__all__ = [
    "DASHBOARD_ROUTE_PATH",
    "DashboardContainer",
    "DashboardPointSource",
    "LocalLlmDashboardService",
    "PostgresDashboardReader",
    "authorize_dashboard_principal",
    "build_dashboard_groups",
    "build_principal_permission_fingerprint",
    "create_dashboard_app",
    "dashboard_router",
    "filter_dashboard_points",
    "get_dashboard_container",
    "infer_coverage_strategy",
    "paginate_dashboard_points",
]
