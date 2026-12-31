"""Hybrid retrieval (TRD 10.3): scope -> rewrite -> dense + keyword -> RRF -> rerank -> assemble.

Safety properties:

* the product, the caller's ACL groups and the sensitivity ceiling are part of every query and
  are applied by the store *before* ranking, so content a caller may not see never reaches a
  reranker or a model on their behalf (TRD 10.4);
* if the caller has no product access or no groups, nothing is searched and the answer is
  "insufficient evidence" (fail closed);
* if the embedding model is down the search degrades to keyword-only; if the reranker is down it
  degrades to the fused order with a stricter fallback relevance test; both are reported in
  ``stats.degraded`` so the consumer can say so (BR-AI-09);
* if too few passages are relevant, the response says so instead of returning weak matches
  (TRD 10.3 step 7).
"""

from __future__ import annotations

import asyncio
import time
import uuid

from aegis_kb.audit import AuditEvent, AuditSink, Event, LogAuditSink
from aegis_kb.chunking.tokens import DEFAULT_COUNTER, TokenCounter
from aegis_kb.config import Settings
from aegis_kb.domain import (
    CallerContext,
    Passage,
    SearchProfile,
    SearchRequest,
    SearchResponse,
    SearchStats,
)
from aegis_kb.embedding import Embedder, EmbeddingError, Reranker, RerankError, encode_query
from aegis_kb.errors import DependencyUnavailable, PolicyDenied
from aegis_kb.observability import (
    DEGRADED,
    SEARCH_SECONDS,
    SEARCH_STAGE_SECONDS,
    SEARCHES,
    current_trace_id,
)
from aegis_kb.retrieval.fusion import reciprocal_rank_fusion
from aegis_kb.retrieval.rewrite import ProductVocabulary, QueryRewriter
from aegis_kb.vectorstore import Hit, SearchFilter, VectorStore


class Retriever:
    def __init__(
        self,
        settings: Settings,
        *,
        store: VectorStore,
        embedder: Embedder,
        reranker: Reranker | None = None,
        rewriter: QueryRewriter | None = None,
        vocabulary: ProductVocabulary | None = None,
        audit: AuditSink | None = None,
        counter: TokenCounter = DEFAULT_COUNTER,
    ) -> None:
        self._s = settings
        self._store = store
        self._embedder = embedder
        self._reranker = reranker if settings.rerank_enabled else None
        self._rewriter = rewriter or QueryRewriter()
        self._vocabulary = vocabulary
        self._audit = audit or LogAuditSink()
        self._counter = counter

    # ------------------------------------------------------------------ public

    async def search(self, caller: CallerContext, req: SearchRequest) -> SearchResponse:
        started = time.monotonic()
        timings: dict[str, float] = {}
        stats = SearchStats(embed_model=self._embedder.model)

        flt = self._scope(caller, req)
        if flt is None:
            self._audit.emit(
                Event(AuditEvent.SEARCH_DENIED, req.product_id, caller.subject, None, {"reason": "no_scope"})
            )
            SEARCHES.labels("denied").inc()
            return SearchResponse(
                passages=[], insufficient_evidence=True, stats=stats, trace_id=current_trace_id()
            )

        # The product's own vocabulary (decision G37), else the default.
        vocab = await self._vocabulary.get(req.product_id) if self._vocabulary else None
        rewritten = self._rewriter.rewrite(req.query, req.incident, vocabulary=vocab or None)

        # --- hybrid search (vector and keyword run concurrently) --------------------------------
        t = time.monotonic()
        dense_hits, sparse_hits = await self._hybrid(rewritten, flt, stats)
        timings["hybrid"] = _ms(t)
        stats.vector_hits, stats.keyword_hits = len(dense_hits), len(sparse_hits)

        # --- fuse ----------------------------------------------------------------------------------
        t = time.monotonic()
        by_id: dict[uuid.UUID, Hit] = {}
        dense_score: dict[uuid.UUID, float] = {}
        sources: dict[uuid.UUID, list[str]] = {}
        for h in dense_hits:
            by_id.setdefault(h.chunk_id, h)
            dense_score[h.chunk_id] = h.score
            sources.setdefault(h.chunk_id, []).append("vector")
        for h in sparse_hits:
            by_id.setdefault(h.chunk_id, h)
            sources.setdefault(h.chunk_id, []).append("keyword")
        fused = reciprocal_rank_fusion(
            [[h.chunk_id for h in dense_hits], [h.chunk_id for h in sparse_hits]], k=self._s.rrf_k
        )[: self._s.candidate_limit]
        stats.fused = len(fused)
        timings["fuse"] = _ms(t)

        # --- rerank -------------------------------------------------------------------------------
        t = time.monotonic()
        ordered, rerank_scores = await self._rerank(rewritten, [cid for cid, _ in fused], by_id, stats)
        timings["rerank"] = _ms(t)

        # --- select, assemble, judge relevance -------------------------------------------------
        top_k = req.top_k or (
            self._s.top_k_fix if req.profile is SearchProfile.FIX_SUGGESTION else self._s.top_k_ask
        )
        fused_score = dict(fused)
        candidates = self._cap_per_document(ordered, by_id)
        passages: list[Passage] = []
        for cid in candidates:
            if len(passages) >= top_k:
                break
            p = by_id[cid].payload
            passages.append(
                Passage(
                    citation_id="",
                    chunk_id=cid,
                    document_id=uuid.UUID(p["document_id"]),
                    external_ref=p.get("external_ref", ""),
                    title=p.get("title"),
                    url=p.get("url"),
                    version=p.get("version"),
                    doc_type=p["doc_type"],
                    heading_path=p.get("heading_path", ""),
                    content=p["content"],
                    token_count=int(p.get("token_count") or self._counter.count(p["content"])),
                    score=rerank_scores.get(cid, fused_score.get(cid, 0.0)),
                    dense_score=dense_score.get(cid),
                    rerank_score=rerank_scores.get(cid),
                    matched_by=sources.get(cid, []),
                )
            )
        relevant = [p for p in passages if self._is_relevant(p)]
        enough = len(relevant) >= self._s.min_relevant_passages
        if req.include_low_relevance:
            chosen = passages
        elif enough:
            chosen = relevant
        else:
            chosen = []  # not enough evidence: return nothing rather than weak matches
        chosen = self._budget(chosen, req.context_token_budget or self._s.context_token_budget)
        for i, passage in enumerate(chosen, start=1):
            passage.citation_id = f"c{i}"

        total = time.monotonic() - started
        stats.timings_ms = {**timings, "total": round(total * 1000, 1)}
        SEARCH_SECONDS.observe(total)
        for stage, ms in timings.items():
            SEARCH_STAGE_SECONDS.labels(stage).observe(ms / 1000)
        for d in stats.degraded:
            DEGRADED.labels(d).inc()
        SEARCHES.labels("ok" if enough else "insufficient").inc()
        return SearchResponse(
            passages=chosen, insufficient_evidence=not enough, stats=stats, trace_id=current_trace_id()
        )

    # ------------------------------------------------------------------ steps

    def _scope(self, caller: CallerContext, req: SearchRequest) -> SearchFilter | None:
        if req.product_id not in caller.product_ids or not caller.groups:
            return None
        f = req.filters
        try:
            return SearchFilter(
                product_ids=frozenset({req.product_id}),
                groups=caller.groups,
                max_sensitivity=caller.max_sensitivity,
                doc_types=frozenset(d.value for d in f.doc_types),
                component_ids=frozenset(f.component_ids),
                entity_ids=frozenset(f.entity_ids),
                updated_after=f.updated_after,
            )
        except PolicyDenied:
            return None

    async def _hybrid(self, text: str, flt: SearchFilter, stats: SearchStats) -> tuple[list[Hit], list[Hit]]:
        idx, vals = encode_query(text)

        async def dense() -> list[Hit]:
            vec = await self._embedder.embed_query(text)
            return await self._store.search_dense(
                vec, flt, self._s.retrieve_vector_top_k, self._s.hnsw_ef_search
            )

        async def sparse() -> list[Hit]:
            return await self._store.search_sparse(idx, vals, flt, self._s.retrieve_keyword_top_k)

        d_res, s_res = await asyncio.gather(dense(), sparse(), return_exceptions=True)
        if isinstance(s_res, BaseException):
            if not isinstance(s_res, DependencyUnavailable):
                raise s_res
            if isinstance(d_res, BaseException):
                raise s_res  # nothing left to search with
            stats.degraded.append("keyword_search_unavailable")
            s_res = []
        if isinstance(d_res, BaseException):
            if not isinstance(d_res, DependencyUnavailable):
                raise d_res
            stats.degraded.append(
                "embedding_unavailable" if isinstance(d_res, EmbeddingError) else "vector_search_unavailable"
            )
            d_res = []
        return d_res, s_res

    async def _rerank(
        self, query: str, ids_: list[uuid.UUID], by_id: dict[uuid.UUID, Hit], stats: SearchStats
    ) -> tuple[list[uuid.UUID], dict[uuid.UUID, float]]:
        if not ids_:
            return [], {}
        if self._reranker is None:
            return ids_, {}
        texts = [
            f"{by_id[i].payload.get('heading_path', '')}\n{by_id[i].payload['content']}".strip() for i in ids_
        ]
        try:
            scores = await self._reranker.rerank(query, texts)
        except RerankError:
            stats.degraded.append("reranker_unavailable")
            return ids_, {}
        stats.reranked = True
        scored = dict(zip(ids_, scores, strict=True))
        order = {cid: n for n, cid in enumerate(ids_)}  # fused rank breaks score ties
        return sorted(ids_, key=lambda c: (-scored[c], order[c])), scored

    def _cap_per_document(self, ordered: list[uuid.UUID], by_id: dict[uuid.UUID, Hit]) -> list[uuid.UUID]:
        counts: dict[str, int] = {}
        out: list[uuid.UUID] = []
        for cid in ordered:
            doc = by_id[cid].payload["document_id"]
            if counts.get(doc, 0) >= self._s.max_chunks_per_document:
                continue
            counts[doc] = counts.get(doc, 0) + 1
            out.append(cid)
        return out

    def _is_relevant(self, p: Passage) -> bool:
        if p.rerank_score is not None:
            return p.rerank_score >= self._s.min_rerank_score
        if p.dense_score is not None:  # reranker unavailable: the cosine similarity is the next best signal
            return p.dense_score >= self._s.min_dense_score
        # keyword-only with no reranker (both models down): there is nothing calibrated to judge
        # relevance with, so claim none. The caller sees `insufficient_evidence` and degrades (BR-AI-09).
        return False

    def _budget(self, passages: list[Passage], budget: int) -> list[Passage]:
        out: list[Passage] = []
        used = 0
        for p in passages:
            if out and used + p.token_count > budget:
                break
            out.append(p)
            used += p.token_count
        return out


def _ms(t: float) -> float:
    return round((time.monotonic() - t) * 1000, 1)


__all__ = ["Retriever"]
