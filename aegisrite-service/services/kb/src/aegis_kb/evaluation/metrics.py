"""Retrieval metrics (TRD 10.6). Relevance is judged per *document* (its external ref): chunk ids
change whenever chunking does, document refs do not."""

from __future__ import annotations

from collections.abc import Sequence


def _dedupe(ranked: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(ranked))


def recall_at_k(ranked: Sequence[str], relevant: set[str], k: int) -> float:
    """Share of the relevant documents found in the top k (1.0 when there is nothing to find)."""
    if not relevant:
        return 1.0
    return len(relevant & set(_dedupe(ranked)[:k])) / len(relevant)


def reciprocal_rank(ranked: Sequence[str], relevant: set[str], k: int) -> float:
    """1 / rank of the first relevant document within the top k, else 0."""
    for rank, ref in enumerate(_dedupe(ranked)[:k], start=1):
        if ref in relevant:
            return 1.0 / rank
    return 0.0


def hit_at_k(ranked: Sequence[str], relevant: set[str], k: int) -> bool:
    return bool(relevant & set(_dedupe(ranked)[:k]))
