"""Runtime configuration for the 8 single-host Wave 2/3 services."""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class RuntimeSettings(BaseSettings):
    """Runtime settings for API, Celery workers, timers, egress proxies, and Wave 3 quality."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    parser_proxy_url: str = Field(
        default="http://parser-proxy:8101",
        alias="APD_PARSER_PROXY_URL",
    )
    model_gateway_url: str = Field(
        default="http://model-gateway:8102",
        alias="APD_MODEL_GATEWAY_URL",
    )
    external_model_url: str = Field(
        default="",
        alias="APD_EXTERNAL_MODEL_URL",
    )
    external_model_api_key: SecretStr = Field(
        default=SecretStr(""),
        alias="APD_EXTERNAL_MODEL_API_KEY",
    )
    allowed_model_hosts: tuple[str, ...] = Field(
        default=("model.vendor.invalid", "127.0.0.1", "localhost"),
        alias="APD_EXTERNAL_MODEL_ALLOWED_HOSTS",
    )
    gateway_max_inflight: int = Field(
        default=1,
        ge=1,
        alias="APD_GATEWAY_MAX_INFLIGHT",
    )
    gateway_connect_timeout_seconds: float = Field(default=3.0, gt=0.0)
    gateway_read_timeout_seconds: float = Field(default=90.0, gt=0.0)
    external_parser_versions: str = Field(
        default="external@1",
        alias="APD_EXTERNAL_PARSER_VERSIONS",
    )
    outbox_rescan_interval_seconds: float = Field(
        default=15.0,
        gt=0.0,
        alias="APD_OUTBOX_RESCAN_INTERVAL_SECONDS",
    )
    daily_cleanup_hour_utc: int = Field(
        default=2,
        ge=0,
        le=23,
        alias="APD_DAILY_CLEANUP_HOUR_UTC",
    )
    cleanup_min_age_hours: int = Field(
        default=24,
        ge=0,
        alias="APD_CLEANUP_MIN_AGE_HOURS",
    )
    enable_background_timers: bool = Field(
        default=True,
        alias="APD_ENABLE_BACKGROUND_TIMERS",
    )
    ensure_buckets_on_startup: bool = Field(
        default=True,
        alias="APD_ENSURE_BUCKETS_ON_STARTUP",
    )
    seed_dev_accounts: bool = Field(
        default=False,
        alias="APD_SEED_DEV_ACCOUNTS",
    )
    allow_external_judge: bool = Field(
        default=False,
        alias="APD_ALLOW_EXTERNAL_JUDGE",
    )
    judge_model_alias: str = Field(
        default="judge-default",
        alias="APD_JUDGE_MODEL_ALIAS",
    )
    judge_prompt_version: str = Field(
        default="judge@1",
        alias="APD_JUDGE_PROMPT_VERSION",
    )
    shadow_iou_threshold: float = Field(
        default=0.5,
        ge=0.5,
        le=1.0,
        alias="APD_SHADOW_IOU_THRESHOLD",
    )
    feedback_state_path: str = Field(
        default=".apd-feedback-state.json",
        alias="APD_FEEDBACK_STATE_PATH",
    )

    def parsed_external_parser_versions(self) -> set[str]:
        """Return configured external parser version identifiers."""
        return {
            item.strip()
            for item in self.external_parser_versions.split(",")
            if item.strip()
        }


@lru_cache(maxsize=1)
def get_runtime_settings() -> RuntimeSettings:
    """Return cached RuntimeSettings loaded from environment and optional .env."""
    return RuntimeSettings()
