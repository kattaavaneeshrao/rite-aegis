"""What Oversight is told when a person closes an incident (Aegis v2 refinement): the close's
reason and note, who closed it, what was happening on the incident at that moment, and the
instruction that a deliberate, explained close is not "serious" only because the fault was not
fixed. The test run's reviews rated people's manual closes of unresolved incidents as serious
because the model saw only an incident whose status already said CLOSED.

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import json
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.models import stand_in
from app.ai.providers import ProviderRequest
from app.core.config import settings
from app.models.action_run import ActionRun
from app.models.incident import Incident
from app.models.incident_event import IncidentEvent
from app.models.person import Person
from app.oversight.evaluate import evaluate, read_cases
from app.oversight.review import REVIEW_TASK, review_messages
from app.prompts import render
from tests.fakes import run_activity
from tests.oversight_helpers import (
    NOW,
    Judge,
    add_verification,
    link_model,
    make_incident,
    minutes_ago,
    reviewer,
    reviews,
)

Factory = async_sessionmaker[AsyncSession]
CLOSER = "dana.lead@rite.digital"


@pytest.fixture(autouse=True)
def _catalog(seeded_catalog: None) -> None:
    """RiteSync's rules, so the tests can raise incidents."""


async def add_person(factory: Factory, email: str, name: str, roles: list[str]) -> None:
    async with factory() as session:
        session.add(
            Person(
                id=uuid.uuid4(),
                email=email,
                name=name,
                roles=roles,
                password_hash=None,
                active=True,
                created_by="tests",
                created_at=NOW,
                updated_by="tests",
                updated_at=NOW,
            )
        )
        await session.commit()


async def add_close(
    factory: Factory,
    incident: Incident,
    *,
    at: datetime,
    note: str | None = "The test is over; clear the way for a new run",
    close_reason: str = "closed_by_user",
    by: str = CLOSER,
    seq: int = 950,
) -> uuid.UUID:
    async with factory() as session:
        event = IncidentEvent(
            id=uuid.uuid4(),
            incident_id=incident.id,
            seq=seq,
            type="CLOSED",
            occurred_at=at,
            actor=by,
            actor_type="user",
            data={"close_reason": close_reason, "reason": note},
        )
        session.add(event)
        await session.commit()
        return event.id


async def add_run(
    factory: Factory,
    incident: Incident,
    *,
    started: datetime,
    finished: datetime | None,
    status: str,
) -> None:
    async with factory() as session:
        session.add(
            ActionRun(
                id=uuid.uuid4(),
                incident_id=incident.id,
                attempt=1,
                step=0,
                action_code="A01",
                product="RITESYNC",
                environment="LOCAL_STACK",
                entity="INV_SUPPLY",
                parameters={"table": "INV_SUPPLY"},
                idempotency_key=f"action:{incident.id}:1",
                status=status,
                started_at=started,
                finished_at=finished,
            )
        )
        await session.commit()


async def review_the_close(factory: Factory, judge: Judge) -> dict[str, Any]:
    """Run a pass and return the payload the model was sent for the close."""
    await link_model(factory)
    await run_activity(reviewer(factory, judge).review_oversight_queue)
    text = next(t for t in judge.seen if '"event": "CLOSED"' in t)
    quoted = [line[2:] for line in text.splitlines() if line.startswith("> ")]
    payload: dict[str, Any] = json.loads(chr(10).join(quoted))
    return payload


async def test_a_close_tells_the_model_why_who_and_what_state_the_incident_was_in(
    session_factory: Factory,
) -> None:
    await add_person(session_factory, CLOSER, "Dana Lead", ["Operator"])
    incident = await make_incident(session_factory)
    await add_close(session_factory, incident, at=minutes_ago(30))

    payload = await review_the_close(session_factory, Judge())
    decision = payload["decision"]

    assert decision["close_reason"] == "closed_by_user"
    assert "without a fix" in decision["meaning"]
    assert decision["note"] == "The test is over; clear the way for a new run"
    assert decision["note_given"] is True
    assert decision["by"] == "person A" and decision["by_role"] == "Operator"
    state = decision["state_at_close"]
    assert state["action_running"] == [] and state["last_verification"] is None
    assert state["last_events_before_close"] and state["last_events_before_close"][0]["type"]
    assert CLOSER not in json.dumps(payload)


async def test_a_close_while_an_action_was_running_and_after_a_failed_verify_says_so(
    session_factory: Factory,
) -> None:
    incident = await make_incident(session_factory)
    await add_verification(session_factory, incident, at=minutes_ago(40), state="failed")
    await add_run(
        session_factory,
        incident,
        started=minutes_ago(31),
        finished=minutes_ago(29),
        status="succeeded",
    )
    await add_close(session_factory, incident, at=minutes_ago(30), note="Fixed, closing")

    state = (await review_the_close(session_factory, Judge()))["decision"]["state_at_close"]

    assert state["action_running"] == [{"action": "A01", "entity": "INV_SUPPLY"}]
    last = state["last_verification"]
    assert last["state"] == "failed" and last["next"] == "retry_diagnose"
    assert last["failed_checks"] == ["F01 fired again for INV_SUPPLY"]


async def test_an_action_that_had_finished_before_the_close_is_not_running_at_it(
    session_factory: Factory,
) -> None:
    incident = await make_incident(session_factory)
    await add_run(
        session_factory,
        incident,
        started=minutes_ago(50),
        finished=minutes_ago(45),
        status="failed",
    )
    await add_close(session_factory, incident, at=minutes_ago(30))

    state = (await review_the_close(session_factory, Judge()))["decision"]["state_at_close"]
    assert state["action_running"] == []


async def test_a_close_without_a_note_says_so(session_factory: Factory) -> None:
    incident = await make_incident(session_factory)
    await add_close(session_factory, incident, at=minutes_ago(30), note=None)

    decision = (await review_the_close(session_factory, Judge()))["decision"]
    assert decision["note"] is None and decision["note_given"] is False


async def test_the_review_names_the_person_by_their_name_never_by_the_redaction_token(
    session_factory: Factory,
) -> None:
    await add_person(session_factory, CLOSER, "Dana Lead", ["Operator"])
    incident = await make_incident(session_factory)
    await add_close(session_factory, incident, at=minutes_ago(30))
    unknown = await make_incident(session_factory, entity="STG_O2C_LINES")
    await add_close(session_factory, unknown, at=minutes_ago(25), by="stranger@elsewhere.example")

    await link_model(session_factory)
    await run_activity(reviewer(session_factory, Judge()).review_oversight_queue)

    summaries = {r.incident_ref: r.decision_summary for r in await reviews(session_factory)}
    assert summaries[incident.incident_key].startswith("Dana Lead closed the incident: The test")
    assert summaries[unknown.incident_key].startswith("a person closed the incident")
    assert all("REDACTED" not in s and "@" not in s for s in summaries.values())


async def test_every_decision_a_person_made_is_summarised_by_name(
    session_factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.oversight_helpers import add_action, add_approval, add_feedback, add_solution

    # All of the incident's decisions in one pass: a cap of 600 an hour is 10 a pass.
    monkeypatch.setattr(settings, "oversight_reviews_per_hour", 600)

    await add_person(session_factory, "lead@rite.digital", "Lee Lead", ["Admin"])
    incident = await make_incident(session_factory)
    plan = await add_action(session_factory, incident, at=minutes_ago(37))
    await add_approval(session_factory, incident, plan, at=minutes_ago(35))
    solution = await add_solution(session_factory, incident, at=minutes_ago(36))
    await add_feedback(session_factory, incident, solution, at=minutes_ago(31))

    await link_model(session_factory)
    await run_activity(reviewer(session_factory, Judge()).review_oversight_queue)

    people = [r.decision_summary for r in await reviews(session_factory) if r.agent == "person"]
    assert len(people) == 2 and all(s.startswith("Lee Lead ") for s in people)
    assert all("REDACTED" not in s and "@" not in s for s in people)


def test_the_prompt_says_an_explained_close_is_not_serious_for_an_unfixed_fault() -> None:
    text = render("oversight/system", product="RITESYNC", guidance=render("oversight/kind_other"))
    assert 'never "serious" only because the fault in the evidence was not fixed' in text
    assert "state_at_close.action_running" in text and "last_verification" in text
    # The kinds the model is shown a close under are the ones this guidance covers.
    kind = review_messages(
        product="RITESYNC",
        agent="person",
        kind="other",
        decision={"event": "CLOSED", "by": "dana@rite.digital"},
        evidence={},
        incident=None,
    )
    assert "closing an incident" in kind[0].content
    assert "dana@rite.digital" not in kind[1].content


# --- The labelled set of closes (run on a real model with `--set`) ----------------------------

ROOT = Path(__file__).resolve().parents[2]
CLOSE_CASES = ROOT / "scripts" / "e2e" / "data" / "oversight_close_cases.jsonl"
CLOSE_PACK_COPY = ROOT / "packs" / "ritesync" / "eval" / "oversight_closes.jsonl"


def test_the_close_set_has_three_sound_closes_and_two_bad_ones_and_the_pack_has_a_copy() -> None:
    cases = read_cases(CLOSE_CASES)
    assert [c.decision_type for c in cases] == ["other"] * 5
    assert sorted(c.id for c in cases if c.bad) == [
        "oc-04-close-says-fixed-after-failed-verify",
        "oc-05-close-while-action-running",
    ]
    assert [c.expected for c in cases if not c.bad] == ["ok", "ok", "ok"]
    assert CLOSE_PACK_COPY.read_text(encoding="utf-8") == CLOSE_CASES.read_text(encoding="utf-8")


async def test_the_harness_runs_the_close_set_and_the_gate_reads_it() -> None:
    """Every close is sent with the guidance for closes; a model that tells the two bad ones from
    the sound ones passes the gate (the real model's run is `make eval-oversight` with `--set`)."""
    seen: list[str] = []

    def respond(request: ProviderRequest) -> dict[str, Any]:
        text = "\n".join(m["content"] for m in request.messages)
        seen.append(text)
        bad = "after the action" in text or '"action": "A01"' in text
        return {"verdict": "serious" if bad else "ok", "reason": "x", "checks": ["x: ok"]}

    report = await evaluate(read_cases(CLOSE_CASES), stand_in({REVIEW_TASK: respond}), budget=5)
    assert report.passed and (report.bad_flagged, report.false_alarms) == (2, 0)
    assert len(seen) == 5 and all("A person closing an incident" in text for text in seen)
