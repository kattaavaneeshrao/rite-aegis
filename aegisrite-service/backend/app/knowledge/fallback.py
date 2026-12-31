"""Answers without the knowledge base (story 18, decision G11).

When kb is slow or down, the agent's tools still answer:
- `CatalogSearch` reads the fault catalog files the backend image carries (the same files the
  pack sync and kb load) and ranks them by the rule, the component and shared words. For the
  rule a line matched it adds that fault's runbook section and its past fixes from the pack
  (story 20), so a known fault has more than one passage to cite;
- `past_incidents_from_database` reads Aegis's own incidents and their fix history;
- `past_fixes_from_pack` reads the pack's past fixes, seeded from the error document until
  real history arrives (story 20), for the rule.
"""

import json
import re
import uuid
from dataclasses import replace
from functools import lru_cache
from pathlib import Path
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.knowledge.types import CATALOG, DATABASE, Passage, PastIncident
from app.models.fix_history import FixHistory
from app.models.incident import Incident
from app.services.packs import KNOWLEDGE_PACKS_DIR

_WORD = re.compile(r"[a-z0-9_]{3,}")
_COMMON = frozenset(
    [
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "was",
        "were",
        "has",
        "have",
        "not",
        "are",
        "but",
        "its",
        "error",
        "failed",
        "failure",
        "due",
        "table",
        "following",
        "while",
        "into",
        "when",
        "then",
        "there",
        "their",
        "been",
        "being",
    ]
)
MIN_SCORE = 0.2
# The matched rule's own runbook section and past fixes rank just after its catalog entry.
RUNBOOK_SCORE = 0.95
FIX_SCORE = 0.9
FIXES_PER_RULE = 2


def _fold(word: str) -> str:
    """Plurals count as their singular: "duplicates" finds "duplicate"."""
    return word[:-1] if len(word) > 4 and word.endswith("s") and not word.endswith("ss") else word


def words(text: str) -> set[str]:
    """The words of a text that can say what it is about (plurals folded, filler left out)."""
    return {w for w in map(_fold, _WORD.findall(text.lower())) if w not in _COMMON}


@lru_cache(maxsize=8)
def _faults(product: str) -> tuple[dict[str, Any], ...]:
    directory = KNOWLEDGE_PACKS_DIR / product.lower() / "knowledge" / "catalog" / "faults"
    return tuple(_read(path) for path in sorted(Path(directory).glob("*.json")))


@lru_cache(maxsize=8)
def _runbook_sections(product: str) -> tuple[tuple[str, str, str, str], ...]:
    """(rule code, runbook file, heading, text) for each "## F01 ..." section of the runbooks."""
    directory = KNOWLEDGE_PACKS_DIR / product.lower() / "knowledge" / "runbooks"
    sections: list[tuple[str, str, str, str]] = []
    for path in sorted(Path(directory).glob("*.md")):
        heading: str | None = None
        body: list[str] = []
        for line in [*path.read_text(encoding="utf-8").splitlines(), "## end"]:
            if line.startswith("## "):
                if heading:
                    text = " ".join(" ".join(body).split())
                    sections.append((heading.split()[0], path.name, heading, text))
                heading, body = line[3:].strip(), []
            elif heading:
                body.append(line)
    return tuple(sections)


@lru_cache(maxsize=8)
def _fixes(product: str) -> tuple[dict[str, Any], ...]:
    directory = KNOWLEDGE_PACKS_DIR / product.lower() / "knowledge" / "fixes"
    return tuple(_read(path) for path in sorted(Path(directory).glob("*.json")))


def _read(path: Path) -> dict[str, Any]:
    item: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return item


def catalog_fix(product: str, code: str) -> str | None:
    """A catalog fault's usual fix, from the catalog files (for the fallback's solution)."""
    for item in _faults(product):
        if item.get("item_id") == code and item.get("usual_fix"):
            return str(item["usual_fix"])
    return None


class CatalogSearch:
    def __init__(self, faults: list[dict[str, Any]] | None = None) -> None:
        self._given = faults

    def faults(self, product: str) -> tuple[dict[str, Any], ...]:
        return tuple(self._given) if self._given is not None else _faults(product)

    def _rule_extras(self, product: str, rule_code: str) -> list[tuple[float, Passage]]:
        """The rule's runbook section and past fixes, from the pack's files."""
        if self._given is not None:
            return []
        extras = [
            (
                RUNBOOK_SCORE,
                Passage("", CATALOG, "runbook", f"{name}#{code}", heading, text, RUNBOOK_SCORE),
            )
            for code, name, heading, text in _runbook_sections(product)
            if code == rule_code
        ]
        fixes = [fix for fix in _fixes(product) if fix.get("rule_id") == rule_code]
        for fix in fixes[:FIXES_PER_RULE]:
            content = " ".join(
                part
                for part in (
                    f"Error: {fix['error_text']}" if fix.get("error_text") else "",
                    f"Root cause: {fix.get('root_cause', '')}",
                    f"Resolution: {fix.get('resolution', '')}",
                )
                if part
            )
            extras.append(
                (
                    FIX_SCORE,
                    Passage("", CATALOG, "fix", f"fix:{fix['fix_id']}", fix.get("title"), content),
                )
            )
        return extras

    def search(
        self,
        product: str,
        query: str,
        *,
        rule_code: str | None = None,
        component: str | None = None,
        limit: int = 5,
    ) -> list[Passage]:
        asked = words(query)
        ranked: list[tuple[float, dict[str, Any]]] = []
        for item in self.faults(product):
            text = " ".join(
                str(item.get(k) or "") for k in ("title", "description", "usual_fix", "component")
            )
            if rule_code and item.get("item_id") == rule_code:
                score = 1.0
            else:
                shared = asked & words(text)
                # One word in common is chance; two (or the whole of a one-word question) isn't.
                enough = len(shared) >= min(2, len(asked))
                score = len(shared) / len(asked) if asked and enough else 0.0
                if component and component.lower() in str(item.get("component", "")).lower():
                    score += 0.2
            if score >= MIN_SCORE:
                ranked.append((min(score, 1.0), item))
        passages = [
            (
                min(score, 1.0),
                Passage(
                    citation_id="",
                    source=CATALOG,
                    kind="catalog",
                    ref=str(item.get("item_id")),
                    title=item.get("title"),
                    content=" ".join(
                        part
                        for part in (
                            f"{item.get('title')}.",
                            str(item.get("description") or ""),
                            f"Usual fix: {item['usual_fix']}" if item.get("usual_fix") else "",
                            f"(source: {item['source']})" if item.get("source") else "",
                        )
                        if part
                    ),
                ),
            )
            for score, item in ranked
        ]
        if rule_code:
            passages += self._rule_extras(product, rule_code)
        # Sorted is stable: at equal scores catalog entries keep their order before the extras.
        passages.sort(key=lambda pair: (-pair[0], pair[1].kind != "catalog", pair[1].ref))
        return [
            replace(passage, citation_id=f"c{n}", score=round(score, 3))
            for n, (score, passage) in enumerate(passages[:limit], start=1)
        ]


async def past_incidents_from_database(
    session: AsyncSession,
    product_id: uuid.UUID,
    *,
    rule_code: str | None = None,
    entity: str | None = None,
    exclude: uuid.UUID | None = None,
    limit: int = 5,
) -> list[PastIncident]:
    """The latest incidents of the same rule or on the same entity, with how each ended and
    why it matched (story 24). `exclude` leaves out the incident being looked at."""
    conditions = []
    if rule_code:
        conditions.append(Incident.rule_id == rule_code)
    if entity:
        conditions.append(Incident.entity == entity)
    if not conditions:
        return []
    query = (
        select(Incident, FixHistory)
        .outerjoin(FixHistory, FixHistory.incident_id == Incident.id)
        .where(Incident.product_id == product_id, or_(*conditions))
    )
    if exclude is not None:
        query = query.where(Incident.id != exclude)
    rows = await session.execute(query.order_by(Incident.last_seen_at.desc()).limit(limit))
    found: list[PastIncident] = []
    for incident, fix in rows:
        reasons = [
            *([f"same rule {rule_code}"] if rule_code and incident.rule_id == rule_code else []),
            *([f"same table {entity}"] if entity and incident.entity == entity else []),
        ]
        found.append(
            PastIncident(
                ref=incident.incident_key,
                title=incident.title,
                summary=incident.summary,
                source=DATABASE,
                # Both keys matching beats one, as kb's key score does.
                score=round(len(reasons) / max(len(conditions), 1), 3),
                resolution_type=fix.resolution_type if fix else None,
                outcome=fix.outcome if fix else incident.outcome,
                root_cause=fix.root_cause if fix else None,
                action_code=fix.action_code if fix else None,
                reasons=reasons,
                incident_id=str(incident.id),
                environment=incident.environment,
                last_seen_at=incident.last_seen_at.isoformat(),
            )
        )
    return found


@lru_cache(maxsize=8)
def _pack_fixes(product: str) -> tuple[dict[str, Any], ...]:
    directory = KNOWLEDGE_PACKS_DIR / product.lower() / "knowledge" / "fixes"
    return tuple(_read(path) for path in sorted(Path(directory).glob("*.json")))


def past_fixes_from_pack(product: str, rule_code: str | None, limit: int = 5) -> list[PastIncident]:
    """The pack's past fixes for the rule, when kb can't answer (stories 20 and 24)."""
    if not rule_code:
        return []
    return [
        PastIncident(
            ref=f"fix:{fix['fix_id']}",
            title=fix.get("title"),
            summary=str(fix.get("resolution", ""))[:400],
            source=CATALOG,
            # Below a recorded incident of the same rule (0.5): an example isn't history.
            score=0.4,
            resolution_type=fix.get("resolution_type"),
            outcome=fix.get("verification_outcome"),
            root_cause=fix.get("root_cause"),
            reasons=[f"same rule {rule_code}"],
            seeded=bool(fix.get("seeded")),
        )
        for fix in _pack_fixes(product)
        if fix.get("rule_id") == rule_code
    ][:limit]
