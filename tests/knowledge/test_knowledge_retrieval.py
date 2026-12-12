"""Tests for auxiliary RULE/MAPPING knowledge retrieval, pgvector, and CPU degradation."""

from __future__ import annotations

import threading
import time
import uuid
from datetime import date

import pytest
from sqlalchemy.orm import Session, sessionmaker

from apd.contracts import ApdContractError, ErrorCode, KnowledgeKind
from apd.knowledge import (
    CpuHashingBgeM3Embedder,
    CpuLexicalReranker,
    KnowledgeEntryInput,
    KnowledgeService,
    PostgresKnowledgeStore,
)
from apd.storage.models import UserModel


def test_knowledge_index_rejects_case_data_pii_and_non_rule_mapping_kinds() -> None:
    svc = KnowledgeService()

    # Pydantic rejects non-RULE/MAPPING kinds
    with pytest.raises(ValueError):
        KnowledgeEntryInput(
            kind="COMPANY_PROFILE",  # type: ignore[arg-type]
            source_ref="rule-bad-kind",
            version="1",
            valid_from=date(2026, 1, 1),
            content="Invalid kind",
            approved_by="admin-1",
        )

    # Unmasked PII (EIN / Email / SSN) is rejected before indexing
    for pii_text in (
        "Company EIN 12-3456789 rule example",
        "Contact email user@example.invalid mapping",
        "Owner SSN 123-45-6789",
    ):
        with pytest.raises(ApdContractError) as exc_pii:
            svc.index_entry(
                KnowledgeEntryInput(
                    kind=KnowledgeKind.RULE,
                    source_ref=f"rule-pii-{uuid.uuid4().hex[:6]}",
                    version="1",
                    valid_from=date(2026, 1, 1),
                    content=pii_text,
                    approved_by="admin-1",
                )
            )
        assert exc_pii.value.code == ErrorCode.POLICY_EGRESS_DENIED

    # Case IR / gold answer payloads are rejected (zero case vectors)
    with pytest.raises(ApdContractError) as exc_case:
        svc.index_entry(
            KnowledgeEntryInput(
                kind=KnowledgeKind.MAPPING,
                source_ref="map-ir-leak",
                version="1",
                valid_from=date(2026, 1, 1),
                content='{"schema_version":"ir.v1","pages":[]}',
                approved_by="admin-1",
            )
        )
    assert exc_case.value.code == ErrorCode.POLICY_EGRESS_DENIED


def test_hybrid_retrieval_and_cpu_degradation_cascade() -> None:
    embedder = CpuHashingBgeM3Embedder()
    reranker = CpuLexicalReranker()
    # Verify lazy initialization before first use
    assert not embedder.is_initialized
    assert not reranker.is_initialized

    svc = KnowledgeService(embedder=embedder, reranker=reranker)
    svc.index_entry(
        KnowledgeEntryInput(
            kind=KnowledgeKind.RULE,
            source_ref="rule.ein.format",
            version="1",
            locale="en-US",
            valid_from=date(2026, 1, 1),
            content="EIN must contain exactly 9 ASCII digits formatted as NN-NNNNNNN.",
            approved_by="admin-1",
            aliases=["ein", "employer identification number", "tax id"],
        )
    )
    svc.index_entry(
        KnowledgeEntryInput(
            kind=KnowledgeKind.MAPPING,
            source_ref="map.cbp.importer",
            version="1",
            locale="en-US",
            valid_from=date(2026, 1, 1),
            content="Map IRS EIN with suffix 00 to importer.cbp_number when not contradicted.",
            approved_by="admin-1",
            aliases=["cbp importer number", "importer number"],
        )
    )
    svc.index_entry(
        KnowledgeEntryInput(
            kind=KnowledgeKind.RULE,
            source_ref="rule.expired",
            version="1",
            locale="en-US",
            valid_from=date(2020, 1, 1),
            valid_to=date(2024, 12, 31),
            content="Expired EIN rule from 2020.",
            approved_by="admin-1",
        )
    )
    assert embedder.is_initialized
    assert not reranker.is_initialized

    # 1. Normal hybrid RRF + BGE reranker retrieval
    hits = svc.retrieve(
        "Employer Identification Number 9 digits NN-NNNNNNN",
        as_of_date=date(2026, 12, 12),
        kind=KnowledgeKind.RULE,
        locale="en-US",
    )
    assert reranker.is_initialized
    assert len(hits) == 1
    assert hits[0].source_ref == "rule.ein.format"
    assert hits[0].degraded_mode == "NONE"

    # 2. Reranker failure / timeout degrades gracefully to NO_RERANK
    class _FailingReranker:
        def rerank(self, query: str, documents: list[str]) -> list[float]:
            raise TimeoutError("reranker CPU timeout")

    svc_no_rerank = KnowledgeService(
        store=svc.store,
        embedder=embedder,
        reranker=_FailingReranker(),  # type: ignore[arg-type]
    )
    hits_no_rerank = svc_no_rerank.retrieve(
        "cbp importer number suffix 00",
        as_of_date=date(2026, 12, 12),
    )
    assert hits_no_rerank
    assert hits_no_rerank[0].source_ref == "map.cbp.importer"
    assert hits_no_rerank[0].degraded_mode == "NO_RERANK"

    # 3. Embedder failure / busy contention degrades to LOCAL_ALIAS_FALLBACK
    class _FailingEmbedder:
        embedding_version = "broken"

        def embed_document(self, text: str) -> None:  # type: ignore[override]
            raise RuntimeError("busy")

        def embed_query(self, text: str) -> None:  # type: ignore[override]
            raise TimeoutError("embedder CPU timeout")

    svc_fallback = KnowledgeService(
        store=svc.store,
        embedder=_FailingEmbedder(),  # type: ignore[arg-type]
        reranker=reranker,
    )
    hits_alias = svc_fallback.retrieve(
        "tax id",
        as_of_date=date(2026, 12, 12),
    )
    assert hits_alias
    assert hits_alias[0].source_ref == "rule.ein.format"
    assert hits_alias[0].degraded_mode == "LOCAL_ALIAS_FALLBACK"


def test_knowledge_concurrency_busy_skips_to_local_alias_fallback() -> None:
    class _SlowEmbedder(CpuHashingBgeM3Embedder):
        def embed_query(self, text: str):  # type: ignore[override]
            time.sleep(0.15)
            return super().embed_query(text)

    svc = KnowledgeService(embedder=_SlowEmbedder(), max_concurrent_compute=1)
    svc.index_entry(
        KnowledgeEntryInput(
            kind=KnowledgeKind.MAPPING,
            source_ref="map.legal_name",
            version="1",
            valid_from=date(2026, 1, 1),
            content="Legal name maps to company.legal_name preserving corporate suffix.",
            approved_by="admin-1",
            aliases=["legal name"],
        )
    )

    second_hits: list[str] = []

    def _first() -> None:
        svc.retrieve("legal name", as_of_date=date(2026, 12, 12))

    t = threading.Thread(target=_first)
    t.start()
    time.sleep(0.03)
    # While first compute holds the single CPU slot, second call immediately degrades cleanly
    hits = svc.retrieve("legal name", as_of_date=date(2026, 12, 12))
    second_hits.extend(h.degraded_mode for h in hits)
    t.join()
    assert second_hits == ["LOCAL_ALIAS_FALLBACK"]


def test_postgres_pgvector_knowledge_retrieval_roundtrip(
    pg_session_factory: sessionmaker[Session],
    seed_test_user: UserModel,
) -> None:
    prefix = f"w23-{uuid.uuid4().hex[:8]}."
    store = PostgresKnowledgeStore(pg_session_factory, source_ref_prefix=prefix)
    svc = KnowledgeService(store=store)

    svc.index_entry(
        KnowledgeEntryInput(
            kind=KnowledgeKind.RULE,
            source_ref=f"{prefix}years_in_business",
            version="1",
            locale="en-US",
            valid_from=date(2026, 1, 1),
            content="Derive company.years_in_business from formation_date relative to as_of_date.",
            approved_by=str(seed_test_user.id),
        )
    )
    svc.index_entry(
        KnowledgeEntryInput(
            kind=KnowledgeKind.MAPPING,
            source_ref=f"{prefix}mailing_zip",
            version="1",
            locale="en-US",
            valid_from=date(2026, 1, 1),
            content="Map postal ZIP+4 code to address.mailing.zip.",
            approved_by=str(seed_test_user.id),
        )
    )

    hits = svc.retrieve(
        "formation_date as_of_date years_in_business",
        as_of_date=date(2026, 12, 12),
        locale="en-US",
    )
    assert hits
    assert hits[0].source_ref == f"{prefix}years_in_business"
    assert hits[0].kind == KnowledgeKind.RULE
    assert hits[0].degraded_mode == "NONE"
