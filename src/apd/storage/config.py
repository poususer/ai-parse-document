"""Storage and single-host infrastructure configuration."""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class StorageSettings(BaseSettings):
    """Configuration for PostgreSQL, MinIO, Redis, and single-host resource limits."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    database_url: str = Field(
        default="postgresql+psycopg://dev:Dev123456!@127.0.0.1:15432/apd",
        alias="APD_DATABASE_URL",
    )
    test_database_url: str = Field(
        default="postgresql+psycopg://dev:Dev123456!@127.0.0.1:15432/apd_test",
        alias="APD_TEST_DATABASE_URL",
    )

    minio_endpoint: str = Field(default="127.0.0.1:19000", alias="APD_MINIO_ENDPOINT")
    minio_access_key: str = Field(default="dev", alias="APD_MINIO_ACCESS_KEY")
    minio_secret_key: str = Field(default="Dev123456!", alias="APD_MINIO_SECRET_KEY")
    minio_secure: bool = Field(default=False, alias="APD_MINIO_SECURE")

    redis_url: str = Field(default="redis://127.0.0.1:16379/0", alias="APD_REDIS_URL")
    celery_broker_url: str = Field(
        default="redis://127.0.0.1:16379/1", alias="APD_CELERY_BROKER_URL"
    )
    celery_result_backend: str = Field(
        default="redis://127.0.0.1:16379/2", alias="APD_CELERY_RESULT_BACKEND"
    )

    hmac_key: str = Field(
        default="dev-only-hmac-key-local-32-bytes",
        alias="APD_HMAC_KEY",
    )
    encryption_key: str = Field(
        default="dev-only-encryption-key-local-32",
        alias="APD_ENCRYPTION_KEY",
    )

    heavy_compute_concurrency: int = Field(
        default=1, ge=1, alias="APD_HEAVY_COMPUTE_CONCURRENCY"
    )
    outbox_rescan_interval_seconds: int = Field(default=15, ge=1)
    outbox_dedup_ttl_seconds: int = Field(default=60, ge=1)
    task_cache_running_ttl_seconds: int = Field(default=60, ge=1)
    task_cache_terminal_ttl_seconds: int = Field(default=900, ge=1)
    mask_cache_ttl_seconds: int = Field(default=600, ge=1, le=600)
    circuit_breaker_ttl_seconds: int = Field(default=60, ge=1)

    max_batch_files: int = Field(default=50, ge=1, alias="APD_MAX_BATCH_FILES")
    max_file_bytes: int = Field(default=104_857_600, ge=1, alias="APD_MAX_FILE_BYTES")
    max_batch_bytes: int = Field(default=524_288_000, ge=1, alias="APD_MAX_BATCH_BYTES")
    upload_part_bytes: int = Field(default=8_388_608, ge=1, alias="APD_UPLOAD_PART_BYTES")
    max_template_bytes: int = Field(default=52_428_800, ge=1, alias="APD_MAX_TEMPLATE_BYTES")


@lru_cache(maxsize=1)
def get_storage_settings() -> StorageSettings:
    """Return cached StorageSettings loaded from environment and optional .env."""
    return StorageSettings()
