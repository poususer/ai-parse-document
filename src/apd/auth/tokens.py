"""JWT issuance/validation with algorithm whitelist, purpose separation, and CSRF binding."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import jwt
from jwt import InvalidTokenError

from apd.auth.config import AuthSettings
from apd.contracts import ApdContractError, ErrorCode, ErrorItem, ErrorScope


@dataclass(frozen=True)
class TokenClaims:
    """Validated JWT claims extracted after signature, audience, and type verification."""

    user_id: str
    sid: str
    token_type: Literal["access", "refresh"]
    auth_version: int
    issued_at: datetime
    expires_at: datetime
    csrf_digest: str | None = None


class JwtService:
    """Issues and validates separated Access (15m) and Refresh (7d) JWTs + CSRF tokens."""

    def __init__(self, settings: AuthSettings) -> None:
        self._settings = settings

    def issue_access_token(
        self,
        *,
        user_id: str,
        sid: str,
        auth_version: int,
        now: datetime | None = None,
    ) -> tuple[str, int]:
        """Issue a short-lived Access JWT (default 900s) for API Bearer auth."""
        issued = now or datetime.now(UTC)
        expires = issued + timedelta(seconds=self._settings.access_ttl_seconds)
        payload: dict[str, Any] = {
            "iss": self._settings.jwt_issuer,
            "aud": self._settings.access_audience,
            "typ": "access",
            "sub": user_id,
            "sid": sid,
            "ver": auth_version,
            "jti": str(uuid.uuid4()),
            "iat": int(issued.timestamp()),
            "exp": int(expires.timestamp()),
        }
        alg = self._settings.allowed_algorithms[0]
        token = jwt.encode(payload, self._settings.jwt_secret, algorithm=alg)
        return token, self._settings.access_ttl_seconds

    def issue_refresh_token(
        self,
        *,
        user_id: str,
        sid: str,
        auth_version: int,
        csrf_token: str,
        now: datetime | None = None,
    ) -> tuple[str, int]:
        """Issue a fixed-lifetime Refresh JWT (default 7 days) bound to `sid` and `csrf`."""
        issued = now or datetime.now(UTC)
        expires = issued + timedelta(seconds=self._settings.refresh_ttl_seconds)
        payload: dict[str, Any] = {
            "iss": self._settings.jwt_issuer,
            "aud": self._settings.refresh_audience,
            "typ": "refresh",
            "sub": user_id,
            "sid": sid,
            "ver": auth_version,
            "csrf": self._hash_csrf(csrf_token, sid),
            "jti": str(uuid.uuid4()),
            "iat": int(issued.timestamp()),
            "exp": int(expires.timestamp()),
        }
        alg = self._settings.allowed_algorithms[0]
        token = jwt.encode(payload, self._settings.jwt_secret, algorithm=alg)
        return token, self._settings.refresh_ttl_seconds

    def generate_csrf_token(self) -> str:
        """Generate a high-entropy URL-safe CSRF token."""
        return secrets.token_urlsafe(32)

    def verify_csrf_binding(
        self,
        *,
        claims: TokenClaims,
        csrf_cookie: str | None,
        csrf_header: str | None,
    ) -> None:
        """Verify double-submit CSRF cookie + header and cryptographic binding to refresh `sid`."""
        if not csrf_cookie or not csrf_header:
            raise ApdContractError(
                ErrorCode.AUTH_FORBIDDEN,
                "Missing CSRF credential",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.REQUEST,
                        ref_id="csrf",
                        code=ErrorCode.AUTH_FORBIDDEN,
                        retryable=False,
                    )
                ],
            )
        if not hmac.compare_digest(csrf_cookie, csrf_header):
            raise ApdContractError(
                ErrorCode.AUTH_FORBIDDEN,
                "CSRF token mismatch",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.REQUEST,
                        ref_id="csrf",
                        code=ErrorCode.AUTH_FORBIDDEN,
                        retryable=False,
                    )
                ],
            )
        expected_digest = self._hash_csrf(csrf_header, claims.sid)
        if not claims.csrf_digest or not hmac.compare_digest(expected_digest, claims.csrf_digest):
            raise ApdContractError(
                ErrorCode.AUTH_FORBIDDEN,
                "CSRF binding mismatch",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.REQUEST,
                        ref_id="csrf",
                        code=ErrorCode.AUTH_FORBIDDEN,
                        retryable=False,
                    )
                ],
            )

    def decode_access_token(self, token: str) -> TokenClaims:
        """Decode and strictly verify an Access JWT."""
        return self._decode(
            token,
            expected_type="access",
            expected_audience=self._settings.access_audience,
        )

    def decode_refresh_token(self, token: str) -> TokenClaims:
        """Decode and strictly verify a Refresh JWT."""
        return self._decode(
            token,
            expected_type="refresh",
            expected_audience=self._settings.refresh_audience,
        )

    def _decode(
        self,
        token: str,
        *,
        expected_type: Literal["access", "refresh"],
        expected_audience: str,
    ) -> TokenClaims:
        try:
            header = jwt.get_unverified_header(token)
            alg = header.get("alg")
            if not isinstance(alg, str) or alg not in self._settings.allowed_algorithms:
                raise InvalidTokenError("Unapproved JWT algorithm")

            required = ["iss", "aud", "typ", "sub", "sid", "ver", "iat", "exp"]
            if expected_type == "refresh":
                required.append("csrf")

            decoded = jwt.decode(
                token,
                self._settings.jwt_secret,
                algorithms=list(self._settings.allowed_algorithms),
                issuer=self._settings.jwt_issuer,
                audience=expected_audience,
                options={"require": required},
            )
        except InvalidTokenError as exc:
            raise ApdContractError(
                ErrorCode.AUTH_REQUIRED,
                "Authentication token is missing, invalid, or expired",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.REQUEST,
                        ref_id="session",
                        code=ErrorCode.AUTH_REQUIRED,
                        retryable=False,
                    )
                ],
            ) from exc

        if decoded.get("typ") != expected_type:
            raise ApdContractError(
                ErrorCode.AUTH_REQUIRED,
                "Token purpose mismatch",
            )

        sub = decoded.get("sub")
        sid = decoded.get("sid")
        ver = decoded.get("ver")
        if (
            not isinstance(sub, str)
            or not sub
            or not isinstance(sid, str)
            or not sid
            or not isinstance(ver, int)
            or isinstance(ver, bool)
            or ver < 1
        ):
            raise ApdContractError(ErrorCode.AUTH_REQUIRED, "Malformed token claims")

        return TokenClaims(
            user_id=sub,
            sid=sid,
            token_type=expected_type,
            auth_version=ver,
            issued_at=datetime.fromtimestamp(int(decoded["iat"]), tz=UTC),
            expires_at=datetime.fromtimestamp(int(decoded["exp"]), tz=UTC),
            csrf_digest=str(decoded["csrf"]) if expected_type == "refresh" else None,
        )

    def _hash_csrf(self, csrf_token: str, sid: str) -> str:
        raw = f"{sid}:{csrf_token}".encode()
        return hmac.new(
            self._settings.jwt_secret.encode("utf-8"),
            raw,
            hashlib.sha256,
        ).hexdigest()
