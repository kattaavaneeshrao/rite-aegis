"""Known faults drafted from unknown faults that were fixed (Catalog, Suggested faults).

An unknown fault (U01) has no rule, so the next time it happens it is unknown again. Once its fix
is confirmed, this drafts the rule that would recognise it, filled in from the incident:

| Rule value | From |
|---|---|
| name | the incident's title (the diagnosis's, once there is one) |
| signature | the cause Diagnose found, else the incident's summary |
| component | the component most of its evidence lines came from |
| detection | a log pattern from its evidence lines, their levels and component; 1 line in 60 s |
| fix | the actions that ran and fixed it, with the table made `{entity}`; none for a code fix |
| tier | Approve when there is a fix to run, else Human |
| priority | the incident's |
| code | the application's next free F code |

In the pattern the parts that vary are wildcards, and the table, when the line names it, is
the rule's entity (the group `entity_id`).

Confirmed means: its fix record was approved (an action fixed it), or the 7-day watch of its
code fix closed with no recurrence. A person then approves or rejects the draft; approving opens
the rule form with these values, which the person can still change before saving. An incident whose
evidence has no log line gets no draft: there is nothing to recognise it by. Drafting never fails
the step that called it: a problem is logged.
"""

import logging
import re
import uuid
from collections import Counter
from datetime import UTC, datetime
from typing import Any

from fastapi import status
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.models.action_run import ActionRun
from app.models.catalog import Rule
from app.models.fault_suggestion import FaultSuggestion
from app.models.incident import Incident
from app.models.solution import IncidentSolution
from app.repositories.audit_repo import AuditRepository
from app.repositories.incident_event_repo import IncidentTimeline
from app.schemas.audit import AuditActor
from app.schemas.rule_detection import RuleDetection
from app.services.platform_rules import UNCLASSIFIED

logger = logging.getLogger(__name__)

ACTOR = AuditActor.system("aegis")
MAX_SAMPLES = 5
MAX_PATTERN_TEXT = 160
ERROR_LEVELS = ("warn", "error", "fatal")
_CODE = re.compile(r"^F([0-9]{2,3})$")
# What varies from one occurrence to the next, as the new-error-type check masks it.
_VARIES = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    r"|\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b"
    r"|\b0x[0-9a-fA-F]+\b|\b[0-9a-fA-F]{16,}\b"
    r"|\"[^\"]*\"|(?<![A-Za-z0-9])'[^']*'"
    r"|(?<![A-Za-z0-9_\-])\d+(?:\.\d+)?(?:ms|s|kb|mb|gb|%)?(?![A-Za-z0-9_])"
)
ENTITY_GROUP = r"(?P<entity_id>[A-Za-z0-9_.$#-]+)"
MESSAGE_KEYS = ("message", "msg", "log", "error", "error_message")


# --- drafting -------------------------------------------------------------------------------


def message_of(line: str) -> str:
    """A log line's message: a JSON line's message field, anything else as it is."""
    import json

    text = line.strip()
    if text.startswith("{"):
        try:
            found = json.loads(text)
        except ValueError:
            return text
        if isinstance(found, dict):
            for key in MESSAGE_KEYS:
                if found.get(key):
                    return str(found[key]).strip()
    return text


def log_pattern(message: str, entity: str | None) -> str | None:
    """A case-insensitive regex that matches this message and its variations: the literal words
    kept, what varies (numbers, ids, addresses, quoted values) made a wildcard, and the entity,
    when the message names it, the named group `entity_id`. None when nothing literal is left."""
    text = " ".join(message.split())[:MAX_PATTERN_TEXT]
    parts: list[str] = []
    named = False
    cursor = 0
    spans: list[tuple[int, int, str]] = [
        (m.start(), m.end(), "vary") for m in _VARIES.finditer(text)
    ]
    if entity and len(entity) >= 3:
        at = text.find(entity)
        if at >= 0 and not any(s < at + len(entity) and at < e for s, e, _ in spans):
            spans.append((at, at + len(entity), "entity"))
    for start, end, kind in sorted(spans):
        if start < cursor:
            continue
        parts.append(re.escape(text[cursor:start]))
        if kind == "entity" and not named:
            parts.append(ENTITY_GROUP)
            named = True
        else:
            parts.append(".*?")
        cursor = end
    parts.append(re.escape(text[cursor:]))
    literal = re.sub(r"[^A-Za-z]", "", "".join(p for p in parts if p not in (".*?", ENTITY_GROUP)))
    if len(literal) < 6:
        return None
    pattern = "".join(parts)
    # Runs of wildcards and spaces collapse; a trailing wildcard says nothing.
    pattern = re.sub(r"(?:\.\*\?\s*){2,}", ".*?", pattern)
    pattern = re.sub(r"(?:\\ )+", r"\\s+", pattern)
    pattern = re.sub(r"(?:\.\*\?)+$", "", pattern)
    return "(?i)" + pattern


def _evidence(incident: Incident) -> list[dict[str, Any]]:
    raw = (incident.diagnostic_pack or {}).get("evidence") or []
    return [item for item in raw if isinstance(item, dict) and str(item.get("line") or "").strip()]


def _plan(runs: list[ActionRun], entity: str) -> list[dict[str, Any]]:
    """The actions that fixed it, in order, once each, with the incident's table made {entity}."""
    steps: list[dict[str, Any]] = []
    seen: set[str] = set()
    for run in runs:
        if run.action_code in seen:
            continue
        seen.add(run.action_code)
        parameters = {
            str(k): ("{entity}" if str(v) == entity else str(v))
            for k, v in (run.parameters or {}).items()
        }
        steps.append({"code": run.action_code, "parameters": parameters})
    return steps[:10]


async def next_code(session: AsyncSession, product_id: uuid.UUID, product: str) -> str:
    """The application's next free F code, past its rules and the suggestions still open."""
    taken = list(
        (await session.execute(select(Rule.code).where(Rule.product_id == product_id))).scalars()
    )
    taken += list(
        (
            await session.execute(
                select(FaultSuggestion.code).where(
                    FaultSuggestion.product == product,
                    FaultSuggestion.status.in_(("pending", "approved")),
                )
            )
        ).scalars()
    )
    numbers = [int(m.group(1)) for code in taken if (m := _CODE.match(code))]
    return f"F{(max(numbers) + 1) if numbers else 1:02d}"


async def build_draft(
    session: AsyncSession, incident: Incident, *, with_actions: bool
) -> tuple[dict[str, Any], str, list[str]] | None:
    """The rule's values, the cause they came from and the sample lines; None when the incident's
    evidence gives no log pattern to recognise it by."""
    evidence = _evidence(incident)
    if not evidence:
        return None
    messages = [message_of(str(e["line"])) for e in evidence]
    pattern = next((p for m in reversed(messages) if (p := log_pattern(m, incident.entity))), None)
    if pattern is None:
        return None
    components = Counter(str(e["component"]) for e in evidence if e.get("component"))
    component = components.most_common(1)[0][0] if components else None
    levels = sorted({str(e.get("level") or "").lower() for e in evidence} & set(ERROR_LEVELS))
    match: dict[str, Any] = {"level": levels or ["error"], "message_regex": pattern}
    if component:
        match["component"] = [component]
    detection = {
        "enabled": True,
        "grouping_window_seconds": 900,
        "match": match,
        "entity": "entity_id",
        "threshold": {"count": 1, "within_seconds": 60},
    }
    try:
        RuleDetection.model_validate(detection)
    except ValidationError as exc:
        logger.warning("No known fault drafted for %s: %s", incident.incident_key, exc)
        return None
    cause: str | None = await session.scalar(
        select(IncidentSolution.cause)
        .where(IncidentSolution.incident_id == incident.id, IncidentSolution.rejected.is_(False))
        .order_by(IncidentSolution.version.desc())
        .limit(1)
    )
    runs = (
        list(
            (
                await session.execute(
                    select(ActionRun)
                    .where(ActionRun.incident_id == incident.id, ActionRun.status == "succeeded")
                    .order_by(ActionRun.attempt)
                )
            ).scalars()
        )
        if with_actions
        else []
    )
    plan = _plan(runs, incident.entity)
    signature = " ".join((cause or incident.summary or incident.title).split())
    name = " ".join((incident.display_title or incident.title).split())
    draft = {
        "name": name[:128],
        "component": (component or incident.entity or "Unknown")[:64],
        "signature": signature[:4000],
        "default_tier": "approve" if plan else "human",
        "default_priority": incident.priority,
        "action_plan": plan,
        "detection": detection,
    }
    samples = [str(e["line"])[:500] for e in evidence[-MAX_SAMPLES:]]
    return draft, signature, samples


async def suggest_from_fix(
    session: AsyncSession,
    incident: Incident,
    *,
    source: str,
    resolution: str,
) -> FaultSuggestion | None:
    """Draft a known fault from a fixed unknown fault, once (a second call finds the first).
    The caller commits. None for a known fault, or when nothing to recognise it by was found."""
    if incident.rule_id != UNCLASSIFIED:
        return None
    existing = await session.scalar(
        select(FaultSuggestion).where(FaultSuggestion.incident_id == incident.id)
    )
    if existing is not None:
        return existing
    built = await build_draft(session, incident, with_actions=source == "fix_record")
    if built is None:
        logger.info(
            "No known fault drafted for %s: no log pattern in its evidence", incident.incident_key
        )
        return None
    draft, cause, samples = built
    now = datetime.now(UTC)
    row = FaultSuggestion(
        id=uuid.uuid4(),
        incident_id=incident.id,
        product_id=incident.product_id,
        product=incident.product,
        environment=incident.environment,
        incident_ref=incident.incident_key,
        source=source,
        code=await next_code(session, incident.product_id, incident.product),
        draft=draft,
        cause=cause,
        resolution=resolution[:4000],
        sample_lines=samples,
        drafted_at=now,
        status="pending",
    )
    session.add(row)
    data = {"suggestion_id": str(row.id), "code": row.code, "name": draft["name"], "source": source}
    await IncidentTimeline(session).append(
        incident.id, "FAULT_SUGGESTED", actor=ACTOR, data=data, occurred_at=now
    )
    await AuditRepository(session).append_block(
        "FAULT_SUGGESTED",
        {"incident_key": incident.incident_key} | data,
        actor=ACTOR,
        target_type="incident",
        target_id=str(incident.id),
        reason="An unknown fault was fixed; a known fault was drafted for a person to approve",
    )
    return row


async def suggest_safely(
    session: AsyncSession, incident_id: uuid.UUID, *, source: str, resolution: str
) -> None:
    """`suggest_from_fix` in its own savepoint, committed; a failure is logged, never raised."""
    try:
        incident = await session.get(Incident, incident_id)
        if incident is None or incident.rule_id != UNCLASSIFIED:
            return
        async with session.begin_nested():
            await suggest_from_fix(session, incident, source=source, resolution=resolution)
        await session.commit()
    except Exception:  # noqa: BLE001 - drafting must never fail the fix's own step
        logger.exception("Could not draft a known fault from incident %s", incident_id)
        await session.rollback()


# --- a person decides ------------------------------------------------------------------------


class FaultSuggestionService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list(
        self, *, product: str | None, status_filter: str | None
    ) -> list[FaultSuggestion]:
        stmt = select(FaultSuggestion)
        if product:
            stmt = stmt.where(FaultSuggestion.product == product.upper())
        if status_filter:
            stmt = stmt.where(FaultSuggestion.status == status_filter)
        stmt = stmt.order_by(FaultSuggestion.drafted_at.desc(), FaultSuggestion.id).limit(200)
        return list((await self.session.execute(stmt)).scalars())

    async def _get(self, suggestion_id: uuid.UUID) -> FaultSuggestion:
        row = (
            await self.session.execute(
                select(FaultSuggestion).where(FaultSuggestion.id == suggestion_id).with_for_update()
            )
        ).scalar_one_or_none()
        if row is None:
            raise AppError(
                status_code=status.HTTP_404_NOT_FOUND,
                code="FAULT_SUGGESTION_NOT_FOUND",
                message=f"No suggested fault {suggestion_id}",
            )
        return row

    async def decide(
        self, suggestion_id: uuid.UUID, *, approve: bool, reason: str, user_email: str
    ) -> FaultSuggestion:
        row = await self._get(suggestion_id)
        if row.status != "pending":
            by = f" by {row.decided_by}" if row.decided_by else ""
            raise AppError(
                status_code=status.HTTP_409_CONFLICT,
                code="ALREADY_DECIDED",
                message=f"This suggested fault was already {row.status}{by}",
                details={"state": row.status, "decided_by": row.decided_by},
            )
        row.status = "approved" if approve else "rejected"
        row.decided_by, row.decided_at, row.decision_reason = user_email, datetime.now(UTC), reason
        await self._record(
            row,
            "FAULT_SUGGESTION_APPROVED" if approve else "FAULT_SUGGESTION_REJECTED",
            user_email,
            reason,
        )
        await self.session.commit()
        return row

    async def adopted(
        self, suggestion_id: uuid.UUID, *, rule_code: str, user_email: str
    ) -> FaultSuggestion:
        """Record the rule an approved suggestion became, once its form was saved."""
        row = await self._get(suggestion_id)
        if row.status not in ("approved", "adopted"):
            raise AppError(
                status_code=status.HTTP_409_CONFLICT,
                code="NOT_APPROVED",
                message="Approve the suggested fault before saving it as a rule",
                details={"state": row.status},
            )
        rule = await self.session.scalar(
            select(Rule).where(Rule.product_id == row.product_id, Rule.code == rule_code.upper())
        )
        if rule is None:
            raise AppError(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                code="RULE_NOT_FOUND",
                message=f"{row.product} has no rule {rule_code.upper()}; save the rule first",
            )
        if row.status != "adopted":
            row.status, row.rule_code, row.adopted_at = "adopted", rule.code, datetime.now(UTC)
            await self._record(
                row, "FAULT_SUGGESTION_ADOPTED", user_email, f"Saved as rule {rule.code}"
            )
            await self.session.commit()
        return row

    async def _record(self, row: FaultSuggestion, event: str, user_email: str, reason: str) -> None:
        actor = AuditActor.user(user_email)
        data = {
            "suggestion_id": str(row.id),
            "code": row.rule_code or row.code,
            "name": row.draft.get("name"),
            "decided_by": user_email,
            "reason": reason,
        }
        await IncidentTimeline(self.session).append(row.incident_id, event, actor=actor, data=data)
        await AuditRepository(self.session).append_block(
            event,
            {"incident_key": row.incident_ref} | data,
            actor=actor,
            target_type="incident",
            target_id=str(row.incident_id),
            reason=reason,
        )
