"""What a solution rests on, gathered by code before the model is asked (story 22, G21).

- the incident, its evidence lines and the Detection decision's first answer;
- the fault's plan, filled from the incident as the planning agent proposes it (story 21);
- the actions the solution may recommend (G26): a known fault's own plan; for an unknown
  anomaly, the product's enabled catalog actions that can be filled from the incident alone
  (its table), recommended only for a person to approve (story 23);
- the knowledge tools: kb passages (runbooks, catalog, past fixes) and similar past incidents,
  with the catalog files and Postgres when kb is slow or down (story 18).
"""

import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.integrations.db_monitor import is_database_text
from app.knowledge import KnowledgeService
from app.knowledge.fallback import catalog_fix
from app.knowledge.relevance import Subject, narrow, narrow_past
from app.knowledge.types import Knowledge, PastIncidents
from app.models.incident import Incident
from app.repositories.catalog_repo import CatalogRepository
from app.services.plans import (
    PlanError,
    PlanStep,
    describe,
    evidence_lines,
    plan_templates,
    resolve_plan,
)
from app.services.platform_rules import STORM, UNCLASSIFIED
from app.solution.scope import compute_scope

logger = logging.getLogger(__name__)

# How many evidence lines go into the search query and the prompt.
QUERY_LINES = 5
PROMPT_LINES = 40


def natural(ids: Iterable[str]) -> list[str]:
    """Ids in reading order: c1, c2, ... c10 (not c1, c10, c2)."""
    return sorted(ids, key=lambda i: (i[:1], int(i[1:]) if i[1:].isdigit() else 0, i))


@dataclass
class SolutionContext:
    incident_id: uuid.UUID
    product: str
    environment: str
    rule: str
    entity: str
    title: str
    summary: str
    priority: str
    classification: str | None
    known_fault: bool
    evidence: list[str]
    plan: list[dict[str, Any]]
    allowed: list[str]
    catalog_fix: str | None
    # The Detection decision's first answer (G24), shown until this one is ready.
    first_answer: dict[str, Any] | None
    knowledge: Knowledge = field(default_factory=Knowledge)
    past: PastIncidents = field(default_factory=PastIncidents)
    plan_problem: str | None = None
    # Story 23: what the investigation loop's tools need, and what it may recommend for an
    # unknown anomaly (each a described step: code, name, parameters, preview).
    incident_key: str = ""
    component: str | None = None
    first_seen: datetime | None = None
    options: list[dict[str, Any]] = field(default_factory=list)
    # Lines the loop read beyond the evidence (the log window), as "[w1] ..." ids.
    window: list[str] = field(default_factory=list)
    # Aegis v2 B3: the incident's environment (for the map and probe tools), and its scope,
    # worked out by code (app.solution.scope), shown to the model as facts.
    environment_id: uuid.UUID | None = None
    scope: dict[str, Any] | None = None
    # Aegis v2 B6: the fix Verify found did not work, so Diagnose looks again knowing it
    # ({attempt, action_code, window_seconds, failed_checks}); empty on the first diagnosis.
    failed_attempt: dict[str, Any] = field(default_factory=dict)

    def subject(self, asked: str = "") -> Subject:
        """What the incident is about, for telling relevant knowledge from the rest: its rule
        (when known), its table, and its evidence, summary and anything asked about it."""
        text = "\n".join([*self.evidence, self.summary, asked])
        return Subject(text=text, rule=self.rule if self.known_fault else None, entity=self.entity)

    @property
    def citation_ids(self) -> set[str]:
        return {p.citation_id for p in self.knowledge.passages}

    @property
    def line_ids(self) -> set[str]:
        """The ids a likely cause may point at: e1.. for evidence, w1.. for the log window
        (none until a window was read)."""
        return {f"e{n}" for n in range(1, len(self.evidence) + 1)} | {
            f"w{n}" for n in range(1, len(self.window) + 1)
        }

    def facts(self, *, lines: bool = True) -> dict[str, Any]:
        """The incident as the model sees it, built by code. Text read from the product goes as
        quoted data instead: the evidence lines, and the summary, which carries the last log
        line or the error template (review S3-05). The entity is an identifier
        (ENTITY_PATTERN), and the title is the rule's name on it. `line_ids` is the allowed set
        for a likely cause's evidence (`lines=False` where the lines carry no ids)."""
        facts: dict[str, Any] = {
            "rule": self.rule,
            "known_fault": self.known_fault,
            "entity": self.entity,
            "title": self.title,
            "priority": self.priority,
            "classification": self.classification,
            "plan": [step["code"] for step in self.plan],
            "allowed_actions": self.allowed,
            "citation_ids": sorted(self.citation_ids),
        }
        if lines:
            facts["line_ids"] = natural(self.line_ids)
        if self.scope:
            facts["scope"] = {
                "affected_boxes": [
                    f"{b['name']} ({b['kind']}, {b['relation']})"
                    for b in self.scope.get("affected_boxes", [])
                ],
                "related_open_incidents": [
                    f"{i['title']} ({i['status']}; {i['reason']})"
                    for i in self.scope.get("related_incidents", [])
                ],
            }
        if self.failed_attempt:
            facts["previous_fix_did_not_work"] = True
        if self.entity.startswith("map-"):
            box = self.entity.removeprefix("map-")
            if is_database_text(self.summary):
                facts["raised_by"] = (
                    f"Aegis's own check of the database box {box} (how long it takes to answer "
                    "against its usual, and how many of its connections are in use), "
                    "not a line in the product's logs"
                )
            else:
                facts["raised_by"] = (
                    "Aegis's own check of the System Map box "
                    f"{box} (its web address or its log feed), "
                    "not a line in the product's logs"
                )
        return facts


async def gather_context(
    session_factory: async_sessionmaker[AsyncSession],
    knowledge: KnowledgeService,
    incident_id: uuid.UUID,
    failed_attempt: dict[str, Any] | None = None,
) -> SolutionContext | None:
    async with session_factory() as session:
        incident = await session.get(Incident, incident_id)
        if incident is None:
            return None
        catalog = CatalogRepository(session)
        rule = await catalog.get_rule(incident.product_id, incident.rule_id)
        plan: list[dict[str, Any]] = []
        problem: str | None = None
        if rule is not None and plan_templates(rule):
            try:
                for step in resolve_plan(rule, incident):
                    action = await catalog.get_action(incident.product_id, step.code)
                    if action is None:
                        raise PlanError("no_mapped_action", f"{step.code} isn't in the catalog")
                    plan.append(describe(step, action))
            except PlanError as exc:
                plan, problem = [], str(exc)
        lines = evidence_lines(incident)
        pack = incident.diagnostic_pack or {}
        known = incident.rule_id not in (UNCLASSIFIED, STORM)
        own_key = incident.incident_key
        options: list[dict[str, Any]] = []
        if not known:
            # Tier `investigate`: anything recommended is for a person to approve; only what
            # can be filled from the incident's table is offered.
            for action in await catalog.list_actions(incident.product):
                needed = set(action.parameters_schema.get("required", []))
                if action.enabled and needed <= {"table"}:
                    step = PlanStep(action.code, {"table": incident.entity} if needed else {})
                    options.append({**describe(step, action), "needs_approval": True})
        try:
            scope: dict[str, Any] | None = await compute_scope(session, incident)
        except Exception:  # the scope is an extra; the diagnosis never waits on it failing
            logger.exception("Scope of incident %s could not be worked out", incident.id)
            scope = None
        context = SolutionContext(
            incident_id=incident.id,
            product=incident.product,
            environment=incident.environment,
            rule=incident.rule_id,
            entity=incident.entity,
            title=incident.title,
            summary=incident.summary,
            priority=incident.priority,
            classification=incident.classification,
            known_fault=known,
            evidence=lines[-PROMPT_LINES:],
            plan=plan,
            allowed=[step["code"] for step in (plan if known else options)],
            catalog_fix=catalog_fix(incident.product, incident.rule_id) if known else None,
            first_answer=pack.get("solution") if isinstance(pack.get("solution"), dict) else None,
            plan_problem=problem,
            incident_key=own_key,
            first_seen=incident.first_seen_at,
            options=options,
            environment_id=incident.environment_id,
            scope=scope,
            failed_attempt=dict(failed_attempt or {}),
        )
    query = "\n".join(lines[-QUERY_LINES:]) or f"{context.title}. {context.summary}"
    found = pack.get("evidence")
    evidence: list[Any] = found if isinstance(found, list) else []
    component = next(
        (str(e["component"]) for e in evidence if isinstance(e, dict) and e.get("component")),
        None,
    )
    context.component = component
    context.knowledge = await knowledge.search_rules(
        context.product,
        query,
        rule_code=context.rule if known else None,
        entity=context.entity,
        component=component,
    )
    past = await knowledge.past_incidents(
        context.product,
        rule_code=context.rule if known else None,
        entity=context.entity,
        component=component,
        error_text=query,
    )
    # Postgres lists this incident among those of its rule and entity; it isn't a past one.
    context.past = PastIncidents(
        incidents=[i for i in past.incidents if i.ref != own_key], note=past.note
    )
    # What the knowledge base returns is ranked by meaning, so it always returns something;
    # keep only what is about this incident (app.knowledge.relevance).
    subject = context.subject()
    context.knowledge = narrow(context.knowledge, subject)
    context.past = narrow_past(context.past, subject)
    return context
