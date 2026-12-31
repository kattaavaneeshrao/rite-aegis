"""The dismissal log and its weekly review (story 15, AC11, detection plan 9).

- **Log:** every candidate the Detect agent called noise is `dismissed`, with its decision
  (reason, confidence) and a CANDIDATE_DISMISSED block (story 12).
- **Review:** every Monday the `dismissal-review` schedule samples the week before into
  `dismissal_reviews`: every dismissal below REVIEW_CONFIDENCE_BELOW, plus REVIEW_RANDOM_SAMPLE
  more at random (the same each time for a given week). A reviewer marks each one correct or
  "should have been an incident", with a note.
- **Export:** the misses become labelled cases for the detection evaluation (story 16):

      python -m app.detection.reviews export --product RITESYNC [--all]    (make export-missed)

  writes them as JSON lines, in the evaluation's format, to standard output. `--all` adds the
  ones marked correct, labelled noise.
"""

import argparse
import asyncio
import json
import random
import sys
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio import activity

from app.models.detection import DetectionCandidate, DetectionDecision, DismissalReview
from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor
from app.schemas.signals import Candidate

REVIEW_ACTOR = AuditActor.system("dismissal-review")


def week_of(day: date) -> date:
    """The Monday of the week `day` is in."""
    return day - timedelta(days=day.weekday())


def last_full_week(today: date) -> date:
    return week_of(today) - timedelta(days=7)


def _bounds(week: date) -> tuple[datetime, datetime]:
    start = datetime.combine(week, time(0), tzinfo=UTC)
    return start, start + timedelta(days=7)


def choose(
    decisions: Sequence[tuple[uuid.UUID, float | None]],
    *,
    week: date,
    confidence_below: float,
    random_count: int,
) -> list[tuple[uuid.UUID, str]]:
    """Which dismissals to review: every one below `confidence_below` (or without a
    confidence), plus `random_count` of the rest, the same each time for the week."""
    low = [(d, "low_confidence") for d, c in decisions if c is None or c < confidence_below]
    rest = sorted(d for d, c in decisions if c is not None and c >= confidence_below)
    picked = random.Random(week.isoformat()).sample(rest, min(random_count, len(rest)))
    return low + [(d, "random") for d in sorted(picked)]


async def dismissals(
    session: AsyncSession,
    *,
    week: date | None = None,
    product: str | None = None,
    kind: str | None = None,
    component: str | None = None,
    limit: int = 200,
) -> list[tuple[DetectionDecision, DetectionCandidate]]:
    """The dismissal log, newest first."""
    stmt = (
        select(DetectionDecision, DetectionCandidate)
        .join(DetectionCandidate, DetectionCandidate.id == DetectionDecision.candidate_id)
        .where(DetectionDecision.outcome == "noise", DetectionDecision.shadow.is_(False))
        .order_by(DetectionDecision.decided_at.desc())
        .limit(limit)
    )
    if week is not None:
        start, end = _bounds(week)
        stmt = stmt.where(DetectionDecision.decided_at >= start, DetectionDecision.decided_at < end)
    if product:
        stmt = stmt.where(DetectionDecision.product == product.upper())
    if kind:
        stmt = stmt.where(DetectionCandidate.kind == kind)
    if component:
        stmt = stmt.where(DetectionCandidate.component == component)
    return [(decision, candidate) for decision, candidate in await session.execute(stmt)]


async def sample_week(
    session: AsyncSession, week: date, *, confidence_below: float, random_count: int
) -> int:
    """Add the week's sample to the review queue, **per product** (decision G37: each
    application gets its own unsure dismissals plus `random_count` at random). Safe to run
    again: a dismissal already in the queue isn't added twice, and each product's random part
    only tops up to `random_count` (a late low-confidence dismissal is still added). Returns how
    many were added."""
    start, end = _bounds(week)
    sampled = select(DismissalReview.decision_id)
    counted = await session.execute(
        select(DismissalReview.product, func.count())
        .where(DismissalReview.week == week, DismissalReview.sampled_reason == "random")
        .group_by(DismissalReview.product)
    )
    already_random = {str(product): int(count) for product, count in counted}
    rows = (
        await session.execute(
            select(DetectionDecision).where(
                DetectionDecision.outcome == "noise",
                DetectionDecision.shadow.is_(False),
                DetectionDecision.decided_at >= start,
                DetectionDecision.decided_at < end,
                DetectionDecision.id.not_in(sampled),
            )
        )
    ).scalars()
    by_product: dict[str, dict[uuid.UUID, DetectionDecision]] = {}
    for decision in rows:
        by_product.setdefault(decision.product, {})[decision.id] = decision
    added: dict[str, int] = {}
    for product, by_id in sorted(by_product.items()):
        picks = choose(
            [(d.id, d.confidence) for d in by_id.values()],
            week=week,
            confidence_below=confidence_below,
            random_count=max(random_count - int(already_random.get(product, 0)), 0),
        )
        for decision_id, reason in picks:
            decision = by_id[decision_id]
            session.add(
                DismissalReview(
                    decision_id=decision.id,
                    candidate_id=decision.candidate_id,
                    product=decision.product,
                    environment=decision.environment,
                    week=week,
                    sampled_reason=reason,
                )
            )
        if picks:
            added[product] = len(picks)
    if added:
        await AuditRepository(session).append_block(
            "DISMISSALS_SAMPLED",
            {"week": week.isoformat(), "sampled": sum(added.values()), "by_product": added},
            actor=REVIEW_ACTOR,
            target_type="dismissal_review",
            target_id=week.isoformat(),
        )
    await session.commit()
    return sum(added.values())


class ReviewError(ValueError):
    pass


async def record_verdict(
    session: AsyncSession,
    review_id: uuid.UUID,
    *,
    verdict: str,
    note: str | None,
    expected_rule: str | None,
    actor: AuditActor,
) -> DismissalReview:
    review = await session.get(DismissalReview, review_id)
    if review is None:
        raise LookupError(f"no review {review_id}")
    if verdict == "should_have_been_incident" and not (note or "").strip():
        raise ReviewError("say why it should have been an incident")
    review.verdict = verdict
    review.note = (note or "").strip() or None
    review.expected_rule = expected_rule.upper() if expected_rule else None
    review.reviewer = actor.name
    review.reviewed_at = datetime.now(UTC)
    await AuditRepository(session).append_block(
        "DISMISSAL_REVIEWED",
        {
            "candidate_id": review.candidate_id,
            "week": review.week.isoformat(),
            "verdict": verdict,
            "expected_rule": review.expected_rule,
        },
        actor=actor,
        target_type="dismissal_review",
        target_id=str(review.id),
        reason=review.note,
    )
    await session.commit()
    return review


def evaluation_case(review: DismissalReview, candidate: Candidate) -> dict[str, Any]:
    """A reviewed dismissal as a labelled case (story 16's format)."""
    if review.verdict == "should_have_been_incident":
        expected: dict[str, Any] = (
            {"outcome": "known_fault", "rule_code": review.expected_rule}
            if review.expected_rule
            else {"outcome": "new_anomaly"}
        )
    else:
        expected = {"outcome": "noise"}
    return {
        "id": f"review-{candidate.id}",
        "kind": candidate.kind,
        "rule_code": candidate.rule_code,
        "match": candidate.match,
        "component": candidate.component,
        "entity": candidate.entity,
        "lines": [line.line for line in candidate.evidence],
        "details": candidate.details,
        "expected": expected,
        "source": f"dismissal review, week of {review.week}, by {review.reviewer}: {review.note}",
    }


async def export_cases(
    session: AsyncSession, *, product: str, include_correct: bool
) -> list[dict[str, Any]]:
    verdicts = ["should_have_been_incident", *(["correct"] if include_correct else [])]
    rows = await session.execute(
        select(DismissalReview, DetectionCandidate)
        .join(DetectionCandidate, DetectionCandidate.id == DismissalReview.candidate_id)
        .where(DismissalReview.verdict.in_(verdicts), DismissalReview.product == product.upper())
        .order_by(DismissalReview.week, DismissalReview.candidate_id)
    )
    return [evaluation_case(review, Candidate.model_validate(row.body)) for review, row in rows]


@dataclass(frozen=True)
class SampleRequest:
    # None: the last full week before today (the Monday schedule's case).
    week: str | None = None


class ReviewActivities:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        confidence_below: float,
        random_count: int,
    ) -> None:
        self.session_factory = session_factory
        self.confidence_below = confidence_below
        self.random_count = random_count

    @activity.defn(name="sample_dismissals")
    async def sample_dismissals(self, request: SampleRequest) -> int:
        week = (
            week_of(date.fromisoformat(request.week))
            if request.week
            else last_full_week(datetime.now(UTC).date())
        )
        async with self.session_factory() as session:
            return await sample_week(
                session,
                week,
                confidence_below=self.confidence_below,
                random_count=self.random_count,
            )


async def _export(product: str, include_correct: bool) -> str:
    from app.core.database import async_session_factory

    async with async_session_factory() as session:
        cases = await export_cases(session, product=product, include_correct=include_correct)
    return "".join(json.dumps(case, ensure_ascii=False) + "\n" for case in cases)


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app.detection.reviews")
    commands = parser.add_subparsers(dest="command", required=True)
    export = commands.add_parser("export", help="reviewed dismissals as evaluation cases")
    export.add_argument("--product", required=True)
    export.add_argument("--all", action="store_true", help="also the ones marked correct")
    args = parser.parse_args()
    sys.stdout.write(asyncio.run(_export(args.product, args.all)))


if __name__ == "__main__":
    main()
