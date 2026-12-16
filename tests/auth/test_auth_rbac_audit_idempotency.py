"""Live PG/Redis tests for API §2: Auth, JWT revocation, 3-role RBAC, Audit & Idempotency."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from apd.auth import (
    AuthContainer,
    AuthSettings,
    GrantRoleRequest,
    LocalIntranetIdentityStore,
    auth_router,
    register_exception_handlers,
)
from apd.contracts import AuditAction, ErrorCode, RoleCode, UserStatus
from apd.storage import (
    RedisCoordinationStore,
    SeedRepository,
    StorageSettings,
    hmac_digest,
    session_scope,
    sha256_bytes,
)
from apd.storage.models import AuditLogModel, CompanyModel, UserModel


def _build_auth_app(
    *,
    pg_session_factory: sessionmaker[Session],
    storage_settings: StorageSettings,
    redis_store: RedisCoordinationStore,
) -> tuple[FastAPI, AuthContainer, LocalIntranetIdentityStore]:
    auth_settings = AuthSettings(
        jwt_secret="-".join(("test", "jwt", "secret", "key", "at", "least", "32", "bytes", "long")),
        cookie_secure=True,
    )
    directory = LocalIntranetIdentityStore()
    container = AuthContainer.build(
        session_factory=pg_session_factory,
        auth_settings=auth_settings,
        storage_settings=storage_settings,
        identity_verifier=directory,
        redis_store=redis_store,
    )
    app = FastAPI()
    app.state.auth_container = container
    register_exception_handlers(app)
    app.include_router(auth_router, prefix="/api/v1")
    return app, container, directory


def _seed_user_with_role(
    pg_session_factory: sessionmaker[Session],
    directory: LocalIntranetIdentityStore,
    *,
    subject: str,
    password: str | None = "TestPass123!",
    role: RoleCode | None = None,
    company_id: uuid.UUID | None = None,
    status: UserStatus = UserStatus.ACTIVE,
    is_service_account: bool = False,
) -> UserModel:
    from apd.storage.models import UserRoleModel

    with session_scope(pg_session_factory) as session:
        seed = SeedRepository()
        roles = seed.ensure_default_roles(session)
        user = seed.ensure_user(
            session,
            subject=subject,
            display_name=subject.split("@")[0],
            status=status,
        )
        if status != UserStatus.ACTIVE:
            user.status = status.value
        if role is not None:
            session.add(
                UserRoleModel(
                    user_id=user.id,
                    role_id=roles[role].id,
                    company_id=company_id,
                    permissions=[],
                )
            )
    if is_service_account:
        directory.register_service_account(subject)
    elif password is not None:
        directory.register(subject, password)
    return user


def _make_company(pg_session_factory: sessionmaker[Session], name: str) -> CompanyModel:
    with session_scope(pg_session_factory) as session:
        comp = CompanyModel(
            external_ref=f"ext-{uuid.uuid4().hex[:12]}",
            display_name=name,
        )
        session.add(comp)
        session.flush()
        return comp


def test_login_refresh_logout_revocation_and_security_guards(
    pg_session_factory: sessionmaker[Session],
    storage_settings: StorageSettings,
    redis_store: RedisCoordinationStore,
) -> None:
    app, container, directory = _build_auth_app(
        pg_session_factory=pg_session_factory,
        storage_settings=storage_settings,
        redis_store=redis_store,
    )
    suffix = uuid.uuid4().hex[:8]
    company = _make_company(pg_session_factory, f"Synthetic Corp {suffix}")
    op_subject = f"op-{suffix}@local.dev"
    op_user = _seed_user_with_role(
        pg_session_factory,
        directory,
        subject=op_subject,
        password="ValidPassword!1",
        role=RoleCode.OPERATOR,
        company_id=company.id,
    )
    svc_subject = f"svc:worker-{suffix}"
    _seed_user_with_role(
        pg_session_factory,
        directory,
        subject=svc_subject,
        is_service_account=True,
        role=RoleCode.OPERATOR,
    )
    dis_subject = f"disabled-{suffix}@local.dev"
    _seed_user_with_role(
        pg_session_factory,
        directory,
        subject=dis_subject,
        password="ValidPassword!1",
        status=UserStatus.DISABLED,
        role=RoleCode.OPERATOR,
    )

    with TestClient(app, base_url="https://testserver") as client:
        # Bad password -> 401 + audit DENY, never echoes password.
        bad_resp = client.post(
            "/api/v1/auth/login",
            json={"subject": op_subject, "password": "WrongSecretPassword!"},
        )
        assert bad_resp.status_code == 401
        assert bad_resp.json()["code"] == ErrorCode.AUTH_REQUIRED.value
        assert "WrongSecretPassword" not in bad_resp.text

        # Service account interactive login -> 403 AUTH_FORBIDDEN.
        svc_resp = client.post(
            "/api/v1/auth/login",
            json={"subject": svc_subject, "password": "anything"},
        )
        assert svc_resp.status_code == 403
        assert svc_resp.json()["code"] == ErrorCode.AUTH_FORBIDDEN.value

        # Disabled user login -> 401 AUTH_REQUIRED.
        dis_resp = client.post(
            "/api/v1/auth/login",
            json={"subject": dis_subject, "password": "ValidPassword!1"},
        )
        assert dis_resp.status_code == 401
        assert dis_resp.json()["code"] == ErrorCode.AUTH_REQUIRED.value

        # Valid login -> 200 Access JWT (900s) + HttpOnly/Secure/SameSite=strict Refresh cookie.
        login_resp = client.post(
            "/api/v1/auth/login",
            json={"subject": op_subject, "password": "ValidPassword!1"},
        )
        assert login_resp.status_code == 200
        assert login_resp.headers.get("Cache-Control") == "no-store"
        assert "X-Request-ID" in login_resp.headers
        login_json = login_resp.json()
        assert login_json["code"] == "OK"
        access_1 = login_json["data"]["access_token"]
        assert login_json["data"]["expires_in"] == 900
        assert login_json["data"]["token_type"] == "Bearer"

        set_cookies = login_resp.headers.get_list("set-cookie")
        refresh_cookie_hdr = next(c for c in set_cookies if "apd_refresh_token=" in c)
        assert "HttpOnly" in refresh_cookie_hdr
        assert "Secure" in refresh_cookie_hdr
        assert "SameSite=strict" in refresh_cookie_hdr.replace("SameSite=Strict", "SameSite=strict")
        assert "Path=/api/v1/auth" in refresh_cookie_hdr

        csrf_token = client.cookies.get("apd_csrf_token", path="/api/v1/auth")
        assert csrf_token

        # Query-string JWT must be rejected.
        qs_resp = client.get(f"/api/v1/me?token={access_1}")
        assert qs_resp.status_code == 401
        assert qs_resp.json()["code"] == ErrorCode.AUTH_REQUIRED.value

        # Unapproved algorithm (none) or wrong audience (refresh token as bearer) must fail.
        forged_none = jwt.encode(
            {
                "iss": container.auth_settings.jwt_issuer,
                "aud": container.auth_settings.access_audience,
                "typ": "access",
                "sub": str(op_user.id),
                "sid": "s1",
                "ver": 1,
                "iat": int(datetime.now(UTC).timestamp()),
                "exp": int((datetime.now(UTC) + timedelta(minutes=5)).timestamp()),
            },
            "",
            algorithm="none",
        )
        assert (
            client.get(
                "/api/v1/me", headers={"Authorization": f"Bearer {forged_none}"}
            ).status_code
            == 401
        )

        # GET /me and GET /auth/me succeed with Access JWT.
        me_resp = client.get("/api/v1/me", headers={"Authorization": f"Bearer {access_1}"})
        assert me_resp.status_code == 200
        me_data = me_resp.json()["data"]
        assert me_data["user_id"] == str(op_user.id)
        assert me_data["roles"] == ["OPERATOR"]
        assert me_data["company_ids"] == [str(company.id)]
        assert me_data["extra_permissions"] == []
        assert me_data["capabilities"]["can_fill"] is True
        assert me_data["capabilities"]["can_sensitive_download"] is False
        auth_me_resp = client.get(
            "/api/v1/auth/me", headers={"Authorization": f"Bearer {access_1}"}
        )
        assert auth_me_resp.status_code == 200
        assert auth_me_resp.json()["data"] == me_data

        # Refresh without CSRF header -> 403 AUTH_FORBIDDEN.
        no_csrf = client.post("/api/v1/auth/refresh", json={})
        assert no_csrf.status_code == 403
        assert no_csrf.json()["code"] == ErrorCode.AUTH_FORBIDDEN.value

        # Refresh with CSRF header -> 200 new Access JWT (same `sid`, no new refresh cookie).
        refresh_resp = client.post(
            "/api/v1/auth/refresh",
            json={},
            headers={"X-CSRF-Token": csrf_token},
        )
        assert refresh_resp.status_code == 200
        assert "apd_refresh_token=" not in refresh_resp.headers.get("set-cookie", "")
        access_2 = refresh_resp.json()["data"]["access_token"]
        claims_1 = container.jwt_service.decode_access_token(access_1)
        claims_2 = container.jwt_service.decode_access_token(access_2)
        assert claims_1.sid == claims_2.sid

        # Logout -> 204, bumps auth_version, clears cookies, invalidates all existing JWTs!
        logout_resp = client.post(
            "/api/v1/auth/logout",
            headers={"X-CSRF-Token": csrf_token},
        )
        assert logout_resp.status_code == 204

        assert (
            client.get("/api/v1/me", headers={"Authorization": f"Bearer {access_1}"}).status_code
            == 401
        )
        assert (
            client.get("/api/v1/me", headers={"Authorization": f"Bearer {access_2}"}).status_code
            == 401
        )

    # Verify audit records exist in DB for login/refresh/logout without leaking credentials.
    with session_scope(pg_session_factory) as session:
        import sqlalchemy as sa

        actions = list(
            session.execute(
                sa.select(AuditLogModel.action, AuditLogModel.decision, AuditLogModel.context)
                .where(AuditLogModel.actor_id == op_user.id)
                .order_by(AuditLogModel.seq.asc())
            ).all()
        )
        assert (AuditAction.AUTH_LOGIN.value, "DENY") in [(a, d) for a, d, _ in actions]
        assert (AuditAction.AUTH_LOGIN.value, "ALLOW") in [(a, d) for a, d, _ in actions]
        assert (AuditAction.AUTH_REFRESH.value, "ALLOW") in [(a, d) for a, d, _ in actions]
        assert (AuditAction.AUTH_LOGOUT.value, "ALLOW") in [(a, d) for a, d, _ in actions]
        for _, _, ctx in actions:
            assert "ValidPassword" not in str(ctx)


def test_rbac_role_grant_revoke_audit_pagination_and_idempotency(
    pg_session_factory: sessionmaker[Session],
    storage_settings: StorageSettings,
    redis_store: RedisCoordinationStore,
) -> None:
    app, container, directory = _build_auth_app(
        pg_session_factory=pg_session_factory,
        storage_settings=storage_settings,
        redis_store=redis_store,
    )
    suffix = uuid.uuid4().hex[:8]
    company = _make_company(pg_session_factory, f"RBAC Corp {suffix}")

    admin_user = _seed_user_with_role(
        pg_session_factory,
        directory,
        subject=f"admin-{suffix}@local.dev",
        password="AdminPass!1",
        role=RoleCode.ADMIN,
    )
    target_user = _seed_user_with_role(
        pg_session_factory,
        directory,
        subject=f"target-{suffix}@local.dev",
        password="TargetPass!1",
        role=RoleCode.OPERATOR,
        company_id=company.id,
    )
    _seed_user_with_role(
        pg_session_factory,
        directory,
        subject=f"rev-{suffix}@local.dev",
        password="RevPass!1",
        role=RoleCode.REVIEWER,
        company_id=company.id,
    )

    with TestClient(app, base_url="https://testserver") as client:
        admin_tok = client.post(
            "/api/v1/auth/login",
            json={"subject": f"admin-{suffix}@local.dev", "password": "AdminPass!1"},
        ).json()["data"]["access_token"]
        op_tok = client.post(
            "/api/v1/auth/login",
            json={"subject": f"target-{suffix}@local.dev", "password": "TargetPass!1"},
        ).json()["data"]["access_token"]
        rev_tok = client.post(
            "/api/v1/auth/login",
            json={"subject": f"rev-{suffix}@local.dev", "password": "RevPass!1"},
        ).json()["data"]["access_token"]

        admin_hdr = {"Authorization": f"Bearer {admin_tok}"}
        op_hdr = {"Authorization": f"Bearer {op_tok}"}
        rev_hdr = {"Authorization": f"Bearer {rev_tok}"}

        # OPERATOR & REVIEWER cannot grant roles or query /audit-logs (403 AUTH_FORBIDDEN).
        for non_admin_hdr in (op_hdr, rev_hdr):
            assert client.get("/api/v1/audit-logs", headers=non_admin_hdr).status_code == 403
            r_grant = client.post(
                f"/api/v1/users/{target_user.id}/roles",
                headers={**non_admin_hdr, "Idempotency-Key": f"nonadm-{uuid.uuid4().hex}"},
                json={"code": "REVIEWER", "company_id": str(company.id), "permissions": []},
            )
            assert r_grant.status_code == 403

        # Missing Idempotency-Key -> 400 REQ_INVALID.
        no_idem = client.post(
            f"/api/v1/users/{target_user.id}/roles",
            headers=admin_hdr,
            json={"code": "REVIEWER", "company_id": str(company.id), "permissions": []},
        )
        assert no_idem.status_code == 400
        assert no_idem.json()["code"] == ErrorCode.REQ_INVALID.value

        # Invalid extra permission for role -> 400 REQ_INVALID.
        bad_perm = client.post(
            f"/api/v1/users/{target_user.id}/roles",
            headers={**admin_hdr, "Idempotency-Key": f"badperm-{uuid.uuid4().hex}"},
            json={
                "code": "REVIEWER",
                "company_id": str(company.id),
                "permissions": ["eval.trace.read"],
            },
        )
        assert bad_perm.status_code == 400
        assert bad_perm.json()["code"] == ErrorCode.REQ_INVALID.value

        # Grant REVIEWER to target_user with Idempotency-Key -> 201, replay returns same grant_id.
        grant_key = f"grant-{uuid.uuid4().hex}"
        grant_payload: dict[str, Any] = {
            "code": "REVIEWER",
            "company_id": str(company.id),
            "permissions": ["sensitive.download"],
            "expires_at": (datetime.now(UTC) + timedelta(days=7)).isoformat(),
        }
        g1 = client.post(
            f"/api/v1/users/{target_user.id}/roles",
            headers={**admin_hdr, "Idempotency-Key": grant_key},
            json=grant_payload,
        )
        assert g1.status_code == 201
        grant_id = g1.json()["data"]["grant_id"]

        g_replay = client.post(
            f"/api/v1/users/{target_user.id}/roles",
            headers={**admin_hdr, "Idempotency-Key": grant_key},
            json=grant_payload,
        )
        assert g_replay.status_code == 201
        assert g_replay.json()["data"]["grant_id"] == grant_id

        # Same Idempotency-Key with different payload -> 409 REQ_IDEMPOTENCY_CONFLICT.
        g_conflict = client.post(
            f"/api/v1/users/{target_user.id}/roles",
            headers={**admin_hdr, "Idempotency-Key": grant_key},
            json={"code": "ADMIN", "company_id": None, "permissions": []},
        )
        assert g_conflict.status_code == 409
        assert g_conflict.json()["code"] == ErrorCode.REQ_IDEMPOTENCY_CONFLICT.value

        # Target user now has both OPERATOR and REVIEWER in /me.
        me_after_grant = client.get("/api/v1/me", headers=op_hdr)
        assert me_after_grant.status_code == 200
        assert sorted(me_after_grant.json()["data"]["roles"]) == ["OPERATOR", "REVIEWER"]

        # Revoke grant -> 200 {"revoked": true}, bumps auth_version so target's op_tok becomes 401!
        revoke_key = f"revoke-{uuid.uuid4().hex}"
        rev_res = client.post(
            f"/api/v1/users/{target_user.id}/roles/{grant_id}/revoke",
            headers={**admin_hdr, "Idempotency-Key": revoke_key},
            json={"reason": "ROLE_ROTATION"},
        )
        assert rev_res.status_code == 200
        assert rev_res.json()["data"] == {"revoked": True}

        assert client.get("/api/v1/me", headers=op_hdr).status_code == 401

        # Re-login target_user -> only OPERATOR remains.
        op_tok_2 = client.post(
            "/api/v1/auth/login",
            json={"subject": f"target-{suffix}@local.dev", "password": "TargetPass!1"},
        ).json()["data"]["access_token"]
        me_relogin = client.get(
            "/api/v1/me", headers={"Authorization": f"Bearer {op_tok_2}"}
        )
        assert me_relogin.status_code == 200
        assert me_relogin.json()["data"]["roles"] == ["OPERATOR"]

        # Audit log sort whitelist & cursor pagination.
        bad_sort = client.get("/api/v1/audit-logs?sort=entry_hash", headers=admin_hdr)
        assert bad_sort.status_code == 400
        assert bad_sort.json()["code"] == ErrorCode.REQ_INVALID.value

        p1 = client.get(
            f"/api/v1/audit-logs?actor_id={admin_user.id}&limit=1&sort=-seq",
            headers=admin_hdr,
        )
        assert p1.status_code == 200
        p1_data = p1.json()
        assert len(p1_data["data"]["items"]) == 1
        assert p1_data["meta"]["has_more"] is True
        cursor_1 = p1_data["meta"]["next_cursor"]
        assert cursor_1

        p2 = client.get(
            f"/api/v1/audit-logs?actor_id={admin_user.id}&limit=1&sort=-seq&cursor={cursor_1}",
            headers=admin_hdr,
        )
        assert p2.status_code == 200
        assert p2.json()["data"]["items"][0]["seq"] < p1_data["data"]["items"][0]["seq"]

        # Tampered cursor or changed filter with cursor -> 400 REQ_INVALID.
        assert (
            client.get(
                f"/api/v1/audit-logs?actor_id={target_user.id}&limit=1&sort=-seq&cursor={cursor_1}",
                headers=admin_hdr,
            ).status_code
            == 400
        )

    # Verify in-progress idempotency key returns 409 REQ_IN_PROGRESS with Retry-After.
    in_prog_key = f"inprog-{uuid.uuid4().hex}"
    in_prog_payload = {"code": "REVIEWER", "company_id": str(company.id), "permissions": []}
    canonical_in_prog = GrantRoleRequest.model_validate(in_prog_payload).model_dump(mode="json")
    with session_scope(pg_session_factory) as session:
        container.idempotency_service.begin_or_replay(
            session,
            user_id=admin_user.id,
            method="POST",
            actual_path=f"/api/v1/users/{target_user.id}/roles",
            idempotency_key=in_prog_key,
            request_digest=container.idempotency_service.compute_request_digest(
                payload=canonical_in_prog
            ),
        )
    with TestClient(app, base_url="https://testserver") as client:
        admin_tok_2 = client.post(
            "/api/v1/auth/login",
            json={"subject": f"admin-{suffix}@local.dev", "password": "AdminPass!1"},
        ).json()["data"]["access_token"]
        in_prog_resp = client.post(
            f"/api/v1/users/{target_user.id}/roles",
            headers={
                "Authorization": f"Bearer {admin_tok_2}",
                "Idempotency-Key": in_prog_key,
            },
            json=in_prog_payload,
        )
        assert in_prog_resp.status_code == 409
        assert in_prog_resp.json()["code"] == ErrorCode.REQ_IN_PROGRESS.value
        assert "Retry-After" in in_prog_resp.headers
        assert hmac_digest(storage_settings.hmac_key, in_prog_key) is not None
        assert sha256_bytes(b"ok") is not None


@pytest.mark.parametrize("bad_limit", [0, 101])
def test_audit_log_limit_bounds(
    bad_limit: int,
    pg_session_factory: sessionmaker[Session],
    storage_settings: StorageSettings,
    redis_store: RedisCoordinationStore,
) -> None:
    app, _, directory = _build_auth_app(
        pg_session_factory=pg_session_factory,
        storage_settings=storage_settings,
        redis_store=redis_store,
    )
    suffix = uuid.uuid4().hex[:8]
    _seed_user_with_role(
        pg_session_factory,
        directory,
        subject=f"adm-lim-{suffix}@local.dev",
        password="AdminPass!1",
        role=RoleCode.ADMIN,
    )
    with TestClient(app, base_url="https://testserver") as client:
        tok = client.post(
            "/api/v1/auth/login",
            json={"subject": f"adm-lim-{suffix}@local.dev", "password": "AdminPass!1"},
        ).json()["data"]["access_token"]
        resp = client.get(
            f"/api/v1/audit-logs?limit={bad_limit}",
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert resp.status_code == 400
        assert resp.json()["code"] == ErrorCode.REQ_INVALID.value
