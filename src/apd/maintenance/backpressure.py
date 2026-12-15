"""Recompute backpressure, memory headroom guard, and high/low watermark shedding."""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from typing import Any, Literal

import sqlalchemy as sa
from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy.orm import Session

from apd.contracts import ApdContractError, ContractModel, ErrorCode, ErrorItem, ErrorScope
from apd.storage.models import TaskModel


class BackpressureConfig(ContractModel):
    """Per-scope capacity limits, watermarks, and memory reserve guard (Architecture §6)."""

    max_global_inflight_bytes: int = 524_288_000  # 500 MiB
    max_global_queued_pages: int = 1000
    max_global_inflight_tokens: int = 200_000

    max_company_inflight_bytes: int = 209_715_200  # 200 MiB
    max_company_queued_pages: int = 400
    max_company_inflight_tokens: int = 100_000

    max_user_inflight_bytes: int = 104_857_600  # 100 MiB
    max_user_queued_pages: int = 200
    max_user_inflight_tokens: int = 50_000

    high_watermark_ratio: float = 0.85
    low_watermark_ratio: float = 0.70
    min_free_memory_ratio: float = 0.25
    retry_after_seconds: int = 15


@dataclass(frozen=True)
class MemoryBudget:
    """Host memory availability snapshot for heavy-compute admission."""

    total_memory_bytes: int | None = None
    available_memory_bytes: int | None = None
    estimated_page_bytes: int | None = None


@dataclass(frozen=True)
class LoadCounters:
    """In-flight resource usage counters for a single scope."""

    inflight_bytes: int = 0
    queued_pages: int = 0
    inflight_tokens: int = 0


@dataclass(frozen=True)
class AdmissionDecision:
    """Result of backpressure admission evaluation."""

    allowed: bool
    state: Literal["NORMAL", "SHEDDING_EVAL", "OVERLOADED"]
    utilization_ratio: float
    reason_code: str
    retry_after_seconds: int = 0


class BackpressureController:
    """Tracks global/company/user load with high/low watermark hysteresis and shedding."""

    def __init__(
        self,
        *,
        config: BackpressureConfig | None = None,
        redis_client: Redis | None = None,
        key_prefix: str = "apd:v1:rate:bp",
    ) -> None:
        self._config = config or BackpressureConfig()
        self._redis = redis_client
        self._key_prefix = key_prefix
        self._lock = threading.Lock()
        self._mem_counters: dict[str, LoadCounters] = {}
        self._mem_shedding: bool = False

    def get_counters(self, scope: str) -> LoadCounters:
        """Read current counters for `global`, `company:{id}`, or `user:{id}`."""
        if self._redis is not None:
            try:
                raw = self._redis.get(f"{self._key_prefix}:{scope}")
                if raw is not None:
                    text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
                    data = json.loads(text)
                    return LoadCounters(
                        inflight_bytes=int(data.get("b", 0)),
                        queued_pages=int(data.get("p", 0)),
                        inflight_tokens=int(data.get("t", 0)),
                    )
                return LoadCounters()
            except RedisError:
                pass
        with self._lock:
            return self._mem_counters.get(scope, LoadCounters())

    def _set_counters(self, scope: str, counters: LoadCounters) -> None:
        if self._redis is not None:
            try:
                payload = json.dumps(
                    {
                        "b": max(0, counters.inflight_bytes),
                        "p": max(0, counters.queued_pages),
                        "t": max(0, counters.inflight_tokens),
                    },
                    separators=(",", ":"),
                ).encode("utf-8")
                self._redis.set(f"{self._key_prefix}:{scope}", payload, ex=3600)
                return
            except RedisError:
                pass
        with self._lock:
            self._mem_counters[scope] = LoadCounters(
                inflight_bytes=max(0, counters.inflight_bytes),
                queued_pages=max(0, counters.queued_pages),
                inflight_tokens=max(0, counters.inflight_tokens),
            )

    def _is_shedding(self) -> bool:
        if self._redis is not None:
            try:
                return bool(self._redis.exists(f"{self._key_prefix}:shedding"))
            except RedisError:
                pass
        with self._lock:
            return self._mem_shedding

    def _set_shedding(self, active: bool) -> None:
        if self._redis is not None:
            try:
                key = f"{self._key_prefix}:shedding"
                if active:
                    self._redis.set(key, b"1", ex=3600)
                else:
                    self._redis.delete(key)
                return
            except RedisError:
                pass
        with self._lock:
            self._mem_shedding = active

    def compute_global_utilization(self) -> float:
        """Compute max utilization ratio across bytes, pages, and tokens."""
        g = self.get_counters("global")
        return max(
            g.inflight_bytes / max(1, self._config.max_global_inflight_bytes),
            g.queued_pages / max(1, self._config.max_global_queued_pages),
            g.inflight_tokens / max(1, self._config.max_global_inflight_tokens),
        )

    def evaluate_admission(
        self,
        *,
        company_id: str | None = None,
        user_id: str | None = None,
        request_bytes: int = 0,
        request_pages: int = 0,
        request_tokens: int = 0,
        is_eval: bool = False,
        is_shadow: bool = False,
        memory_budget: MemoryBudget | None = None,
        require_known_memory_budget: bool = False,
    ) -> AdmissionDecision:
        """Evaluate whether a request may be admitted under watermarks, caps, and memory guard."""
        # 1. Memory headroom check (>= 25% free memory, page budget within remaining headroom).
        if require_known_memory_budget and (
            memory_budget is None
            or memory_budget.total_memory_bytes is None
            or memory_budget.available_memory_bytes is None
            or memory_budget.total_memory_bytes <= 0
        ):
            return AdmissionDecision(
                allowed=False,
                state="OVERLOADED",
                utilization_ratio=1.0,
                reason_code="MEMORY_BUDGET_UNKNOWN",
                retry_after_seconds=self._config.retry_after_seconds,
            )

        if (
            memory_budget is not None
            and memory_budget.total_memory_bytes is not None
            and memory_budget.available_memory_bytes is not None
            and memory_budget.total_memory_bytes > 0
        ):
            reserve = memory_budget.total_memory_bytes * self._config.min_free_memory_ratio
            headroom = memory_budget.available_memory_bytes - reserve
            if headroom < 0:
                return AdmissionDecision(
                    allowed=False,
                    state="OVERLOADED",
                    utilization_ratio=1.0,
                    reason_code="MEMORY_RESERVE_EXHAUSTED",
                    retry_after_seconds=self._config.retry_after_seconds,
                )
            if (
                memory_budget.estimated_page_bytes is not None
                and memory_budget.estimated_page_bytes > headroom
            ):
                return AdmissionDecision(
                    allowed=False,
                    state="OVERLOADED",
                    utilization_ratio=1.0,
                    reason_code="PAGE_MEMORY_EXCEEDS_HEADROOM",
                    retry_after_seconds=self._config.retry_after_seconds,
                )

        # 2. High/low watermark hysteresis update.
        current_util = self.compute_global_utilization()
        shedding = self._is_shedding()
        if current_util >= self._config.high_watermark_ratio:
            shedding = True
            self._set_shedding(True)
        elif shedding and current_util <= self._config.low_watermark_ratio:
            shedding = False
            self._set_shedding(False)

        # 3. Shed shadow & offline eval first whenever in high-watermark zone.
        if shedding and (is_eval or is_shadow):
            return AdmissionDecision(
                allowed=False,
                state="SHEDDING_EVAL",
                utilization_ratio=current_util,
                reason_code="HIGH_WATERMARK_SHED_NON_CRITICAL",
                retry_after_seconds=self._config.retry_after_seconds,
            )

        # 4. Enforce global, per-company, and per-user hard capacity caps.
        g = self.get_counters("global")
        if (
            g.inflight_bytes + request_bytes > self._config.max_global_inflight_bytes
            or g.queued_pages + request_pages > self._config.max_global_queued_pages
            or g.inflight_tokens + request_tokens > self._config.max_global_inflight_tokens
        ):
            self._set_shedding(True)
            return AdmissionDecision(
                allowed=False,
                state="OVERLOADED",
                utilization_ratio=max(1.0, current_util),
                reason_code="GLOBAL_CAPACITY_EXCEEDED",
                retry_after_seconds=self._config.retry_after_seconds,
            )

        if company_id is not None:
            c = self.get_counters(f"company:{company_id}")
            if (
                c.inflight_bytes + request_bytes > self._config.max_company_inflight_bytes
                or c.queued_pages + request_pages > self._config.max_company_queued_pages
                or c.inflight_tokens + request_tokens > self._config.max_company_inflight_tokens
            ):
                return AdmissionDecision(
                    allowed=False,
                    state="OVERLOADED",
                    utilization_ratio=current_util,
                    reason_code="COMPANY_CAPACITY_EXCEEDED",
                    retry_after_seconds=self._config.retry_after_seconds,
                )

        if user_id is not None:
            u = self.get_counters(f"user:{user_id}")
            if (
                u.inflight_bytes + request_bytes > self._config.max_user_inflight_bytes
                or u.queued_pages + request_pages > self._config.max_user_queued_pages
                or u.inflight_tokens + request_tokens > self._config.max_user_inflight_tokens
            ):
                return AdmissionDecision(
                    allowed=False,
                    state="OVERLOADED",
                    utilization_ratio=current_util,
                    reason_code="USER_CAPACITY_EXCEEDED",
                    retry_after_seconds=self._config.retry_after_seconds,
                )

        return AdmissionDecision(
            allowed=True,
            state="SHEDDING_EVAL" if shedding else "NORMAL",
            utilization_ratio=current_util,
            reason_code="ALLOWED",
        )

    def acquire_or_raise(
        self,
        *,
        company_id: str | None = None,
        user_id: str | None = None,
        request_bytes: int = 0,
        request_pages: int = 0,
        request_tokens: int = 0,
        is_eval: bool = False,
        is_shadow: bool = False,
        memory_budget: MemoryBudget | None = None,
        require_known_memory_budget: bool = False,
        ref_id: str = "system",
    ) -> AdmissionDecision:
        """Evaluate admission, raise 503 SYS_OVERLOADED with Retry-After or reserve capacity."""
        decision = self.evaluate_admission(
            company_id=company_id,
            user_id=user_id,
            request_bytes=request_bytes,
            request_pages=request_pages,
            request_tokens=request_tokens,
            is_eval=is_eval,
            is_shadow=is_shadow,
            memory_budget=memory_budget,
            require_known_memory_budget=require_known_memory_budget,
        )
        if not decision.allowed:
            raise ApdContractError(
                ErrorCode.SYS_OVERLOADED,
                f"System capacity overloaded: {decision.reason_code}",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.REQUEST,
                        ref_id=ref_id,
                        code=ErrorCode.SYS_OVERLOADED,
                        retryable=True,
                        retry_after_seconds=decision.retry_after_seconds,
                    )
                ],
            )

        self._adjust_scopes(
            company_id=company_id,
            user_id=user_id,
            delta_bytes=request_bytes,
            delta_pages=request_pages,
            delta_tokens=request_tokens,
        )
        return decision

    def release(
        self,
        *,
        company_id: str | None = None,
        user_id: str | None = None,
        request_bytes: int = 0,
        request_pages: int = 0,
        request_tokens: int = 0,
    ) -> None:
        """Release reserved load and recover from shedding when below low watermark."""
        self._adjust_scopes(
            company_id=company_id,
            user_id=user_id,
            delta_bytes=-request_bytes,
            delta_pages=-request_pages,
            delta_tokens=-request_tokens,
        )
        if (
            self._is_shedding()
            and self.compute_global_utilization() <= self._config.low_watermark_ratio
        ):
            self._set_shedding(False)

    def _adjust_scopes(
        self,
        *,
        company_id: str | None,
        user_id: str | None,
        delta_bytes: int,
        delta_pages: int,
        delta_tokens: int,
    ) -> None:
        scopes = ["global"]
        if company_id is not None:
            scopes.append(f"company:{company_id}")
        if user_id is not None:
            scopes.append(f"user:{user_id}")
        for scope in scopes:
            cur = self.get_counters(scope)
            self._set_counters(
                scope,
                LoadCounters(
                    inflight_bytes=max(0, cur.inflight_bytes + delta_bytes),
                    queued_pages=max(0, cur.queued_pages + delta_pages),
                    inflight_tokens=max(0, cur.inflight_tokens + delta_tokens),
                ),
            )


def is_online_queue_busy(session: Session) -> bool:
    """Return True if any online task (`PARSE`/`TEMPLATE_IMPORT`/`FILL`) is QUEUED or RUNNING."""
    found: Any = session.execute(
        sa.select(sa.literal(1))
        .where(
            TaskModel.kind.in_(["PARSE", "TEMPLATE_IMPORT", "FILL"]),
            TaskModel.status.in_(["QUEUED", "RUNNING"]),
        )
        .limit(1)
    ).scalar()
    return found is not None
