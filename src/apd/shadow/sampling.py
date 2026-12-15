"""NON_SENSITIVE-only deterministic hash-based shadow sampling within bounded windows."""

from __future__ import annotations

import hashlib
import math
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal

from apd.contracts import (
    ApdContractError,
    AuditAction,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    SensitivityLevel,
    ShadowSampleDecision,
    ShadowSamplingWindow,
    SourceRef,
)
from apd.policy import resolve_effective_sensitivity

_BUCKET_MODULUS = 10_000


def compute_batch_hash_bucket(batch_hash_salt: str, batch_id: str) -> int:
    """Compute a deterministic hash bucket in [0, 10000) for a sealed batch."""
    if not batch_hash_salt:
        raise ValueError("batch_hash_salt must be non-empty")
    if not batch_id:
        raise ValueError("batch_id must be non-empty")
    payload = f"{batch_hash_salt}:{batch_id}".encode()
    digest = hashlib.sha256(payload).digest()
    return int.from_bytes(digest[:8], "big") % _BUCKET_MODULUS


def assert_non_sensitive_shadow_sources(
    source_refs: Sequence[SourceRef],
    *,
    ref_id: str,
) -> None:
    """Enforce zero shadow collection and zero external egress for SENSITIVE sources."""
    if not source_refs:
        raise ApdContractError(
            ErrorCode.EVAL_DATASET_INVALID,
            "SHADOW evaluation requires at least one SourceRef",
            errors=[
                ErrorItem(
                    scope=ErrorScope.REQUEST,
                    ref_id=ref_id,
                    code=ErrorCode.EVAL_DATASET_INVALID,
                    retryable=False,
                )
            ],
        )
    effective = resolve_effective_sensitivity(
        *(ref.sensitivity_level for ref in source_refs),
    )
    if effective != SensitivityLevel.NON_SENSITIVE:
        raise ApdContractError(
            ErrorCode.POLICY_EGRESS_DENIED,
            "SHADOW sampling and external evaluation strictly forbid SENSITIVE sources",
            errors=[
                ErrorItem(
                    scope=ErrorScope.BATCH,
                    ref_id=ref_id,
                    code=ErrorCode.POLICY_EGRESS_DENIED,
                    retryable=False,
                )
            ],
        )


def _resolve_window_rejection_reason(
    window: ShadowSamplingWindow,
    *,
    now: datetime | None,
    sampled_pages_today: int,
    estimated_pages: int | None,
    estimated_cost: Decimal | None,
) -> str | None:
    if window.kill_switch_triggered:
        return "KILL_SWITCH_TRIGGERED"
    if not window.enabled:
        return "WINDOW_DISABLED"
    if now is not None and (now < window.window_start or now >= window.window_end):
        return "OUTSIDE_SAMPLING_WINDOW"
    if window.sampled_count_today >= window.daily_sample_limit:
        return "DAILY_SAMPLE_LIMIT_REACHED"
    if window.spent_today >= window.daily_cost_limit:
        return "DAILY_COST_LIMIT_REACHED"
    if (
        estimated_cost is not None
        and window.spent_today + estimated_cost > window.daily_cost_limit
    ):
        return "DAILY_COST_LIMIT_REACHED"
    if window.daily_page_limit is not None:
        if sampled_pages_today >= window.daily_page_limit:
            return "DAILY_PAGE_LIMIT_REACHED"
        if (
            estimated_pages is not None
            and sampled_pages_today + estimated_pages > window.daily_page_limit
        ):
            return "DAILY_PAGE_LIMIT_REACHED"
    return None


def sample_shadow_batch(
    window: ShadowSamplingWindow,
    batch_id: str,
    source_refs: Sequence[SourceRef],
    *,
    now: datetime | None = None,
    sampled_pages_today: int = 0,
    estimated_pages: int | None = None,
    estimated_cost: Decimal | None = None,
) -> list[ShadowSampleDecision]:
    """Deterministically evaluate a sealed batch against a NON_SENSITIVE shadow window.

    Guarantees:
    - Any SENSITIVE source (or mixed batch containing a SENSITIVE source) is never selected.
    - Kill switch, window bounds, and daily sample/page/cost caps are enforced before selection.
    - Hash bucketing is deterministic over `(window.batch_hash_salt, batch_id)`.
    """
    if not source_refs:
        return []

    bucket = compute_batch_hash_bucket(window.batch_hash_salt, batch_id)
    has_sensitive = any(
        ref.sensitivity_level != SensitivityLevel.NON_SENSITIVE for ref in source_refs
    )
    if has_sensitive:
        return [
            ShadowSampleDecision(
                batch_id=batch_id,
                window_id=window.window_id,
                source_ref=ref,
                batch_hash_bucket=bucket,
                selected=False,
                reason=(
                    "SENSITIVE_SOURCE_REJECTED"
                    if ref.sensitivity_level != SensitivityLevel.NON_SENSITIVE
                    else "SENSITIVE_BATCH_REJECTED"
                ),
            )
            for ref in source_refs
        ]

    rejection_reason = _resolve_window_rejection_reason(
        window,
        now=now,
        sampled_pages_today=sampled_pages_today,
        estimated_pages=estimated_pages,
        estimated_cost=estimated_cost,
    )
    if rejection_reason is not None:
        return [
            ShadowSampleDecision(
                batch_id=batch_id,
                window_id=window.window_id,
                source_ref=ref,
                batch_hash_bucket=bucket,
                selected=False,
                reason=rejection_reason,
            )
            for ref in source_refs
        ]

    threshold = min(_BUCKET_MODULUS, math.floor(window.sample_rate_pct * 100.0 + 1e-9))
    selected = bucket < threshold
    reason = "HASH_BUCKET_MATCH" if selected else "HASH_BUCKET_EXCLUDED"
    return [
        ShadowSampleDecision(
            batch_id=batch_id,
            window_id=window.window_id,
            source_ref=ref,
            batch_hash_bucket=bucket,
            selected=selected,
            reason=reason,
        )
        for ref in source_refs
    ]


def build_shadow_sample_audit_summary(
    decisions: Sequence[ShadowSampleDecision],
) -> dict[str, object]:
    """Produce a desensitized audit summary for `AuditAction.SHADOW_SAMPLED`."""
    if not decisions:
        return {
            "action": AuditAction.SHADOW_SAMPLED.value,
            "decision_count": 0,
            "selected_count": 0,
            "rejected_count": 0,
            "reasons": {},
        }
    first = decisions[0]
    reasons: dict[str, int] = {}
    selected_count = 0
    for dec in decisions:
        if dec.selected:
            selected_count += 1
        reasons[dec.reason] = reasons.get(dec.reason, 0) + 1
    return {
        "action": AuditAction.SHADOW_SAMPLED.value,
        "window_id": first.window_id,
        "batch_id": first.batch_id,
        "batch_hash_bucket": first.batch_hash_bucket,
        "decision_count": len(decisions),
        "selected_count": selected_count,
        "rejected_count": len(decisions) - selected_count,
        "reasons": reasons,
    }


__all__ = [
    "assert_non_sensitive_shadow_sources",
    "build_shadow_sample_audit_summary",
    "compute_batch_hash_bucket",
    "sample_shadow_batch",
]
