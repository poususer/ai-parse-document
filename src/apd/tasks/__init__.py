"""Task execution engine, outbox coordination, SSE streaming, and API §6 routes."""

from apd.tasks.engine import (
    TERMINAL_TASK_STATUSES,
    LeaseHeartbeat,
    TaskExecutionEngine,
    TaskLeaseLostError,
    TaskLeaseSession,
    assert_task_lease_in_session,
    validate_stage_transition,
)
from apd.tasks.outbox import OutboxRecoveryReport, TaskOutboxCoordinator, queue_for_task_kind
from apd.tasks.router import get_tasks_container, tasks_router
from apd.tasks.service import CancelTaskRequest, TaskQueryService, TasksContainer
from apd.tasks.sse import (
    SseEventStreamer,
    SseValidationResult,
    format_sse_frame,
    parse_last_event_id,
)

__all__ = [
    "CancelTaskRequest",
    "LeaseHeartbeat",
    "OutboxRecoveryReport",
    "SseEventStreamer",
    "SseValidationResult",
    "TERMINAL_TASK_STATUSES",
    "TaskExecutionEngine",
    "TaskLeaseLostError",
    "TaskLeaseSession",
    "TaskOutboxCoordinator",
    "TaskQueryService",
    "TasksContainer",
    "assert_task_lease_in_session",
    "format_sse_frame",
    "get_tasks_container",
    "parse_last_event_id",
    "queue_for_task_kind",
    "tasks_router",
    "validate_stage_transition",
]
