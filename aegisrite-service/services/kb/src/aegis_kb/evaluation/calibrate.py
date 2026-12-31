"""Calibrate the relevance threshold from a golden set.

Without a reranker (the default on CPU-only servers) the service decides "is there enough evidence?"
by the dense similarity of the retrieved passages: at least ``min_relevant_passages`` of them must
reach ``min_dense_score``. The right bar depends on the embedding model and the corpus, so measure it:

* for every answerable question: the score of the passage that has to clear the bar
  (the k-th best, k = ``min_relevant_passages``);
* for every unanswerable question: the same.

A good threshold sits between the two groups. If they overlap, no threshold is perfect and the report
says how many answerable questions each candidate would wrongly refuse.
"""

from __future__ import annotations

import statistics
import uuid

from pydantic import BaseModel

from aegis_kb.domain import CallerContext, IncidentContext, SearchFilters, SearchRequest
from aegis_kb.evaluation.golden import GoldenSet
from aegis_kb.retrieval import Retriever


class Calibration(BaseModel):
    k: int
    answerable: list[float]
    unanswerable: list[float]
    suggested: float
    separable: bool
    refused_answerable_at_suggested: int
    accepted_unanswerable_at_suggested: int

    def summary(self) -> str:
        def stats(xs: list[float]) -> str:
            if not xs:
                return "none"
            return f"min {min(xs):.3f}  median {statistics.median(xs):.3f}  max {max(xs):.3f}"

        lines = [
            f"k = {self.k} (a question needs {self.k} passages at or above the bar)",
            f"answerable   ({len(self.answerable):>3}): {stats(self.answerable)}",
            f"unanswerable ({len(self.unanswerable):>3}): {stats(self.unanswerable)}",
            f"suggested AEGIS_KB_MIN_DENSE_SCORE = {self.suggested:.2f}"
            + (
                "  (the groups are cleanly separated)"
                if self.separable
                else "  (the groups OVERLAP: see below)"
            ),
            f"at {self.suggested:.2f}: {self.refused_answerable_at_suggested} answerable question(s) refused, "
            f"{self.accepted_unanswerable_at_suggested} unanswerable one(s) answered",
        ]
        return "\n".join(lines)


async def calibrate(
    retriever: Retriever,
    caller: CallerContext,
    product_id: uuid.UUID,
    golden: GoldenSet,
    *,
    k: int,
    top_k: int = 8,
) -> Calibration:
    async def kth_score(question: str, incident: IncidentContext | None, filters: SearchFilters) -> float:
        res = await retriever.search(
            caller,
            SearchRequest(
                product_id=product_id,
                query=question,
                incident=incident,
                filters=filters,
                top_k=top_k,
                include_low_relevance=True,
            ),
        )
        scores = sorted((p.dense_score or 0.0 for p in res.passages), reverse=True)
        return scores[k - 1] if len(scores) >= k else 0.0

    answerable = [
        await kth_score(q.question, q.incident, q.filters) for q in golden.questions if not q.unanswerable
    ]
    unanswerable = [
        await kth_score(q.question, q.incident, q.filters) for q in golden.questions if q.unanswerable
    ]

    top_unans = max(unanswerable, default=0.0)
    low_ans = min(answerable, default=1.0)
    separable = top_unans < low_ans
    # between the groups when they are separated; otherwise just above the unanswerable ceiling
    # (refusing the odd answerable question is safer than answering an unrelated one)
    suggested = round((top_unans + low_ans) / 2, 2) if separable else round(min(top_unans + 0.02, 0.99), 2)
    return Calibration(
        k=k,
        answerable=sorted(answerable),
        unanswerable=sorted(unanswerable),
        suggested=suggested,
        separable=separable,
        refused_answerable_at_suggested=sum(1 for s in answerable if s < suggested),
        accepted_unanswerable_at_suggested=sum(1 for s in unanswerable if s >= suggested),
    )
