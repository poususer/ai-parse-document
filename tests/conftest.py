"""Shared Wave 1 pytest fixtures: blank template SHA-256 and synthetic document factories."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import fitz
import pytest

from apd.contracts import (
    ParseRoute,
    RuleSnapshot,
    SensitivityLevel,
    SourceRef,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
BLANK_TEMPLATE_SHA256 = "6ea7c967fe7a1ce708d9ab653605d1482e5ed172b9dc49cc04839f7d3a4f0298"
DEFAULT_BLANK_TEMPLATE_PATH = (
    REPO_ROOT / "docs" / "Customs_Bond_Client_Application_Fillable空白表格.pdf"
)


def compute_sha256_bytes(data: bytes) -> str:
    """Compute lowercase hexadecimal SHA-256 digest for raw bytes."""
    return hashlib.sha256(data).hexdigest()


def compute_sha256_file(path: Path) -> str:
    """Compute lowercase hexadecimal SHA-256 digest for a file."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def resolve_blank_template_path() -> Path:
    """Locate the controlled blank PDF template and verify its SHA-256 checksum."""
    env_override = os.environ.get("APD_BLANK_PDF")
    candidate = Path(env_override) if env_override else DEFAULT_BLANK_TEMPLATE_PATH
    if not candidate.is_file():
        raise FileNotFoundError(
            f"Blank PDF template not found at {candidate}. "
            "Set APD_BLANK_PDF to the controlled blank template path."
        )
    actual_sha256 = compute_sha256_file(candidate)
    if actual_sha256 != BLANK_TEMPLATE_SHA256:
        raise ValueError(
            f"Blank PDF template SHA-256 mismatch at {candidate}: "
            f"expected {BLANK_TEMPLATE_SHA256}, got {actual_sha256}"
        )
    return candidate


@dataclass(frozen=True)
class SyntheticArtifact:
    """Synthetic document artifact metadata for local Wave 1 tests."""

    path: Path
    sha256: str
    size_bytes: int
    media_type: str
    raw_bytes: bytes


@pytest.fixture(scope="session")
def blank_template_pdf_path() -> Path:
    """Session-scoped verified path to the blank 11-page Customs Bond template."""
    return resolve_blank_template_path()


@pytest.fixture(scope="session")
def blank_template_bytes(blank_template_pdf_path: Path) -> bytes:
    """Session-scoped raw bytes of the verified blank template."""
    return blank_template_pdf_path.read_bytes()


@pytest.fixture
def synthetic_text_pdf_factory(
    tmp_path: Path,
) -> Callable[[str, Sequence[str] | None], SyntheticArtifact]:
    """Create a synthetic text-layer PDF in tmp_path using strictly placeholder values."""

    def _create(
        filename: str = "synthetic_company_doc.pdf",
        pages_text: Sequence[str] | None = None,
    ) -> SyntheticArtifact:
        text_pages = list(
            pages_text
            or [
                "\n".join(
                    [
                        "INTERNAL REVENUE SERVICE - SYNTHETIC NOTICE CP575",
                        "Legal Name: SYNTHETIC EXAMPLE LOGISTICS LLC",
                        "EIN: 00-0000001",
                        "Formation Date: 2020-05-15",
                        "Address: 100 SYNTHETIC PLAZA, EXAMPLEVILLE, CA 90001",
                    ]
                )
            ]
        )
        doc = fitz.open()
        try:
            for page_content in text_pages:
                page = doc.new_page(width=612, height=792)
                page.insert_text((72, 72), page_content, fontsize=11)
            raw_bytes = doc.tobytes()
        finally:
            doc.close()

        out_path = tmp_path / filename
        out_path.write_bytes(raw_bytes)
        return SyntheticArtifact(
            path=out_path,
            sha256=compute_sha256_bytes(raw_bytes),
            size_bytes=len(raw_bytes),
            media_type="application/pdf",
            raw_bytes=raw_bytes,
        )

    return _create


@pytest.fixture
def synthetic_txt_factory(
    tmp_path: Path,
) -> Callable[[str, str | None], SyntheticArtifact]:
    """Create a synthetic UTF-8 TXT document in tmp_path using strictly placeholder values."""

    def _create(
        filename: str = "synthetic_contact_note.txt",
        content: str | None = None,
    ) -> SyntheticArtifact:
        text = content if content is not None else (
            "Primary Contact Email: contact@example.invalid\n"
            "Phone: +1-555-0100\n"
            "Shareholder: Synthetic Holder A\n"
            "Residential Address: 200 PLACEHOLDER RD, SAMPLETOWN, MI 49000\n"
        )
        raw_bytes = text.encode("utf-8")
        out_path = tmp_path / filename
        out_path.write_bytes(raw_bytes)
        return SyntheticArtifact(
            path=out_path,
            sha256=compute_sha256_bytes(raw_bytes),
            size_bytes=len(raw_bytes),
            media_type="text/plain",
            raw_bytes=raw_bytes,
        )

    return _create


@pytest.fixture
def synthetic_source_ref_factory() -> Callable[..., SourceRef]:
    """Build immutable SourceRef objects for synthetic test artifacts."""

    def _make(
        *,
        object_id: str = "obj-synthetic-1",
        version_id: str = "v1",
        sha256: str = "0" * 64,
        media_type: str = "application/pdf",
        sensitivity_level: SensitivityLevel = SensitivityLevel.SENSITIVE,
        doc_id: str = "doc-synthetic-1",
        batch_id: str = "batch-synthetic-1",
        company_id: str | None = None,
        size_bytes: int = 1024,
    ) -> SourceRef:
        return SourceRef(
            object_id=object_id,
            version_id=version_id,
            sha256=sha256,
            media_type=media_type,
            sensitivity_level=sensitivity_level,
            doc_id=doc_id,
            batch_id=batch_id,
            company_id=company_id,
            size_bytes=size_bytes,
        )

    return _make


@pytest.fixture
def synthetic_rule_snapshot() -> RuleSnapshot:
    """Return a minimal synthetic RuleSnapshot for Wave 1 tests."""
    return RuleSnapshot(
        rule_version="rules@synthetic-1",
        definitions={"cbp_importer_suffix": "00"},
        digest="a" * 64,
        default_rules_enabled=False,
    )


@pytest.fixture
def default_parse_route() -> ParseRoute:
    """Default safe local parse route."""
    return ParseRoute.LOCAL
