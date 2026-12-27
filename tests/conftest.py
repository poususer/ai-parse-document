"""Shared Wave 1 pytest fixtures: blank template SHA-256 and synthetic document factories."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING

import fitz
import pytest
import sqlalchemy as sa
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from minio import Minio
from redis import Redis
from sqlalchemy.engine import make_url

from apd.contracts import (
    CoverageStrategy,
    EvidenceRef,
    FeedbackReviewRequest,
    FeedbackTargetKind,
    GateMode,
    JudgeEvaluationRequest,
    ModelPurpose,
    ParseRoute,
    QualityGatePolicy,
    ReviewStatus,
    RuleSnapshot,
    SensitivityLevel,
    SftJsonlMessage,
    SftJsonlRecord,
    ShadowSamplingWindow,
    SourceRef,
)

if TYPE_CHECKING:
    from sqlalchemy import Engine
    from sqlalchemy.orm import Session, sessionmaker

    from apd.storage import (
        MinioObjectStore,
        PostgresAdvisoryLockManager,
        PostgresTaskStore,
        RedisCoordinationStore,
        StorageSettings,
    )
    from apd.storage.models import UserModel

REPO_ROOT = Path(__file__).resolve().parent.parent
BLANK_TEMPLATE_SHA256 = "6ea7c967fe7a1ce708d9ab653605d1482e5ed172b9dc49cc04839f7d3a4f0298"
DEFAULT_BLANK_TEMPLATE_PATH = (
    REPO_ROOT / "docs" / "Customs_Bond_Client_Application_Fillable空白表格.pdf"
)


_TEST_SETTINGS_ENV: dict[str, str] = {
    "APD_JWT_SECRET": "test-only-jwt-secret-not-for-production-0001",
    "APD_HMAC_KEY": "test-only-hmac-key-not-for-production-0001",
    "APD_ENCRYPTION_KEY": "test-only-encryption-key-not-for-production-0001",
    "APD_DATABASE_URL": "postgresql+psycopg://dev:Dev123456!@127.0.0.1:15432/apd",
    "APD_TEST_DATABASE_URL": "postgresql+psycopg://dev:Dev123456!@127.0.0.1:15432/apd_test",
    "APD_MINIO_ACCESS_KEY": "dev",
    "APD_MINIO_SECRET_KEY": "Dev123456!",
}


# Populate test-only settings before any `apd` module builds its Celery apps or
# settings at import time (e.g. tests/integration/conftest.py importing workers).
for _key, _value in _TEST_SETTINGS_ENV.items():
    os.environ.setdefault(_key, _value)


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


@pytest.fixture
def synthetic_shadow_window() -> ShadowSamplingWindow:
    """Bounded NON_SENSITIVE shadow sampling window fixture for Wave 3 W31/W35."""
    start = datetime(2026, 12, 12, 0, 0, tzinfo=UTC)
    return ShadowSamplingWindow(
        window_id="shadow-win-1",
        dataset_id="ds-shadow-1",
        enabled=True,
        kill_switch_triggered=False,
        sensitivity_level=SensitivityLevel.NON_SENSITIVE,
        sample_rate_pct=25.0,
        batch_hash_salt="synthetic-salt-wave3",
        daily_sample_limit=50,
        daily_page_limit=500,
        daily_cost_limit=Decimal("25.000000"),
        currency="USD",
        window_start=start,
        window_end=start + timedelta(days=7),
        sampled_count_today=0,
        spent_today=Decimal("0.000000"),
    )


@pytest.fixture
def synthetic_judge_request_factory(
    synthetic_source_ref_factory: Callable[..., SourceRef],
) -> Callable[..., JudgeEvaluationRequest]:
    """Build blind, non-recursive, NON_SENSITIVE JudgeEvaluationRequest fixtures for W32."""

    def _make(
        *,
        judge_request_id: str = "judge-req-1",
        run_id: str = "eval-run-1",
        target_call_id: str = "model-call-1",
        target_purpose: ModelPurpose = ModelPurpose.EXTRACT,
        candidate_alias: str = "cand-slot-a",
    ) -> JudgeEvaluationRequest:
        if target_purpose == ModelPurpose.JUDGE:
            raise ValueError("Recursive JUDGE target_purpose is forbidden")
        source_ref = synthetic_source_ref_factory(
            object_id="obj-nonsens-judge-1",
            doc_id="doc-nonsens-1",
            sensitivity_level=SensitivityLevel.NON_SENSITIVE,
        )
        return JudgeEvaluationRequest(
            judge_request_id=judge_request_id,
            run_id=run_id,
            target_call_id=target_call_id,
            target_purpose=target_purpose,  # type: ignore[arg-type]
            sensitivity_level=SensitivityLevel.NON_SENSITIVE,
            source_refs=[source_ref],
            candidate_alias=candidate_alias,
            prompt_text="Judge synthetic extraction completeness and faithfulness.",
            approved_evidence=[
                EvidenceRef(
                    doc_id="doc-nonsens-1",
                    page=1,
                    element_id="e1",
                    evidence_snippet="SYNTHETIC EXAMPLE LOGISTICS LLC",
                )
            ],
            candidate_output={"company.legal_name": "SYNTHETIC EXAMPLE LOGISTICS LLC"},
        )

    return _make


@pytest.fixture
def synthetic_quality_gate_policy() -> QualityGatePolicy:
    """Approved server-side ENFORCE quality gate policy fixture for Wave 3 W32/W35."""
    return QualityGatePolicy(
        policy_version="wave3-enforce@1",
        mode=GateMode.ENFORCE,
        coverage_strategy=CoverageStrategy.FULL_THREE_LAYER,
        approved_by="admin-user-1",
        approved_at=datetime(2026, 12, 12, 12, 0, tzinfo=UTC),
    )


@pytest.fixture
def synthetic_feedback_review_request() -> FeedbackReviewRequest:
    """Independent REVIEWER correction approval request fixture for Wave 3 W34/W35."""
    return FeedbackReviewRequest(
        correction_id="corr-synthetic-1",
        target_kind=FeedbackTargetKind.PROFILE_FIELD,
        profile_field_id="pf-synthetic-1",
        result_version_id="pv-synthetic-2",
        actor_id="operator-1",
        reviewer_id="reviewer-1",
        decision=ReviewStatus.APPROVED,
        reason="VERIFIED_AGAINST_SOURCE_DOCUMENT",
        evidence_verified=True,
        scope_verified=True,
        source_digest="b" * 64,
        evidence=[
            EvidenceRef(
                doc_id="doc-synthetic-1",
                page=1,
                element_id="e1",
                evidence_snippet="SYNTHETIC EXAMPLE LOGISTICS LLC",
            )
        ],
    )


@pytest.fixture
def synthetic_sft_jsonl_record() -> SftJsonlRecord:
    """Desensitized SFT/LoRA JSONL training record fixture using strictly placeholder text."""
    import json

    ir_payload = {
        "schema_version": "ir.v1",
        "doc_id": "doc-train-1",
        "pages": [{"page": 1, "markdown": "Legal Name: SYNTHETIC EXAMPLE LOGISTICS LLC"}],
    }
    truth_payload = {
        "fields": [
            {
                "field_path": "company.legal_name",
                "value": "SYNTHETIC EXAMPLE LOGISTICS LLC",
                "value_source_tier": "DOCUMENT_EXTRACTED",
            }
        ]
    }
    return SftJsonlRecord(
        messages=(
            SftJsonlMessage(
                role="system",
                content="Extract canonical company fields grounded strictly in ir.v1 evidence.",
            ),
            SftJsonlMessage(role="user", content=json.dumps(ir_payload, separators=(",", ":"))),
            SftJsonlMessage(
                role="assistant", content=json.dumps(truth_payload, separators=(",", ":"))
            ),
        )
    )


def _ensure_test_database_exists(test_db_url: str) -> None:
    url = make_url(test_db_url)
    db_name = url.database
    if not db_name:
        return
    admin_url = url.set(database="postgres")
    admin_engine = sa.create_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with admin_engine.connect() as conn:
            exists = conn.execute(
                sa.text("SELECT 1 FROM pg_database WHERE datname = :name"),
                {"name": db_name},
            ).scalar()
            if not exists:
                quoted = db_name.replace('"', '""')
                conn.execute(sa.text(f'CREATE DATABASE "{quoted}"'))
    finally:
        admin_engine.dispose()


@pytest.fixture(scope="session")
def storage_settings() -> StorageSettings:
    """Session-scoped StorageSettings for live Wave 2 storage tests."""
    from apd.storage import StorageSettings

    return StorageSettings()


@pytest.fixture(scope="session")
def pg_engine(storage_settings: StorageSettings) -> Iterator[Engine]:
    """Session-scoped PostgreSQL engine migrated cleanly to Alembic head on test DB."""
    from apd.storage import create_db_engine

    test_url = storage_settings.test_database_url
    _ensure_test_database_exists(test_url)

    alembic_cfg = AlembicConfig(str(REPO_ROOT / "alembic.ini"))
    alembic_cfg.set_main_option("path_separator", "os")
    alembic_cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    alembic_cfg.set_main_option("sqlalchemy.url", test_url)
    alembic_command.upgrade(alembic_cfg, "head")

    engine = create_db_engine(test_url)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture(scope="session")
def pg_session_factory(pg_engine: Engine) -> sessionmaker[Session]:
    """Session-scoped SQLAlchemy sessionmaker bound to the test PostgreSQL DB."""
    from apd.storage import create_session_factory

    return create_session_factory(pg_engine)


@pytest.fixture(scope="session")
def minio_client(storage_settings: StorageSettings) -> Minio:
    """Session-scoped MinIO client."""
    return Minio(
        storage_settings.minio_endpoint,
        access_key=storage_settings.minio_access_key,
        secret_key=storage_settings.minio_secret_key,
        secure=storage_settings.minio_secure,
    )


@pytest.fixture(scope="session")
def minio_object_store(
    minio_client: Minio,
    pg_session_factory: sessionmaker[Session],
) -> MinioObjectStore:
    """Session-scoped MinioObjectStore with 5 versioned buckets ensured."""
    from apd.storage import MinioObjectStore

    store = MinioObjectStore(minio_client, pg_session_factory)
    store.ensure_buckets(enable_versioning=True)
    return store


@pytest.fixture(scope="session")
def redis_client(storage_settings: StorageSettings) -> Iterator[Redis]:
    """Session-scoped isolated Redis DB 15 client."""
    base_url = storage_settings.redis_url.rsplit("/", 1)[0]
    test_redis_url = os.environ.get("APD_TEST_REDIS_URL", f"{base_url}/15")
    client = Redis.from_url(test_redis_url, decode_responses=False)
    client.flushdb()
    try:
        yield client
    finally:
        client.flushdb()
        client.close()


@pytest.fixture
def redis_store(redis_client: Redis) -> RedisCoordinationStore:
    """Function-scoped clean RedisCoordinationStore."""
    from apd.storage import RedisCoordinationStore

    redis_client.flushdb()
    return RedisCoordinationStore(redis_client)


@pytest.fixture
def lock_manager() -> PostgresAdvisoryLockManager:
    """PostgreSQL advisory lock manager instance."""
    from apd.storage import PostgresAdvisoryLockManager

    return PostgresAdvisoryLockManager()


@pytest.fixture
def seed_test_user(pg_session_factory: sessionmaker[Session]) -> UserModel:
    """Ensure a deterministic test user exists in the test database."""
    from apd.storage import SeedRepository, session_scope

    with session_scope(pg_session_factory) as session:
        repo = SeedRepository()
        repo.ensure_default_roles(session)
        return repo.ensure_user(
            session,
            subject="storage-test@local.dev",
            display_name="Storage Test Operator",
        )


@pytest.fixture
def task_store(
    pg_session_factory: sessionmaker[Session],
    seed_test_user: UserModel,
) -> PostgresTaskStore:
    """PostgresTaskStore bound to the test DB and default test user."""
    from apd.storage import PostgresTaskStore

    return PostgresTaskStore(
        pg_session_factory,
        default_created_by=seed_test_user.id,
    )
