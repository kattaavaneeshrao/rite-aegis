"""The shadow comparison report (story 17): the agent's decisions against the fallback's."""

from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.detection.shadow_report import Pair, Side, compare, load_pairs, pairs_from, render
from app.models.detection import DetectionDecision

SINCE = datetime(2026, 10, 15, tzinfo=UTC)


def pair(n: int, agent: tuple[str, str | None, float], fallback: tuple[str, str | None]) -> Pair:
    return Pair(f"c{n}", Side(*agent), Side(*fallback))


PAIRS = [
    pair(1, ("known_fault", "F03", 0.95), ("known_fault", "F03")),  # agreed
    pair(2, ("noise", None, 0.8), ("noise", None)),  # agreed
    pair(3, ("new_anomaly", "U01", 0.6), ("pending", None)),  # the agent found more
    pair(4, ("noise", None, 0.7), ("known_fault", "F01")),  # the agent dismissed an incident
    pair(5, ("known_fault", "F21", 0.85), ("known_fault", "F20")),  # different fault (G18)
]


def test_decisions_fall_into_the_comparisons_categories() -> None:
    c = compare(PAIRS)
    assert [p.candidate_id for p in c.agreements] == ["c1", "c2"]
    assert [p.candidate_id for p in c.agent_extra] == ["c3"]
    assert [p.candidate_id for p in c.agent_dismissed] == ["c4"]
    assert [p.candidate_id for p in c.different_fault] == ["c5"]
    assert c.total == 5


def test_the_report_shows_counts_differences_and_the_threshold_table() -> None:
    text = render(compare(PAIRS), since=SINCE, product="RITESYNC")
    assert "5 candidates decided by both" in text
    assert "| Agent dismissed, fallback would have opened | 1 |" in text
    assert "| c4 | noise | known_fault F01 |" in text
    assert "| c5 | known_fault F21 | known_fault F20 |" in text
    # Confidences 0.95, 0.8, 0.6, 0.7, 0.85: below 0.75 are 0.6 and 0.7.
    assert "| 0.75 | 2 |" in text
    assert "| 0.9–1.0 | 1 |" in text


def decision(candidate_id: str, decided_by: str, outcome: str, **kw: object) -> DetectionDecision:
    return DetectionDecision(
        candidate_id=candidate_id,
        product="RITESYNC",
        environment="LOCAL_STACK",
        workflow_id="detect:test",
        decided_by=decided_by,
        outcome=outcome,
        reasoning="r",
        latency_ms=1,
        **kw,
    )


def test_only_candidates_with_both_sides_are_paired() -> None:
    rows = [
        decision("a", "agent", "noise", confidence=0.7, shadow=False),
        decision("a", "fallback", "known_fault", rule_code="F01", shadow=True),
        decision("b", "fallback", "pending", shadow=False),  # agent off: nothing to compare
    ]
    [only] = pairs_from(rows)
    assert (only.candidate_id, only.agent.outcome, only.fallback.rule_code) == ("a", "noise", "F01")


async def test_pairs_load_from_the_period_and_product(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    now = datetime.now(UTC)
    async with session_factory() as session:
        session.add_all(
            [
                decision(
                    "01JA9Z0000000000000000S001",
                    "agent",
                    "known_fault",
                    rule_code="F03",
                    confidence=0.9,
                    shadow=False,
                    decided_at=now,
                ),
                decision(
                    "01JA9Z0000000000000000S001",
                    "fallback",
                    "known_fault",
                    rule_code="F03",
                    shadow=True,
                    decided_at=now,
                ),
                decision(
                    "01JA9Z0000000000000000S002",
                    "agent",
                    "noise",
                    confidence=0.9,
                    shadow=False,
                    decided_at=now - timedelta(days=10),
                ),
                decision(
                    "01JA9Z0000000000000000S002",
                    "fallback",
                    "noise",
                    shadow=True,
                    decided_at=now - timedelta(days=10),
                ),
            ]
        )
        await session.commit()
    async with session_factory() as session:
        pairs = await load_pairs(session, since=now - timedelta(days=7), product="ritesync")
    assert [p.candidate_id for p in pairs] == ["01JA9Z0000000000000000S001"]
