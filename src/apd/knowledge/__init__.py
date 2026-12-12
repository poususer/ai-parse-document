"""Auxiliary non-sensitive RULE & MAPPING retrieval package (AI design §5)."""

from apd.knowledge.embedder import (
    DENSE_DIM,
    BgeEmbedder,
    BgeEmbeddingResult,
    BgeReranker,
    CpuHashingBgeM3Embedder,
    CpuLexicalReranker,
    cosine_similarity,
    sparse_inner_product,
    tokenize_for_sparse,
)
from apd.knowledge.models import (
    KnowledgeEntryInput,
    KnowledgeEntryRecord,
    KnowledgeHit,
    validate_knowledge_entry_safety,
)
from apd.knowledge.service import KnowledgeService
from apd.knowledge.store import (
    InMemoryKnowledgeStore,
    KnowledgeStore,
    PostgresKnowledgeStore,
)

__all__ = [
    "DENSE_DIM",
    "BgeEmbedder",
    "BgeEmbeddingResult",
    "BgeReranker",
    "CpuHashingBgeM3Embedder",
    "CpuLexicalReranker",
    "InMemoryKnowledgeStore",
    "KnowledgeEntryInput",
    "KnowledgeEntryRecord",
    "KnowledgeHit",
    "KnowledgeService",
    "KnowledgeStore",
    "PostgresKnowledgeStore",
    "cosine_similarity",
    "sparse_inner_product",
    "tokenize_for_sparse",
    "validate_knowledge_entry_safety",
]
