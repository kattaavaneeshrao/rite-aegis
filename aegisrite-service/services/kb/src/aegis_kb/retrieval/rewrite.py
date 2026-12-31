"""Query rewriting (TRD 10.3 step 2): expand with incident context and product vocabulary.

Deliberately model-free for incident-driven retrieval: the incident already carries the strongest
keys (rule, entity, component, error template), so we only append them, plus the product's
synonyms for terms it uses (e.g. "BIP" -> "BI Publisher").

Each product has its own vocabulary (Aegis decision G37: many applications): `aegis-kb load-pack`
stores the pack's terms on that product's sources (`config["vocabulary"]`), and
`ProductVocabulary` reads them back for the product being searched. A vocabulary file in the
settings, if any, is only the fallback for a product without one.
"""

from __future__ import annotations

import re
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import yaml

from aegis_kb.domain import IncidentContext

if TYPE_CHECKING:
    from aegis_kb.db.repo import MetadataRepo

_PLACEHOLDER = re.compile(r"<\*>|<[A-Z_]+>|\{\w*\}")
_MAX_CHARS = 2_000


class QueryRewriter:
    def __init__(self, vocabulary: dict[str, list[str]] | None = None) -> None:
        # lower-cased trigger -> synonyms to append when the trigger appears as a whole word
        self._vocab = _normalise(vocabulary or {})

    def rewrite(
        self,
        query: str,
        incident: IncidentContext | None = None,
        vocabulary: dict[str, list[str]] | None = None,
    ) -> str:
        """`vocabulary`, when given, is the product's own and replaces the default."""
        vocab = _normalise(vocabulary) if vocabulary else self._vocab
        parts = [query.strip()]
        if incident is not None:
            for value in (incident.rule_id, incident.component, incident.entity_id, incident.log_template_id):
                if value:
                    parts.append(value)
            if incident.error_template:
                parts.append(_PLACEHOLDER.sub(" ", incident.error_template))
        lowered = " ".join(parts).lower()
        for trigger, synonyms in vocab.items():
            if re.search(rf"(?<!\w){re.escape(trigger)}(?!\w)", lowered):
                parts.extend(s for s in synonyms if s.lower() not in lowered)
        return re.sub(r"\s+", " ", " ".join(parts)).strip()[:_MAX_CHARS]


def _normalise(vocabulary: dict[str, list[str]]) -> dict[str, list[str]]:
    return {k.lower(): [s for s in v if s] for k, v in vocabulary.items()}


class ProductVocabulary:
    """Each product's vocabulary, from its sources' config, cached for `ttl_seconds`."""

    def __init__(
        self,
        repo: MetadataRepo,
        *,
        ttl_seconds: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._repo = repo
        self._ttl = ttl_seconds
        self._clock = clock
        self._cache: dict[uuid.UUID, tuple[float, dict[str, list[str]]]] = {}

    async def get(self, product_id: uuid.UUID) -> dict[str, list[str]]:
        hit = self._cache.get(product_id)
        if hit is not None and self._clock() - hit[0] < self._ttl:
            return hit[1]
        merged: dict[str, list[str]] = {}
        for source in await self._repo.list_sources(product_id):
            terms = (source.config or {}).get("vocabulary") or {}
            if isinstance(terms, dict):
                for term, synonyms in terms.items():
                    values = synonyms if isinstance(synonyms, list) else [synonyms]
                    merged.setdefault(str(term), [])
                    merged[str(term)] += [str(s) for s in values if str(s) not in merged[str(term)]]
        self._cache[product_id] = (self._clock(), merged)
        return merged


def load_vocabulary(path: Path) -> dict[str, list[str]]:
    """YAML file: `terms: {bip: ["BI Publisher"], ...}`. A missing file means no vocabulary."""
    if not path.is_file():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    terms = data.get("terms", {}) if isinstance(data, dict) else {}
    return {str(k): [str(s) for s in (v if isinstance(v, list) else [v])] for k, v in terms.items()}
