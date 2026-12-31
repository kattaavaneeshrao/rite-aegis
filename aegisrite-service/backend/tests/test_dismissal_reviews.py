"""The dismissal log and its weekly review (story 15, AC11)."""

import json
import os
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.detection.evaluate import read_cases
from app.detection.reviews import (
    choose,
    evaluation_case,
    export_cases,
    last_full_week,
    sample_week,
    week_of,
)
from app.models.detection import DetectionCandidate, DetectionDecision, DismissalReview
from app.schemas.signals import Candidate
from tests.helpers import auth_headers
from tests.test_detection_activities import candidate_json, receive

WEEK = date(2026, 10, 5)  # a Monday


def test_weeks_start_on_monday() -> None:
    assert week_of(date(2026, 10, 8)) == WEEK  # a Thursday
    assert week_of(WEEK) == WEEK
    assert last_full_week(date(2026, 10, 12)) == WEEK  # the Monday after


def ids(n: int) -> list[uuid.UUID]:
    return [uuid.UUID(int=i + 1) for i in range(n)]


def test_every_low_confidence_dismissal_and_twenty_more_at_random_are_reviewed() -> None:
    sure, unsure = ids(30), [uuid.UUID(int=100 + i) for i in range(3)]
    decisions = (
        [(d, 0.95) for d in sure] + [(d, 0.5) for d in unsure] + [(uuid.UUID(int=999), None)]
    )
    picks = choose(decisions, week=WEEK, confidence_below=0.9, random_count=20)
    reasons = [reason for _, reason in picks]
    assert reasons.count("low_confidence") == 4  # three below 0.9, one with no confidence
    assert reasons.count("random") == 20
    # The same week always gives the same sample.
    assert picks == choose(decisions, week=WEEK, confidence_below=0.9, random_count=20)


def test_a_quiet_week_reviews_all_it_has() -> None:
    picks = choose([(d, 0.99) for d in ids(5)], week=WEEK, confidence_below=0.9, random_count=20)
    assert len(picks) == 5


def review(**changes: Any) -> DismissalReview:
    fields: dict[str, Any] = {
        "decision_id": uuid.uuid4(),
        "candidate_id": "01JA9Z00000000000000000001",
        "product": "RITESYNC",
        "environment": "LOCAL_STACK",
        "week": WEEK,
        "sampled_reason": "low_confidence",
        "verdict": "should_have_been_incident",
        "expected_rule": None,
        "reviewer": "operator@aegis.test",
        "note": "loads were failing",
    }
    return DismissalReview(**(fields | changes))


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, {"outcome": "new_anomaly"}),
        ({"expected_rule": "F03"}, {"outcome": "known_fault", "rule_code": "F03"}),
        ({"verdict": "correct"}, {"outcome": "noise"}),
    ],
)
def test_a_reviewed_dismissal_becomes_a_labelled_case(
    changes: dict[str, Any], expected: dict[str, Any], tmp_path: Path
) -> None:
    candidate = Candidate.model_validate(candidate_json())
    case = evaluation_case(review(**changes), candidate)
    assert case["expected"] == expected
    assert case["source"].startswith("dismissal review, week of 2026-10-05, by operator@aegis.test")
    # The evaluation reads it back.
    path = tmp_path / "missed.jsonl"
    path.write_text(json.dumps(case) + "\n", encoding="utf-8")
    [read] = read_cases(path, "RITESYNC")
    assert read.expected_outcome == expected["outcome"]
    assert read.candidate.evidence[0].line == candidate.evidence[0].line


@pytest.mark.skipif(
    os.environ.get("AEGIS_WORKFLOW_TESTS") != "1",
    reason="Set AEGIS_WORKFLOW_TESTS=1 to run workflow tests against Core's test server",
)
async def test_the_review_workflow_samples_through_its_activity() -> None:
    from temporalio import activity
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker

    from app.detection.reviews import SampleRequest
    from app.workflows.reviews import DismissalReviewWorkflow

    asked: list[SampleRequest] = []

    @activity.defn(name="sample_dismissals")
    async def sample_dismissals(request: SampleRequest) -> int:
        asked.append(request)
        return 7

    env = await WorkflowEnvironment.start_time_skipping()
    try:
        async with Worker(
            env.client,
            task_queue="aegis.system",
            workflows=[DismissalReviewWorkflow],
            activities=[sample_dismissals],
        ):
            result = await env.client.execute_workflow(
                DismissalReviewWorkflow.run,
                SampleRequest(),
                id="dismissal-review-test",
                task_queue="aegis.system",
            )
    finally:
        await env.shutdown()
    assert result == 7 and asked == [SampleRequest()]


# --- against PostgreSQL -----------------------------------------------------------------------


async def dismissed(
    session_factory: async_sessionmaker[AsyncSession],
    n: int,
    *,
    confidence: float | None,
    decided_at: datetime,
    shadow: bool = False,
) -> str:
    """A candidate the agent called noise, decided at `decided_at`."""
    body = candidate_json(
        n,
        kind="new_error_type",
        rule_code=None,
        match=None,
        entity=None,
        group_key=f"anomaly:ritesync-ui:{n}",
        component="ritesync-ui",
    )
    ref = await receive(session_factory, body)
    async with session_factory() as session:
        row = await session.get(DetectionCandidate, ref.candidate_id)
        assert row is not None
        row.status = "dismissed"
        session.add(
            DetectionDecision(
                candidate_id=ref.candidate_id,
                product="RITESYNC",
                environment="LOCAL_STACK",
                workflow_id=row.workflow_id,
                decided_by="agent",
                outcome="noise",
                confidence=confidence,
                reasoning="the logging pilot's own probe",
                latency_ms=10,
                shadow=shadow,
                decided_at=decided_at,
            )
        )
        await session.commit()
    return ref.candidate_id


def in_week(hours: int) -> datetime:
    return datetime(2026, 10, 5, tzinfo=UTC) + timedelta(hours=hours)


async def test_the_week_is_sampled_once_and_other_weeks_and_shadows_are_left_out(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    for n in range(1, 25):
        await dismissed(session_factory, n, confidence=0.95, decided_at=in_week(n))
    unsure = await dismissed(session_factory, 30, confidence=0.6, decided_at=in_week(30))
    await dismissed(session_factory, 31, confidence=0.6, decided_at=in_week(24 * 8))  # next week
    await dismissed(session_factory, 32, confidence=0.6, decided_at=in_week(5), shadow=True)

    async with session_factory() as session:
        added = await sample_week(session, WEEK, confidence_below=0.9, random_count=20)
    async with session_factory() as session:
        again = await sample_week(session, WEEK, confidence_below=0.9, random_count=20)
        reviews = (await session.execute(select(DismissalReview))).scalars().all()
    # Run again, the random part doesn't top up past 20 from the 4 left over.
    assert (added, again) == (21, 0)
    low = [r for r in reviews if r.sampled_reason == "low_confidence"]
    assert [r.candidate_id for r in low] == [unsure]

    # A low-confidence dismissal recorded late is still added; nothing random is.
    late = await dismissed(session_factory, 33, confidence=0.5, decided_at=in_week(40))
    async with session_factory() as session:
        assert await sample_week(session, WEEK, confidence_below=0.9, random_count=20) == 1
        last = (
            await session.execute(
                select(DismissalReview).where(DismissalReview.candidate_id == late)
            )
        ).scalar_one()
    assert last.sampled_reason == "low_confidence"


async def test_the_api_lists_the_log_and_the_sample_and_takes_verdicts(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    probe = await dismissed(session_factory, 1, confidence=0.6, decided_at=in_week(3))
    async with session_factory() as session:
        await sample_week(session, WEEK, confidence_below=0.9, random_count=0)
    headers = await auth_headers(db_client, "OnCall")  # any role may review

    log = (
        await db_client.get("/api/v1/detection/dismissals?week=2026-10-08", headers=headers)
    ).json()
    [entry] = log["data"]
    assert (entry["candidate_id"], entry["kind"], entry["confidence"]) == (
        probe,
        "new_error_type",
        0.6,
    )

    sample = (
        await db_client.get("/api/v1/detection/reviews?week=2026-10-05", headers=headers)
    ).json()
    [item] = sample["data"]
    assert (item["candidate_id"], item["sampled_reason"], item["verdict"]) == (
        probe,
        "low_confidence",
        None,
    )

    no_note = await db_client.post(
        f"/api/v1/detection/reviews/{item['id']}",
        json={"verdict": "should_have_been_incident"},
        headers=headers,
    )
    assert no_note.status_code == 422
    done = await db_client.post(
        f"/api/v1/detection/reviews/{item['id']}",
        json={
            "verdict": "should_have_been_incident",
            "note": "UI down for users",
            "expected_rule": "f03",
        },
        headers=headers,
    )
    assert done.status_code == 200
    missing = await db_client.post(
        f"/api/v1/detection/reviews/{uuid.uuid4()}", json={"verdict": "correct"}, headers=headers
    )
    assert missing.status_code == 404

    async with session_factory() as session:
        [case] = await export_cases(session, product="RITESYNC", include_correct=False)
        assert await export_cases(session, product="OTHERAPP", include_correct=True) == []
    assert case["expected"] == {"outcome": "known_fault", "rule_code": "F03"}
    assert "UI down for users" in case["source"]


async def test_each_application_gets_its_own_sample(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Decision G37: Aegis monitors many applications, and each is reviewed on its own."""
    async with session_factory() as session:
        for product in ("RITESYNC", "OTHERAPP"):
            for n in range(25):
                session.add(
                    DetectionDecision(
                        candidate_id=f"01JA9Z00000000000000{product[0]}{n:05d}",
                        product=product,
                        environment="DEV",
                        workflow_id="detect:test",
                        decided_by="agent",
                        outcome="noise",
                        confidence=0.95,
                        reasoning="harmless",
                        latency_ms=1,
                        shadow=False,
                        decided_at=in_week(n + 1),
                    )
                )
        await session.commit()
    async with session_factory() as session:
        assert await sample_week(session, WEEK, confidence_below=0.9, random_count=20) == 40
        reviews = (await session.execute(select(DismissalReview))).scalars().all()
    by_product = {p: sum(r.product == p for r in reviews) for p in ("RITESYNC", "OTHERAPP")}
    assert by_product == {"RITESYNC": 20, "OTHERAPP": 20}
