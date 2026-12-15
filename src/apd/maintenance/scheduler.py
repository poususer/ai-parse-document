"""Periodic maintenance task hooks for API outbox rescan (15s) and daily cleanup (02:00 UTC)."""

from __future__ import annotations

from datetime import UTC, datetime

from apd.maintenance.cleanup import OrphanCleanupService, OrphanCleanupSummary
from apd.tasks.outbox import OutboxRecoveryReport, TaskOutboxCoordinator


def run_outbox_rescan_once(coordinator: TaskOutboxCoordinator) -> OutboxRecoveryReport:
    """Execute one 15-second outbox rescan and expired lease recovery cycle."""
    return coordinator.rescan_and_recover()


def should_run_daily_cleanup(
    now: datetime,
    *,
    last_run_date: datetime | None = None,
    target_hour_utc: int = 2,
) -> bool:
    """Check if the UTC 02:00 daily orphan cleanup window has arrived for today."""
    utc_now = now.astimezone(UTC) if now.tzinfo else now.replace(tzinfo=UTC)
    if utc_now.hour < target_hour_utc:
        return False
    if last_run_date is None:
        return True
    last_utc = (
        last_run_date.astimezone(UTC)
        if last_run_date.tzinfo
        else last_run_date.replace(tzinfo=UTC)
    )
    return last_utc.date() < utc_now.date()


def run_orphan_cleanup_once(
    service: OrphanCleanupService,
    *,
    min_age_hours: int = 24,
) -> OrphanCleanupSummary:
    """Execute one single-instance locked orphan object cleanup pass."""
    return service.run(min_age_hours=min_age_hours)
