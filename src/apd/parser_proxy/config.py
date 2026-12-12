"""Configuration for the isolated external parser egress proxy."""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class ParserProxySettings(BaseSettings):
    """Runtime settings for `apd.parser_proxy` (never expose API key in logs/JSON)."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    max_inflight: int = Field(default=1, ge=1, alias="APD_PROXY_MAX_INFLIGHT")
    external_parser_api_key: SecretStr = Field(
        default=SecretStr(""),
        alias="APD_EXTERNAL_PARSER_API_KEY",
    )
    external_parser_url: str = Field(default="", alias="APD_EXTERNAL_PARSER_URL")
    allowed_vendor_hosts: tuple[str, ...] = Field(
        default=("parser.vendor.invalid", "127.0.0.1", "localhost"),
        alias="APD_EXTERNAL_PARSER_ALLOWED_HOSTS",
    )
    connect_timeout_seconds: float = Field(default=3.0, gt=0.0)
    read_timeout_seconds: float = Field(default=60.0, gt=0.0)
    max_retries: int = Field(default=2, ge=0, le=2)
    circuit_failure_threshold: int = Field(default=5, ge=1)
    circuit_window_seconds: int = Field(default=60, ge=1)
    circuit_open_seconds: int = Field(default=60, ge=1)
    allow_opaque_image_egress: bool = Field(default=False)


@lru_cache(maxsize=1)
def get_parser_proxy_settings() -> ParserProxySettings:
    """Return cached ParserProxySettings."""
    return ParserProxySettings()
