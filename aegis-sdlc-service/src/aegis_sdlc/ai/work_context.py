"""The Aegis work context of an item (incident, evidence, diagnosis, approved solution), read-only.

Aegis's `GET /api/v1/sdlc/work-context/{incident_id}` is read by `AegisWorkContextSource`; without a signing key
(local tests) the stages use `NoWorkContext` and rely on the ids, the acceptance check and the repository itself.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from aegis_sdlc.integrations.aegis.work_context import WorkContext as AegisWorkContext
from aegis_sdlc.integrations.aegis.work_context import WorkContextClient
from aegis_sdlc.pipeline.base import WorkItemSnapshot


@dataclass(frozen=True)
class WorkContext:
    """What Aegis knows about the problem. All of it is untrusted text (client-raised, log-derived)."""

    incident: str = ""
    evidence: list[str] = field(default_factory=list)
    diagnosis: str = ""
    approved_solution: str = ""

    def texts(self) -> list[str]:
        """Every text piece, for hint extraction."""
        return [t for t in (self.incident, *self.evidence, self.diagnosis, self.approved_solution) if t]


class WorkContextSource(Protocol):
    """Fetches the context of one work item; None when Aegis has none to give."""

    async def fetch(self, item: WorkItemSnapshot) -> WorkContext | None:
        """Read the context."""
        ...


class NoWorkContext:
    """Used until the Aegis endpoint exists."""

    async def fetch(self, item: WorkItemSnapshot) -> WorkContext | None:
        """There is none."""
        return None


def _text(context: AegisWorkContext) -> WorkContext:
    inc = context.incident
    incident = (
        f"{inc.key}: {inc.title}\nproduct {inc.product}, environment {inc.environment}, entity {inc.entity}, "
        f"rule {inc.rule_id}, priority {inc.priority}, status {inc.status}\n{inc.summary}"
    )
    diagnosis = ""
    if context.diagnosis is not None:
        d = context.diagnosis
        diagnosis = "\n".join(
            [f"Cause: {d.cause}", *(f"Step: {s}" for s in d.steps), *(f"Risk: {r}" for r in d.risks)]
        )
    return WorkContext(
        incident=incident,
        evidence=list(context.evidence),
        diagnosis=diagnosis,
        approved_solution=context.plan.code_change if context.plan is not None else "",
    )


class AegisWorkContextSource:
    """Reads the context from Aegis (`GET /api/v1/sdlc/work-context/{incident_id}`, signed)."""

    def __init__(self, client: WorkContextClient) -> None:
        self._client = client

    async def fetch(self, item: WorkItemSnapshot) -> WorkContext | None:
        """The incident's context as text sections.

        Raises:
            WorkContextError: Aegis could not give it (the stages go on without).
        """
        return _text(await self._client.fetch(item.incident_id))
