"""Celery evaluation worker entrypoint (`celery -A apd.runtime.worker_eval:celery_app worker`)."""

from __future__ import annotations

import threading
import uuid
from typing import Any

from apd.contracts import TaskKind, TaskSnapshot
from apd.maintenance import is_online_queue_busy
from apd.runtime.celery_app import EVAL_TASK_NAME, build_celery_app
from apd.runtime.container import RuntimeContainer
from apd.storage import session_scope
from apd.storage.models import TaskModel

celery_app = build_celery_app(app_name="apd-worker-eval")

_CONTAINER_LOCK = threading.Lock()
_EVAL_CONTAINER: RuntimeContainer | None = None


def get_eval_worker_container() -> RuntimeContainer:
    """Lazily initialize and reuse the evaluation worker's RuntimeContainer."""
    global _EVAL_CONTAINER
    with _CONTAINER_LOCK:
        if _EVAL_CONTAINER is None:
            container = RuntimeContainer.build(celery_app=celery_app)
            container.bootstrap(ensure_buckets=False)
            _EVAL_CONTAINER = container
        return _EVAL_CONTAINER


def _check_online_busy(container: RuntimeContainer) -> bool:
    with session_scope(container.session_factory) as session:
        return is_online_queue_busy(session)


def execute_eval_task_with_container(
    container: RuntimeContainer,
    task_id: str,
    *,
    lease_owner: str = "worker-eval",
    ignore_online_busy: bool = False,
) -> tuple[bool, TaskSnapshot | None]:
    """Execute one PARSER_EVAL or LLM_EVAL task under single-host heavy-compute permit.

    Returns `(executed, snapshot)`. When `executed` is False, the online queue is busy
    or holds the global heavy-compute permit, so the caller should yield and retry later.
    """
    task_uuid = uuid.UUID(task_id)
    with session_scope(container.session_factory) as session:
        task_row = session.get(TaskModel, task_uuid)
        if task_row is None:
            return True, None
        kind = TaskKind(task_row.kind)

    online_busy_fn = (
        (lambda: False)
        if ignore_online_busy
        else (lambda: _check_online_busy(container))
    )
    with container.lock_manager.heavy_compute_permit(
        container.engine,
        is_eval=True,
        online_queue_busy_check=online_busy_fn,
        blocking=False,
    ) as acquired:
        if not acquired:
            return False, None

        if kind == TaskKind.PARSER_EVAL:
            snap = container.build_parser_eval_runner(lease_owner=lease_owner).run_task(task_id)
            return True, snap
        if kind == TaskKind.LLM_EVAL:
            snap = container.build_llm_eval_runner(lease_owner=lease_owner).run_task(task_id)
            return True, snap
        raise ValueError(f"Unsupported task kind {kind.value!r} for eval worker")


@celery_app.task(name=EVAL_TASK_NAME, bind=True, max_retries=60)  # type: ignore[untyped-decorator]
def execute_eval_task(self: Any, task_id: str) -> dict[str, Any]:
    """Celery task entrypoint for PARSER_EVAL and LLM_EVAL tasks (yields if online busy)."""
    container = get_eval_worker_container()
    executed, snap = execute_eval_task_with_container(container, task_id)
    if not executed:
        raise self.retry(countdown=2)
    if snap is None:
        return {"task_id": task_id, "claimed": False}
    return {
        "task_id": snap.task_id,
        "claimed": True,
        "status": snap.status.value,
        "stage": snap.stage.value,
    }
