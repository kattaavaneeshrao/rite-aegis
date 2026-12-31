"""The Detect agent (story 12; decisions G12, G18, G19).

A fixed path with one model decision (G12), so it fits the 30 s budget and can't wander:

1. **Context**, gathered by code: the candidate and its evidence lines; the catalog and runbook
   passages and past incidents from the knowledge tools (story 18; the catalog files and Postgres
   when kb is slow or down); the component's normal error rate; and the product's enabled rules.
   There is no change source yet, and the prompt says so, so the model never invents one.
2. **Decide**: one structured call through the LLM gateway. The log lines, passages and past
   incidents go in as quoted data, never as instructions.
3. **Validate**: the named rule exists and is enabled; every evidence id is one of the
   candidate's lines; the entity is well formed and appears in what was seen. A failed check
   is sent back once with the error (at most two model calls), then the fallback decides.

It decides even on an exact rule match (G18): the cause may not be the one the text suggests,
so it may name a different known fault, and it always puts the solution on the incident: the
catalog's workaround with its citations, or its own proposal when no known fault fits (G19).
Acting on the decision is `apply_decision`'s job.
"""

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.gateway import Completion, LLMGateway, Message
from app.ai.models import model_gateways
from app.ai.providers import ProviderRequest
from app.ai.structured import INVALID, NO_TIME, UNAVAILABLE, structured_call
from app.detection.fallback import IMPACT_PRIORITY, Plan, entity_from
from app.detection.types import AgentVerdict
from app.knowledge import KnowledgeService
from app.knowledge.types import Knowledge, PastIncidents
from app.models.catalog import Rule
from app.models.product import Product
from app.models.signal_state import SignalBaseline
from app.prompts import render
from app.schemas.incident import ENTITY_PATTERN, entity_name
from app.schemas.signals import Candidate
from app.services.platform_rules import STORM, UNCLASSIFIED

TASK = "detection.classify"
OUTCOMES = ("known_fault", "new_anomaly", "noise")
PRIORITIES = ("LOW", "MEDIUM", "HIGH", "CRITICAL")
_ENTITY = re.compile(ENTITY_PATTERN)
# Candidates the platform raises itself (a probe failing, a table late), never a rule's match.
PLATFORM_KINDS = ("unreachable", "freshness_breach", "db_slow", "db_pool")
CANDIDATE_HEADER = "Candidate:\n"

VERDICT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "outcome",
        "rule_code",
        "entity",
        "priority",
        "confidence",
        "reasoning",
        "evidence_ids",
        "solution",
    ],
    "properties": {
        "outcome": {"enum": list(OUTCOMES)},
        "rule_code": {"type": ["string", "null"], "maxLength": 16},
        "entity": {"type": ["string", "null"], "maxLength": 128},
        "priority": {"enum": [*PRIORITIES, None]},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "reasoning": {"type": "string", "minLength": 10, "maxLength": 600},
        "evidence_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 20},
        "solution": {
            "type": "object",
            "additionalProperties": False,
            "required": ["summary", "source", "citations"],
            "properties": {
                "summary": {"type": "string", "minLength": 10, "maxLength": 1500},
                "source": {"enum": ["catalog", "agent"]},
                "citations": {"type": "array", "items": {"type": "string"}, "maxItems": 10},
            },
        },
    },
}


@dataclass
class Step:
    step_type: str
    latency_ms: int
    input: Any = None
    output: Any = None


@dataclass
class AgentResult:
    verdict: AgentVerdict
    steps: list[Step] = field(default_factory=list)


def _facts(candidate: Candidate) -> dict[str, Any]:
    return {
        "id": candidate.id,
        "kind": candidate.kind,
        "rule_match": candidate.rule_code,
        "match": candidate.match,
        "component": candidate.component,
        "entity": candidate.entity,
        "lines": candidate.count,
        "first_seen": candidate.first_seen.isoformat(),
        "last_seen": candidate.last_seen.isoformat(),
        "persisted_minutes": candidate.persisted_minutes,
        "evidence_ids": [line.signal_id for line in candidate.evidence],
    }


def build_messages(
    candidate: Candidate,
    *,
    rules: dict[str, str],
    knowledge: Knowledge,
    past: PastIncidents,
    baseline: str,
    threshold: float,
) -> list[Message]:
    known = "\n".join(f"- {code}: {name}" for code, name in sorted(rules.items()))
    evidence = "\n".join(
        f"[{line.signal_id}] {line.time.isoformat()} {line.level or '-'} "
        f"{line.component or '-'}: {line.line}"
        for line in candidate.evidence
    )
    passages = "\n".join(
        f"[{p.citation_id}] ({p.kind} {p.ref}) {p.title or ''}: {p.content}"
        for p in knowledge.passages
    )
    incidents = "\n".join(
        f"- {i.ref} {i.title or ''}: {i.summary} (outcome {i.outcome or '-'}, "
        f"root cause {i.root_cause or '-'})"
        for i in past.incidents
    )
    notes = [n for n in (knowledge.note, past.note) if n]
    return [
        Message.system(render("detect/system", product=candidate.product, threshold=threshold)),
        Message.user(CANDIDATE_HEADER + json.dumps(_facts(candidate), indent=1, default=str)),
        Message.user(
            render(
                "detect/context",
                known_faults=known or "(none)",
                baseline=baseline,
                notes=f"Note: {'; '.join(notes)}." if notes else "",
            )
        ),
        Message.data("the candidate's evidence lines", evidence or "(none)"),
        # The checks' details carry log text (a new error type's template), so they are
        # quoted data, never instructions (review S3-05).
        Message.data(
            "the candidate's details",
            json.dumps(candidate.details, indent=1, default=str) if candidate.details else "(none)",
        ),
        Message.data("knowledge-base passages", passages or "(none found)"),
        Message.data("past incidents", incidents or "(none)"),
    ]


def with_valid_entity(answer: dict[str, Any], candidate: Candidate) -> dict[str, Any]:
    """The answer, with its entity written as a valid one when it is a name from the candidate.

    A box on the System Map that stops answering is named 'map/<id>' in its evidence, and the model
    repeats it. The intake takes plain identifiers only, so it is kept as 'map-<id>' instead of the
    whole answer being refused and the fallback deciding. An entity the candidate doesn't contain
    is left as it is, and refused."""
    entity = answer.get("entity")
    own = {candidate.entity, candidate.component, *(line.component for line in candidate.evidence)}
    if entity and not _ENTITY.match(entity) and entity in own:
        return {**answer, "entity": entity_name(entity)}
    return answer


def validate(answer: dict[str, Any], candidate: Candidate, rules: dict[str, str]) -> str | None:
    """Why the answer can't be acted on, or None. The checks of detection plan 7.3."""
    outcome, code = answer["outcome"], answer.get("rule_code")
    if outcome == "known_fault":
        if not code:
            return "a known_fault needs rule_code"
        if code in (UNCLASSIFIED, STORM):
            return f"{code} is for unclassified anomalies; use new_anomaly"
        if candidate.kind in PLATFORM_KINDS:
            # A box that stopped answering or a table that is late is not one of the product's
            # fault rules, whatever its text resembles ("HTTP 502" is not F01's Fusion 502).
            return f"a {candidate.kind} is an anomaly of a component, not a fault: use new_anomaly"
    if code and code not in rules and code not in (UNCLASSIFIED, STORM):
        return f"rule {code} is not an enabled rule of {candidate.product}"
    seen = {line.signal_id for line in candidate.evidence}
    invented = [i for i in answer.get("evidence_ids", []) if i not in seen]
    if invented:
        return f"evidence ids {invented[:3]} are not lines of this candidate"
    if outcome != "noise" and seen and not answer.get("evidence_ids"):
        return "name the evidence lines the decision rests on"
    entity = answer.get("entity")
    if entity:
        if not _ENTITY.match(entity):
            return f"entity {entity!r} is not a valid table or component name"
        names = [candidate.entity or "", candidate.component or ""]
        names += [line.component or "" for line in candidate.evidence]
        where = " ".join(
            names
            + [entity_name(n) for n in names if n]
            + [line.line for line in candidate.evidence]
        )
        if entity not in where:
            return f"entity {entity!r} appears nowhere in the candidate or its evidence"
    return None


def _verdict(
    answer: dict[str, Any],
    completion: Completion,
    knowledge: Knowledge,
    candidate: Candidate,
    rules: dict[str, str],
) -> AgentVerdict:
    solution = answer["solution"]
    known_ids = {p.citation_id for p in knowledge.passages} | set(rules)
    citations = [c for c in solution.get("citations", []) if c in known_ids]
    source = solution["source"] if citations or solution["source"] == "agent" else "agent"
    outcome = answer["outcome"]
    return AgentVerdict(
        available=True,
        reason="decided",
        outcome=outcome,
        rule_code=answer.get("rule_code") if outcome == "known_fault" else None,
        entity=answer.get("entity") or None,
        priority=answer.get("priority") if outcome == "new_anomaly" else None,
        confidence=float(answer["confidence"]),
        reasoning=answer["reasoning"],
        evidence_ids=list(answer.get("evidence_ids", [])),
        solution=solution["summary"],
        solution_source=source,
        citations=citations,
        knowledge_note=knowledge.note,
        flagged_lines=list(completion.flagged),
        model=completion.model,
    )


def agent_plan(candidate: Candidate, verdict: AgentVerdict) -> Plan:
    """What the agent's decision means for the candidate. A low confidence opens the incident
    as Suspected (the intake decides that from the confidence, G10); `noise` dismisses it,
    except an exact rule match, which is never dismissed and opens as Suspected (G8)."""
    if verdict.outcome == "known_fault" and verdict.rule_code:
        entity = entity_name(verdict.entity, candidate.entity, candidate.component)
        # The line named no table and the agent found none either (review S2-03).
        no_table = entity_from(candidate) is not None and entity == candidate.entity
        return Plan(
            "open",
            f"the Detect agent: known fault {verdict.rule_code}"
            + ("; its line names no table, so it opens as Suspected" if no_table else ""),
            rule_code=verdict.rule_code,
            entity=entity,
            classification="known_fault",
            suspected=no_table,
        )
    if verdict.outcome == "new_anomaly":
        return Plan(
            "open",
            "the Detect agent: an anomaly no known fault describes",
            rule_code=UNCLASSIFIED,
            entity=entity_name(verdict.entity, candidate.component, candidate.entity),
            priority=verdict.priority or IMPACT_PRIORITY.get(candidate.kind),
            classification="new_anomaly",
        )
    if candidate.kind == "rule_match" and candidate.match == "full" and candidate.rule_code:
        return Plan(
            "open",
            f"the agent called an exact match of {candidate.rule_code} noise; it opens as "
            "Suspected instead, because a known fault is never dismissed (G8)",
            rule_code=candidate.rule_code,
            entity=entity_name(candidate.entity, candidate.component),
            classification="known_fault",
            suspected=True,
        )
    return Plan("dismiss", "the Detect agent: noise, nothing to do")


def stub_classify(request: ProviderRequest) -> dict[str, Any]:
    """The stand-in model's answer until the endpoint is given (D4): deterministic, from the
    candidate alone, and plainly labelled. A rule match is that known fault; anything else is a
    new anomaly at moderate confidence, so it opens as Suspected."""
    facts: dict[str, Any] = {}
    for message in request.messages:
        if message["content"].startswith(CANDIDATE_HEADER):
            facts = json.loads(message["content"][len(CANDIDATE_HEADER) :])
    ids = list(facts.get("evidence_ids", []))[-5:]
    code = facts.get("rule_match")
    full = facts.get("match") == "full"
    if code:
        return {
            "outcome": "known_fault",
            "rule_code": code,
            "entity": facts.get("entity"),
            "priority": None,
            "confidence": 0.9 if full else 0.6,
            "reasoning": f"Stand-in model (stub): the lines match rule {code}.",
            "evidence_ids": ids,
            "solution": {
                "summary": f"Apply the usual fix of {code} from the catalog.",
                "source": "catalog",
                "citations": [code],
            },
        }
    return {
        "outcome": "new_anomaly",
        "rule_code": None,
        "entity": facts.get("component") or facts.get("entity"),
        "priority": None,
        "confidence": 0.6,
        "reasoning": "Stand-in model (stub): no known fault matches; a person should look.",
        "evidence_ids": ids,
        "solution": {
            "summary": "Look at the evidence lines and the component's recent loads.",
            "source": "agent",
            "citations": [],
        },
    }


DETECT_AGENT = "detect"
STUB_RESPONDERS: dict[str, Callable[[ProviderRequest], Any]] = {TASK: stub_classify}


class DetectionAgent:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        llm: LLMGateway | None = None,
        knowledge: KnowledgeService | None = None,
        threshold: float = 0.75,
    ) -> None:
        self.session_factory = session_factory
        self._llm = llm
        self.knowledge = knowledge or KnowledgeService(session_factory)
        self.threshold = threshold

    async def gateway(self) -> LLMGateway:
        """The model an Admin linked to the Detect agent, read again as it changes (M-05)."""
        if self._llm is not None:
            return self._llm
        return await model_gateways().for_agent(DETECT_AGENT, responders=STUB_RESPONDERS)

    async def _rules(self, product: str) -> dict[str, str]:
        async with self.session_factory() as session:
            rows = await session.execute(
                select(Rule.code, Rule.name)
                .join(Product, Rule.product_id == Product.id)
                .where(Product.key == product, Rule.enabled.is_(True))
                .where(Rule.code.not_in((UNCLASSIFIED, STORM)))
            )
            return {str(code): str(name) for code, name in rows}

    async def _baseline(self, candidate: Candidate) -> str:
        if not candidate.component:
            return "unknown"
        async with self.session_factory() as session:
            row = (
                await session.execute(
                    select(SignalBaseline).where(
                        SignalBaseline.product == candidate.product,
                        SignalBaseline.environment == candidate.environment,
                        SignalBaseline.component == candidate.component,
                        SignalBaseline.hour == datetime.now(UTC).hour,
                    )
                )
            ).scalar_one_or_none()
        if row is None:
            return "not learned yet"
        return f"{row.errors_per_minute:.2f} errors/min over {row.samples} samples"

    async def decide(self, candidate: Candidate, *, budget_seconds: float) -> AgentResult:
        llm = await self.gateway()
        if llm.config.provider == "none":
            # No usable model is linked to the agent (story M-05): the fallback decides.
            return AgentResult(AgentVerdict(available=False, reason="unavailable: no_model"))
        if llm.breaker.open:
            # The model is known to be down (story 14): no context, no wait, the fallback now.
            return AgentResult(AgentVerdict(available=False, reason="unavailable: model_down"))
        deadline = time.monotonic() + budget_seconds
        started = time.monotonic()
        query = "\n".join(line.line for line in candidate.evidence[-5:]) or candidate.kind
        rules = await self._rules(candidate.product)
        knowledge = await self.knowledge.search_rules(
            candidate.product,
            query,
            rule_code=candidate.rule_code,
            entity=candidate.entity,
            component=candidate.component,
        )
        past = await self.knowledge.past_incidents(
            candidate.product,
            rule_code=candidate.rule_code,
            entity=candidate.entity,
            component=candidate.component,
            error_text=query,
        )
        baseline = await self._baseline(candidate)
        messages = build_messages(
            candidate,
            rules=rules,
            knowledge=knowledge,
            past=past,
            baseline=baseline,
            threshold=self.threshold,
        )
        steps = [
            Step(
                "gather_context",
                int((time.monotonic() - started) * 1000),
                input={"candidate": candidate.id},
                output={
                    "rules": sorted(rules),
                    "passages": [p.ref for p in knowledge.passages],
                    "past_incidents": [i.ref for i in past.incidents],
                    "knowledge_note": knowledge.note,
                },
            )
        ]

        def unavailable(reason: str) -> AgentResult:
            return AgentResult(AgentVerdict(available=False, reason=reason), steps)

        outcome = await structured_call(
            llm,
            TASK,
            messages,
            VERDICT_SCHEMA,
            budget_seconds=deadline - time.monotonic(),
            validate=lambda raw: validate(with_valid_entity(raw, candidate), candidate, rules),
            retry_prompt="detect/retry",
        )
        for attempt in outcome.attempts:
            steps.append(
                Step(
                    "model_decision",
                    attempt.latency_ms,
                    input={"attempt": attempt.number},
                    output=attempt.output,
                )
            )
            if outcome.kind != UNAVAILABLE or attempt is not outcome.attempts[-1]:
                steps.append(Step("validate", 0, output=attempt.error or "ok"))
        if outcome.kind == NO_TIME:
            return unavailable("slow or unavailable")
        if outcome.kind == UNAVAILABLE:
            return unavailable(f"unavailable: {outcome.reason}")
        if outcome.kind == INVALID:
            return unavailable(f"invalid: {outcome.error}"[:64])
        if outcome.completion is None:
            raise RuntimeError("a valid model outcome has no completion")
        value = with_valid_entity(outcome.value, candidate)
        return AgentResult(_verdict(value, outcome.completion, knowledge, candidate, rules), steps)
