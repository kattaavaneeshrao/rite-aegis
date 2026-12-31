"""Embedding, reranking and keyword encoding."""

from aegis_kb.embedding.base import (
    CircuitBreaker,
    Embedder,
    EmbeddingCache,
    EmbeddingError,
    Priority,
    Reranker,
    RerankError,
    l2_normalize,
    pack_f16,
    unpack_f16,
)
from aegis_kb.embedding.cache import CachedEmbedder, InMemoryEmbeddingCache
from aegis_kb.embedding.fake import FakeEmbedder, FakeReranker
from aegis_kb.embedding.sparse import SPARSE_VERSION, encode_document, encode_query
from aegis_kb.embedding.tei import TeiEmbedder, TeiReranker

__all__ = [
    "SPARSE_VERSION",
    "CachedEmbedder",
    "CircuitBreaker",
    "Embedder",
    "EmbeddingCache",
    "EmbeddingError",
    "FakeEmbedder",
    "FakeReranker",
    "InMemoryEmbeddingCache",
    "Priority",
    "RerankError",
    "Reranker",
    "TeiEmbedder",
    "TeiReranker",
    "encode_document",
    "encode_query",
    "l2_normalize",
    "pack_f16",
    "unpack_f16",
]
