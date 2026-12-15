"""Celery online worker entrypoint (`celery -A apd.runtime.worker_online:celery_app worker`)."""

from __future__ import annotations

import threading
import uuid
from typing import Any

from apd.contracts import TaskKind, TaskSnapshot
from apd.runtime.celery_app import ONLINE_TASK_NAME, build_celery_app
from apd.runtime.container import RuntimeContainer
from apd.storage import session_scope
from apd.storage.models import TaskModel

celery_app = build_celery_app(app_name="apd-worker-online")

_CONTAINER_LOCK = threading.Lock()
_WORKER_CONTAINER: RuntimeContainer | None = None


def get_online_worker_container() -> RuntimeContainer:
    """Lazily initialize and reuse the online worker's RuntimeContainer."""
    global _WORKER_CONTAINER
    with _CONTAINER_LOCK:
        if _WORKER_CONTAINER is None:
            container = RuntimeContainer.build(celery_app=celery_app)
            container.bootstrap(ensure_buckets=False)
            _WORKER_CONTAINER = container
        return _WORKER_CONTAINER


def execute_online_task_with_container(
    container: RuntimeContainer,
    task_id: str,
    *,
    lease_owner: str = "worker-online",
) -> TaskSnapshot | None:
    """Execute one PARSE, TEMPLATE_IMPORT, or FILL task using the given container."""
    task_uuid = uuid.UUID(task_id)
    with session_scope(container.session_factory) as session:
        task_row = session.get(TaskModel, task_uuid)
        if task_row is None:
            return None
        kind = TaskKind(task_row.kind)

    if kind == TaskKind.PARSE:
        return container.build_parse_runner(lease_owner=lease_owner).run_task(task_id)
    if kind == TaskKind.TEMPLATE_IMPORT:
        return container.build_template_runner(lease_owner=lease_owner).run_task(task_id)
    if kind == TaskKind.FILL:
        return container.build_fill_runner(lease_owner=lease_owner).run_task(task_id)
    raise ValueError(f"Unsupported task kind {kind.value!r} for online worker")


@celery_app.task(name=ONLINE_TASK_NAME, bind=True)  # type: ignore[untyped-decorator]
def execute_online_task(self: Any, task_id: str) -> dict[str, Any]:
    """Celery task entrypoint for PARSE, TEMPLATE_IMPORT, and FILL tasks."""
    _ = self
    container = get_online_worker_container()
    snap = execute_online_task_with_container(container, task_id)
    if snap is None:
        return {"task_id": task_id, "claimed": False}
    return {
        "task_id": snap.task_id,
        "claimed": True,
        "status": snap.status.value,
        "stage": snap.stage.value,
    }
