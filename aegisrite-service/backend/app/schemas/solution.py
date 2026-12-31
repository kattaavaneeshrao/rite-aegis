import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.common import Reason


class ScopeBox(BaseModel):
    """A System Map box the incident touches: its own (`origin`) or one linked to it."""

    box_id: str
    name: str
    kind: str
    relation: str


class RelatedIncident(BaseModel):
    incident_id: str
    title: str
    status: str
    component: str | None = None
    reason: str


class SuggestedMerge(BaseModel):
    """Shown to people on the incident page; never applied automatically."""

    incident_id: str
    reason: str


class SolutionScope(BaseModel):
    """What the incident touches, worked out by code with no model (Aegis v2 B3)."""

    affected_boxes: list[ScopeBox] = Field(default_factory=list)
    related_incidents: list[RelatedIncident] = Field(default_factory=list)
    suggested_merge: SuggestedMerge | None = None


class SolutionRead(BaseModel):
    """One draft of an incident's suggested solution (story 22, decision G24)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    incident_id: uuid.UUID
    version: int
    # agent: drafted and validated; catalog: the fault's workaround, the AI explanation being
    # unavailable (G27); unavailable: no known fix.
    source: Literal["agent", "catalog", "unavailable"]
    cause: str
    steps: list[str]
    risks: list[str]
    confidence: float | None
    citations: list[dict[str, Any]]
    recommended_plan: list[dict[str, Any]]
    validation: list[dict[str, Any]]
    thin_evidence: bool
    # Failed validation twice: listed for the audit, never the one shown (AC8).
    rejected: bool
    note: str | None
    path: str
    # The investigation path's timeline, likely causes and tool steps (story 23).
    investigation: dict[str, Any] | None = None
    # Aegis v2 B3: affected boxes, related open incidents, a suggested merge. Null on drafts from
    # before B3. `diagnose_timed_out`: Planning went ahead before this diagnosis was ready.
    scope: SolutionScope | None = None
    diagnose_timed_out: bool = False
    model: str | None
    latency_ms: int
    created_at: datetime


class ProposeSolutionIn(BaseModel):
    """Ask for the shown solution's recommended plan (a person's request, so a reason)."""

    version: int = Field(..., ge=1)
    reason: Reason


class ProposeSolutionAccepted(BaseModel):
    incident_id: uuid.UUID
    version: int
    status: Literal["proposing"]


class SimilarIncidentRead(BaseModel):
    """A past incident like this one, with why it matched (story 24)."""

    ref: str
    title: str | None
    summary: str
    # knowledge_base, database (Aegis's own incidents) or catalog (the pack's past fixes).
    source: str
    score: float | None
    reasons: list[str]
    outcome: str | None
    root_cause: str | None
    action_code: str | None
    # Aegis's own incident: its id, for a link to it. A kb document: its url, if it has one.
    incident_id: uuid.UUID | None
    url: str | None
    # Seeded from the error document, not a recorded incident (story 20).
    seeded: bool
    # An Aegis incident's environment and when it was last seen.
    environment: str | None = None
    last_seen_at: datetime | None = None


class SimilarIncidentsRead(BaseModel):
    # Earlier incidents from Aegis's own history, never the knowledge base's examples.
    incidents: list[SimilarIncidentRead]
    note: str | None


class SolutionFeedbackIn(BaseModel):
    """Accept, Edit or Reject on a solution version (G32). An edit needs the person's text."""

    version: int = Field(..., ge=1)
    verdict: Literal["accept", "edit", "reject"]
    edited_text: str | None = Field(default=None, max_length=8000)
    note: str | None = Field(default=None, max_length=1000)
    # What it should have recommended, when the person says: action codes, in order.
    expected_plan: list[str] | None = Field(default=None, max_length=6)


class SolutionFeedbackRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    incident_id: uuid.UUID
    version: int
    verdict: Literal["accept", "edit", "reject"]
    edited_text: str | None
    note: str | None
    expected_plan: list[str] | None
    given_by: str
    given_at: datetime


class ChatMessageIn(BaseModel):
    """A person's message to the agent about the incident (story 27a). It is redacted first."""

    text: str = Field(..., min_length=1, max_length=2000)


class SolutionMessageRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    incident_id: uuid.UUID
    seq: int
    role: Literal["person", "agent"]
    text: str
    tool_calls: list[dict[str, Any]]
    # The solution version the conversation led to, once it did.
    solution_version: int | None
    given_by: str
    created_at: datetime
