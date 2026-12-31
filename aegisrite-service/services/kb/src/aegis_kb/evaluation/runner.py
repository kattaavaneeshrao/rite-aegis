"""Run a golden set against the live retriever and report the TRD 10.6 retrieval metrics.

Measured here: Recall@10, MRR@10, similar-fix hit rate (top 5), and refusal behaviour
(unanswerable questions should be refused, answerable ones should not). Faithfulness and
citation precision judge *generated answers*, so they belong to the AI agent's evaluation in
Langfuse, not to the retrieval service.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from pydantic import BaseModel

from aegis_kb.domain import CallerContext, SearchRequest, SimilarIncidentRequest
from aegis_kb.evaluation.golden import GoldenSet
from aegis_kb.evaluation.metrics import hit_at_k, recall_at_k, reciprocal_rank
from aegis_kb.retrieval import Retriever, SimilarIncidentMatcher


@dataclass(frozen=True)
class Gates:
    """Proposed release gates (TRD 10.6); the refusal gate is this service's own addition."""

    recall_at_10: float = 0.85
    mrr_at_10: float = 0.6
    similar_hit_at_5: float = 0.7
    unanswerable_refused: float = 0.9


class QuestionResult(BaseModel):
    id: str
    recall_at_10: float
    reciprocal_rank: float
    first_hit: str | None
    top: list[str]


class EvalReport(BaseModel):
    questions: int = 0
    recall_at_10: float | None = None
    mrr_at_10: float | None = None
    similar_cases: int = 0
    similar_hit_at_5: float | None = None
    unanswerable: int = 0
    unanswerable_refused: float | None = None
    answerable_refused: float | None = None  # lower is better: answers wrongly withheld
    misses: list[QuestionResult] = []
    similar_misses: list[str] = []
    embed_model: str = ""

    def failures(self, gates: Gates) -> list[str]:
        out = []
        checks = [
            ("recall@10", self.recall_at_10, gates.recall_at_10),
            ("MRR@10", self.mrr_at_10, gates.mrr_at_10),
            ("similar-fix hit@5", self.similar_hit_at_5, gates.similar_hit_at_5),
            ("unanswerable refused", self.unanswerable_refused, gates.unanswerable_refused),
        ]
        for name, value, gate in checks:
            if value is not None and value < gate:
                out.append(f"{name} {value:.3f} is below the gate {gate:.2f}")
        return out


@dataclass
class _Acc:
    recalls: list[float] = field(default_factory=list)
    rrs: list[float] = field(default_factory=list)


async def evaluate(
    retriever: Retriever,
    matcher: SimilarIncidentMatcher | None,
    caller: CallerContext,
    product_id: uuid.UUID,
    golden: GoldenSet,
    *,
    embed_model: str = "",
) -> EvalReport:
    report = EvalReport(embed_model=embed_model)
    acc = _Acc()
    answerable_refused = answerable = refused_unans = 0

    for q in golden.questions:
        base = {"product_id": product_id, "query": q.question, "incident": q.incident, "filters": q.filters}
        if q.unanswerable:
            report.unanswerable += 1
            res = await retriever.search(caller, SearchRequest(**base))
            refused_unans += int(res.insufficient_evidence)
            continue
        # ranking quality is measured on the raw ranking, independent of the refusal threshold
        ranked = await retriever.search(caller, SearchRequest(**base, top_k=10, include_low_relevance=True))
        refs = [p.external_ref for p in ranked.passages]
        relevant = set(q.relevant)
        r, rr = recall_at_k(refs, relevant, 10), reciprocal_rank(refs, relevant, 10)
        acc.recalls.append(r)
        acc.rrs.append(rr)
        if r < 1.0:
            first = next((p for p in refs if p in relevant), None)
            report.misses.append(
                QuestionResult(
                    id=q.id,
                    recall_at_10=r,
                    reciprocal_rank=rr,
                    first_hit=first,
                    top=list(dict.fromkeys(refs))[:5],
                )
            )
        # and the user-facing behaviour: an answerable question should not be refused
        answerable += 1
        normal = await retriever.search(caller, SearchRequest(**base))
        answerable_refused += int(normal.insufficient_evidence)

    report.questions = len(acc.recalls)
    if acc.recalls:
        report.recall_at_10 = round(sum(acc.recalls) / len(acc.recalls), 4)
        report.mrr_at_10 = round(sum(acc.rrs) / len(acc.rrs), 4)
        report.answerable_refused = round(answerable_refused / answerable, 4)
    if report.unanswerable:
        report.unanswerable_refused = round(refused_unans / report.unanswerable, 4)

    if matcher is not None and golden.similar:
        hits = 0
        for s in golden.similar:
            found = await matcher.find(
                caller,
                SimilarIncidentRequest(
                    product_id=product_id,
                    rule_id=s.rule_id,
                    log_template_id=s.log_template_id,
                    entity_id=s.entity_id,
                    component=s.component,
                    error_text=s.error_text,
                    limit=5,
                ),
            )
            if hit_at_k([f.external_ref for f in found], set(s.expected), 5):
                hits += 1
            else:
                report.similar_misses.append(s.id)
        report.similar_cases = len(golden.similar)
        report.similar_hit_at_5 = round(hits / len(golden.similar), 4)
    return report
