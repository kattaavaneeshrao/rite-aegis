"""The investigation loop's tools (story 23, decision G21): read-only, from Aegis's own records.

Each takes the model's arguments, bounded here whatever the model asked for, and returns text
the next step reads as quoted data, never as instructions. None of them writes or calls a
product.

- `log_window`: the lines Aegis saw from the incident's component (or table) around when it
  started, from the detection candidates; numbered w1, w2, ... so a likely cause can point at
  them;
- `component_baseline`: the component's learned normal for that hour, and its log templates;
- `similar_incidents`: past incidents by the text of an error (kb, or Postgres);
- `search_knowledge`: kb passages for a question, added to what may be cited;
- `recent_incidents`: other incidents on the same table in the last hours;
- `probe_status` (Aegis v2 B3): the latest probe result of each System Map box, the incident's
  own box and the boxes linked to it first;
- `db_activity` (Aegis v2 B3): each database box's latest sessions and slowest queries, read by
  the signals service with the box's read-only user (the backend never signs in to a database).
"""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.integrations.boxes import scope_boxes
from app.integrations.maps import latest
from app.integrations.types import TYPES
from app.knowledge import KnowledgeService
from app.knowledge.relevance import narrow, relevant_incidents
from app.models.db_sample import DbActivity, DbSample
from app.models.detection import DetectionCandidate
from app.models.incident import Incident
from app.models.signal_state import LogTemplate, SignalBaseline, SignalLine
from app.models.system_map import ComponentProbe
from app.solution.context import SolutionContext

TOOLS: dict[str, str] = {
    "log_window": "lines from the incident's component around when it started; minutes 1-60",
    "component_baseline": "the component's normal error rate for that hour, and its log templates",
    "similar_incidents": "past incidents whose error resembles a text you give; text",
    "search_knowledge": "runbook, catalog and past-fix passages for a question; query",
    "recent_incidents": "other incidents on the same table in the last hours; hours 1-48",
    "probe_status": "the latest probe result of each System Map box (answering or not, since "
    "when); optional box name",
    "db_activity": "a database box's latest sessions and slowest queries; optional box name",
}
DONE = "done"
MAX_WINDOW_LINES = 40
MAX_RESULT_CHARS = 6000


def _clamp(value: Any, low: int, high: int, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _box_name(arguments: dict[str, Any]) -> str:
    return str(arguments.get("box") or "").strip().lower()[:100]


def _ago(moment: datetime) -> str:
    seconds = max(int((datetime.now(UTC) - moment).total_seconds()), 0)
    if seconds < 90:
        return f"{seconds} s ago"
    if seconds < 5400:
        return f"{round(seconds / 60)} min ago"
    return f"{round(seconds / 3600)} h ago"


class InvestigationTools:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        knowledge: KnowledgeService,
    ) -> None:
        self.session_factory = session_factory
        self.knowledge = knowledge

    async def run(self, name: str, arguments: dict[str, Any], context: SolutionContext) -> str:
        """The tool's answer as text. An unknown tool says so instead of failing."""
        if name == "log_window":
            text = await self._log_window(_clamp(arguments.get("minutes"), 1, 60, 30), context)
        elif name == "component_baseline":
            text = await self._baseline(context)
        elif name == "similar_incidents":
            text = await self._similar(str(arguments.get("text") or context.summary)[:500], context)
        elif name == "search_knowledge":
            text = await self._search(str(arguments.get("query") or context.title)[:300], context)
        elif name == "recent_incidents":
            text = await self._recent(_clamp(arguments.get("hours"), 1, 48, 24), context)
        elif name == "probe_status":
            text = await self._probe_status(_box_name(arguments), context)
        elif name == "db_activity":
            text = await self._db_activity(_box_name(arguments), context)
        else:
            text = f"There is no tool {name!r}; the tools are {', '.join(TOOLS)}."
        return text[:MAX_RESULT_CHARS]

    async def _log_window(self, minutes: int, context: SolutionContext) -> str:
        around = context.first_seen or datetime.now(UTC)
        start, end = around - timedelta(minutes=minutes), around + timedelta(minutes=minutes)
        conditions = []
        if context.component:
            conditions.append(DetectionCandidate.component == context.component)
        conditions.append(DetectionCandidate.entity == context.entity)
        async with self.session_factory() as session:
            rows = await session.execute(
                select(DetectionCandidate.body)
                .where(
                    DetectionCandidate.product == context.product,
                    DetectionCandidate.environment == context.environment,
                    DetectionCandidate.first_seen <= end,
                    DetectionCandidate.last_seen >= start,
                    or_(*conditions),
                )
                .order_by(DetectionCandidate.first_seen)
                .limit(50)
            )
            lines: list[str] = []
            seen = set(context.evidence)
            bodies: list[dict[str, Any]] = list(rows.scalars())
            for body in bodies:
                for line in body.get("evidence", []):
                    text = (
                        f"{line.get('time', '')} {line.get('level') or '-'} {line.get('line', '')}"
                    )
                    if line.get("line") not in seen and text not in lines:
                        lines.append(text)
            lines.extend(await self._stream_lines(session, context, start, end, seen, lines))
        lines = lines[-MAX_WINDOW_LINES:]
        first = len(context.window) + 1
        context.window.extend(lines)
        if not lines:
            return (
                f"No other lines from {context.component or context.entity} within {minutes} min."
            )
        return "\n".join(f"[w{first + n}] {line}" for n, line in enumerate(lines))

    @staticmethod
    async def _stream_lines(
        session: AsyncSession,
        context: SolutionContext,
        start: datetime,
        end: datetime,
        seen: set[str],
        have: list[str],
    ) -> list[str]:
        """What Aegis read from the product's Loki around then (the stream System Health shows),
        for the incident's component or entity: the lines nothing was detected on, which
        often say what led up to it."""
        match = [SignalLine.entity == context.entity]
        if context.component:
            match.append(SignalLine.component == context.component)
        found = await session.execute(
            select(SignalLine)
            .where(
                SignalLine.product == context.product,
                SignalLine.environment == context.environment,
                SignalLine.time >= start,
                SignalLine.time <= end,
                or_(*match),
            )
            .order_by(SignalLine.time)
            .limit(MAX_WINDOW_LINES * 2)
        )
        extra: list[str] = []
        for row in found.scalars():
            text = f"{row.time.isoformat()} {row.level or '-'} {row.text}"
            if row.text not in seen and text not in have and text not in extra:
                extra.append(text)
        return extra

    async def _baseline(self, context: SolutionContext) -> str:
        if not context.component:
            return "The incident names no component, so there is no baseline to read."
        hour = (context.first_seen or datetime.now(UTC)).hour
        async with self.session_factory() as session:
            base = (
                await session.execute(
                    select(SignalBaseline).where(
                        SignalBaseline.product == context.product,
                        SignalBaseline.environment == context.environment,
                        SignalBaseline.component == context.component,
                        SignalBaseline.hour == hour,
                    )
                )
            ).scalar_one_or_none()
            templates = (
                await session.execute(
                    select(LogTemplate)
                    .where(
                        LogTemplate.product == context.product,
                        LogTemplate.environment == context.environment,
                        LogTemplate.component == context.component,
                    )
                    .order_by(LogTemplate.last_seen.desc())
                    .limit(10)
                )
            ).scalars()
            listed = [
                f"- {t.template} (seen {t.count} times; first {t.first_seen:%Y-%m-%d %H:%M}, "
                f"last {t.last_seen:%Y-%m-%d %H:%M} UTC)"
                for t in templates
            ]
        normal = (
            f"Normal for {context.component} at {hour:02d}:00 UTC: "
            f"{base.errors_per_minute:.2f} errors/min, {base.lines_per_minute:.1f} lines/min, "
            f"over {base.samples} samples."
            if base
            else f"No normal learned yet for {context.component} at {hour:02d}:00 UTC."
        )
        return "\n".join([normal, "Recent log templates:", *(listed or ["(none)"])])

    async def _similar(self, text: str, context: SolutionContext) -> str:
        past = await self.knowledge.past_incidents(
            context.product, entity=context.entity, component=context.component, error_text=text
        )
        found = [i for i in past.incidents if i.ref != context.incident_key]
        # Past incidents that only share the table are another problem: leave them out.
        found = relevant_incidents(found, context.subject(text))
        if not found:
            return "No similar past incidents." + (f" ({past.note})" if past.note else "")
        return "\n".join(
            f"- {i.ref} {i.title or ''}: {i.summary} (outcome {i.outcome or '-'}, "
            f"root cause {i.root_cause or '-'}, action {i.action_code or '-'}; "
            f"matched: {', '.join(i.reasons) or 'similar text'})"
            for i in found[:5]
        )

    async def _search(self, query: str, context: SolutionContext) -> str:
        found = narrow(
            await self.knowledge.search_rules(context.product, query, entity=context.entity),
            context.subject(query),
        )
        known = {(p.kind, p.ref, p.heading) for p in context.knowledge.passages}
        new = [p for p in found.passages if (p.kind, p.ref, p.heading) not in known]
        start = len(context.knowledge.passages) + 1
        renumbered = [replace(p, citation_id=f"c{start + n}") for n, p in enumerate(new)]
        context.knowledge = replace(
            context.knowledge, passages=[*context.knowledge.passages, *renumbered]
        )
        if not renumbered:
            return "Nothing new in the knowledge base for that." + (
                f" ({found.note})" if found.note else ""
            )
        return "\n".join(
            f"[{p.citation_id}] ({p.kind} {p.ref}) {p.title or ''}: {p.content}" for p in renumbered
        )

    async def _recent(self, hours: int, context: SolutionContext) -> str:
        since = datetime.now(UTC) - timedelta(hours=hours)
        async with self.session_factory() as session:
            rows = (
                await session.execute(
                    select(Incident)
                    .where(
                        Incident.product == context.product,
                        Incident.entity == context.entity,
                        Incident.id != context.incident_id,
                        Incident.last_seen_at >= since,
                    )
                    .order_by(Incident.last_seen_at.desc())
                    .limit(10)
                )
            ).scalars()
            listed = [
                f"- {i.incident_key} {i.rule_id} {i.title} ({i.status}, {i.outcome}, "
                f"last seen {i.last_seen_at:%Y-%m-%d %H:%M} UTC)"
                for i in rows
            ]
        return (
            "\n".join(listed) if listed else f"No other incidents on {context.entity} in {hours} h."
        )

    async def _map_body(self, session: AsyncSession, context: SolutionContext) -> dict[str, Any]:
        environment_id = context.environment_id
        if environment_id is None:
            incident = await session.get(Incident, context.incident_id)
            environment_id = incident.environment_id if incident else None
        version = await latest(session, environment_id) if environment_id else None
        body: dict[str, Any] = dict(version.body) if version is not None else {}
        return body

    async def _probe_status(self, box: str, context: SolutionContext) -> str:
        async with self.session_factory() as session:
            body = await self._map_body(session, context)
            incident = await session.get(Incident, context.incident_id)
            probes: dict[str, ComponentProbe] = {}
            if incident is not None:
                rows = await session.execute(
                    select(ComponentProbe).where(
                        ComponentProbe.environment_id == incident.environment_id
                    )
                )
                probes = {p.component_id: p for p in rows.scalars()}
        monitored = [
            c
            for c in body.get("components", [])
            if TYPES.get(c["type"]) is not None and TYPES[c["type"]].group == "monitored"
        ]
        if not monitored:
            return "The System Map has no monitored boxes, so there are no probe results."
        near = {
            b["box_id"]: b["relation"]
            for b in scope_boxes(body, component=context.component, rule=context.rule)
        }
        monitored.sort(key=lambda c: (str(c["id"]) not in near, str(c["name"]).lower()))
        lines: list[str] = []
        for component in monitored:
            name = str(component["name"])
            if box and box not in name.lower():
                continue
            cid = str(component["id"])
            tag = f" [{near[cid]}]" if cid in near else ""
            probe = probes.get(cid)
            if probe is None:
                lines.append(f"- {name} ({component['type']}){tag}: not probed (no address to ask)")
                continue
            if probe.ok:
                state = f"answering: {probe.detail}"
            else:
                since = f" since {probe.failing_since:%H:%M} UTC" if probe.failing_since else ""
                state = f"NOT answering{since} ({probe.failures} failed probes): {probe.detail}"
            lines.append(
                f"- {name} ({component['type']}){tag}: {state}; {probe.latency_ms} ms, "
                f"checked {_ago(probe.checked_at)}"
            )
        if not lines:
            return f"No box on the System Map is named like {box!r}."
        return "\n".join(lines)

    async def _db_activity(self, box: str, context: SolutionContext) -> str:
        async with self.session_factory() as session:
            body = await self._map_body(session, context)
            databases = [
                c
                for c in body.get("components", [])
                if c["type"] == "database" and (not box or box in str(c["name"]).lower())
            ]
            if not databases:
                return (
                    f"No database box on the System Map is named like {box!r}."
                    if box
                    else "The System Map has no database box."
                )
            blocks = [await self._database_block(session, context, c) for c in databases]
        return "\n\n".join(blocks)

    @staticmethod
    async def _database_block(
        session: AsyncSession, context: SolutionContext, component: dict[str, Any]
    ) -> str:
        component_id, name = str(component["id"]), str(component["name"])
        engine = component.get("values", {}).get("engine") or "database"
        sample = await session.scalar(
            select(DbSample)
            .where(
                DbSample.product == context.product,
                DbSample.environment == context.environment,
                DbSample.component_id == component_id,
            )
            .order_by(DbSample.at.desc())
            .limit(1)
        )
        row = await session.scalar(
            select(DbActivity).where(
                DbActivity.product == context.product,
                DbActivity.environment == context.environment,
                DbActivity.component_id == component_id,
            )
        )
        lines = [f"Database box {name} ({engine}):"]
        if sample is not None:
            used = (
                f"{sample.sessions_used}/{sample.sessions_max} sessions in use"
                if sample.sessions_used is not None
                else "sessions in use unknown"
            )
            timing = (
                f"sign-in {sample.connect_ms} ms, query {sample.query_ms} ms"
                if sample.ok and sample.connect_ms is not None
                else f"did not answer ({sample.detail or 'no detail'})"
            )
            lines.append(f"last probe {_ago(sample.at)}: {timing}; {used}")
        if row is None:
            lines.append(
                "No sessions or queries have been collected for it (it needs its read-only "
                "user, and an engine Aegis samples: PostgreSQL, MySQL/MariaDB, SQL Server, Oracle)."
            )
            return "\n".join(lines)
        lines.append(f"activity collected {_ago(row.at)}")
        lines.append("Sessions (longest running first):")
        for s in row.sessions:
            parts = [
                str(s.get(k))
                for k in ("user", "application", "database", "state", "wait")
                if s.get(k)
            ]
            seconds = f"{s['seconds']} s" if s.get("seconds") is not None else "- s"
            lines.append(f"- {' / '.join(parts) or '-'} / {seconds}: {s.get('query') or '-'}")
        if not row.sessions:
            lines.append("- (none listed)")
        lines.append("Slowest queries (by mean time):")
        for q in row.slow_queries:
            lines.append(
                f"- {q.get('calls')} calls, mean {q.get('mean_ms')} ms, total "
                f"{q.get('total_ms')} ms: {q.get('query') or '-'}"
            )
        if not row.slow_queries:
            lines.append("- (none available)")
        if row.note:
            lines.append(f"Note: {row.note}")
        return "\n".join(lines)
