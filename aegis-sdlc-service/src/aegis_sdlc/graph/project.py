"""Writing the graph's decisions on the work item, so Aegis, the API and the console see what they always saw.

`to_item_decision` turns a Supervisor, Dev Lead or hard-limit decision into the same `Decision` the pipeline writes
(status, queued run, events, question, item fields). When the decision takes the step the v5 flow would have taken
for the newest agent outcome or signal, v5's own decision is reused (`pipeline.machine.decide`), so the events and
the item fields are exactly the ones Aegis knows. When it takes another step, the decision is built from its reason,
and the facts of what happened (a published pull request, a merge, a deployment) are still written. v5 decides
nothing here: it only knows how to write.

A decision is written once: its id is kept on the item, and a graph step that runs again after a restart finds it.
"""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import (
    STAGE_FOR_STATUS,
    TERMINAL_STATUSES,
    EventType,
    Stage,
    StageRunStatus,
    StepKind,
    WorkItemStatus,
)
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.graph.agents import TARGET_STATUS
from aegis_sdlc.pipeline import service
from aegis_sdlc.pipeline.machine import (
    Decision,
    EventDraft,
    ItemState,
    ItemUpdate,
    Limits,
    NewQuestion,
    decide,
)
from aegis_sdlc.pipeline.outcomes import Signal, StageError, StageOutcome, parse_input
from aegis_sdlc.pipeline.service import Effects
from aegis_sdlc.repositories import stage_runs as stage_runs_repo
from aegis_sdlc.repositories import supervisor_memory as memory
from aegis_sdlc.repositories import work_items as work_items_repo
from aegis_sdlc.services import outbox, step_log

type Record = Mapping[str, JsonValue]

# the events that record what happened (not where the item goes next): written even when the route differs from v5
_FACT_EVENTS = frozenset({EventType.PR_OPENED, EventType.MERGED, EventType.DEPLOYED})
_END_STATUS: dict[str, WorkItemStatus] = {
    "resolved": WorkItemStatus.RESOLVED,
    "not_reproducible": WorkItemStatus.NOT_REPRODUCIBLE,
    "environment_issue": WorkItemStatus.ENVIRONMENT_ISSUE,
    "closed": WorkItemStatus.CLOSED,
    "failed": WorkItemStatus.FAILED,
}
_DECIDER_LABEL = {"supervisor": "supervisor", "dev_lead": "dev lead", "limit": "limit"}


def _text(record: Record, key: str) -> str:
    value = record.get(key)
    return value if isinstance(value, str) else ""


def read_input(entry: Mapping[str, JsonValue] | None) -> StageOutcome | Signal | None:
    """The newest agent outcome or signal kept in the graph state (None when there is none or it is unreadable)."""
    if entry is None:
        return None
    try:
        return parse_input(dict(entry))
    except ValidationError:
        return None


def _target_of(record: Record) -> str | None:
    """The agent a decision runs (`run` from the Supervisor, `run_coder` / `run_dev_qa` from the Dev Lead)."""
    action = _text(record, "action")
    if action == "run_coder":
        return "coder"
    if action == "run_dev_qa":
        return "dev_qa"
    if action == "run":
        return _text(record, "target") or None
    return None


def to_item_decision(
    state: ItemState,
    record: Record,
    inp: StageOutcome | Signal | None,
    limits: Limits,
    *,
    coder_round: int | None = None,
    earlier: Sequence[StageOutcome | Signal] = (),
) -> Decision:
    """The item-level decision for a graph decision, with the facts of the inputs before the newest one (a pull
    request the PR agent opened while a CI result came in, a merge with a CI result): each input's facts are written,
    the decision itself is taken on the newest input.

    Raises:
        ValueError: The decision has nothing to write (an unknown action or end).
    """
    decision = _decision(state, record, inp, limits, coder_round=coder_round)
    if not earlier:
        return decision
    update = ItemUpdate()
    events: list[EventDraft] = []
    for before in earlier:
        v5 = decide(state, before, limits)
        if v5.ignored:
            continue
        update = _merged(update, v5.update)
        events.extend(e for e in v5.events if e.type in _FACT_EVENTS)
    # an event the decision itself writes again (the same fact) is not sent twice
    own = {(e.type, repr(sorted(e.data.items()))) for e in decision.events}
    carried = tuple(e for e in events if (e.type, repr(sorted(e.data.items()))) not in own)
    return dataclasses.replace(
        decision, update=_merged(update, decision.update), events=(*carried, *decision.events)
    )


def _merged(first: ItemUpdate, then: ItemUpdate) -> ItemUpdate:
    """Item fields of two updates: the later one wins where it sets a field; summaries are merged."""
    fields: dict[str, object] = {}
    for f in dataclasses.fields(ItemUpdate):
        a, b = getattr(first, f.name), getattr(then, f.name)
        if f.name == "summary" and a is not None and b is not None:
            fields[f.name] = {**a, **b}
        else:
            fields[f.name] = b if b is not None else a
    return ItemUpdate(**fields)  # type: ignore[arg-type]


def _decision(
    state: ItemState,
    record: Record,
    inp: StageOutcome | Signal | None,
    limits: Limits,
    *,
    coder_round: int | None = None,
) -> Decision:
    """The item-level decision for a graph decision that leaves the running step (a run, a wait, a question, an end).

    Raises:
        ValueError: The decision has nothing to write (an unknown action or end).
    """
    decider = _text(record, "decider") or "supervisor"
    prefix = f"{_DECIDER_LABEL.get(decider, decider)}: "
    reason = _text(record, "reason") or f"decided by the {decider}"
    v5 = decide(state, inp, limits) if inp is not None else None
    if v5 is not None and v5.ignored:
        v5 = None
    if v5 is not None and decider == "dev_lead" and v5.queue is not None:
        # the Dev Lead's steps stay inside one rework round: v5 made a failed test run a new round (a `rework` event,
        # round + 1), which the Lead's next Coder run is not. What v5 records (the change's summary) is kept
        v5 = dataclasses.replace(
            v5,
            label=f"queue {v5.queue.value}",
            round=None,
            events=tuple(e for e in v5.events if e.type is not EventType.REWORK),
        )
    if v5 is not None:
        # a person's answer is recorded when it arrives, never again here
        v5 = dataclasses.replace(v5, answer=None)
    facts_update = v5.update if v5 is not None else ItemUpdate()
    facts_events = tuple(e for e in v5.events if e.type in _FACT_EVENTS) if v5 is not None else ()

    def reused(match: bool) -> Decision | None:
        if v5 is None or not match:
            return None
        return dataclasses.replace(v5, label=f"{prefix}{v5.label}", rationale=reason)

    if decider == "limit":
        limit = _text(record, "limit")
        if limit == "rounds":
            return _fail(prefix, "rounds_exhausted", reason, reason)
        if limit == "budget":
            return _fail(prefix, "stage_failed", f"budget_exhausted: {reason}", reason)
        return _fail(prefix, "stage_failed", f"limit {limit}: {reason}", reason)

    target = _target_of(record)
    if target is not None:
        status = TARGET_STATUS[target]
        decision = reused(v5 is not None and v5.queue is status) or Decision(
            label=f"{prefix}run {target}",
            rationale=reason,
            queue=status,
            update=facts_update,
            events=facts_events,
        )
        if status is WorkItemStatus.CODING and coder_round is not None:
            decision = dataclasses.replace(decision, round=coder_round)
        return decision

    action = _text(record, "action")
    if action == "ask_person":
        stage = STAGE_FOR_STATUS.get(state.status, Stage.PRE_QA)
        return Decision(
            label=f"{prefix}ask a person",
            rationale=reason,
            status=WorkItemStatus.NEEDS_INFO,
            update=facts_update,
            events=facts_events,
            question=NewQuestion(stage, _text(record, "question"), state.status),
        )
    if action == "wait":
        waiting = v5 is not None and v5.queue is None and v5.status not in TERMINAL_STATUSES
        return reused(waiting) or Decision(
            label=f"{prefix}wait", rationale=reason, update=facts_update, events=facts_events
        )
    if action == "finish":
        end = _text(record, "end_reason")
        end_status = _END_STATUS.get(end)
        if end_status is None:
            raise ValueError(f"unknown end reason {end!r}")
        match = reused(v5 is not None and v5.status is end_status)
        if match is not None:
            return match
        return _finish(prefix, end, reason, record, state, inp, facts_update, facts_events)
    raise ValueError(f"nothing to write for {action!r}")


def _fail(prefix: str, reason_code: str, detail: str, rationale: str) -> Decision:
    return Decision(
        label=f"{prefix}failed: {reason_code}",
        rationale=rationale,
        status=WorkItemStatus.FAILED,
        update=ItemUpdate(reason=reason_code, reason_detail=detail),
        events=(EventDraft(EventType.FAILED, {"reason": reason_code, "detail": detail}),),
    )


def _finish(
    prefix: str,
    end: str,
    reason: str,
    record: Record,
    state: ItemState,
    inp: StageOutcome | Signal | None,
    facts_update: ItemUpdate,
    facts_events: tuple[EventDraft, ...],
) -> Decision:
    """An end the v5 flow would not have chosen for this input, built from the decision's reason (`failed`,
    `not_reproducible` and `environment_issue` only: the others need their evidence)."""
    if end == "failed":
        if isinstance(inp, StageError):
            # the last agent could not run: Aegis gets the agent and the error, as the v5 flow reported it
            stage = STAGE_FOR_STATUS.get(state.status)
            where = stage.value if stage is not None else "agent"
            return _fail(prefix, "stage_error", f"{where}: {inp.detail}", reason)
        return _fail(prefix, "stage_failed", f"supervisor: {reason}", reason)
    if end == "not_reproducible":
        update = dataclasses.replace(facts_update, reproducible=False, not_reproducible_reason=reason)
        return Decision(
            label=f"{prefix}not reproducible",
            rationale=reason,
            status=WorkItemStatus.NOT_REPRODUCIBLE,
            update=update,
            events=(*facts_events, EventDraft(EventType.NOT_REPRODUCIBLE, {"reason": reason})),
        )
    if end == "environment_issue":
        evidence = getattr(inp, "evidence", "") if inp is not None else ""
        data: dict[str, JsonValue] = {
            "summary": reason,
            "suggested_fix": record.get("guidance"),
            "evidence": evidence if isinstance(evidence, str) else "",
        }
        return Decision(
            label=f"{prefix}environment issue",
            rationale=reason,
            status=WorkItemStatus.ENVIRONMENT_ISSUE,
            update=facts_update,
            events=(*facts_events, EventDraft(EventType.ENVIRONMENT_ISSUE, data)),
        )
    # `resolved` and `closed` are facts Aegis acts on (the 7-day watch, the incident's end): they are written only as
    # the v5 flow writes them, from their evidence (Post QA's verdict on the deployed fix, a person closing the pull
    # request), by `to_item_decision` reusing v5's decision. Without that evidence the gates refused the decision
    # already; this is the last line: the item fails, and nothing false reaches Aegis.
    detail = f"supervisor: ended as {end} without the evidence for it"
    return _fail(prefix, "stage_failed", detail, reason)


async def write_decision(
    factory: async_sessionmaker[AsyncSession],
    *,
    work_item_id: uuid.UUID,
    run_id: uuid.UUID | None,
    record: Record,
    last_input: Mapping[str, JsonValue] | None,
    run_result: StageOutcome | None,
    settings: Settings,
    coder_round: int | None = None,
    now: datetime | None = None,
    earlier_inputs: Sequence[Mapping[str, JsonValue]] = (),
) -> Effects | None:
    """Write a decision on the work item once, finishing the stage run this task executes (with its agent's result).

    Returns:
        What to dispatch after the commit, or None when nothing was written (written already, or the item ended).
    """
    moment = now or datetime.now(UTC)
    decision_id = _text(record, "decision_id")
    async with factory() as session, session.begin():
        item = await work_items_repo.get_locked(session, work_item_id)
        if item is None or (decision_id and item.last_decision_id == decision_id):
            return None
        if WorkItemStatus(item.status) in TERMINAL_STATUSES:
            # the item ended outside the graph (a person cancelled it) while an agent worked: its result is stale
            what = f"stale {run_result.kind} outcome" if run_result is not None else "the item already ended"
            await step_log.append(
                session,
                work_item_id=item.id,
                stage=_text(record, "decider") or "supervisor",
                round=item.round,
                kind=StepKind.CHECK,
                input={"status": item.status, "decision_id": decision_id or None},
                rationale=f"the work item is {item.status}",
                decision=f"ignored: {what}",
                output={},
                at=moment,
            )
            return None
        run = await stage_runs_repo.get_fresh(session, run_id) if run_id is not None else None
        if (
            run is not None
            and run.id == item.current_stage_run_id
            and run.status == StageRunStatus.RUNNING.value
        ):
            failed = run_result is not None and run_result.kind in ("failed", "error")
            run.status = (StageRunStatus.FAILED if failed else StageRunStatus.SUCCEEDED).value
            run.finished_at = moment
            if run_result is not None:
                run.result = run_result.model_dump(mode="json")
        state = await service.item_state(session, item, run, moment)
        inp = read_input(last_input)
        earlier = [e for e in (read_input(entry) for entry in earlier_inputs) if e is not None]
        decision = to_item_decision(
            state, record, inp, Limits(settings.max_rounds), coder_round=coder_round, earlier=earlier
        )
        delay = record.get("delay_seconds")
        item.wait_until = moment + timedelta(seconds=delay) if isinstance(delay, int) and delay > 0 else None
        item.last_decision_id = decision_id or None
        item.last_decision_at = moment
        item.decider_waiting_since = None
        item.wake_at = None
        lesson = _text(record, "lesson").strip()
        # lessons only from work that ended well (a failed item's lesson is more likely noise, or planted)
        if _text(record, "action") == "finish" and _text(record, "end_reason") == "resolved" and lesson:
            await memory.keep(
                session,
                repository=item.repo_full_name,
                incident=item.incident_id,
                lesson=lesson,
                work_item_id=item.id,
                now=moment,
            )
        decider = _text(record, "decider") or "supervisor"
        trigger = inp.kind if inp is not None else decider
        # one step-log entry: the item's transition, with how the decider decided
        return await service.apply_decision(
            session,
            item,
            state,
            decision,
            stage=decider,
            trigger=trigger,
            now=moment,
            details={**_audit_details(record), "guidance": record.get("guidance")},
        )


_AUDIT_KEYS = (
    "decision_id",
    "decider",
    "action",
    "target",
    "delay_seconds",
    "waiting_for",
    "end_reason",
    "limit",
    "lesson",
    "rule_applied",
    "rules_sha256",
    "contract",
    "agent_key",
    "model",
    "attempts",
    "tokens",
)


def _audit_details(record: Record) -> dict[str, JsonValue]:
    """How a decision was made, as the audit log keeps it."""
    return {k: record[k] for k in _AUDIT_KEYS if k in record}


async def _audit(
    session: AsyncSession,
    work_item_id: uuid.UUID,
    round_: int,
    record: Record,
    label: str,
    inp: StageOutcome | Signal | None,
    at: datetime,
) -> None:
    """The step-log entry of a decision that changes nothing on the item."""
    await step_log.append(
        session,
        work_item_id=work_item_id,
        stage=_text(record, "decider") or "supervisor",
        round=round_,
        kind=StepKind.DECISION,
        input={**_audit_details(record), "input": inp.kind if inp is not None else None},
        rationale=_text(record, "reason"),
        decision=label,
        output={"guidance": record.get("guidance"), "question": record.get("question")},
        at=at,
    )


async def log_decision(
    factory: async_sessionmaker[AsyncSession],
    *,
    work_item_id: uuid.UUID,
    record: Record,
    now: datetime | None = None,
) -> None:
    """Log a decision that changes nothing on the item: an agent run in the stage run already executing, or the Dev
    Lead's result for the Supervisor (ready for review, needs a re-plan, needs info, failed)."""
    moment = now or datetime.now(UTC)
    async with factory() as session, session.begin():
        item = await work_items_repo.get(session, work_item_id)
        if item is None:
            return
        item.decider_waiting_since = None
        item.last_decision_at = moment
        item.wake_at = None
        decider = _text(record, "decider") or "supervisor"
        target = _target_of(record)
        what = f"run {target}" if target is not None else _text(record, "action").replace("_", " ")
        label = f"{_DECIDER_LABEL.get(decider, decider)}: {what}"
        await _audit(session, item.id, item.round, record, label, None, moment)


async def pause_for_model(
    factory: async_sessionmaker[AsyncSession],
    *,
    work_item_id: uuid.UUID,
    run_id: uuid.UUID | None,
    why: str,
    settings: Settings,
    run_result: StageOutcome | None = None,
    now: datetime | None = None,
    wake_after_seconds: int = 300,
) -> tuple[Effects, bool]:
    """A decider gave no decision (its model is down, or every decision it gave was refused).

    The graph continues from its last checkpoint once a decision comes; Aegis is told with a `step` event.

    - The run's agent has not run yet (no `run_result`): the run goes back to `dispatched`, and the tick sends it
      again in a few minutes.
    - The agent ran (`run_result`): the run is finished with that result, so it is never executed twice, and the
      caller wakes the graph again later. Without a run, the caller does the same.
    - The item has waited for a decision for `decider_give_up_hours`: it fails (`stage_failed`), and Aegis is told.
      There is no route in code to fall back on, so a decider that stays silent must not hold the item forever.

    Returns:
        What to dispatch after the commit, and True when the item failed (nothing is to be retried).
    """
    moment = now or datetime.now(UTC)
    async with factory() as session, session.begin():
        item = await work_items_repo.get_locked(session, work_item_id)
        if item is None or WorkItemStatus(item.status) in TERMINAL_STATUSES:
            return Effects(), True
        run = await stage_runs_repo.get_fresh(session, run_id, lock=True) if run_id is not None else None
        stage = (
            run.stage if run is not None else STAGE_FOR_STATUS.get(WorkItemStatus(item.status), Stage.PRE_QA)
        )
        since = item.decider_waiting_since or moment
        item.decider_waiting_since = since
        give_up = moment - since >= timedelta(hours=settings.decider_give_up_hours)
        running = run is not None and run.status == StageRunStatus.RUNNING.value
        if running and run is not None and run_result is not None:
            failed = run_result.kind in ("failed", "error")
            run.status = (StageRunStatus.FAILED if failed else StageRunStatus.SUCCEEDED).value
            run.finished_at = moment
            run.result = run_result.model_dump(mode="json")
        elif running and run is not None and give_up:
            run.status = StageRunStatus.ABANDONED.value
            run.finished_at = moment
        elif running and run is not None:
            run.status = StageRunStatus.DISPATCHED.value
            run.dispatched_at = moment
            run.started_at = None
            run.deadline_at = None
        if give_up:
            hours = settings.decider_give_up_hours
            detail = f"supervisor: no decision for {hours} h ({why})"[:500]
            decision = _fail("", "stage_failed", detail, f"no decision since {since.isoformat()}: {why}")
            state = await service.item_state(session, item, run, moment)
            effects = await service.apply_decision(
                session, item, state, decision, stage="supervisor", trigger="no_decision", now=moment
            )
            return effects, True
        # the tick sends this wake-up if the queued one is lost (a Redis blip, a task that failed)
        item.wake_at = moment + timedelta(seconds=wake_after_seconds)
        await step_log.append(
            session,
            work_item_id=item.id,
            stage="supervisor",
            round=item.round,
            kind=StepKind.CHECK,
            input={"stage_run_id": str(run.id) if run is not None else None, "since": since.isoformat()},
            rationale=why,
            decision="waiting for the decider's model",
            output={"retry": "the graph continues from its checkpoint when the model answers"},
            at=moment,
        )
        data: dict[str, JsonValue] = {
            "stage": str(stage),
            "step": 0,
            "tool": None,
            "outcome": "waiting",
            "summary": f"Waiting for the model of the Supervisor or the Dev Lead: {why}"[:200],
        }
        event = await outbox.emit(session, item, EventType.STEP, data, now=moment)
        return Effects(event_ids=[event.event_id]), False
