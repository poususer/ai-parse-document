"""Tests for Wave 2/3 API route registry, sort whitelists, envelope, and storage contracts."""

from __future__ import annotations

import pytest

from apd.contracts import (
    API_V1_ROUTES,
    IF_MATCH_ROUTES,
    SORT_WHITELISTS,
    WAVE2_API_ROUTES,
    WAVE2_SORT_WHITELISTS,
    ApdContractError,
    ApiEnvelope,
    ErrorCode,
    ObjectMetadata,
    ObjectPurpose,
    PaginatedItems,
    PaginationMeta,
    RoleCode,
    SensitivityLevel,
    StorageBucket,
    UserPrincipal,
    resolve_sort_spec,
)


def test_route_and_sort_whitelist_counts() -> None:
    assert len(WAVE2_API_ROUTES) == 57
    assert len(API_V1_ROUTES) == 65
    route_keys = [(r.method, r.path) for r in API_V1_ROUTES]
    assert len(set(route_keys)) == 65

    assert len(WAVE2_SORT_WHITELISTS) == 17
    assert len(SORT_WHITELISTS) == 18
    assert ("GET", "/eval/llm-dashboard") not in [(r.method, r.path) for r in WAVE2_API_ROUTES]
    assert "/eval/llm-dashboard" not in WAVE2_SORT_WHITELISTS

    expected_if_match = frozenset(
        {
            ("POST", "/companies/{company_id}/corrections"),
            ("PATCH", "/templates/{template_id}/fields/{template_field_id}"),
            ("POST", "/templates/{template_id}/corrections"),
            ("POST", "/templates/{template_id}/publish"),
        }
    )
    assert expected_if_match == IF_MATCH_ROUTES


def test_sort_whitelist_resolution_and_rejection() -> None:
    assert resolve_sort_spec("/audit-logs", None) == ("seq", True)
    assert resolve_sort_spec("/companies", "display_name") == ("display_name", False)
    assert resolve_sort_spec("/tasks", "-status") == ("status", True)

    with pytest.raises(ApdContractError) as exc_info:
        resolve_sort_spec("/companies", "ein_digest")
    assert exc_info.value.code == ErrorCode.REQ_INVALID

    with pytest.raises(ApdContractError):
        resolve_sort_spec("/companies", "created_at,display_name")


def test_api_envelope_principal_and_object_metadata() -> None:
    env = ApiEnvelope[PaginatedItems[dict[str, str]]](
        request_id="req-1",
        code="OK",
        message="成功",
        data=PaginatedItems(items=[{"company_id": "comp-1"}]),
        meta=PaginationMeta(limit=20, has_more=False).model_dump(),
    )
    assert env.data is not None
    assert env.data.items == [{"company_id": "comp-1"}]

    principal = UserPrincipal(
        user_id="user-1",
        subject="user@local.dev",
        sid="sid-1",
        auth_version=1,
        roles=[RoleCode.OPERATOR],
        company_ids=["comp-1"],
    )
    assert principal.roles == [RoleCode.OPERATOR]

    meta = ObjectMetadata(
        object_id="obj-1",
        bucket=StorageBucket.CASE_INPUT,
        object_key="pending/batch-1/doc-1/source/" + "a" * 64,
        version_id="v1",
        sha256="a" * 64,
        size_bytes=100,
        media_type="application/pdf",
        sensitivity_level=SensitivityLevel.SENSITIVE,
        purpose=ObjectPurpose.SOURCE,
    )
    assert meta.bucket == StorageBucket.CASE_INPUT


def test_runtime_openapi_mounts_all_65_routes() -> None:
    from apd.runtime.api import create_api_app

    app = create_api_app(bootstrap_on_startup=False)
    schema = app.openapi()
    mounted: set[tuple[str, str]] = set()
    for full_path, methods_map in schema["paths"].items():
        if full_path.startswith("/api/v1/"):
            rel_path = full_path.removeprefix("/api/v1")
            for method in methods_map:
                m_upper = method.upper()
                if m_upper in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
                    mounted.add((m_upper, rel_path))

    expected_65 = {(r.method, r.path) for r in API_V1_ROUTES}
    assert len(expected_65) == 65
    assert mounted == expected_65
