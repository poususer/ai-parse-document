"""Authentication, JWT session, RBAC dependencies, idempotency, and audit routes (§2)."""

from apd.auth.config import AuthSettings, get_auth_settings
from apd.auth.dependencies import (
    AuthContainer,
    AuthenticatedSubject,
    authorize_and_audit,
    get_auth_container,
    get_current_subject,
    load_authenticated_subject,
    require_permission,
)
from apd.auth.envelope import (
    decode_signed_cursor,
    encode_signed_cursor,
    error_response,
    extract_request_id,
    format_etag,
    parse_if_match,
    parse_iso_datetime,
    register_exception_handlers,
    sanitize_audit_context,
    success_response,
)
from apd.auth.idempotency import IdempotencyService
from apd.auth.identity import (
    IdentityRecord,
    IdentityVerificationResult,
    IdentityVerifier,
    LocalIntranetIdentityStore,
)
from apd.auth.router import auth_router
from apd.auth.service import (
    AuthService,
    GrantRoleRequest,
    LoginOutcome,
    LoginRequest,
    RefreshRequest,
    RevokeRoleRequest,
    UpdateRoleGrantRequest,
    build_me_payload,
)
from apd.auth.tokens import JwtService, TokenClaims

__all__ = [
    "AuthContainer",
    "AuthService",
    "AuthSettings",
    "AuthenticatedSubject",
    "GrantRoleRequest",
    "IdempotencyService",
    "IdentityRecord",
    "IdentityVerificationResult",
    "IdentityVerifier",
    "JwtService",
    "LocalIntranetIdentityStore",
    "LoginOutcome",
    "LoginRequest",
    "RefreshRequest",
    "RevokeRoleRequest",
    "TokenClaims",
    "UpdateRoleGrantRequest",
    "auth_router",
    "authorize_and_audit",
    "build_me_payload",
    "decode_signed_cursor",
    "encode_signed_cursor",
    "error_response",
    "extract_request_id",
    "format_etag",
    "get_auth_container",
    "get_auth_settings",
    "get_current_subject",
    "load_authenticated_subject",
    "parse_if_match",
    "parse_iso_datetime",
    "register_exception_handlers",
    "require_permission",
    "sanitize_audit_context",
    "success_response",
]
