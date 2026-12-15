"""Tests for NON_SENSITIVE-only shadow sampling, caps, kill switch & zero-egress guards."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from apd.contracts import (
    ApdContractError,
    AuditAction,
    ErrorCode,
    SensitivityLevel,
    ShadowEvalService,
    ShadowSamplingWindow,
    SourceRef,
)
from apd.shadow import (
    LocalShadowEvalService,
    assert_non_sensitive_shadow_sources,
    build_shadow_sample_audit_summary,
    compute_batch_hash_bucket,
)


def _find_batch_id_for_bucket(salt: str, *, select: bool, threshold: int = 2500) -> str:
    for idx in range(500):
        candidate = f"batch-synth-{idx}"
        bucket = compute_batch_hash_bucket(salt, candidate)
        if select and bucket < threshold:
            return candidate
        if not select and bucket >= threshold:
            return candidate
    raise AssertionError("failed to find synthetic batch_id for target bucket")


def test_local_shadow_service_implements_protocol() -> None:
    service = LocalShadowEvalService()
    assert isinstance(service, ShadowEvalService)


def test_non_sensitive_deterministic_sampling_and_audit(
    synthetic_shadow_window: ShadowSamplingWindow,
    synthetic_source_ref_factory: Callable[..., SourceRef],
) -> None:
    service = LocalShadowEvalService()
    now = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    assert synthetic_shadow_window.allow_auto_cutover is False

    in_batch = _find_batch_id_for_bucket(synthetic_shadow_window.batch_hash_salt, select=True)
    out_batch = _find_batch_id_for_bucket(synthetic_shadow_window.batch_hash_salt, select=False)

    refs = [
        synthetic_source_ref_factory(
            object_id="obj-ns-1",
            doc_id="doc-ns-1",
            batch_id=in_batch,
            sensitivity_level=SensitivityLevel.NON_SENSITIVE,
        ),
        synthetic_source_ref_factory(
            object_id="obj-ns-2",
            doc_id="doc-ns-2",
            batch_id=in_batch,
            sensitivity_level=SensitivityLevel.NON_SENSITIVE,
        ),
    ]

    decisions_1 = service.sample(synthetic_shadow_window, in_batch, refs, now=now)
    decisions_2 = service.sample(synthetic_shadow_window, in_batch, refs, now=now)
    assert decisions_1 == decisions_2
    assert len(decisions_1) == 2
    assert all(d.selected for d in decisions_1)
    assert all(d.reason == "HASH_BUCKET_MATCH" for d in decisions_1)

    audit = build_shadow_sample_audit_summary(decisions_1)
    assert audit["action"] == AuditAction.SHADOW_SAMPLED.value
    assert audit["selected_count"] == 2
    assert audit["rejected_count"] == 0

    excluded = service.sample(synthetic_shadow_window, out_batch, refs, now=now)
    assert all(not d.selected and d.reason == "HASH_BUCKET_EXCLUDED" for d in excluded)


def test_sensitive_documents_never_sampled_or_collected(
    synthetic_shadow_window: ShadowSamplingWindow,
    synthetic_source_ref_factory: Callable[..., SourceRef],
) -> None:
    service = LocalShadowEvalService()
    now = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    in_batch = _find_batch_id_for_bucket(synthetic_shadow_window.batch_hash_salt, select=True)

    # Even in a 100% matching bucket, SENSITIVE refs and mixed batches are strictly rejected.
    always_open_window = synthetic_shadow_window.model_copy(update={"sample_rate_pct": 100.0})
    sens_ref = synthetic_source_ref_factory(
        object_id="obj-sens-1",
        doc_id="doc-sens-1",
        batch_id=in_batch,
        sensitivity_level=SensitivityLevel.SENSITIVE,
    )
    nonsens_ref = synthetic_source_ref_factory(
        object_id="obj-nonsens-1",
        doc_id="doc-nonsens-1",
        batch_id=in_batch,
        sensitivity_level=SensitivityLevel.NON_SENSITIVE,
    )

    single_sens = service.sample(always_open_window, in_batch, [sens_ref], now=now)
    assert len(single_sens) == 1
    assert single_sens[0].selected is False
    assert single_sens[0].reason == "SENSITIVE_SOURCE_REJECTED"

    mixed = service.sample(always_open_window, in_batch, [nonsens_ref, sens_ref], now=now)
    assert all(not d.selected for d in mixed)
    assert mixed[0].reason == "SENSITIVE_BATCH_REJECTED"
    assert mixed[1].reason == "SENSITIVE_SOURCE_REJECTED"

    with pytest.raises(ApdContractError) as exc_info:
        assert_non_sensitive_shadow_sources([sens_ref], ref_id="batch-sens")
    assert exc_info.value.code == ErrorCode.POLICY_EGRESS_DENIED

    with pytest.raises(ApdContractError) as sample_exc:
        service.evaluate_sample(
            sample_id="s-sens-1",
            parser_version="local-cpu@1",
            source_ref=sens_ref,
        )
    assert sample_exc.value.code == ErrorCode.POLICY_EGRESS_DENIED


def test_shadow_window_kill_switch_time_bounds_and_budget_caps(
    synthetic_shadow_window: ShadowSamplingWindow,
    synthetic_source_ref_factory: Callable[..., SourceRef],
) -> None:
    service = LocalShadowEvalService()
    window = synthetic_shadow_window.model_copy(update={"sample_rate_pct": 100.0})
    ref = synthetic_source_ref_factory(
        object_id="obj-ns-cap",
        doc_id="doc-ns-cap",
        sensitivity_level=SensitivityLevel.NON_SENSITIVE,
    )
    in_time = window.window_start + timedelta(hours=1)

    # Kill switch
    killed = window.model_copy(update={"kill_switch_triggered": True})
    dec_killed = service.sample(killed, "batch-1", [ref], now=in_time)
    assert not dec_killed[0].selected and dec_killed[0].reason == "KILL_SWITCH_TRIGGERED"

    # Disabled
    disabled = window.model_copy(update={"enabled": False})
    dec_disabled = service.sample(disabled, "batch-1", [ref], now=in_time)
    assert not dec_disabled[0].selected and dec_disabled[0].reason == "WINDOW_DISABLED"

    # Outside window [window_start, window_end)
    dec_before = service.sample(
        window, "batch-1", [ref], now=window.window_start - timedelta(seconds=1)
    )
    dec_at_end = service.sample(window, "batch-1", [ref], now=window.window_end)
    assert not dec_before[0].selected and dec_before[0].reason == "OUTSIDE_SAMPLING_WINDOW"
    assert not dec_at_end[0].selected and dec_at_end[0].reason == "OUTSIDE_SAMPLING_WINDOW"

    # Daily sample limit
    sample_capped = window.model_copy(update={"sampled_count_today": window.daily_sample_limit})
    dec_sample_cap = service.sample(sample_capped, "batch-1", [ref], now=in_time)
    assert (
        not dec_sample_cap[0].selected
        and dec_sample_cap[0].reason == "DAILY_SAMPLE_LIMIT_REACHED"
    )

    # Daily cost limit (both already spent and projected overflow)
    cost_capped = window.model_copy(update={"spent_today": window.daily_cost_limit})
    dec_cost_cap = service.sample(cost_capped, "batch-1", [ref], now=in_time)
    assert not dec_cost_cap[0].selected and dec_cost_cap[0].reason == "DAILY_COST_LIMIT_REACHED"

    dec_proj_cost = service.sample(
        window,
        "batch-1",
        [ref],
        now=in_time,
        estimated_cost=window.daily_cost_limit + Decimal("0.01"),
    )
    assert not dec_proj_cost[0].selected and dec_proj_cost[0].reason == "DAILY_COST_LIMIT_REACHED"

    # Daily page limit
    dec_page_cap = service.sample(
        window,
        "batch-1",
        [ref],
        now=in_time,
        sampled_pages_today=495,
        estimated_pages=10,
    )
    assert not dec_page_cap[0].selected and dec_page_cap[0].reason == "DAILY_PAGE_LIMIT_REACHED"
