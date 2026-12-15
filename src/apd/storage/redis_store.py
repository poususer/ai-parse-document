"""Redis cache, Pub/Sub, rate limit, circuit breaker, encrypted PII mask, and outbox."""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from typing import Any, cast

from redis import Redis
from redis.exceptions import RedisError

from apd.contracts import TaskEvent, TaskSnapshot, TaskStatus
from apd.storage.crypto import decrypt_json, encrypt_json
from apd.storage.task_store import PostgresTaskStore

_TERMINAL_STATUSES: frozenset[TaskStatus] = frozenset(
    {
        TaskStatus.SUCCEEDED,
        TaskStatus.PARTIAL_SUCCESS,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
    }
)


class RedisKeys:
    """Canonical Redis key namespace (Data design §5)."""

    @staticmethod
    def broker(queue: str) -> str:
        return f"apd:v1:broker:{queue}"

    @staticmethod
    def sent(task_id: str, attempt: int) -> str:
        return f"apd:v1:sent:{task_id}:{attempt}"

    @staticmethod
    def task(task_id: str) -> str:
        return f"apd:v1:task:{task_id}"

    @staticmethod
    def events(task_id: str) -> str:
        return f"apd:v1:events:{task_id}"

    @staticmethod
    def rate(scope: str) -> str:
        return f"apd:v1:rate:{scope}"

    @staticmethod
    def mask(call_id: str) -> str:
        return f"apd:v1:mask:{call_id}"

    @staticmethod
    def circuit(provider: str) -> str:
        return f"apd:v1:circuit:{provider}"


class RedisCoordinationStore:
    """Redis wrapper for non-authoritative cache, Pub/Sub, rate limits, masks, and circuit."""

    def __init__(
        self,
        client: Redis,
        *,
        running_ttl_seconds: int = 60,
        terminal_ttl_seconds: int = 900,
    ) -> None:
        self._client = client
        self._running_ttl_seconds = running_ttl_seconds
        self._terminal_ttl_seconds = terminal_ttl_seconds

    def ping(self) -> bool:
        """Check Redis liveness."""
        return bool(self._client.ping())

    def mark_dispatch_sent(
        self,
        task_id: str,
        attempt: int,
        *,
        ttl_seconds: int = 60,
    ) -> bool:
        """Set `apd:v1:sent:{task_id}:{attempt}` with NX and 60s TTL to suppress duplicate push."""
        key = RedisKeys.sent(task_id, attempt)
        return bool(self._client.set(key, b"1", nx=True, ex=ttl_seconds))

    def cache_task_snapshot(self, snapshot: TaskSnapshot) -> None:
        """Cache sanitized TaskSnapshot with 60s (active) or 900s (terminal) TTL."""
        key = RedisKeys.task(snapshot.task_id)
        ttl = (
            self._terminal_ttl_seconds
            if snapshot.status in _TERMINAL_STATUSES
            else self._running_ttl_seconds
        )
        self._client.set(key, snapshot.model_dump_json().encode("utf-8"), ex=ttl)

    def get_cached_task_snapshot(self, task_id: str) -> TaskSnapshot | None:
        """Read cached TaskSnapshot if present."""
        raw = self._client.get(RedisKeys.task(task_id))
        if raw is None:
            return None
        text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
        return TaskSnapshot.model_validate_json(text)

    def publish_event_seq(self, task_id: str, seq: int) -> int:
        """Publish only the latest `seq` to `apd:v1:events:{task_id}` (never raw values)."""
        payload = str(seq).encode("utf-8")
        return int(cast(int, self._client.publish(RedisKeys.events(task_id), payload)))

    def subscribe_task_events(self, task_id: str) -> Any:
        """Open a Redis Pub/Sub subscription for `apd:v1:events:{task_id}`."""
        pubsub = self._client.pubsub(ignore_subscribe_messages=True)  # type: ignore[no-untyped-call]
        pubsub.subscribe(RedisKeys.events(task_id))
        return pubsub

    def put_mask_mapping(
        self,
        call_id: str,
        mapping: dict[str, str],
        *,
        encryption_key: bytes | str,
        ttl_seconds: int = 600,
    ) -> None:
        """Store encrypted short-lived placeholder mapping (max 10 minutes, never persisted)."""
        if ttl_seconds < 1 or ttl_seconds > 600:
            raise ValueError("PII mask mapping TTL must be in [1, 600] seconds")
        token = encrypt_json(encryption_key, mapping)
        self._client.set(RedisKeys.mask(call_id), token, ex=ttl_seconds)

    def pop_mask_mapping(
        self,
        call_id: str,
        *,
        encryption_key: bytes | str,
        max_age_seconds: int = 600,
    ) -> dict[str, str] | None:
        """Atomically fetch and delete encrypted PII mask mapping; return None if missed."""
        key = RedisKeys.mask(call_id)
        pipe = self._client.pipeline()
        pipe.get(key)
        pipe.delete(key)
        raw, _ = pipe.execute()
        if raw is None:
            return None
        token = raw if isinstance(raw, bytes) else str(raw).encode("utf-8")
        decoded = decrypt_json(encryption_key, token, ttl_seconds=max_age_seconds)
        return {str(k): str(v) for k, v in decoded.items()}

    def check_rate_limit(
        self,
        scope: str,
        *,
        limit: int,
        window_seconds: int = 60,
        now_epoch: float | None = None,
    ) -> tuple[bool, int]:
        """Sliding-window rate limiter returning `(allowed, remaining)`."""
        now = now_epoch if now_epoch is not None else time.time()
        window_start = now - window_seconds
        key = RedisKeys.rate(scope)
        member = f"{now:.6f}:{uuid.uuid4().hex[:8]}"

        pipe = self._client.pipeline()
        pipe.zremrangebyscore(key, "-inf", window_start)
        pipe.zcard(key)
        _, current_count = pipe.execute()

        if int(current_count) >= limit:
            return False, 0

        pipe2 = self._client.pipeline()
        pipe2.zadd(key, {member: now})
        pipe2.expire(key, window_seconds)
        pipe2.execute()
        return True, max(0, limit - int(current_count) - 1)

    def record_circuit_failure(
        self,
        provider: str,
        *,
        threshold: int = 5,
        window_seconds: int = 60,
        open_seconds: int = 60,
    ) -> bool:
        """Record an upstream dependency failure; open circuit for `open_seconds` at threshold."""
        base_key = RedisKeys.circuit(provider)
        open_key = f"{base_key}:open"
        fail_key = f"{base_key}:failures"
        count = int(cast(int, self._client.incr(fail_key)))
        if count == 1:
            self._client.expire(fail_key, window_seconds)
        if count >= threshold:
            self._client.set(open_key, b"1", ex=open_seconds)
            return True
        return False

    def is_circuit_open(self, provider: str) -> bool:
        """Check whether an upstream provider circuit breaker is currently open."""
        return bool(self._client.exists(f"{RedisKeys.circuit(provider)}:open"))

    def reset_circuit(self, provider: str) -> None:
        """Close and clear failure counters for a provider circuit."""
        base_key = RedisKeys.circuit(provider)
        self._client.delete(f"{base_key}:open", f"{base_key}:failures")


class OutboxDispatcher:
    """Best-effort Redis outbox dispatcher + periodic DB rescan recovery."""

    def __init__(
        self,
        task_store: PostgresTaskStore,
        redis_store: RedisCoordinationStore,
        enqueue_broker: Callable[[str, str], None],
        *,
        dedup_ttl_seconds: int = 60,
    ) -> None:
        self._task_store = task_store
        self._redis_store = redis_store
        self._enqueue_broker = enqueue_broker
        self._dedup_ttl_seconds = dedup_ttl_seconds

    def notify_committed(self, snapshot: TaskSnapshot, events: list[TaskEvent]) -> None:
        """Cache sanitized snapshot and publish newest event seq without failing DB work."""
        try:
            self._redis_store.cache_task_snapshot(snapshot)
            if events:
                max_seq = max(evt.id for evt in events)
                self._redis_store.publish_event_seq(snapshot.task_id, max_seq)
        except RedisError:
            pass

    def dispatch_task(self, task_id: str, attempt: int, *, queue: str = "online") -> bool:
        """Dispatch task ID to broker if 60s dedup key is absent; tolerate Redis outage."""
        try:
            should_send = self._redis_store.mark_dispatch_sent(
                task_id,
                attempt,
                ttl_seconds=self._dedup_ttl_seconds,
            )
            if not should_send:
                return False
            self._enqueue_broker(queue, task_id)
            return True
        except RedisError:
            return False

    def rescan_due_tasks(self, *, queue: str = "online", limit: int = 100) -> int:
        """Scan due QUEUED tasks from PostgreSQL and re-dispatch un-sent tasks."""
        due_items = self._task_store.list_due_queued(limit=limit)
        dispatched = 0
        for task_id, attempt in due_items:
            if self.dispatch_task(task_id, attempt, queue=queue):
                dispatched += 1
        return dispatched
