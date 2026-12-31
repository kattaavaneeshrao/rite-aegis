"""Ask Aegis's tools (story C-09, plan C9): read-only, from Aegis's own records, for one product
environment. Each bounds its arguments whatever the model asked for and answers in text, which
the next step reads as quoted data, never as instructions. None writes anything or calls a
product.
"""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ask import assistant
from app.detection.activities import agent_paused
from app.knowledge import KnowledgeService
from app.models.agent import Agent
from app.models.approval import Approval
from app.models.incident import TERMINAL_STATES, Incident
from app.models.signal_state import SignalLine, TableFreshness
from app.models.solution import IncidentSolution
from app.repositories.agent_repo import is_planned
from app.services.health_reads import log_patterns_of
from app.services.log_settings import read_freshness
from app.services.system_health import table_status

TOOLS: dict[str, str] = {
    "open_incidents": "the environment's open incidents, newest first; no arguments",
    "recent_incidents": "the latest incidents in any state, newest first, each with how it "
    "ended and its cause when known; limit 1-10 (default 3)",
    "pending_approvals": "fixes waiting for a person's approval; no arguments",
    "incident_detail": "one incident by its key, with its latest solution; key",
    "table_freshness": "each scheduled table against its last load; no arguments",
    "log_patterns": "warn and error log patterns that are new or rising today; no arguments",
    "recent_lines": "the latest log lines, optionally of one component, errors only or not; "
    "component, errors_only, limit 1-30",
    "search_knowledge": "runbook, catalog and past-fix passages for a question; query",
    "agents_status": "each agent here: running or paused, deployed or not, whether it has a "
    "model, and when it last reported; no arguments",
    # As an assistant (21 Oct): Aegis itself, and the application's setup and catalog.
    "aegis_guide": "how Aegis works and how to use it: its pages, agents, modes, roles, setting "
    "up an application, and common problems with their fixes; topic",
    "project_setup": "how far this application is set up in Aegis, what is missing, and who "
    "sets each part and where; no arguments",
    "catalog": "this application's rules (each fault, its handling, priority and fix) and "
    "actions (each call and its safeguards); code, for one in full (optional)",
}
# What one answer may carry into the next model call: the model reads every lookup again at each
# step and when it writes, so a long answer is paid for several times over (Aegis v2).
MAX_RESULT_CHARS = 2500
CUT = " ...(cut)"


def _clamp(value: Any, low: int, high: int, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


class AskTools:
    def __init__(
        self, session_factory: async_sessionmaker[AsyncSession], knowledge: KnowledgeService
    ) -> None:
        self.session_factory = session_factory
        self.knowledge = knowledge

    async def run(
        self, name: str, arguments: dict[str, Any], product: str, environment: str
    ) -> str:
        """The tool's answer as text; an unknown tool says so instead of failing."""
        async with self.session_factory() as session:
            if name == "open_incidents":
                text = await self._open(session, product, environment)
            elif name == "recent_incidents":
                limit = _clamp(arguments.get("limit"), 1, 10, 3)
                text = await self._recent(session, product, environment, limit)
            elif name == "pending_approvals":
                text = await self._approvals(session, product, environment)
            elif name == "incident_detail":
                key = str(arguments.get("key") or "")[:64]
                text = await self._detail(session, product, environment, key)
            elif name == "table_freshness":
                text = await self._freshness(session, product, environment)
            elif name == "log_patterns":
                text = await self._patterns(session, product, environment)
            elif name == "recent_lines":
                text = await self._lines(session, product, environment, arguments)
            elif name == "search_knowledge":
                query = str(arguments.get("query") or "")[:300]
                text = await self._search(product, query)
            elif name == "agents_status":
                text = await self._agents(session, product, environment)
            elif name == "aegis_guide":
                text = assistant.guide(str(arguments.get("topic") or "")[:300])
            elif name == "project_setup":
                text = await assistant.setup(session, product, environment)
            elif name == "catalog":
                text = await assistant.catalog(
                    session, product, str(arguments.get("code") or "")[:16]
                )
            else:
                text = f"There is no tool {name!r}; the tools are {', '.join(TOOLS)}."
        return text if len(text) <= MAX_RESULT_CHARS else text[: MAX_RESULT_CHARS - len(CUT)] + CUT

    async def _open(self, session: AsyncSession, product: str, environment: str) -> str:
        rows = await session.execute(
            select(Incident)
            .where(
                Incident.product == product,
                Incident.environment == environment,
                Incident.status.not_in(TERMINAL_STATES),
            )
            .order_by(Incident.first_seen_at.desc())
            .limit(15)
        )
        listed = [
            f"- {i.incident_key} {i.rule_id} {i.priority} {i.status}: {i.title} "
            f"(on {i.entity}, since {i.first_seen_at:%Y-%m-%d %H:%M} UTC)"
            for i in rows.scalars()
        ]
        return "\n".join(listed) or f"No open incidents in {environment}."

    async def _recent(
        self, session: AsyncSession, product: str, environment: str, limit: int
    ) -> str:
        """The latest incidents whatever their state, each with its newest solution's cause: the
        answer to "what happened lately", which `open_incidents` (open ones only) cannot give."""
        rows = await session.execute(
            select(Incident)
            .where(Incident.product == product, Incident.environment == environment)
            .order_by(Incident.first_seen_at.desc())
            .limit(limit)
        )
        listed = []
        for i in rows.scalars():
            solution = await session.scalar(
                select(IncidentSolution.cause)
                .where(IncidentSolution.incident_id == i.id)
                .order_by(IncidentSolution.version.desc())
                .limit(1)
            )
            cause = f" Cause: {solution[:160]}" if solution else ""
            listed.append(
                f"- {i.incident_key} {i.rule_id} {i.priority} {i.status} ({i.outcome}): "
                f"{i.title} (on {i.entity}, {i.first_seen_at:%Y-%m-%d %H:%M} UTC).{cause}"
            )
        return "\n".join(listed) or f"No incidents in {environment}."

    async def _approvals(self, session: AsyncSession, product: str, environment: str) -> str:
        now = datetime.now(UTC)
        rows = await session.execute(
            select(Approval, Incident.incident_key)
            .join(Incident, Incident.id == Approval.incident_id)
            .where(
                Approval.product == product,
                Approval.environment == environment,
                Approval.state == "pending",
            )
        )
        listed = [
            f"- {a.action_code} on {a.entity} for incident {key}, waiting "
            f"{int((now - a.requested_at).total_seconds() // 60)} min"
            for a, key in rows.tuples()
        ]
        return "\n".join(listed) or f"No approvals waiting in {environment}."

    async def _detail(self, session: AsyncSession, product: str, environment: str, key: str) -> str:
        incident = await session.scalar(
            select(Incident).where(
                Incident.product == product,
                Incident.environment == environment,
                Incident.incident_key == key,
            )
        )
        if incident is None:
            return f"No incident {key!r} in {environment}."
        solution = await session.scalar(
            select(IncidentSolution)
            .where(IncidentSolution.incident_id == incident.id)
            .order_by(IncidentSolution.version.desc())
            .limit(1)
        )
        lines = [
            f"{incident.incident_key} {incident.rule_id} {incident.priority} {incident.status} "
            f"({incident.outcome}): {incident.title}",
            f"Summary: {incident.summary}",
            f"On {incident.entity}; seen {incident.detection_count} times, first "
            f"{incident.first_seen_at:%Y-%m-%d %H:%M} UTC, last {incident.last_seen_at:%H:%M} UTC.",
        ]
        if incident.owner:
            lines.append(f"With {incident.owner}.")
        if solution is not None:
            lines.append(f"Latest solution (v{solution.version}): {solution.cause}")
        return "\n".join(lines)

    async def _freshness(self, session: AsyncSession, product: str, environment: str) -> str:
        config = (await read_freshness(session, [product]))[product]
        if not config.tables:
            return f"{product}'s freshness schedule lists no tables, so there is nothing to check."
        loads = await session.execute(
            select(TableFreshness.entity, TableFreshness.last_load_at).where(
                TableFreshness.product == product, TableFreshness.environment == environment
            )
        )
        last = dict(loads.tuples().all())
        now = datetime.now(UTC)
        listed = []
        for t in config.tables:
            found = table_status(
                t.entity, t.every_minutes, t.grace_minutes, last.get(t.entity), now
            )
            listed.append(f"- {t.entity}: {found.status}")
        return "\n".join(listed)

    async def _patterns(self, session: AsyncSession, product: str, environment: str) -> str:
        found = [
            p
            for p in await log_patterns_of(session, product, environment, datetime.now(UTC))
            if p.status != "SAME"
        ][:10]
        listed = [
            f"- {p.status} on {p.component} ({p.last_hour} in the last hour): {p.template[:200]}"
            for p in found
        ]
        return "\n".join(listed) or "No new or rising warn or error patterns today."

    async def _lines(
        self, session: AsyncSession, product: str, environment: str, arguments: dict[str, Any]
    ) -> str:
        limit = _clamp(arguments.get("limit"), 1, 30, 15)
        stmt = select(SignalLine).where(
            SignalLine.product == product, SignalLine.environment == environment
        )
        if arguments.get("component"):
            stmt = stmt.where(SignalLine.component == str(arguments["component"])[:128])
        if arguments.get("errors_only"):
            stmt = stmt.where(SignalLine.level.in_(("error", "fatal")))
        rows = await session.execute(stmt.order_by(SignalLine.id.desc()).limit(limit))
        listed = [
            f"{line.time:%H:%M:%S} {line.level or '-'} {line.component}: {line.text[:300]}"
            for line in reversed(list(rows.scalars()))
        ]
        return "\n".join(listed) or "No such lines in the last day."

    async def _agents(self, session: AsyncSession, product: str, environment: str) -> str:
        """Which agents are paused here (by the most specific pause that applies), and whether
        each is deployed, has a model and has reported lately."""
        now = datetime.now(UTC)
        agents = (await session.execute(select(Agent).order_by(Agent.name))).scalars().all()
        listed = []
        for agent in agents:
            if is_planned(agent):
                continue
            paused = await agent_paused(session, agent.key, product, environment)
            state = "PAUSED" if paused else "running"
            beat = agent.last_heartbeat_at
            seen = (
                f"last reported {int((now - beat).total_seconds() // 60)} min ago"
                if beat
                else "has not reported"
            )
            listed.append(
                f"- {agent.name}: {state}, {'deployed' if agent.deployed else 'not deployed'}, "
                f"{'has a model' if agent.ai_model_id else 'no model'}, {seen}"
            )
        paused_names = [line.split(":")[0][2:] for line in listed if ": PAUSED" in line]
        head = (
            f"Paused in {environment}: {', '.join(paused_names)}."
            if paused_names
            else f"No agent is paused in {environment}."
        )
        return "\n".join([head, *listed])

    async def _search(self, product: str, query: str) -> str:
        if not query:
            return "Give a query."
        found = await self.knowledge.search_rules(product, query)
        listed = [
            f"- ({p.kind} {p.ref}) {p.title or ''}: {p.content[:400]}" for p in found.passages[:5]
        ]
        return "\n".join(listed) or "Nothing in the knowledge base for that." + (
            f" ({found.note})" if found.note else ""
        )
