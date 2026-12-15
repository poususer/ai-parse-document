"""Parser proxy service entrypoint (`uvicorn apd.runtime.parser_proxy:app`)."""

from __future__ import annotations

from fastapi import FastAPI
from minio import Minio
from redis import Redis

from apd.parser_proxy import (
    HttpExternalParserVendor,
    ParserProxyService,
    ParserProxySettings,
    create_parser_proxy_app,
    get_parser_proxy_settings,
)
from apd.storage import (
    MinioObjectStore,
    RedisCoordinationStore,
    StorageSettings,
    create_db_engine,
    create_session_factory,
    get_storage_settings,
)


def create_runtime_parser_proxy_app(
    *,
    storage_settings: StorageSettings | None = None,
    proxy_settings: ParserProxySettings | None = None,
) -> FastAPI:
    """Build the runtime parser proxy FastAPI app wired to PG, MinIO, and Redis."""
    s_cfg = storage_settings or get_storage_settings()
    p_cfg = proxy_settings or get_parser_proxy_settings()

    engine = create_db_engine(s_cfg.database_url)
    session_factory = create_session_factory(engine)
    minio_client = Minio(
        s_cfg.minio_endpoint,
        access_key=s_cfg.minio_access_key,
        secret_key=s_cfg.minio_secret_key,
        secure=s_cfg.minio_secure,
    )
    object_store = MinioObjectStore(minio_client, session_factory)
    redis_client = Redis.from_url(s_cfg.redis_url, decode_responses=False)
    redis_store = RedisCoordinationStore(
        redis_client,
        running_ttl_seconds=s_cfg.task_cache_running_ttl_seconds,
        terminal_ttl_seconds=s_cfg.task_cache_terminal_ttl_seconds,
    )
    vendor = HttpExternalParserVendor(p_cfg)
    service = ParserProxyService(
        session_factory=session_factory,
        object_store=object_store,
        vendor=vendor,
        settings=p_cfg,
        redis_store=redis_store,
        require_db_verification=True,
    )
    return create_parser_proxy_app(service)


app = create_runtime_parser_proxy_app()
