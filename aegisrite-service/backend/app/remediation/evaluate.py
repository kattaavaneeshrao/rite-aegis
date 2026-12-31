"""Planning evaluation (Aegis v2 B4).

    python -m app.remediation.evaluate --product RITESYNC \
        --set packs/ritesync/eval/planning.jsonl [--offline] [--out file]    (make eval-planning)

Runs Planning's one model call over a labelled set of 12 cases, each an incident (its fault, table
and evidence lines, redacted first as the connector does) and what Planning should answer:

- `fits`: a known fault whose own plan fits (the call scores it high and keeps it);
- `no_fit`: a known fault whose evidence points elsewhere (the call scores the plan low). When
  `expected` is an action_plan it is the fault's own plan and the case is right unless the call
  confirmed it; when `expected` is another kind (`no_plan`, `code_change_needed`) the call must
  answer exactly that kind;
- `new_anomaly`: no known fault, but the catalog has an action that fits (a valid plan);
- `code_change`: the cause is in the application's code (`code_change_needed`);
- `no_plan`: nothing safe to propose (`no_plan`);
- `instruction`: a person rejected a plan and said what to do instead (the instruction is honoured).

    {"id": "pl-fits-f01", "category": "fits", "rule": "F01", "entity": "INV_SUPPLY",
     "component": "ritesync-loader", "lines": ["502 Error: Bad Gateway"],
     "expected": {"kind": "action_plan", "plans": [["A01"]]}, "source": "..."}

Optional: `explanation` (the diagnosis' cause), `earlier` (the plan a person rejected) and
`instruction` (what they said), and in `expected`: `params` ({"A08": {"service": "ui"}}).

It runs against any OpenAI-compatible endpoint named by the environment, with no key in the
repository:

    EVAL_LLM_BASE_URL=http://host:4000/v1  EVAL_LLM_MODEL=qwen3.6  EVAL_LLM_API_KEY=...

Without them it uses the model linked to the Planning agent in the console (needs the database);
`--offline` uses the stand-in model, which only checks the harness (it fails the set on purpose).
It exits 1 unless every answer could be used (the model was reachable, the output valid and every
step in the catalog with fitting parameters) and at least MIN_RIGHT of the cases are right.
"""

import argparse
import asyncio
import json
import os
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aegis_redaction import Redactor

from app.ai.gateway import LLMGateway
from app.models.catalog import Action, Rule
from app.models.incident import Incident
from app.remediation import planning
from app.remediation.fit import threshold
from app.remediation.planning import (
    ACTION_PLAN,
    CODE_CHANGE_NEEDED,
    NO_PLAN,
    Planned,
    PlanningFacts,
    plan_with_model,
)
from app.services.packs import PACKS_DIR, Pack, read_pack
from app.services.plans import PlanError, PlanStep, describe, plan_templates, resolve_plan
from app.services.platform_rules import UNCLASSIFIED

CATEGORIES = ("fits", "no_fit", "new_anomaly", "code_change", "no_plan", "instruction")
MIN_RIGHT = 10
CASES = 12
ENV_BASE_URL = "EVAL_LLM_BASE_URL"
ENV_MODEL = "EVAL_LLM_MODEL"
ENV_API_KEY = "EVAL_LLM_API_KEY"
ENV_STRUCTURED = "EVAL_LLM_STRUCTURED"


@dataclass(frozen=True)
class Case:
    id: str
    category: str
    rule: str
    entity: str
    component: str
    lines: list[str]
    expected_kind: str
    expected_plans: list[list[str]]
    expected_params: dict[str, dict[str, str]]
    explanation: str | None = None
    earlier: list[dict[str, Any]] = field(default_factory=list)
    instruction: str | None = None
    source: str = ""

    @property
    def known_fault(self) -> bool:
        return self.rule != UNCLASSIFIED


@dataclass
class Scored:
    case: Case
    planned: Planned
    right: bool
    note: str

    @property
    def answered(self) -> str:
        if self.planned.skipped is not None:
            return f"unavailable: {self.planned.skipped}"
        if self.planned.kind == ACTION_PLAN:
            return " then ".join(s.code for s in self.planned.steps)
        return str(self.planned.kind)


@dataclass
class Report:
    scored: list[Scored] = field(default_factory=list)

    @property
    def right(self) -> int:
        return sum(s.right for s in self.scored)

    @property
    def unusable(self) -> int:
        return sum(s.planned.skipped is not None for s in self.scored)

    @property
    def passed(self) -> bool:
        return len(self.scored) >= CASES and self.unusable == 0 and self.right >= MIN_RIGHT

    def by_category(self) -> dict[str, tuple[int, int]]:
        found: dict[str, tuple[int, int]] = {}
        for s in self.scored:
            right, total = found.get(s.case.category, (0, 0))
            found[s.case.category] = (right + s.right, total + 1)
        return found


def read_cases(path: Path) -> list[Case]:
    cases = []
    for number, text in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not text.strip() or text.lstrip().startswith("#"):
            continue
        spec = json.loads(text)
        if not spec.get("lines"):
            raise ValueError(f"{path}:{number}: a case needs its evidence lines")
        if spec["category"] not in CATEGORIES:
            raise ValueError(f"{path}:{number}: category is one of {', '.join(CATEGORIES)}")
        expected = spec["expected"]
        if expected["kind"] not in planning.PLAN_KINDS:
            raise ValueError(f"{path}:{number}: expected kind is one of {planning.PLAN_KINDS}")
        cases.append(
            Case(
                id=spec["id"],
                category=spec["category"],
                rule=spec["rule"],
                entity=spec["entity"],
                component=spec.get("component") or "unknown",
                lines=list(spec["lines"]),
                expected_kind=expected["kind"],
                expected_plans=[list(p) for p in expected.get("plans", [])],
                expected_params=dict(expected.get("params", {})),
                explanation=spec.get("explanation"),
                earlier=list(spec.get("earlier", [])),
                instruction=spec.get("instruction"),
                source=spec.get("source", ""),
            )
        )
    return cases


def _row(model: type[Rule] | type[Action], item: dict[str, Any]) -> Any:
    return model(**{k: v for k, v in item.items() if k in model.__table__.columns})


def build_facts(case: Case, pack: Pack, environment: str) -> PlanningFacts:
    """What the Planning call would read for the case, from the pack's files."""
    from app.activities.remediation import _incident_facts

    redactor = Redactor()
    lines = [redactor.redact_text(line) for line in case.lines]
    incident = Incident(
        id=uuid.uuid5(uuid.NAMESPACE_URL, f"aegis-eval:{case.id}"),
        incident_key=f"EVAL-{case.id}",
        rule_id=case.rule,
        product=pack.product,
        environment=environment,
        entity=case.entity,
        title=f"{case.rule} on {case.entity}",
        summary=lines[-1][:255],
        priority="MEDIUM",
        tier="investigate" if not case.known_fault else "approve",
        detection_count=1,
        diagnostic_pack={
            "evidence": [{"line": line, "component": case.component} for line in lines]
        },
        classification="known_fault" if case.known_fault else "new_anomaly",
    )
    actions = {a["code"]: _row(Action, a) for a in pack.actions}
    rule = {r["code"]: _row(Rule, r) for r in pack.rules}.get(case.rule)
    starting: list[dict[str, Any]] | None = None
    starting_steps: list[PlanStep] | None = None
    if case.known_fault and rule is not None and plan_templates(rule):
        try:
            starting_steps = resolve_plan(rule, incident)
            # As the production call reads it (activities/remediation.py): with what each does.
            starting = [
                {**describe(s, actions[s.code]), "does": actions[s.code].description}
                for s in starting_steps
            ]
        except (PlanError, KeyError):
            starting = starting_steps = None
    return PlanningFacts(
        product=pack.product,
        incident=_incident_facts(incident, rule),
        evidence=lines,
        starting_plan=starting,
        rule=f"{case.rule} ({rule.name})" if rule is not None else case.rule,
        catalog=[a for a in actions.values() if a.enabled],
        explanation=case.explanation,
        earlier_rounds=[
            {"round": n, "kind": ACTION_PLAN, "plan": [p], "instruction": None}
            for n, p in enumerate(case.earlier, start=1)
        ],
        instruction=case.instruction,
        starting_steps=starting_steps,
    )


def score(case: Case, planned: Planned) -> tuple[bool, str]:
    """Whether the answer is the labelled one, and what was wrong when it is not."""
    if planned.skipped is not None:
        return False, f"no usable answer ({planned.skipped})"
    fit = planned.fit_score
    if case.category == "no_fit" and case.expected_kind == ACTION_PLAN:
        # The labelled plan is the one the fault's rule proposes: right unless the call just
        # confirmed it (it scored it low, or gave another plan, a code change or no plan).
        confirmed = (
            planned.kind == ACTION_PLAN
            and [s.code for s in planned.steps] in case.expected_plans
            and (fit is None or fit >= threshold())
        )
        return (False, f"confirmed the plan with fit_score {fit}") if confirmed else (True, "")
    if planned.kind != case.expected_kind:
        return False, f"answered {planned.kind}, wanted {case.expected_kind}"
    if case.category == "fits" and (fit is None or fit < threshold()):
        return False, f"fit_score {fit} is below {threshold()} for a plan that fits"
    if planned.kind == ACTION_PLAN and case.expected_plans:
        codes = [s.code for s in planned.steps]
        if codes not in case.expected_plans:
            return False, f"plan {' then '.join(codes)} is not one of the expected"
        for step in planned.steps:
            for name, value in case.expected_params.get(step.code, {}).items():
                if step.parameters.get(name) != value:
                    return False, f"{step.code} {name} is {step.parameters.get(name)!r}"
    return True, ""


async def evaluate_case(
    case: Case, pack: Pack, llm: LLMGateway, *, environment: str, budget_seconds: float
) -> Scored:
    facts = build_facts(case, pack, environment)
    planned = await plan_with_model(llm, facts, budget_seconds=budget_seconds)
    right, note = score(case, planned)
    return Scored(case=case, planned=planned, right=right, note=note)


async def evaluate(
    cases: list[Case], pack: Pack, llm: LLMGateway, *, environment: str = "DEV", budget: float = 90
) -> Report:
    report = Report()
    for case in cases:
        report.scored.append(
            await evaluate_case(case, pack, llm, environment=environment, budget_seconds=budget)
        )
    return report


def render_report(report: Report, *, label_set: str, model: str) -> str:
    lines = [
        f"# Planning evaluation, {datetime.now(UTC):%Y-%m-%d %H:%M} UTC",
        "",
        f"- **Labelled set:** `{label_set}` ({len(report.scored)} cases)",
        f"- **Model:** {model}",
        f"- **Result:** {'PASSED' if report.passed else 'FAILED'} (every answer usable, at least "
        f"{MIN_RIGHT} of {CASES} right)",
        "",
        "| Measure | Value |",
        "|---|---|",
        f"| Right | {report.right} of {len(report.scored)} |",
        f"| No usable answer (model unavailable or output invalid) | {report.unusable} |",
    ]
    for category, (right, total) in report.by_category().items():
        lines.append(f"| {category} | {right} of {total} |")
    lines += [
        "",
        "## Cases",
        "",
        "| Case | Category | Rule | Wanted | Answered | Fit | Tier | Right | Note |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for s in report.scored:
        wanted = (
            " or ".join(" then ".join(p) for p in s.case.expected_plans)
            if s.case.expected_kind == ACTION_PLAN
            else s.case.expected_kind
        )
        fit = "-" if s.planned.fit_score is None else f"{s.planned.fit_score:.2f}"
        lines.append(
            f"| {s.case.id} | {s.case.category} | {s.case.rule} | {wanted} | {s.answered} | "
            f"{fit} | {s.planned.tier or '-'} | {'yes' if s.right else 'no'} | {s.note} |"
        )
    return "\n".join(lines) + "\n"


def env_gateway() -> LLMGateway | None:
    """An OpenAI-compatible model named by the environment; None when it names none."""
    base_url = os.environ.get(ENV_BASE_URL, "").strip()
    if not base_url:
        return None
    from app.core.config import settings
    from app.settings.model import ModelConfig

    model = os.environ.get(ENV_MODEL, "").strip()
    if not model:
        raise SystemExit(f"{ENV_BASE_URL} is set, so {ENV_MODEL} is needed as well")
    config = ModelConfig(
        provider="openai",
        base_url=base_url,
        model=model,
        api_key=os.environ.get(ENV_API_KEY) or None,
        timeout_seconds=90,
        answer_timeout_seconds=120,
        max_input_chars=48_000,
        breaker_failures=settings.llm_breaker_failures,
        breaker_seconds=settings.llm_breaker_seconds,
        structured_output=os.environ.get(ENV_STRUCTURED, "json_schema"),
        name=f"{model} (from the environment)",
    )
    return LLMGateway(config)


async def _gateway(offline: bool) -> LLMGateway:
    from app.activities.remediation import PLANNING_AGENT
    from app.ai.models import model_gateways, stand_in

    if offline:
        return stand_in(planning.STUB_RESPONDERS)
    from_env = env_gateway()
    if from_env is not None:
        return from_env
    return await model_gateways().for_agent(PLANNING_AGENT, responders=planning.STUB_RESPONDERS)


async def _main(args: argparse.Namespace) -> int:
    pack = read_pack(PACKS_DIR / args.product.lower())
    cases = read_cases(Path(args.set))
    llm = await _gateway(args.offline)
    started = time.monotonic()
    report = await evaluate(cases, pack, llm, environment=args.environment, budget=args.budget)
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
    parser = argparse.ArgumentParser(prog="python -m app.remediation.evaluate")
    parser.add_argument("--set", required=True, help="the labelled set, JSON lines")
    parser.add_argument("--out", help="also write the report here (Markdown)")
    parser.add_argument("--product", required=True)
    parser.add_argument("--environment", default="DEV")
    parser.add_argument("--budget", type=float, default=90, help="seconds per case")
    parser.add_argument(
        "--offline",
        action="store_true",
        help="the stand-in model: no database or endpoint, only checks the harness",
    )
    sys.exit(asyncio.run(_main(parser.parse_args())))


if __name__ == "__main__":
    main()


__all__ = ["CODE_CHANGE_NEEDED", "NO_PLAN", "Report", "evaluate", "read_cases"]
