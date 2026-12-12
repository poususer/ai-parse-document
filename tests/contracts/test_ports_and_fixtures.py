"""Tests for all 9 domain ports, storage Protocols, and synthetic conftest fixtures."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Any

import fitz
import pytest

from apd.contracts import (
    BaseProfile,
    ChildRef,
    EvalCoverage,
    EvalReport,
    EvalRequest,
    EvaluationService,
    ExpandLimits,
    FillPlan,
    IRRef,
    ModelGateway,
    ModelRequest,
    ModelResult,
    ObjectStore,
    PackageExpander,
    ParseIR,
    ParserAdapter,
    ParseRequest,
    PdfEngine,
    ProfileRequest,
    ProfileService,
    RenderResult,
    RuleSnapshot,
    SourceRef,
    TaskContext,
    TaskEvent,
    TaskQuality,
    TaskSnapshot,
    TaskStore,
    TemplateRegistry,
    TemplateSchema,
    TemplateSource,
)
from tests.conftest import BLANK_TEMPLATE_SHA256, SyntheticArtifact, resolve_blank_template_path


class _StubPackageExpander:
    def expand(
        self,
        source_ref: SourceRef,
        kind: str,
        limits: ExpandLimits,
    ) -> list[ChildRef]:
        raise NotImplementedError


class _StubParserAdapter:
    def parse(self, request: ParseRequest) -> ParseIR:
        raise NotImplementedError


class _StubModelGateway:
    def invoke(self, request: ModelRequest) -> ModelResult:
        raise NotImplementedError


class _StubProfileService:
    def materialize(self, request: ProfileRequest) -> BaseProfile:
        raise NotImplementedError


class _StubTemplateRegistry:
    def inspect(self, source: TemplateSource) -> TemplateSchema:
        raise NotImplementedError

    def resolve(
        self,
        schema: TemplateSchema,
        base_profile: BaseProfile,
        task_context: TaskContext,
        rules: RuleSnapshot,
        as_of_date: date,
        defaults_applied: bool = False,
    ) -> FillPlan:
        raise NotImplementedError


class _StubPdfEngine:
    def render(self, source: TemplateSource, fill_plan: FillPlan) -> RenderResult:
        raise NotImplementedError


class _StubEvaluationService:
    def verify(
        self,
        fill_plan: FillPlan,
        render_result: RenderResult,
        task_context: TaskContext,
        ir_refs: list[IRRef],
    ) -> TaskQuality:
        raise NotImplementedError

    def run(self, request: EvalRequest) -> EvalReport:
        raise NotImplementedError


class _StubTaskStore:
    def enqueue(self, snapshot: TaskSnapshot, events: list[TaskEvent]) -> TaskSnapshot:
        raise NotImplementedError

    def claim(
        self,
        task_id: str,
        lease_owner: str,
        lease_until: datetime,
    ) -> TaskSnapshot | None:
        raise NotImplementedError

    def renew(
        self,
        task_id: str,
        lease_owner: str,
        revision: int,
        lease_until: datetime,
    ) -> bool:
        raise NotImplementedError

    def commit(
        self,
        snapshot: TaskSnapshot,
        events: list[TaskEvent],
        *,
        expected_revision: int,
        lease_owner: str,
    ) -> TaskSnapshot:
        raise NotImplementedError

    def replay(self, task_id: str, after_event_id: int = 0) -> list[TaskEvent]:
        raise NotImplementedError


class _StubObjectStore:
    def put_verified(
        self,
        ref: SourceRef,
        data: bytes,
        *,
        expected_sha256: str | None = None,
    ) -> SourceRef:
        raise NotImplementedError

    def open_version(self, ref: SourceRef) -> bytes:
        raise NotImplementedError

    def delete_unreferenced(self, candidates: list[SourceRef]) -> dict[str, Any]:
        raise NotImplementedError


def test_runtime_checkable_ports() -> None:
    assert isinstance(_StubPackageExpander(), PackageExpander)
    assert isinstance(_StubParserAdapter(), ParserAdapter)
    assert isinstance(_StubModelGateway(), ModelGateway)
    assert isinstance(_StubProfileService(), ProfileService)
    assert isinstance(_StubTemplateRegistry(), TemplateRegistry)
    assert isinstance(_StubPdfEngine(), PdfEngine)
    assert isinstance(_StubEvaluationService(), EvaluationService)
    assert isinstance(_StubTaskStore(), TaskStore)
    assert isinstance(_StubObjectStore(), ObjectStore)
    assert EvalCoverage(attempted=0, paired=0, failed=0).attempted == 0


def test_blank_template_fixture_and_env_override(
    blank_template_pdf_path: Path,
    blank_template_bytes: bytes,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    assert blank_template_pdf_path.is_file()
    assert hashlib.sha256(blank_template_bytes).hexdigest() == BLANK_TEMPLATE_SHA256

    monkeypatch.setenv("APD_BLANK_PDF", str(blank_template_pdf_path))
    assert resolve_blank_template_path() == blank_template_pdf_path

    tampered = tmp_path / "tampered.pdf"
    tampered.write_bytes(b"not-the-blank-template")
    monkeypatch.setenv("APD_BLANK_PDF", str(tampered))
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        resolve_blank_template_path()


def test_synthetic_pdf_and_txt_factories(
    synthetic_text_pdf_factory: Callable[[str, Sequence[str] | None], SyntheticArtifact],
    synthetic_txt_factory: Callable[[str, str | None], SyntheticArtifact],
    synthetic_source_ref_factory: Callable[..., SourceRef],
    synthetic_rule_snapshot: RuleSnapshot,
) -> None:
    pdf_artifact = synthetic_text_pdf_factory(
        "synthetic_two_pages.pdf",
        ["SYNTHETIC PAGE 1\nEIN: 00-0000001", "SYNTHETIC PAGE 2\nSTATE: CA"],
    )
    assert pdf_artifact.path.is_file()
    assert hashlib.sha256(pdf_artifact.raw_bytes).hexdigest() == pdf_artifact.sha256
    doc = fitz.open(pdf_artifact.path)
    try:
        assert doc.page_count == 2
        assert "00-0000001" in doc[0].get_text()
    finally:
        doc.close()

    txt_artifact = synthetic_txt_factory("synthetic_note.txt", None)
    assert txt_artifact.path.is_file()
    assert "contact@example.invalid" in txt_artifact.path.read_text(encoding="utf-8")

    ref = synthetic_source_ref_factory(
        sha256=pdf_artifact.sha256,
        size_bytes=pdf_artifact.size_bytes,
    )
    assert ref.sha256 == pdf_artifact.sha256
    assert synthetic_rule_snapshot.rule_version == "rules@synthetic-1"
