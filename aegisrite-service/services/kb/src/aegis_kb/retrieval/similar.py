"""Similar-incident matching (TRD 10.5, BR-COD-14).

Candidates are chosen by exact keys first (same rule, log template, entity, component), then the
redacted error text is embedded and matched against fix history. The final score combines the
two (default weights: keys 0.6, vector 0.4) and each result says *why* it matched.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from aegis_kb.config import Settings
from aegis_kb.domain import CallerContext, DocType, SimilarIncident, SimilarIncidentRequest
from aegis_kb.embedding import Embedder, EmbeddingError
from aegis_kb.errors import PolicyDenied
from aegis_kb.redaction import Redactor
from aegis_kb.vectorstore import Hit, SearchFilter, VectorStore

_CANDIDATE_LIMIT = 200
_VECTOR_LIMIT = 100


@dataclass
class _Candidate:
    document_id: uuid.UUID
    payload: dict[str, Any]
    key_matches: list[str] = field(default_factory=list)
    vector_score: float = 0.0


class SimilarIncidentMatcher:
    def __init__(
        self, settings: Settings, *, store: VectorStore, embedder: Embedder, redactor: Redactor | None = None
    ) -> None:
        self._s = settings
        self._store = store
        self._embedder = embedder
        self._redactor = redactor or Redactor()

    async def find(self, caller: CallerContext, req: SimilarIncidentRequest) -> list[SimilarIncident]:
        if req.product_id not in caller.product_ids or not caller.groups:
            return []
        keys = self._keys(req)
        try:
            base: dict[str, Any] = {
                "product_ids": frozenset({req.product_id}),
                "groups": caller.groups,
                "max_sensitivity": caller.max_sensitivity,
                "doc_types": frozenset({DocType.FIX.value}),
            }
            candidates: dict[uuid.UUID, _Candidate] = {}

            if keys:
                flt = SearchFilter(**base, extra_any=tuple((k, v) for k, v, _ in keys))
                for hit in await self._store.find(flt, _CANDIDATE_LIMIT):
                    self._add(candidates, hit, keys)

            degraded = False
            if req.error_text and req.error_text.strip():
                text = self._redactor.redact_text(
                    req.error_text
                )  # the caller's text is redacted before embedding
                try:
                    vec = await self._embedder.embed_query(text)
                    vflt = SearchFilter(**base)
                    for hit in await self._store.search_dense(
                        vec, vflt, _VECTOR_LIMIT, self._s.hnsw_ef_search
                    ):
                        c = self._add(candidates, hit, keys)
                        c.vector_score = max(c.vector_score, max(0.0, hit.score))
                except EmbeddingError:
                    degraded = True  # key matches alone still answer
        except PolicyDenied:
            return []

        results = [self._score(c, keys, bool(req.error_text) and not degraded) for c in candidates.values()]
        results = [r for r in results if r.key_score > 0 or r.vector_score >= self._s.min_dense_score]
        results.sort(key=lambda r: (-r.score, r.external_ref))
        return results[: req.limit]

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _keys(req: SimilarIncidentRequest) -> list[tuple[str, str, str]]:
        """(payload key, value, human reason) for every key the incident provides."""
        out = []
        if req.rule_id:
            out.append(("rule_id", req.rule_id, f"same rule {req.rule_id}"))
        if req.log_template_id:
            out.append(("log_template_id", req.log_template_id, f"same log template {req.log_template_id}"))
        if req.entity_id:
            out.append(("entity_id", req.entity_id, f"same entity {req.entity_id}"))
        if req.component:
            out.append(("component", req.component, f"same component {req.component}"))
        return out

    @staticmethod
    def _add(
        candidates: dict[uuid.UUID, _Candidate], hit: Hit, keys: list[tuple[str, str, str]]
    ) -> _Candidate:
        doc_id = uuid.UUID(hit.payload["document_id"])
        c = candidates.get(doc_id)
        if c is None:
            extra = hit.payload.get("extra") or {}
            c = _Candidate(doc_id, hit.payload, [reason for k, v, reason in keys if extra.get(k) == v])
            candidates[doc_id] = c
        return c

    def _score(self, c: _Candidate, keys: list[tuple[str, str, str]], used_vector: bool) -> SimilarIncident:
        key_score = len(c.key_matches) / len(keys) if keys else 0.0
        reasons = list(c.key_matches)
        if used_vector and c.vector_score > 0:
            reasons.append(f"similar error text ({c.vector_score:.2f})")
        p = c.payload
        extra = p.get("extra") or {}
        score = self._s.similar_key_weight * key_score + self._s.similar_vector_weight * c.vector_score
        return SimilarIncident(
            document_id=c.document_id,
            external_ref=p.get("external_ref", ""),
            title=p.get("title"),
            url=p.get("url"),
            score=round(score, 4),
            key_score=round(key_score, 4),
            vector_score=round(c.vector_score, 4),
            reasons=reasons,
            summary=p["content"][:400],
            resolution_type=extra.get("resolution_type"),
            verification_outcome=extra.get("verification_outcome"),
        )
