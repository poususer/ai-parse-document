"""CPU-safe BGE-M3 dense/sparse embedder and BGE-Reranker-v2-m3 ports and fallbacks."""

from __future__ import annotations

import hashlib
import math
import re
import threading
from collections import Counter
from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from pydantic import Field

from apd.contracts import ContractModel

DENSE_DIM = 1024
_TOKEN_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]+", re.I)


class BgeEmbeddingResult(ContractModel):
    """Dual dense (1024-d) and sparse lexical vector output."""

    dense: list[float] = Field(min_length=DENSE_DIM, max_length=DENSE_DIM)
    sparse: dict[str, float] = Field(default_factory=dict)
    embedding_version: str = "bge-m3-cpu@1"


@runtime_checkable
class BgeEmbedder(Protocol):
    """Port for local BGE-M3 dense + sparse embedding generation."""

    @property
    def embedding_version(self) -> str:
        """Identifier of the embedding model/version."""
        ...

    def embed_document(self, text: str) -> BgeEmbeddingResult:
        """Embed a RULE/MAPPING document snippet."""
        ...

    def embed_query(self, text: str) -> BgeEmbeddingResult:
        """Embed a search query."""
        ...


@runtime_checkable
class BgeReranker(Protocol):
    """Port for local BGE-Reranker-v2-m3 pairwise relevance scoring."""

    def rerank(self, query: str, documents: Sequence[str]) -> list[float]:
        """Return relevance scores aligned 1-to-1 with `documents`."""
        ...


def tokenize_for_sparse(text: str) -> list[str]:
    """Extract normalized word & CJK tokens for lexical sparse weighting."""
    tokens: list[str] = []
    for tok in _TOKEN_RE.findall(text.lower()):
        if all("\u4e00" <= ch <= "\u9fff" for ch in tok):
            # Include individual CJK characters and bigrams for robust recall
            tokens.extend(list(tok))
            tokens.extend(tok[i : i + 2] for i in range(len(tok) - 1))
        else:
            tokens.append(tok)
            if len(tok) >= 4:
                tokens.extend(tok[i : i + 3] for i in range(len(tok) - 2))
    return tokens


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """Compute cosine similarity between two equal-length vectors."""
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return dot / (na * nb)


def sparse_inner_product(a: dict[str, float], b: dict[str, float]) -> float:
    """Compute inner product between two sparse lexical weight maps."""
    if len(a) > len(b):
        a, b = b, a
    return sum(weight * b[tok] for tok, weight in a.items() if tok in b)


class CpuHashingBgeM3Embedder:
    """Deterministic pure-CPU BGE-M3 fallback using lazy state and 1024-d feature hashing."""

    def __init__(self, *, embedding_version: str = "bge-m3-cpu@1") -> None:
        self._version = embedding_version
        self._initialized = False
        self._lock = threading.Lock()

    @property
    def embedding_version(self) -> str:
        return self._version

    @property
    def is_initialized(self) -> bool:
        """Expose lazy-initialization status for tests."""
        return self._initialized

    def _ensure_ready(self) -> None:
        if not self._initialized:
            with self._lock:
                self._initialized = True

    def _embed(self, text: str) -> BgeEmbeddingResult:
        self._ensure_ready()
        tokens = tokenize_for_sparse(text)
        vec = [0.0] * DENSE_DIM
        counts = Counter(tokens)
        sparse: dict[str, float] = {}
        total = max(1, len(tokens))

        for tok, freq in counts.items():
            weight = (1.0 + math.log(freq)) / math.sqrt(float(total))
            sparse[tok] = round(weight, 6)
            digest = hashlib.sha256(tok.encode("utf-8")).digest()
            idx = int.from_bytes(digest[:4], "big") % DENSE_DIM
            sign = 1.0 if (digest[4] & 1) == 0 else -1.0
            vec[idx] += sign * weight

        norm = math.sqrt(sum(v * v for v in vec))
        if norm > 0.0:
            vec = [v / norm for v in vec]
        return BgeEmbeddingResult(
            dense=vec,
            sparse=sparse,
            embedding_version=self._version,
        )

    def embed_document(self, text: str) -> BgeEmbeddingResult:
        return self._embed(text)

    def embed_query(self, text: str) -> BgeEmbeddingResult:
        return self._embed(text)


class CpuLexicalReranker:
    """Deterministic pure-CPU BGE-Reranker-v2-m3 fallback with lazy state."""

    def __init__(self) -> None:
        self._initialized = False
        self._lock = threading.Lock()

    @property
    def is_initialized(self) -> bool:
        return self._initialized

    def rerank(self, query: str, documents: Sequence[str]) -> list[float]:
        if not self._initialized:
            with self._lock:
                self._initialized = True
        q_norm = query.strip().lower()
        q_tokens = set(tokenize_for_sparse(q_norm))
        scores: list[float] = []
        for doc in documents:
            d_norm = doc.strip().lower()
            d_tokens = set(tokenize_for_sparse(d_norm))
            overlap = len(q_tokens & d_tokens) / max(1, len(q_tokens))
            phrase_bonus = 0.25 if q_norm and q_norm in d_norm else 0.0
            scores.append(round(min(1.0, 0.75 * overlap + phrase_bonus), 6))
        return scores


__all__ = [
    "DENSE_DIM",
    "BgeEmbedder",
    "BgeEmbeddingResult",
    "BgeReranker",
    "CpuHashingBgeM3Embedder",
    "CpuLexicalReranker",
    "cosine_similarity",
    "sparse_inner_product",
    "tokenize_for_sparse",
]
