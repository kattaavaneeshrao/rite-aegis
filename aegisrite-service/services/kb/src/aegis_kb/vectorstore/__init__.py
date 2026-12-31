"""Vector store abstraction and implementations."""

from aegis_kb.vectorstore.base import (
    INDEXED_EXTRA_KEYS,
    Hit,
    SearchFilter,
    StoredPoint,
    VectorStore,
    build_payload,
)
from aegis_kb.vectorstore.memory import MemoryVectorStore, matches

__all__ = [
    "INDEXED_EXTRA_KEYS",
    "Hit",
    "MemoryVectorStore",
    "SearchFilter",
    "StoredPoint",
    "VectorStore",
    "build_payload",
    "matches",
]
