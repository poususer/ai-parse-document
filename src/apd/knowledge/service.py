"""Hybrid BGE-M3 + BGE-Reranker-v2-m3 retrieval service with pure-CPU degradation."""

from __future__ import annotations

import threading
import uuid
from datetime import date

from apd.contracts import KnowledgeKind
from apd.knowledge.embedder import (
    BgeEmbedder,
    BgeReranker,
    CpuHashingBgeM3Embedder,
    CpuLexicalReranker,
    sparse_inner_product,
    tokenize_for_sparse,
)
from apd.knowledge.models import (
    KnowledgeEntryInput,
    KnowledgeEntryRecord,
    KnowledgeHit,
    validate_knowledge_entry_safety,
)
from apd.knowledge.store import InMemoryKnowledgeStore, KnowledgeStore

_RRF_K = 60
_CANDIDATE_POOL = 20
_RERANK_POOL = 10
_MAX_HITS = 3


class KnowledgeService:
    """Lightweight RAG service for non-sensitive RULE & MAPPING hints (AI §5)."""

    def __init__(
        self,
        *,
        store: KnowledgeStore | None = None,
        embedder: BgeEmbedder | None = None,
        reranker: BgeReranker | None = None,
        max_concurrent_compute: int = 1,
    ) -> None:
        self._store: KnowledgeStore = store or InMemoryKnowledgeStore()
        self._embedder: BgeEmbedder = embedder or CpuHashingBgeM3Embedder()
        self._reranker: BgeReranker = reranker or CpuLexicalReranker()
        self._compute_sem = threading.Semaphore(max(1, max_concurrent_compute))
        self._alias_index: dict[tuple[KnowledgeKind, str, str, str], tuple[str, ...]] = {}

    @property
    def store(self) -> KnowledgeStore:
        return self._store

    def index_entry(self, entry: KnowledgeEntryInput) -> KnowledgeEntryRecord:
        """Validate de-identification/kind constraints, embed, and index a RULE/MAPPING entry."""
        validate_knowledge_entry_safety(entry)
        emb = self._embedder.embed_document(entry.content)
        record = KnowledgeEntryRecord(
            entry_id=str(uuid.uuid4()),
            kind=entry.kind,
            source_ref=entry.source_ref,
            version=entry.version,
            locale=entry.locale,
            valid_from=entry.valid_from,
            valid_to=entry.valid_to,
            content=entry.content,
            embedding_version=emb.embedding_version,
            dense=emb.dense,
            sparse=emb.sparse,
            approved_by=entry.approved_by,
            aliases=entry.aliases,
        )
        stored = self._store.upsert(record)
        self._alias_index[(stored.kind, stored.source_ref, stored.version, stored.locale)] = tuple(
            a.strip().lower() for a in entry.aliases if a.strip()
        )
        return stored

    def _local_alias_fallback(
        self,
        *,
        query: str,
        as_of_date: date,
        kind: KnowledgeKind | None,
        locale: str | None,
        top_k: int,
    ) -> list[KnowledgeHit]:
        scoped = self._store.list_scoped(as_of_date=as_of_date, kind=kind, locale=locale)
        q_lower = query.strip().lower()
        q_tokens = set(tokenize_for_sparse(q_lower))
        scored: list[tuple[float, KnowledgeEntryRecord]] = []
        for rec in scoped:
            aliases = self._alias_index.get(
                (rec.kind, rec.source_ref, rec.version, rec.locale),
                tuple(a.strip().lower() for a in rec.aliases if a.strip()),
            )
            alias_exact = 1.0 if any(a == q_lower or a in q_lower for a in aliases) else 0.0
            c_tokens = set(tokenize_for_sparse(f"{rec.source_ref} {rec.content}"))
            overlap = len(q_tokens & c_tokens) / max(1, len(q_tokens))
            score = round(alias_exact + 0.5 * overlap, 6)
            if score > 0.0:
                scored.append((score, rec))
        scored.sort(key=lambda item: (-item[0], item[1].source_ref, item[1].version))
        return [
            KnowledgeHit(
                kind=rec.kind,
                source_ref=rec.source_ref,
                version=rec.version,
                locale=rec.locale,
                content=rec.content,
                score=score,
                degraded_mode="LOCAL_ALIAS_FALLBACK",
            )
            for score, rec in scored[:top_k]
        ]

    def retrieve(
        self,
        query: str,
        *,
        as_of_date: date,
        kind: KnowledgeKind | None = None,
        locale: str | None = None,
        top_k: int = _MAX_HITS,
        skip_rerank: bool = False,
        force_alias_fallback: bool = False,
    ) -> list[KnowledgeHit]:
        """Hybrid dense + sparse RRF retrieval with BGE reranking and CPU fallback."""
        bounded_k = max(1, min(_MAX_HITS, top_k))
        if force_alias_fallback or not self._compute_sem.acquire(blocking=False):
            return self._local_alias_fallback(
                query=query,
                as_of_date=as_of_date,
                kind=kind,
                locale=locale,
                top_k=bounded_k,
            )

        try:
            try:
                q_emb = self._embedder.embed_query(query)
                dense_hits = self._store.query_dense_top_k(
                    query_dense=q_emb.dense,
                    as_of_date=as_of_date,
                    kind=kind,
                    locale=locale,
                    limit=_CANDIDATE_POOL,
                )
                scoped = self._store.list_scoped(
                    as_of_date=as_of_date,
                    kind=kind,
                    locale=locale,
                )
            except Exception:
                return self._local_alias_fallback(
                    query=query,
                    as_of_date=as_of_date,
                    kind=kind,
                    locale=locale,
                    top_k=bounded_k,
                )

            sparse_scored = [
                (rec, sparse_inner_product(q_emb.sparse, rec.sparse))
                for rec in scoped
            ]
            sparse_scored.sort(key=lambda pair: (-pair[1], pair[0].source_ref, pair[0].version))
            sparse_hits = sparse_scored[:_CANDIDATE_POOL]

            # Reciprocal Rank Fusion: Σ 1 / (60 + rank)
            rrf_scores: dict[tuple[KnowledgeKind, str, str, str], float] = {}
            by_key: dict[tuple[KnowledgeKind, str, str, str], KnowledgeEntryRecord] = {}

            for rank, (rec, _sim) in enumerate(dense_hits, start=1):
                k = (rec.kind, rec.source_ref, rec.version, rec.locale)
                by_key[k] = rec
                rrf_scores[k] = rrf_scores.get(k, 0.0) + 1.0 / (_RRF_K + rank)

            for rank, (rec, sp_score) in enumerate(sparse_hits, start=1):
                if sp_score <= 0.0:
                    continue
                k = (rec.kind, rec.source_ref, rec.version, rec.locale)
                by_key[k] = rec
                rrf_scores[k] = rrf_scores.get(k, 0.0) + 1.0 / (_RRF_K + rank)

            if not rrf_scores:
                return []

            fused_keys = sorted(
                rrf_scores.keys(),
                key=lambda k: (-rrf_scores[k], k[1], k[2]),
            )[:_RERANK_POOL]
            fused_records = [by_key[k] for k in fused_keys]

            def _rrf_val(rec: KnowledgeEntryRecord) -> float:
                return round(
                    rrf_scores[(rec.kind, rec.source_ref, rec.version, rec.locale)], 6
                )

            if skip_rerank:
                return [
                    KnowledgeHit(
                        kind=rec.kind,
                        source_ref=rec.source_ref,
                        version=rec.version,
                        locale=rec.locale,
                        content=rec.content,
                        score=_rrf_val(rec),
                        degraded_mode="NO_RERANK",
                    )
                    for rec in fused_records[:bounded_k]
                ]

            try:
                rerank_scores = self._reranker.rerank(
                    query, [rec.content for rec in fused_records]
                )
                if len(rerank_scores) != len(fused_records):
                    raise ValueError("Reranker score count mismatch")
            except Exception:
                return [
                    KnowledgeHit(
                        kind=rec.kind,
                        source_ref=rec.source_ref,
                        version=rec.version,
                        locale=rec.locale,
                        content=rec.content,
                        score=_rrf_val(rec),
                        degraded_mode="NO_RERANK",
                    )
                    for rec in fused_records[:bounded_k]
                ]

            reranked = sorted(
                zip(fused_records, rerank_scores, strict=True),
                key=lambda pair: (
                    -pair[1],
                    -_rrf_val(pair[0]),
                    pair[0].source_ref,
                ),
            )
            return [
                KnowledgeHit(
                    kind=rec.kind,
                    source_ref=rec.source_ref,
                    version=rec.version,
                    locale=rec.locale,
                    content=rec.content,
                    score=round(float(r_score), 6),
                    degraded_mode="NONE",
                )
                for rec, r_score in reranked[:bounded_k]
            ]
        finally:
            self._compute_sem.release()


__all__ = ["KnowledgeService"]
