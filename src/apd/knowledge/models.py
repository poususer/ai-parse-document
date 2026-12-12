"""Knowledge contracts and strict de-identification / zero-case-data guards (AI §5)."""

from __future__ import annotations

import re
from datetime import date
from typing import Literal

from pydantic import Field, field_validator, model_validator

from apd.contracts import (
    ApdContractError,
    ContractModel,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    KnowledgeKind,
)
from apd.policy import scan_credentials, scan_residual_pii

_FORBIDDEN_CASE_MARKERS: tuple[re.Pattern[str], ...] = (
    re.compile(r'["\']?schema_version["\']?\s*[:=]\s*["\']?ir\.v1', re.I),
    re.compile(r"\b(?:raw_ir|gold_answers?|company_profile_versions|fill_tasks)\b", re.I),
    re.compile(r"<<(?:PH|SNIP)_[0-9a-f]+>>", re.I),
)


class KnowledgeEntryInput(ContractModel):
    """Non-sensitive RULE or MAPPING entry submitted for auxiliary RAG indexing."""

    kind: KnowledgeKind
    source_ref: str = Field(min_length=1)
    version: str = Field(min_length=1)
    locale: str = Field(default="en-US", min_length=1)
    valid_from: date
    valid_to: date | None = None
    content: str = Field(min_length=1)
    approved_by: str = Field(min_length=1)
    aliases: list[str] = Field(default_factory=list)

    @field_validator("kind", mode="before")
    @classmethod
    def _only_rule_or_mapping(cls, value: object) -> KnowledgeKind:
        if isinstance(value, KnowledgeKind):
            return value
        if isinstance(value, str) and value in {
            KnowledgeKind.RULE.value,
            KnowledgeKind.MAPPING.value,
        }:
            return KnowledgeKind(value)
        raise ValueError("Knowledge index only accepts RULE or MAPPING entries")

    @model_validator(mode="after")
    def _validate_dates_and_deidentification(self) -> KnowledgeEntryInput:
        if self.valid_to is not None and self.valid_to < self.valid_from:
            raise ValueError("valid_to must be >= valid_from")
        return self


class KnowledgeEntryRecord(ContractModel):
    """Indexed RULE or MAPPING entry with 1024-dim dense and sparse BGE vectors."""

    entry_id: str
    kind: KnowledgeKind
    source_ref: str
    version: str
    locale: str
    valid_from: date
    valid_to: date | None = None
    content: str
    embedding_version: str
    dense: list[float] = Field(min_length=1024, max_length=1024)
    sparse: dict[str, float] = Field(default_factory=dict)
    approved_by: str
    aliases: list[str] = Field(default_factory=list)


class KnowledgeHit(ContractModel):
    """Single retrieved RULE or MAPPING hint with provenance and degradation status."""

    kind: KnowledgeKind
    source_ref: str
    version: str
    locale: str
    content: str
    score: float
    degraded_mode: Literal["NONE", "NO_RERANK", "LOCAL_ALIAS_FALLBACK"] = "NONE"


def validate_knowledge_entry_safety(entry: KnowledgeEntryInput) -> None:
    """Reject credentials, unmasked PII, or raw case/profile payloads before indexing."""
    texts = [entry.source_ref, entry.content, *entry.aliases]
    for text in texts:
        if scan_credentials(text).has_credentials:
            raise ApdContractError(
                ErrorCode.POLICY_EGRESS_DENIED,
                "Credential pattern forbidden in knowledge index",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.REQUEST,
                        ref_id=entry.source_ref,
                        code=ErrorCode.POLICY_EGRESS_DENIED,
                        retryable=False,
                    )
                ],
            )
        if scan_residual_pii(text):
            raise ApdContractError(
                ErrorCode.POLICY_EGRESS_DENIED,
                "Unmasked PII (SSN/EIN/email/phone) forbidden in knowledge index",
                errors=[
                    ErrorItem(
                        scope=ErrorScope.REQUEST,
                        ref_id=entry.source_ref,
                        code=ErrorCode.POLICY_EGRESS_DENIED,
                        retryable=False,
                    )
                ],
            )
        for pattern in _FORBIDDEN_CASE_MARKERS:
            if pattern.search(text):
                raise ApdContractError(
                    ErrorCode.POLICY_EGRESS_DENIED,
                    "Case IR, profile, or gold-answer payloads cannot be indexed in knowledge",
                    errors=[
                        ErrorItem(
                            scope=ErrorScope.REQUEST,
                            ref_id=entry.source_ref,
                            code=ErrorCode.POLICY_EGRESS_DENIED,
                            retryable=False,
                        )
                    ],
                )


__all__ = [
    "KnowledgeEntryInput",
    "KnowledgeEntryRecord",
    "KnowledgeHit",
    "validate_knowledge_entry_safety",
]
