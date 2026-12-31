"""The shadow comparison report (story 17, P2-08).

    python -m app.detection.shadow_report [--days 7] [--product RITESYNC]    (make shadow-report)

Every candidate decided while its environment's Detection mode is `shadow` or `live` (set on the
agent's card) has two decisions: the
one that acted and, with shadow=true, the other side's. This lists, for the period:
- agreements (same outcome, and the same fault for a known fault);
- incidents the agent opened that the fallback wouldn't have (it held them or had nothing);
- the agent's dismissals the fallback would have opened as incidents;
- both opening, on different faults;
- the agent's confidence, as a histogram, with how many would open as Suspected at a few
  thresholds, to tune SUSPECTED_CONFIDENCE_BELOW (0.75).
"""

import argparse
import asyncio
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.detection import DetectionDecision

OPENS = ("known_fault", "new_anomaly")
THRESHOLDS = (0.6, 0.7, 0.75, 0.8, 0.9)


@dataclass(frozen=True)
class Side:
    outcome: str
    rule_code: str | None
    confidence: float | None = None


@dataclass(frozen=True)
class Pair:
    candidate_id: str
    agent: Side
    fallback: Side


@dataclass
class Comparison:
    agreements: list[Pair] = field(default_factory=list)
    agent_extra: list[Pair] = field(default_factory=list)  # the agent opened, the fallback didn't
    agent_dismissed: list[Pair] = field(default_factory=list)  # the fallback would have opened
    different_fault: list[Pair] = field(default_factory=list)
    other: list[Pair] = field(default_factory=list)
    confidences: list[float] = field(default_factory=list)

    @property
    def total(self) -> int:
        return sum(
            len(group)
            for group in (
                self.agreements,
                self.agent_extra,
                self.agent_dismissed,
                self.different_fault,
                self.other,
            )
        )


def _same(pair: Pair) -> bool:
    a, f = pair.agent, pair.fallback
    if a.outcome != f.outcome:
        return False
    return a.outcome != "known_fault" or a.rule_code == f.rule_code


def compare(pairs: list[Pair]) -> Comparison:
    result = Comparison()
    for pair in pairs:
        a, f = pair.agent, pair.fallback
        if a.confidence is not None:
            result.confidences.append(a.confidence)
        if _same(pair):
            result.agreements.append(pair)
        elif a.outcome in OPENS and f.outcome not in OPENS:
            result.agent_extra.append(pair)
        elif a.outcome == "noise" and f.outcome in OPENS:
            result.agent_dismissed.append(pair)
        elif a.outcome in OPENS and f.outcome in OPENS:
            result.different_fault.append(pair)
        else:
            result.other.append(pair)
    return result


def pairs_from(rows: list[DetectionDecision]) -> list[Pair]:
    """One pair per candidate that has both an agent and a fallback decision."""
    by_candidate: dict[str, dict[str, DetectionDecision]] = {}
    for row in rows:
        by_candidate.setdefault(row.candidate_id, {})[row.decided_by] = row
    pairs = []
    for candidate_id, sides in sorted(by_candidate.items()):
        if "agent" in sides and "fallback" in sides:
            agent, fallback = sides["agent"], sides["fallback"]
            pairs.append(
                Pair(
                    candidate_id,
                    Side(agent.outcome, agent.rule_code, agent.confidence),
                    Side(fallback.outcome, fallback.rule_code),
                )
            )
    return pairs


async def load_pairs(session: AsyncSession, *, since: datetime, product: str | None) -> list[Pair]:
    stmt = select(DetectionDecision).where(DetectionDecision.decided_at >= since)
    if product:
        stmt = stmt.where(DetectionDecision.product == product.upper())
    return pairs_from(list((await session.execute(stmt)).scalars()))


def _side(side: Side) -> str:
    return side.outcome + (f" {side.rule_code}" if side.rule_code else "")


def render(comparison: Comparison, *, since: datetime, product: str | None) -> str:
    c = comparison
    lines = [
        f"# Shadow comparison, since {since:%Y-%m-%d %H:%M} UTC"
        + (f", {product}" if product else ""),
        "",
        f"{c.total} candidates decided by both the Detect agent and the fallback.",
        "",
        "| | Candidates |",
        "|---|---|",
        f"| Agreed | {len(c.agreements)} |",
        f"| Agent opened, fallback wouldn't have | {len(c.agent_extra)} |",
        f"| Agent dismissed, fallback would have opened | {len(c.agent_dismissed)} |",
        f"| Both opened, different faults | {len(c.different_fault)} |",
        f"| Other differences | {len(c.other)} |",
        "",
        "## The agent's confidence",
        "",
        "| Confidence | Decisions |",
        "|---|---|",
    ]
    buckets = Counter(min(int(conf * 10), 9) for conf in c.confidences)
    for b in range(10):
        lines.append(f"| {b / 10:.1f}–{(b + 1) / 10:.1f} | {buckets[b]} |")
    lines += ["", "| If Suspected were below | Would open as Suspected |", "|---|---|"]
    for threshold in THRESHOLDS:
        lines.append(f"| {threshold:.2f} | {sum(conf < threshold for conf in c.confidences)} |")
    for title, group in (
        ("Agent dismissed, fallback would have opened", c.agent_dismissed),
        ("Agent opened, fallback wouldn't have", c.agent_extra),
        ("Both opened, different faults", c.different_fault),
    ):
        if group:
            lines += ["", f"## {title}", "", "| Candidate | Agent | Fallback |", "|---|---|---|"]
            lines += [
                f"| {p.candidate_id} | {_side(p.agent)} | {_side(p.fallback)} |" for p in group
            ]
    return "\n".join(lines) + "\n"


async def _main(days: int, product: str | None) -> str:
    from app.core.database import async_session_factory

    since = datetime.now(UTC) - timedelta(days=days)
    async with async_session_factory() as session:
        pairs = await load_pairs(session, since=since, product=product)
    return render(compare(pairs), since=since, product=product)


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app.detection.shadow_report")
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--product")
    args = parser.parse_args()
    sys.stdout.write(asyncio.run(_main(args.days, args.product)))


if __name__ == "__main__":
    main()
