"""What the knowledge tools return (story 18, decision G11).

Plain dataclasses, so a Core activity can return them unchanged.
"""

from dataclasses import dataclass, field

KNOWLEDGE_BASE = "knowledge_base"
CATALOG = "catalog"  # the fault catalog files in the backend image
DATABASE = "database"  # Aegis's own incidents and fix history
KB_UNAVAILABLE = "knowledge base unavailable"


@dataclass(frozen=True)
class Passage:
    citation_id: str  # "c1", "c2", ... stable inside one answer
    source: str  # knowledge_base or catalog
    kind: str  # catalog, runbook, fix, incident, ...
    ref: str  # the catalog item (F03) or the kb document it came from
    title: str | None
    content: str
    score: float | None = None
    # Where it sits in its document ("RiteSync fault runbook > F03 Invalid BIPSessionToken"):
    # a runbook's sections share one reference, so this says which fault a passage is about.
    heading: str | None = None


@dataclass(frozen=True)
class Knowledge:
    """Catalog entries and runbook passages for a candidate."""

    passages: list[Passage] = field(default_factory=list)
    source: str = KNOWLEDGE_BASE
    # Set when kb didn't answer, so the decision can say so (G11).
    note: str | None = None


@dataclass(frozen=True)
class PastIncident:
    ref: str  # an incident key, or a kb document reference
    title: str | None
    summary: str
    source: str  # knowledge_base or database
    score: float | None = None
    resolution_type: str | None = None
    outcome: str | None = None
    root_cause: str | None = None
    action_code: str | None = None
    # Story 24: why it matched (same rule, same table, similar error text), where its record
    # is (an Aegis incident's id, or a kb document's url), and whether it was seeded from
    # the error document rather than recorded (story 20).
    reasons: list[str] = field(default_factory=list)
    incident_id: str | None = None
    url: str | None = None
    seeded: bool = False
    # An Aegis incident's environment and when it was last seen (ISO 8601), for the panel.
    environment: str | None = None
    last_seen_at: str | None = None


@dataclass(frozen=True)
class PastIncidents:
    incidents: list[PastIncident] = field(default_factory=list)
    note: str | None = None
