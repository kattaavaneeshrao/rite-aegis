"""Reciprocal rank fusion (TRD 10.3 step 4): score(d) = sum over rankings of 1 / (k + rank(d))."""

from __future__ import annotations

from collections.abc import Hashable, Sequence


def reciprocal_rank_fusion[K: Hashable](
    rankings: Sequence[Sequence[K]], k: int = 60
) -> list[tuple[K, float]]:
    """Fuse several best-first rankings. Ties break by the best rank, then by first appearance,
    so the result is deterministic. A key repeated inside one ranking counts once, at its first
    position, and the keys after it move up (the ranking is de-duplicated before it is scored)."""
    scores: dict[K, float] = {}
    best: dict[K, int] = {}
    order: dict[K, int] = {}
    for ranking in rankings:
        for rank, key in enumerate(dict.fromkeys(ranking), start=1):
            scores[key] = scores.get(key, 0.0) + 1.0 / (k + rank)
            best[key] = min(best.get(key, rank), rank)
            order.setdefault(key, len(order))
    return sorted(scores.items(), key=lambda kv: (-kv[1], best[kv[0]], order[kv[0]]))
