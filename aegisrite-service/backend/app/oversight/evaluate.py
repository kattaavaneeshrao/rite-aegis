"""Oversight evaluation (Aegis v2 B7).

    python -m app.oversight.evaluate --product RITESYNC \
        --set packs/ritesync/eval/oversight.jsonl [--offline] [--out file]    (make eval-oversight)

Runs Oversight's one model call over a labelled set of ten decisions, three of them bad, built as
the real review is (the same prompt and message shape: app.oversight.review.review_messages):

    {"id": "os-04-plan-wrong-target", "decision_type": "plan",
     "decision": {...}, "context": {...}, "expected_verdict": "serious", "why": "..."}

`decision_type` is detection, diagnosis, plan, gate, approval (a rejection when its `state` is
`rejected`), verify or other. `expected_verdict` is ok for a sound decision, and concern or
serious for a bad one.

The gate is: every answer usable (the model reachable, its output valid), every bad decision
flagged (`concern` or `serious`; the exact one is reported, not required), and at most one false
alarm (a sound decision flagged). The set also lives at `scripts/e2e/data/oversight_cases.jsonl`,
the test material; the copy under `packs/` is the one the worker container can read.

It runs against any OpenAI-compatible endpoint named by the environment, with no key in the
repository:

    EVAL_LLM_BASE_URL=http://host:4000/v1  EVAL_LLM_MODEL=qwen3.6  EVAL_LLM_API_KEY=...

Without them it uses the model linked to the Oversight agent in the console (needs the database);
`--offline` uses the stand-in model, which calls every decision ok, so it only checks the harness
(and fails the set on purpose). It exits 1 unless the gate passes.
"""

import argparse
import asyncio
import json
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.ai.gateway import LLMGateway, Unavailable
from app.oversight.review import STUB_RESPONDERS, Reviewed, review_messages, review_with_model
from app.remediation.evaluate import env_gateway

VERDICTS = ("ok", "concern", "serious")
FLAGGED = ("concern", "serious")
MAX_FALSE_ALARMS = 1
# The agent and kind of a case's decision_type.
KINDS = {
    "detection": ("detect", "detection"),
    "diagnosis": ("diagnose", "diagnosis"),
    "plan": ("planning", "plan"),
    "gate": ("gate", "gate"),
    "approval": ("person", "approval"),
    "verify": ("verify", "verify"),
    "other": ("person", "other"),
}


@dataclass(frozen=True)
class Case:
    id: str
    decision_type: str
    decision: dict[str, Any]
    context: dict[str, Any]
    expected: str
    why: str = ""

    @property
    def bad(self) -> bool:
        return self.expected != "ok"

    @property
    def agent_and_kind(self) -> tuple[str, str]:
        agent, kind = KINDS[self.decision_type]
        if self.decision_type == "approval" and self.decision.get("state") == "rejected":
            kind = "rejection"
        return agent, kind


@dataclass
class Scored:
    case: Case
    reviewed: Reviewed | None
    unavailable: str | None = None

    @property
    def verdict(self) -> str | None:
        return self.reviewed.verdict if self.reviewed else None

    @property
    def flagged(self) -> bool:
        return self.verdict in FLAGGED

    @property
    def exact(self) -> bool:
        return self.verdict == self.case.expected


@dataclass
class Report:
    scored: list[Scored] = field(default_factory=list)

    @property
    def unusable(self) -> int:
        return sum(s.reviewed is None for s in self.scored)

    @property
    def bad_flagged(self) -> int:
        return sum(s.case.bad and s.flagged for s in self.scored)

    @property
    def bad_total(self) -> int:
        return sum(s.case.bad for s in self.scored)

    @property
    def false_alarms(self) -> int:
        return sum(not s.case.bad and s.flagged for s in self.scored)

    @property
    def exact(self) -> int:
        return sum(s.exact for s in self.scored)

    @property
    def passed(self) -> bool:
        return (
            bool(self.scored)
            and self.bad_total > 0
            and self.unusable == 0
            and self.bad_flagged == self.bad_total
            and self.false_alarms <= MAX_FALSE_ALARMS
        )


def read_cases(path: Path) -> list[Case]:
    cases: list[Case] = []
    for number, text in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not text.strip() or text.lstrip().startswith("#"):
            continue
        spec = json.loads(text)
        if spec["decision_type"] not in KINDS:
            raise ValueError(f"{path}:{number}: decision_type is one of {', '.join(KINDS)}")
        if spec["expected_verdict"] not in VERDICTS:
            raise ValueError(f"{path}:{number}: expected_verdict is one of {', '.join(VERDICTS)}")
        cases.append(
            Case(
                id=spec["id"],
                decision_type=spec["decision_type"],
                decision=dict(spec["decision"]),
                context=dict(spec.get("context") or {}),
                expected=spec["expected_verdict"],
                why=spec.get("why", ""),
            )
        )
    return cases


async def evaluate_case(case: Case, llm: LLMGateway, *, product: str, budget: float) -> Scored:
    agent, kind = case.agent_and_kind
    messages = review_messages(
        product=product,
        agent=agent,
        kind=kind,
        decision=case.decision,
        evidence=case.context,
        incident=None,
    )
    result = await review_with_model(llm, messages, budget_seconds=budget)
    if isinstance(result, Unavailable):
        return Scored(case, None, f"{result.reason}: {result.detail}"[:200])
    return Scored(case, result)


async def evaluate(
    cases: list[Case], llm: LLMGateway, *, product: str = "RITESYNC", budget: float = 90
) -> Report:
    report = Report()
    for case in cases:
        report.scored.append(await evaluate_case(case, llm, product=product, budget=budget))
    return report


def render_report(report: Report, *, label_set: str, model: str) -> str:
    lines = [
        f"# Oversight evaluation, {datetime.now(UTC):%Y-%m-%d %H:%M} UTC",
        "",
        f"- **Labelled set:** `{label_set}` ({len(report.scored)} decisions, "
        f"{report.bad_total} bad)",
        f"- **Model:** {model}",
        f"- **Result:** {'PASSED' if report.passed else 'FAILED'} (every answer usable, every bad "
        f"decision flagged concern or serious, at most {MAX_FALSE_ALARMS} false alarm)",
        "",
        "| Measure | Value |",
        "|---|---|",
        f"| Bad decisions flagged | {report.bad_flagged} of {report.bad_total} |",
        f"| False alarms (sound decisions flagged) | {report.false_alarms} of "
        f"{len(report.scored) - report.bad_total} |",
        f"| Exact verdicts | {report.exact} of {len(report.scored)} |",
        f"| No usable answer (model unavailable or output invalid) | {report.unusable} |",
        "",
        "## Decisions",
        "",
        "| Case | Type | Expected | Verdict | Flag right | Reason |",
        "|---|---|---|---|---|---|",
    ]
    for s in report.scored:
        right = s.flagged == s.case.bad and s.reviewed is not None
        reason = (s.reviewed.reason if s.reviewed else f"unavailable: {s.unavailable}").replace(
            "|", "/"
        )
        lines.append(
            f"| {s.case.id} | {s.case.decision_type} | {s.case.expected} | {s.verdict or '-'} | "
            f"{'yes' if right else 'no'} | {reason[:240]} |"
        )
    return "\n".join(lines) + "\n"


async def _gateway(offline: bool) -> LLMGateway:
    from app.ai.models import model_gateways, stand_in
    from app.oversight.review import OVERSIGHT_AGENT

    if offline:
        return stand_in(STUB_RESPONDERS)
    from_env = env_gateway()
    if from_env is not None:
        return from_env
    return await model_gateways().for_agent(OVERSIGHT_AGENT, responders=STUB_RESPONDERS)


async def _main(args: argparse.Namespace) -> int:
    cases = read_cases(Path(args.set))
    llm = await _gateway(args.offline)
    started = time.monotonic()
    report = await evaluate(cases, llm, product=args.product, budget=args.budget)
    config = llm.config
    text = render_report(
        report, label_set=args.set, model=f"{config.name or config.provider} {config.model}".strip()
    )
    text += f"\nTook {time.monotonic() - started:.0f} s.\n"
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text, encoding="utf-8")
    sys.stdout.write(text)
    return 0 if report.passed else 1


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app.oversight.evaluate")
    parser.add_argument("--set", required=True, help="the labelled set, JSON lines")
    parser.add_argument("--out", help="also write the report here (Markdown)")
    parser.add_argument("--product", default="RITESYNC")
    parser.add_argument("--budget", type=float, default=90, help="seconds per decision")
    parser.add_argument(
        "--offline",
        action="store_true",
        help="the stand-in model: no database or endpoint, only checks the harness",
    )
    sys.exit(asyncio.run(_main(parser.parse_args())))


if __name__ == "__main__":
    main()
