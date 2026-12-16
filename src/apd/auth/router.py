"""FastAPI router for API design §2 (Session, Me, RBAC Grants, and Audit Logs)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Cookie, Depends, Header, Query, Request, Response
from fastapi.responses import JSONResponse

from apd.auth.dependencies import (
    AuthContainer,
    AuthenticatedSubject,
    get_auth_container,
    get_current_subject,
)
from apd.auth.envelope import extract_request_id, success_response
from apd.auth.service import (
    AuthService,
    GrantRoleRequest,
    LoginRequest,
    RefreshRequest,
    RevokeRoleRequest,
    UpdateRoleGrantRequest,
    build_me_payload,
)

auth_router = APIRouter(tags=["auth"])


@auth_router.post("/auth/login")
def login(
    request: Request,
    payload: LoginRequest,
    container: Annotated[AuthContainer, Depends(get_auth_container)],
    origin: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    """`POST /auth/login` — intranet credential verification and cookie/JWT issuance."""
    req_id = extract_request_id(request)
    outcome = AuthService(container).login(
        request_id=req_id,
        payload=payload,
        origin=origin,
    )
    resp = success_response(
        request_id=req_id,
        status_code=200,
        data={
            "access_token": outcome.access_token,
            "expires_in": outcome.expires_in,
            "token_type": "Bearer",
        },
    )
    settings = container.auth_settings
    resp.set_cookie(
        key=settings.refresh_cookie_name,
        value=outcome.refresh_token,
        max_age=outcome.refresh_ttl_seconds,
        path=settings.cookie_path,
        secure=settings.cookie_secure,
        httponly=True,
        samesite="strict",
    )
    resp.set_cookie(
        key=settings.csrf_cookie_name,
        value=outcome.csrf_token,
        max_age=outcome.refresh_ttl_seconds,
        path=settings.cookie_path,
        secure=settings.cookie_secure,
        httponly=False,
        samesite="strict",
    )
    return resp


@auth_router.post("/auth/refresh")
def refresh(
    request: Request,
    container: Annotated[AuthContainer, Depends(get_auth_container)],
    payload: RefreshRequest | None = None,
    apd_refresh_token: Annotated[str | None, Cookie()] = None,
    apd_csrf_token: Annotated[str | None, Cookie()] = None,
    x_csrf_token: Annotated[str | None, Header()] = None,
    origin: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    """`POST /auth/refresh` — rotate Access JWT using HttpOnly refresh cookie + CSRF."""
    _ = payload
    req_id = extract_request_id(request)
    access_token, expires_in = AuthService(container).refresh(
        request_id=req_id,
        refresh_cookie=apd_refresh_token,
        csrf_cookie=apd_csrf_token,
        csrf_header=x_csrf_token,
        origin=origin,
    )
    return success_response(
        request_id=req_id,
        status_code=200,
        data={
            "access_token": access_token,
            "expires_in": expires_in,
            "token_type": "Bearer",
        },
    )


@auth_router.post("/auth/logout", status_code=204)
def logout(
    request: Request,
    container: Annotated[AuthContainer, Depends(get_auth_container)],
    apd_refresh_token: Annotated[str | None, Cookie()] = None,
    apd_csrf_token: Annotated[str | None, Cookie()] = None,
    x_csrf_token: Annotated[str | None, Header()] = None,
    origin: Annotated[str | None, Header()] = None,
) -> Response:
    """`POST /auth/logout` — bump `auth_version` to revoke all sessions & clear cookies."""
    req_id = extract_request_id(request)
    AuthService(container).logout(
        request_id=req_id,
        refresh_cookie=apd_refresh_token,
        csrf_cookie=apd_csrf_token,
        csrf_header=x_csrf_token,
        origin=origin,
    )
    resp = Response(
        status_code=204,
        headers={
            "X-Request-ID": str(req_id),
            "Cache-Control": "no-store",
        },
    )
    settings = container.auth_settings
    resp.delete_cookie(
        key=settings.refresh_cookie_name,
        path=settings.cookie_path,
        secure=settings.cookie_secure,
        httponly=True,
        samesite="strict",
    )
    resp.delete_cookie(
        key=settings.csrf_cookie_name,
        path=settings.cookie_path,
        secure=settings.cookie_secure,
        httponly=False,
        samesite="strict",
    )
    return resp


@auth_router.get("/me")
@auth_router.get("/auth/me")
def get_me(
    request: Request,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
) -> JSONResponse:
    """`GET /me` and `GET /auth/me` — return identity, roles, extra permissions & capabilities."""
    req_id = extract_request_id(request)
    return success_response(
        request_id=req_id,
        status_code=200,
        data=build_me_payload(subject),
    )


@auth_router.get("/users")
def list_users(
    request: Request,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    container: Annotated[AuthContainer, Depends(get_auth_container)],
    status: Annotated[str | None, Query()] = None,
    search: Annotated[str | None, Query()] = None,
    subject_filter: Annotated[str | None, Query(alias="subject")] = None,
    created_from: Annotated[str | None, Query()] = None,
    created_to: Annotated[str | None, Query()] = None,
    sort: Annotated[str | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query()] = 20,
) -> JSONResponse:
    """`GET /users` — ADMIN-only paginated user directory with active grant summaries."""
    req_id = extract_request_id(request)
    items, meta = AuthService(container).list_users(
        request_id=req_id,
        actor=subject,
        status=status,
        search=search or subject_filter,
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


@auth_router.get("/role-grants")
def list_role_grants(
    request: Request,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    container: Annotated[AuthContainer, Depends(get_auth_container)],
    user_id: Annotated[str | None, Query()] = None,
    role: Annotated[str | None, Query()] = None,
    company_id: Annotated[str | None, Query()] = None,
    include_expired: Annotated[bool, Query()] = False,
    created_from: Annotated[str | None, Query()] = None,
    created_to: Annotated[str | None, Query()] = None,
    sort: Annotated[str | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query()] = 20,
) -> JSONResponse:
    """`GET /role-grants` — ADMIN-only paginated role grant directory."""
    req_id = extract_request_id(request)
    items, meta = AuthService(container).list_role_grants(
        request_id=req_id,
        actor=subject,
        user_id=user_id,
        role=role,
        company_id=company_id,
        include_expired=include_expired,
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


@auth_router.get("/audit-logs")
def list_audit_logs(
    request: Request,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    container: Annotated[AuthContainer, Depends(get_auth_container)],
    resource_id: Annotated[str | None, Query()] = None,
    actor_id: Annotated[str | None, Query()] = None,
    action: Annotated[str | None, Query()] = None,
    decision: Annotated[str | None, Query()] = None,
    created_from: Annotated[str | None, Query()] = None,
    created_to: Annotated[str | None, Query()] = None,
    sort: Annotated[str | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query()] = 20,
) -> JSONResponse:
    """`GET /audit-logs` — ADMIN-only desensitized audit trail query with cursor pagination."""
    req_id = extract_request_id(request)
    items, meta = AuthService(container).list_audit_logs(
        request_id=req_id,
        actor=subject,
        resource_id=resource_id,
        actor_id=actor_id,
        action=action,
        decision=decision,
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


@auth_router.post("/users/{user_id}/roles", status_code=201)
def grant_user_role(
    user_id: str,
    request: Request,
    payload: GrantRoleRequest,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    container: Annotated[AuthContainer, Depends(get_auth_container)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """`POST /users/{user_id}/roles` — ADMIN-only idempotent RBAC role grant."""
    req_id = extract_request_id(request)
    status_code, data = AuthService(container).grant_role(
        request_id=req_id,
        actor=subject,
        target_user_id=user_id,
        payload=payload,
        idempotency_key=idempotency_key,
        actual_path=request.url.path,
    )
    return success_response(
        request_id=req_id,
        status_code=status_code,
        data=data,
    )


@auth_router.post("/users/{user_id}/roles/{grant_id}/revoke")
def revoke_user_role(
    user_id: str,
    grant_id: str,
    request: Request,
    payload: RevokeRoleRequest,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    container: Annotated[AuthContainer, Depends(get_auth_container)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """`POST /users/{user_id}/roles/{grant_id}/revoke` — revoke grant & bump auth_version."""
    req_id = extract_request_id(request)
    status_code, data = AuthService(container).revoke_role(
        request_id=req_id,
        actor=subject,
        target_user_id=user_id,
        grant_id=grant_id,
        payload=payload,
        idempotency_key=idempotency_key,
        actual_path=request.url.path,
    )
    return success_response(
        request_id=req_id,
        status_code=status_code,
        data=data,
    )


@auth_router.patch("/users/{user_id}/roles/{grant_id}")
def update_user_role_grant(
    user_id: str,
    grant_id: str,
    request: Request,
    payload: UpdateRoleGrantRequest,
    subject: Annotated[AuthenticatedSubject, Depends(get_current_subject)],
    container: Annotated[AuthContainer, Depends(get_auth_container)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """`PATCH /users/{user_id}/roles/{grant_id}` — update permissions/expiry & bump auth_version."""
    req_id = extract_request_id(request)
    status_code, data = AuthService(container).update_role_grant(
        request_id=req_id,
        actor=subject,
        target_user_id=user_id,
        grant_id=grant_id,
        payload=payload,
        idempotency_key=idempotency_key,
        actual_path=request.url.path,
    )
    return success_response(
        request_id=req_id,
        status_code=status_code,
        data=data,
    )
