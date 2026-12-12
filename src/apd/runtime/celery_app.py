"""Shared Celery application factory and queue routing helpers."""

from __future__ import annotations

from celery import Celery  # type: ignore[import-untyped]

from apd.storage import StorageSettings, get_storage_settings

ONLINE_QUEUE = "online"
EVAL_QUEUE = "eval"
ONLINE_TASK_NAME = "apd.runtime.execute_online_task"
EVAL_TASK_NAME = "apd.runtime.execute_eval_task"


def normalize_broker_queue(queue: str) -> str:
    """Map domain queue hints onto the two single-slot worker queues (`online` / `eval`)."""
    cleaned = queue.strip().lower()
    if cleaned == EVAL_QUEUE:
        return EVAL_QUEUE
    return ONLINE_QUEUE


def task_name_for_queue(queue: str) -> str:
    """Return canonical Celery task name for a target queue."""
    if normalize_broker_queue(queue) == EVAL_QUEUE:
        return EVAL_TASK_NAME
    return ONLINE_TASK_NAME


def build_celery_app(
    storage_settings: StorageSettings | None = None,
    *,
    app_name: str = "apd",
) -> Celery:
    """Create a configured Celery app using Redis DB 1/2 and single-slot limits."""
    settings = storage_settings or get_storage_settings()
    app = Celery(
        app_name,
        broker=settings.celery_broker_url,
        backend=settings.celery_result_backend,
    )
    app.conf.update(
        task_serializer="json",
        accept_content=["json"],
        result_serializer="json",
        timezone="UTC",
        enable_utc=True,
        worker_prefetch_multiplier=1,
        worker_concurrency=1,
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        broker_connection_retry_on_startup=True,
        task_default_queue=ONLINE_QUEUE,
        task_routes={
            ONLINE_TASK_NAME: {"queue": ONLINE_QUEUE},
            EVAL_TASK_NAME: {"queue": EVAL_QUEUE},
        },
    )
    return app
