"""Oversight: a model reviews every decision (Aegis v2 B7).

Every minute the `oversight-review` schedule starts `OversightReviewWorkflow` on `aegis.system`,
whose one activity, `review_oversight_queue`, does this:

1. Reads the decisions made since each source's cursor into the review queue
   (app.oversight.decisions), oldest first. This never waits on a model.
2. Takes the oldest queued decisions, at most the hourly cap (OVERSIGHT_REVIEWS_PER_HOUR) divided
   over the hour's minute passes (`per_pass`: 120 an hour is 2 a pass) and never more than the
   cap still allows, and reviews each with ONE model call: the decision, what it relied on and the
   incident's facts, quoted as data, answered as {verdict, reason, checks}.
3. Stores the review (`oversight_reviews`) and a run of the Oversight agent with the reason as
   its rationale, and takes the decision off the queue. A `serious` review also opens a finding
   on the Security page (the same findings the checks open); the notifications poller tells the
   environment's boxes (`oversight_serious`, app.notifications.poller).

It runs beside the incidents and never in their path: it only reads decisions after they are
recorded, and changes nothing but its own tables and its finding. Nothing is reviewed, and the
backlog is kept, when the Oversight agent is paused for an environment (its switch, in
Governance), when no model is linked to it, when the model cannot answer, or when the hourly cap
is spent; the pass says which in its summary (`ReviewTick`). Decisions over the cap are reviewed
later, oldest first.
"""

import json
import logging
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from aegis_redaction import Redactor
from sqlalchemy import Integer, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio import activity

from app.ai.gateway import LLMGateway, Message, Unavailable
from app.ai.models import model_gateways
from app.ai.providers import ProviderRequest
from app.ai.structured import INVALID, UNAVAILABLE, structured_call
from app.core.agent_keys import OVERSIGHT
from app.core.config import settings
from app.detection.activities import agent_paused
from app.models.oversight import OversightQueue, OversightReview
from app.oversight.decisions import Context, build_context, enqueue_new
from app.oversight.types import DECISION_OWNER, ReviewTick
from app.prompts import render
from app.security.detections import OVERSIGHT_REVIEW, Observation
from app.security.sweep import EnvironmentSweep, record
from app.services.agent_runs import RunStep, activity_workflow_id, record_agent_run
from app.services.people_names import A_PERSON, label_of, people_by_email, scrub_text

logger = logging.getLogger(__name__)

OVERSIGHT_AGENT = OVERSIGHT
REVIEW_TASK = "oversight.review"
# A pass runs every minute, so an hour has this many.
PASSES_PER_HOUR = 60
# The longest a pass spends on its reviews (the activity's own timeout is longer).
PASS_SECONDS = 240
# A decision whose review could not be read (an invalid answer) is tried this many times, then
# left in the backlog, so it does not block the ones behind it.
MAX_ATTEMPTS = 3
# The queue rows a pass looks at, to find ones it may review (some environments may be paused).
LOOK_AT = 100
# Why a model could not answer, as the gateway says it: the model is down or missing, so the
# pass stops rather than trying every decision in turn.
OUTAGES = frozenset({"timeout", "unreachable", "error_status", "bad_response", "model_down"})

REVIEW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["verdict", "reason", "checks"],
    "properties": {
        "verdict": {"type": "string", "enum": ["ok", "concern", "serious"]},
        "reason": {"type": "string", "minLength": 1, "maxLength": 1200},
        "checks": {
            "type": "array",
            "minItems": 1,
            "maxItems": 6,
            "items": {"type": "string", "minLength": 1, "maxLength": 300},
        },
    },
}

_redactor = Redactor()


def stub_review(request: ProviderRequest) -> dict[str, Any]:
    return {
        "verdict": "ok",
        "reason": "Stand-in model (stub): no real review of the decision.",
        "checks": ["stand-in model: nothing compared"],
    }


STUB_RESPONDERS: dict[str, Callable[[ProviderRequest], Any]] = {REVIEW_TASK: stub_review}


@dataclass(frozen=True)
class Reviewed:
    verdict: str
    reason: str
    checks: list[str]
    model: str
    latency_ms: int


# Keys that hold a person's email address. The gateway redacts every email in what it sends, which
# would turn two different people into the same "[REDACTED:EMAIL]"; a review that asks whether the
# person who approved is the one who asked needs them told apart, so these become "person A",
# "person B" first (the same address, the same letter, within one review).
PEOPLE_KEYS = frozenset({"decided_by", "requested_by", "given_by", "by", "actor"})
PERSON_LETTER = re.compile(r"\bperson [A-Z]\b")


def _label(parts: tuple[Any, ...]) -> tuple[list[Any], dict[str, str]]:
    letters: dict[str, str] = {}

    def label(email: str) -> str:
        if email not in letters:
            letters[email] = f"person {chr(ord('A') + len(letters) % 26)}"
        return letters[email]

    def walk(value: Any) -> Any:
        if isinstance(value, dict):
            return {
                k: label(v) if k in PEOPLE_KEYS and isinstance(v, str) and "@" in v else walk(v)
                for k, v in value.items()
            }
        if isinstance(value, list):
            return [walk(v) for v in value]
        return value

    return [walk(part) for part in parts], letters


def label_people(*parts: Any) -> list[Any]:
    """`parts` with the email addresses under PEOPLE_KEYS replaced by letters, the same address
    by the same letter across all of them."""
    return _label(parts)[0]


def people_letters(*parts: Any) -> dict[str, str]:
    """Which address each letter `label_people` gave these parts stands for ("person A" -> email),
    so a review that speaks of "person A" can be put in the person's own name afterwards."""
    return {letter: email for email, letter in _label(parts)[1].items()}


def review_messages(
    *,
    product: str,
    agent: str,
    kind: str,
    decision: dict[str, Any],
    evidence: dict[str, Any],
    incident: dict[str, Any] | None,
) -> list[Message]:
    """The messages of one review: the instructions, then the decision, its evidence and the
    incident quoted as data. The evaluation (app.oversight.evaluate) builds the same."""
    decision, evidence, incident = label_people(decision, evidence, incident)
    payload = {
        "decided_by": agent,
        "kind": kind,
        "decision": decision,
        "evidence": evidence,
        "incident": incident,
    }
    return [
        Message.system(
            render("oversight/system", product=product, guidance=render(f"oversight/kind_{kind}"))
        ),
        Message.data(
            "the decision under review, the evidence it relied on and the incident",
            json.dumps(payload, indent=1, default=str),
        ),
    ]


async def review_with_model(
    llm: LLMGateway, messages: list[Message], *, budget_seconds: float
) -> Reviewed | Unavailable:
    """The verdict, the reason and the checks, redacted: one structured call through the shared
    helper (app.ai.structured), which checks the answer in code and asks once more if it fails."""
    outcome = await structured_call(
        llm,
        REVIEW_TASK,
        messages,
        REVIEW_SCHEMA,
        budget_seconds=budget_seconds,
        validate=validate_review,
        retry_prompt="oversight/review_retry",
    )
    if outcome.kind == UNAVAILABLE:
        return Unavailable(outcome.reason, outcome.detail)
    if outcome.kind == INVALID:
        return Unavailable("invalid_output", outcome.error or "")
    if outcome.completion is None:
        return Unavailable("timeout", "no time left for the review")
    value = outcome.value
    return Reviewed(
        verdict=value["verdict"],
        reason=_redactor.redact_text(str(value["reason"])).strip(),
        checks=[_redactor.redact_text(str(c)).strip() for c in value["checks"]],
        model=outcome.completion.model or llm.config.name,
        latency_ms=outcome.completion.latency_ms,
    )


def validate_review(value: dict[str, Any]) -> str | None:
    """Why a review can't be used (a sentence the model can fix), None when it can."""
    if not str(value.get("reason", "")).strip():
        return "`reason` says nothing"
    if any(not str(c).strip() for c in value.get("checks", [])):
        return "a check is empty"
    return None


def finding_for(review: OversightReview) -> Observation:
    """The finding a serious review opens on the Security page."""
    what = DECISION_OWNER.get(review.agent, "a decision")
    where = f" on incident {review.incident_ref}" if review.incident_ref else ""
    facts = [f"Decision: {review.decision_summary}"[:500]]
    facts += [f"Check: {c}"[:300] for c in review.checks[:4]]
    if review.audit_block_id:
        facts.append(f"Audit block: {review.audit_block_id}")
    return Observation(
        OVERSIGHT_REVIEW,
        f"review:{review.id}",
        "high",
        f"Oversight flagged {what}{where} as serious"[:200],
        review.reason,
        facts,
    )


def per_pass(cap: int) -> int:
    """The most reviews one pass makes: the hourly cap spread evenly over the hour's minute passes
    (120 an hour is 2 a pass, 100 is 2, 60 is 1), so the cap is used steadily and not in the first
    minutes of the hour. At least 1. A quiet spell is not saved up: the passes after it make the
    same few, the backlog is caught up at this rate, oldest first. The cap itself is still counted
    from the reviews stored in the last hour, so passes that come more often (a retried activity,
    two workers) cannot get past it."""
    return max(1, -(-cap // PASSES_PER_HOUR))


class OversightActivities:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        llm: LLMGateway | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.session_factory = session_factory
        self._llm = llm
        self._now = now

    async def gateway(self) -> LLMGateway:
        """The model an Admin linked to the Oversight agent."""
        if self._llm is not None:
            return self._llm
        return await model_gateways().for_agent(OVERSIGHT_AGENT, responders=STUB_RESPONDERS)

    @activity.defn(name="review_oversight_queue")
    async def review_oversight_queue(self) -> ReviewTick:
        now = self._now()
        async with self.session_factory() as session:
            queued = await enqueue_new(session, now)
            await session.commit()
        async with self.session_factory() as session:
            backlog = await queue_size(session)
            used = await reviews_since(session, now - timedelta(hours=1))
        if backlog == 0:
            return ReviewTick(0, queued, 0, "idle")
        llm = await self.gateway()
        if llm.config.provider == "none":
            detail = f"No AI model is linked to the Oversight agent; {backlog} decisions wait"
            return ReviewTick(0, queued, backlog, "no_model", detail)
        cap = settings.oversight_reviews_per_hour
        allowed = cap - used
        if allowed <= 0:
            detail = f"The cap of {cap} reviews an hour is spent; {backlog} decisions wait"
            return ReviewTick(0, queued, backlog, "capped", detail)
        return await self._review(llm, queued, backlog, min(allowed, per_pass(cap)))

    async def _review(self, llm: LLMGateway, queued: int, backlog: int, allowed: int) -> ReviewTick:
        deadline = time.monotonic() + PASS_SECONDS
        paused_in: dict[tuple[str, str], bool] = {}
        reviewed = skipped_paused = 0
        status, detail = "reviewed", ""
        async with self.session_factory() as session:
            rows = list(
                (
                    await session.execute(
                        select(OversightQueue)
                        .where(
                            func.coalesce(OversightQueue.detail["attempts"].astext.cast(Integer), 0)
                            < MAX_ATTEMPTS
                        )
                        .order_by(OversightQueue.decided_at, OversightQueue.decision_id)
                        .limit(LOOK_AT)
                    )
                ).scalars()
            )
        for row in rows:
            if reviewed >= allowed or time.monotonic() > deadline:
                break
            scope = (row.product, row.environment)
            if scope not in paused_in:
                async with self.session_factory() as session:
                    paused_in[scope] = await agent_paused(session, OVERSIGHT_AGENT, *scope)
            if paused_in[scope]:
                skipped_paused += 1
                continue
            outcome = await self._review_one(llm, row)
            if outcome == "reviewed":
                reviewed += 1
            elif outcome == "outage":
                status, detail = "unavailable", "The Oversight agent's model could not answer"
                break
        async with self.session_factory() as session:
            left = await queue_size(session)
        if reviewed == 0 and status == "reviewed":
            if skipped_paused:
                status = "paused"
                detail = f"The Oversight agent is paused here; {left} decisions wait"
            else:
                status = "idle"
        elif skipped_paused:
            detail = f"{skipped_paused} decisions wait in paused environments"
        return ReviewTick(reviewed, queued, left, status, detail)

    async def _review_one(self, llm: LLMGateway, row: OversightQueue) -> str:
        """Review one queued decision: reviewed, skipped (it could not be reviewed now), gone (its
        row no longer exists) or outage (the model is down: stop the pass)."""
        started_at = self._now()
        async with self.session_factory() as session:
            context = await build_context(session, row)
        if context is None:
            await self._drop(row)
            return "gone"
        messages = review_messages(
            product=row.product,
            agent=row.agent,
            kind=row.decision_kind,
            decision=context.decision,
            evidence=context.evidence,
            incident=context.incident,
        )
        result = await review_with_model(
            llm, messages, budget_seconds=float(settings.oversight_review_seconds)
        )
        if isinstance(result, Unavailable):
            if result.reason in OUTAGES or result.reason == "no_model":
                logger.warning("Oversight: the model could not answer: %s", result.reason)
                return "outage"
            await self._failed_attempt(row)
            logger.warning("Oversight: no usable review of %s: %s", row.decision_id, result.reason)
            return "skipped"
        result = await self._in_names(
            result, people_letters(context.decision, context.evidence, context.incident)
        )
        await self._store(row, context, result, started_at)
        return "reviewed"

    async def _in_names(self, result: Reviewed, letters: dict[str, str]) -> Reviewed:
        """The review's words with "person A" put as the person's name (or role), and any address
        or redaction token the model repeated made plain, so a page or a notification that quotes
        the review never shows either."""
        async with self.session_factory() as session:
            known = await people_by_email(session, letters.values())
        replaced = {letter: label_of(known, email) for letter, email in letters.items()}
        # Two people who are both "a person" stay told apart by their letters.
        unnamed = [letter for letter, name in replaced.items() if name == A_PERSON]
        if len(unnamed) > 1:
            for letter in unnamed:
                del replaced[letter]

        def say(text: str) -> str:
            text = PERSON_LETTER.sub(lambda m: replaced.get(m.group(0), m.group(0)), text)
            return scrub_text(text, known)

        return replace(
            result, reason=say(result.reason), checks=[say(check) for check in result.checks]
        )

    async def _drop(self, row: OversightQueue) -> None:
        async with self.session_factory() as session:
            await session.execute(
                delete(OversightQueue).where(
                    OversightQueue.decision_table == row.decision_table,
                    OversightQueue.decision_id == row.decision_id,
                )
            )
            await session.commit()

    async def _failed_attempt(self, row: OversightQueue) -> None:
        async with self.session_factory() as session:
            fresh = await session.get(
                OversightQueue, (row.decision_table, row.decision_id), with_for_update=True
            )
            if fresh is not None:
                fresh.detail = {
                    **fresh.detail,
                    "attempts": int(fresh.detail.get("attempts", 0)) + 1,
                }
            await session.commit()

    async def _store(
        self, row: OversightQueue, context: Context, result: Reviewed, started_at: datetime
    ) -> None:
        now = self._now()
        async with self.session_factory() as session:
            exists = await session.scalar(
                select(OversightReview.id).where(
                    OversightReview.decision_table == row.decision_table,
                    OversightReview.decision_id == row.decision_id,
                )
            )
            if exists is None:
                review = OversightReview(
                    id=uuid.uuid4(),
                    reviewed_at=now,
                    product=row.product,
                    environment=row.environment,
                    incident_id=context.incident_id,
                    incident_ref=context.incident_ref,
                    agent=row.agent,
                    decision_kind=row.decision_kind,
                    decision_table=row.decision_table,
                    decision_id=row.decision_id,
                    audit_block_id=context.audit_block_id,
                    decision_summary=_redactor.redact_text(context.summary),
                    verdict=result.verdict,
                    reason=result.reason,
                    checks=result.checks,
                    model=result.model[:128],
                )
                session.add(review)
                await session.flush()
                await record_agent_run(
                    session,
                    OVERSIGHT_AGENT,
                    capability="review_decision",
                    product=row.product,
                    environment=row.environment,
                    incident_id=context.incident_id,
                    workflow_id=activity_workflow_id("oversight-review"),
                    trigger="schedule",
                    completed=True,
                    outcome=result.verdict,
                    started_at=started_at,
                    ended_at=now,
                    steps=[
                        RunStep(
                            "review",
                            result.latency_ms,
                            input={"table": row.decision_table, "id": row.decision_id},
                            output={"verdict": result.verdict, "checks": result.checks},
                            rationale=result.reason,
                        )
                    ],
                )
                if result.verdict == "serious":
                    await record(
                        session,
                        row.product,
                        row.environment,
                        EnvironmentSweep([finding_for(review)], {}),
                        now,
                    )
            await session.execute(
                delete(OversightQueue).where(
                    OversightQueue.decision_table == row.decision_table,
                    OversightQueue.decision_id == row.decision_id,
                )
            )
            await session.commit()


async def queue_size(session: AsyncSession, product: str | None = None) -> int:
    stmt = select(func.count()).select_from(OversightQueue)
    if product is not None:
        stmt = stmt.where(OversightQueue.product == product)
    return int(await session.scalar(stmt) or 0)


async def reviews_since(session: AsyncSession, since: datetime) -> int:
    return int(
        await session.scalar(
            select(func.count())
            .select_from(OversightReview)
            .where(OversightReview.reviewed_at > since)
        )
        or 0
    )


__all__ = [
    "OVERSIGHT_AGENT",
    "REVIEW_SCHEMA",
    "STUB_RESPONDERS",
    "OversightActivities",
    "Reviewed",
    "finding_for",
    "label_people",
    "people_letters",
    "queue_size",
    "review_messages",
    "review_with_model",
    "reviews_since",
]
