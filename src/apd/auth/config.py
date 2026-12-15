"""Authentication, JWT, cookie, and idempotency configuration."""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class AuthSettings(BaseSettings):
    """Configuration for JWT sessions, cookies, CSRF, and intranet identity adapter."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    app_env: str = Field(default="development", alias="APD_ENV")
    jwt_secret: str = Field(
        default="dev-only-jwt-secret-local-32-bytes",
        alias="APD_JWT_SECRET",
    )
    jwt_issuer: str = Field(default="apd-auth", alias="APD_JWT_ISSUER")
    access_audience: str = Field(default="apd:api", alias="APD_JWT_ACCESS_AUD")
    refresh_audience: str = Field(default="apd:auth:refresh", alias="APD_JWT_REFRESH_AUD")
    allowed_algorithms: tuple[str, ...] = ("HS256",)

    access_ttl_seconds: int = Field(default=900, ge=60, le=3600)
    refresh_ttl_seconds: int = Field(default=604800, ge=300, le=2592000)

    refresh_cookie_name: str = "apd_refresh_token"
    csrf_cookie_name: str = "apd_csrf_token"
    csrf_header_name: str = "X-CSRF-Token"
    cookie_path: str = "/api/v1/auth"
    cookie_secure: bool = Field(default=True, alias="APD_COOKIE_SECURE")
    allowed_origins: tuple[str, ...] = ()

    idempotency_ttl_hours: int = Field(default=24, ge=24)
    login_rate_limit_per_minute: int = Field(default=30, ge=1)

    dev_admin_email: str = Field(default="admin@local.dev", alias="APD_DEV_ADMIN_EMAIL")
    dev_operator_email: str = Field(default="user@local.dev", alias="APD_DEV_OPERATOR_EMAIL")
    dev_default_password: str | None = Field(default=None, alias="APD_DEV_DEFAULT_PASSWORD")


@lru_cache(maxsize=1)
def get_auth_settings() -> AuthSettings:
    """Return cached AuthSettings loaded from environment and optional .env."""
    return AuthSettings()
