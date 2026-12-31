"""Detection evaluation (story 16, AC3, decision G16).

    python -m app.detection.evaluate --product RITESYNC --set packs/ritesync/eval/detection.jsonl \
        [--out project-docs/p3-incident-to-solution/eval/<date>.md]      (make eval-detection)

Runs the Detect agent over a labelled set and scores what would have happened: the agent's
decision when it gave one, the fallback's when it didn't, with G8 applied. It fails (exit 1)
when the agent's precision is below 0.9 or any known fault is missed, counting the fallback.

A labelled case is one JSON line:

    {"id": "doc-f03", "kind": "rule_match", "rule_code": "F03", "match": "full",
     "component": "ritesync-loader", "entity": "AP_INVOICES_ALL",
     "lines": ["Error While Creating The Data Model: ... invalid BIPSessionToken [...]"],
     "expected": {"outcome": "known_fault", "rule_code": "F03"},
     "source": "RiteSync error document, STALLION_PROD"}

`kind`, `rule_code` and `match` say what the pre-filter or the rule-free checks raised;
`expected` is the label. Teja's set (D7) uses the same format.

Scoring:
- **Precision**: of the incidents the agent itself would open, the share with the right outcome
  (and the right fault for a known fault). Dismissals aren't incidents, so they don't count here.
- **Known-fault recall**: of the cases labelled known_fault, the share that opens that fault,
  by the agent, the fallback, or G8. A known fault that opens nothing, or opens as another
  fault, is **missed**.
- **Noise precision**: of the agent's dismissals, the share labelled noise.
"""

import argparse
import asyncio
import json
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from aegis_connector.events import deterministic_ulid

from app.detection.agent import DetectionAgent, agent_plan
from app.detection.fallback import Plan, fallback_plan
from app.detection.types import AgentVerdict
from app.knowledge.fallback import CatalogSearch
from app.knowledge.types import CATALOG, Knowledge, PastIncidents
from app.schemas.signals import Candidate
from app.services.packs import PACKS_DIR, read_pack

PRECISION_TARGET = 0.9
T0 = datetime(2026, 10, 15, 9, 0, tzinfo=UTC)


@dataclass(frozen=True)
class Case:
    id: str
    candidate: Candidate
    expected_outcome: str
    expected_rule: str | None
    source: str


@dataclass(frozen=True)
class Scored:
    case: Case
    decided_by: str  # agent or fallback
    outcome: str  # known_fault, new_anomaly, noise, pending
    rule_code: str | None
    agent_reason: str
    correct: bool
    missed_known_fault: bool


@dataclass
class Report:
    scored: list[Scored] = field(default_factory=list)

    @property
    def agent_incidents(self) -> list[Scored]:
        return [s for s in self.scored if s.decided_by == "agent" and s.outcome in OPENS]

    @property
    def precision(self) -> float | None:
        opened = self.agent_incidents
        return sum(s.correct for s in opened) / len(opened) if opened else None

    @property
    def known_faults(self) -> list[Scored]:
        return [s for s in self.scored if s.case.expected_outcome == "known_fault"]

    @property
    def missed(self) -> list[Scored]:
        return [s for s in self.scored if s.missed_known_fault]

    @property
    def recall(self) -> float | None:
        known = self.known_faults
        return 1 - len(self.missed) / len(known) if known else None

    @property
    def noise_precision(self) -> float | None:
        dismissed = [s for s in self.scored if s.decided_by == "agent" and s.outcome == "noise"]
        if not dismissed:
            return None
        return sum(s.case.expected_outcome == "noise" for s in dismissed) / len(dismissed)

    @property
    def passed(self) -> bool:
        precision = self.precision
        return precision is not None and precision >= PRECISION_TARGET and not self.missed

    def confusion(self) -> Counter[tuple[str, str]]:
        return Counter((s.case.expected_outcome, s.outcome) for s in self.scored)


OPENS = ("known_fault", "new_anomaly")


def build_candidate(spec: dict[str, Any], product: str, environment: str) -> Candidate:
    """A candidate from a labelled case: evidence lines one second apart from T0."""
    lines = spec["lines"]
    times = [T0 + timedelta(seconds=n) for n in range(len(lines))]
    component = spec.get("component") or "unknown"
    entity = spec.get("entity")
    rule = spec.get("rule_code")
    kind = spec["kind"]
    group = f"{rule}:{entity}" if kind == "rule_match" else f"anomaly:{component}:1"
    return Candidate.model_validate(
        {
            "id": deterministic_ulid(T0, f"eval|{spec['id']}"),
            "product": product,
            "environment": environment,
            "kind": kind,
            "rule_code": rule if kind == "rule_match" else None,
            "match": spec.get("match") if kind == "rule_match" else None,
            "component": component,
            "entity": entity,
            "group_key": group,
            "first_seen": times[0].isoformat(),
            "last_seen": times[-1].isoformat(),
            "count": len(lines),
            "persisted_minutes": spec.get("persisted_minutes", 10),
            "details": spec.get("details", {}),
            "evidence": [
                {
                    "signal_id": deterministic_ulid(t, f"eval|{spec['id']}|{n}"),
                    "time": t.isoformat(),
                    "level": spec.get("level", "error"),
                    "component": component,
                    "request_id": spec.get("request_id"),
                    "line": line,
                }
                for n, (t, line) in enumerate(zip(times, lines, strict=True))
            ],
            "raised_at": times[-1].isoformat(),
        }
    )


def read_cases(path: Path, product: str, environment: str = "DEV") -> list[Case]:
    cases = []
    for number, text in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not text.strip() or text.lstrip().startswith("#"):
            continue
        spec = json.loads(text)
        expected = spec["expected"]
        if expected["outcome"] not in ("known_fault", "new_anomaly", "noise"):
            raise ValueError(f"{path}:{number}: unknown expected outcome {expected['outcome']}")
        cases.append(
            Case(
                id=spec["id"],
                candidate=build_candidate(spec, product, environment),
                expected_outcome=expected["outcome"],
                expected_rule=expected.get("rule_code"),
                source=spec.get("source", ""),
            )
        )
    return cases


def score(case: Case, verdict: AgentVerdict, *, persist_minutes: int = 10) -> Scored:
    """What would have happened to the case, and whether it was right."""
    if verdict.available:
        plan: Plan = agent_plan(case.candidate, verdict)
        decided_by = "agent"
    else:
        plan = fallback_plan(case.candidate, persist_minutes=persist_minutes)
        decided_by = "fallback"
    if plan.action == "dismiss":
        outcome = "noise"
    elif plan.action == "pending":
        outcome = "pending"
    else:
        outcome = plan.classification or "known_fault"
    rule = plan.rule_code if plan.action == "open" else None
    if case.expected_outcome == "known_fault":
        correct = outcome == "known_fault" and rule == case.expected_rule
    else:
        correct = outcome == case.expected_outcome
    missed = case.expected_outcome == "known_fault" and not (
        plan.action == "open" and rule == case.expected_rule
    )
    return Scored(case, decided_by, outcome, rule, verdict.reason, correct, missed)


async def evaluate(agent: DetectionAgent, cases: list[Case], *, budget_seconds: float) -> Report:
    report = Report()
    for case in cases:
        run = await agent.decide(case.candidate, budget_seconds=budget_seconds)
        report.scored.append(score(case, run.verdict))
    return report


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.0%}"


def render_report(report: Report, *, label_set: str, model: str) -> str:
    outcomes = ("known_fault", "new_anomaly", "noise", "pending")
    confusion = report.confusion()
    lines = [
        f"# Detection evaluation, {datetime.now(UTC):%Y-%m-%d %H:%M} UTC",
        "",
        f"- **Labelled set:** `{label_set}` ({len(report.scored)} cases)",
        f"- **Model:** {model}",
        f"- **Result:** {'PASSED' if report.passed else 'FAILED'} "
        f"(precision at least {PRECISION_TARGET:.0%}, no known fault missed)",
        "",
        "| Measure | Value |",
        "|---|---|",
        f"| Agent precision (incidents it opened) | {_pct(report.precision)} "
        f"of {len(report.agent_incidents)} |",
        f"| Known-fault recall, counting the fallback | {_pct(report.recall)} "
        f"of {len(report.known_faults)} |",
        f"| Known faults missed | {len(report.missed)} |",
        f"| Noise precision (its dismissals) | {_pct(report.noise_precision)} |",
        f"| Decided by the fallback | {sum(s.decided_by == 'fallback' for s in report.scored)} |",
        "",
        "## Confusion (labelled → decided)",
        "",
        "| Labelled \\ decided | " + " | ".join(outcomes) + " |",
        "|---|" + "---|" * len(outcomes),
    ]
    for expected in ("known_fault", "new_anomaly", "noise"):
        row = [str(confusion[(expected, decided)]) for decided in outcomes]
        lines.append(f"| {expected} | " + " | ".join(row) + " |")
    lines += [
        "",
        "## Cases",
        "",
        "| Case | Labelled | Decided | By | Right | Note |",
        "|---|---|---|---|---|---|",
    ]
    for s in report.scored:
        labelled = s.case.expected_outcome + (
            f" {s.case.expected_rule}" if s.case.expected_rule else ""
        )
        decided = s.outcome + (f" {s.rule_code}" if s.rule_code else "")
        note = (
            "MISSED known fault"
            if s.missed_known_fault
            else ("" if s.decided_by == "agent" else s.agent_reason)
        )
        lines.append(
            f"| {s.case.id} | {labelled} | {decided} | {s.decided_by} | "
            f"{'yes' if s.correct else 'no'} | {note} |"
        )
    return "\n".join(lines) + "\n"


class _CatalogOnlyKnowledge:
    """The knowledge tools from the catalog files alone: no kb, no database."""

    async def search_rules(self, product: str, query: str, **kw: Any) -> Knowledge:
        rule_code, component = kw.get("rule_code"), kw.get("component")
        passages = CatalogSearch().search(product, query, rule_code=rule_code, component=component)
        return Knowledge(passages=passages, source=CATALOG, note="evaluated offline")

    async def past_incidents(self, product: str, **_: Any) -> PastIncidents:
        return PastIncidents()


class OfflineDetectionAgent(DetectionAgent):
    """The agent without a database: rules from the pack files, no learned baseline. For
    evaluating from a laptop, without the stack (--offline)."""

    async def _rules(self, product: str) -> dict[str, str]:
        return {
            str(rule["code"]): str(rule["name"])
            for rule in read_pack(PACKS_DIR / product.lower()).rules
            if rule["enabled"]
        }

    async def _baseline(self, candidate: Candidate) -> str:
        return "not known offline"


async def _main(args: argparse.Namespace) -> int:
    from app.ai.models import stand_in
    from app.core.config import settings
    from app.detection.agent import STUB_RESPONDERS

    cases = read_cases(Path(args.set), args.product, args.environment)
    threshold = settings.suspected_confidence_below
    agent: DetectionAgent
    if args.offline:
        # No database, so no model from the console: the stand-in answers.
        agent = OfflineDetectionAgent(
            None,  # type: ignore[arg-type]
            llm=stand_in(STUB_RESPONDERS),
            knowledge=_CatalogOnlyKnowledge(),  # type: ignore[arg-type]
            threshold=threshold,
        )
    else:
        from app.core.database import async_session_factory
        from app.knowledge import KnowledgeService

        agent = DetectionAgent(
            async_session_factory,
            knowledge=KnowledgeService(async_session_factory),
            threshold=threshold,
        )
    report = await evaluate(
        agent, cases, budget_seconds=max(settings.detection_agent_timeout_seconds - 5, 1)
    )
    config = (await agent.gateway()).config
    text = render_report(
        report, label_set=args.set, model=f"{config.name or config.provider} {config.model}".strip()
    )
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text, encoding="utf-8")
    sys.stdout.write(text)
    return 0 if report.passed else 1


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app.detection.evaluate")
    parser.add_argument("--set", required=True, help="the labelled set, JSON lines")
    parser.add_argument("--out", help="also write the report here (Markdown)")
    parser.add_argument("--product", required=True)
    parser.add_argument("--environment", default="DEV")
    parser.add_argument(
        "--offline",
        action="store_true",
        help="rules from the pack files and knowledge from the catalog files: no database",
    )
    sys.exit(asyncio.run(_main(parser.parse_args())))


if __name__ == "__main__":
    main()
