"""Pydantic request and response schemas for quality cutover and rollback REST endpoints."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import Field, field_validator, model_validator

from apd.contracts import (
    ContractModel,
    CutoverAction,
    CutoverApproval,
    DeploymentVersionRef,
    ModelPurpose,
    OpaqueId,
    RollbackTrigger,
)


class ApproveCutoverHttpRequest(ContractModel):
    """`POST /api/v1/eval/cutovers/approve` request payload."""

    offline_report_task_id: OpaqueId
    candidate_version: DeploymentVersionRef
    rollback_target: DeploymentVersionRef | None = None
    reason: str = Field(min_length=1, max_length=512)
    approval_id: OpaqueId | None = None

    @field_validator("reason")
    @classmethod
    def _clean_reason(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("reason must not be blank")
        return cleaned


class ExecuteRollbackHttpRequest(ContractModel):
    """`POST /api/v1/eval/cutovers/rollback` request payload."""

    target_version: DeploymentVersionRef | None = None
    purpose: ModelPurpose | None = None
    target_version_id: OpaqueId | None = None
    from_version: DeploymentVersionRef | None = None
    reason: str = Field(min_length=1, max_length=512)
    trigger_source: RollbackTrigger = RollbackTrigger.MANUAL_ADMIN

    @field_validator("reason")
    @classmethod
    def _clean_reason(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("reason must not be blank")
        return cleaned

    @model_validator(mode="after")
    def _validate_target_selector(self) -> ExecuteRollbackHttpRequest:
        if self.target_version is None and (
            self.purpose is None or self.target_version_id is None
        ):
            raise ValueError(
                "Must provide either target_version or both purpose and target_version_id"
            )
        if (
            self.target_version is not None
            and self.purpose is not None
            and self.target_version.purpose != self.purpose
        ):
            raise ValueError("purpose must match target_version.purpose")
        if (
            self.target_version is not None
            and self.target_version_id is not None
            and self.target_version.version_id != self.target_version_id
        ):
            raise ValueError("target_version_id must match target_version.version_id")
        return self


class RollbackHistoryItem(ContractModel):
    """Completed rollback history item exposed by `GET /api/v1/eval/cutovers`."""

    rollback_id: OpaqueId
    action: Literal[CutoverAction.ROLLBACK] = CutoverAction.ROLLBACK
    purpose: ModelPurpose
    restored_version: DeploymentVersionRef
    previous_version: DeploymentVersionRef
    trigger_source: RollbackTrigger
    approved_by: OpaqueId
    approval_audit_id: OpaqueId
    executed_at: datetime
    reason_code: str = Field(min_length=1)


class CutoverStateResponse(ContractModel):
    """`GET /api/v1/eval/cutovers` response payload."""

    active_versions: dict[ModelPurpose, DeploymentVersionRef | None]
    approved_versions: dict[ModelPurpose, list[DeploymentVersionRef]]
    cutovers: list[CutoverApproval] = Field(default_factory=list)
    rollbacks: list[RollbackHistoryItem] = Field(default_factory=list)


__all__ = [
    "ApproveCutoverHttpRequest",
    "CutoverStateResponse",
    "ExecuteRollbackHttpRequest",
    "RollbackHistoryItem",
]
