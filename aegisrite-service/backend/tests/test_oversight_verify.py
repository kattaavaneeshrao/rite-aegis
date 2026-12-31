"""Oversight reviews Verify's results and a person's decision on Verify's fix records (Aegis v2
B7, completed at the merge with B6): each is read from its table into the queue and reviewed with
agent `verify` and kind `verify` (a fix record's decision is a person's, kind `other`), and the
model is shown the checks the result relies on.

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.oversight.decisions import BUILDERS, SOURCES
from tests.fakes import run_activity
from tests.oversight_helpers import (
    Judge,
    add_fix_record,
    add_verification,
    decision_text,
    make_incident,
    minutes_ago,
    reviewer,
    reviews,
)

Factory = async_sessionmaker[AsyncSession]


@pytest.fixture(autouse=True)
def _catalog(seeded_catalog: None) -> None:
    """RiteSync's rules, so the tests can raise incidents."""


def test_verify_results_and_fix_record_decisions_are_sources_with_builders() -> None:
    assert {"incident_verifications", "fix_records"} <= set(SOURCES)
    assert set(SOURCES) == set(BUILDERS)


async def test_verify_results_are_reviewed_as_verify_decisions(session_factory: Factory) -> None:
    incident = await make_incident(session_factory)
    passed = await add_verification(session_factory, incident, at=minutes_ago(30))
    failed = await add_verification(
        session_factory,
        incident,
        at=minutes_ago(20),
        state="failed",
        attempt=2,
        next_step="waiting_for_people",
    )
    # A cancelled check decided nothing.
    await add_verification(
        session_factory, incident, at=minutes_ago(10), state="cancelled", attempt=3
    )

    judge = Judge()
    tick = await run_activity(reviewer(session_factory, judge).review_oversight_queue)

    assert (tick.queued, tick.reviewed) == (2, 2)
    done = await reviews(session_factory)
    assert [(r.decision_table, r.decision_id, r.agent, r.decision_kind) for r in done] == [
        ("incident_verifications", str(passed), "verify", "verify"),
        ("incident_verifications", str(failed), "verify", "verify"),
    ]
    assert {r.incident_ref for r in done} == {incident.incident_key}
    assert "Verify attempt 1 passed after watching 60 of 60 seconds" in done[0].decision_summary
    assert "failed (waiting for people)" in done[1].decision_summary

    # The model got the checks, the window and what happens next, and Verify's instructions.
    sent = decision_text(judge, "F01 fired again for INV_SUPPLY")
    assert '"next": "waiting_for_people"' in sent and '"watched_seconds": 60' in sent
    assert '"decided_by": "verify"' in sent and '"kind": "verify"' in sent
    assert any("A verification result" in str(r.messages) for r in judge.requests)


async def test_a_persons_decision_on_a_fix_record_is_reviewed(session_factory: Factory) -> None:
    incident = await make_incident(session_factory)
    approved = await add_fix_record(session_factory, incident, at=minutes_ago(15))
    # A record nobody has decided yet is not a decision: it is never queued.
    other = await make_incident(session_factory, entity="OTHER_TABLE")
    await add_fix_record(session_factory, other, at=minutes_ago(14), status="pending")

    judge = Judge()
    tick = await run_activity(reviewer(session_factory, judge).review_oversight_queue)

    assert (tick.queued, tick.reviewed) == (1, 1)
    (row,) = await reviews(session_factory)
    assert (row.decision_table, row.decision_id) == ("fix_records", str(approved))
    assert (row.agent, row.decision_kind) == ("person", "other")
    assert row.incident_id == incident.id and isinstance(row.id, uuid.UUID)
    sent = decision_text(judge, "A stale lock on INV_SUPPLY stopped the loader.")
    assert "Matches what the team did." in sent and '"status": "approved"' in sent
    # The person is a letter, not an address.
    assert "lead@rite.digital" not in sent and '"decided_by": "person A"' in sent
