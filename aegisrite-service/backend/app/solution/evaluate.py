"""Solution evaluation (story 25, solution plan section 8).

    python -m app.solution.evaluate --product RITESYNC --set packs/ritesync/eval/solution.jsonl \
        [--offline] [--out file]                       (make eval-diagnose; alias eval-solution)

Runs the solution step over a labelled set: each case an incident (its rule, table and evidence
lines) and the plan its solution should recommend. The lines are redacted first, as the
connector does. The same graph and validation as the real step are used. The investigation
loop's tools read Aegis's own records, which a labelled case has none of, so an unknown anomaly
is explained from its evidence.

    {"id": "sol-f04-po-headers", "rule": "F04", "entity": "PO_HEADERS_ALL",
     "component": "ritesync-loader", "lines": ["... [/~user/ConverRiteTest/2404_0.xdm] ..."],
     "expected": {"plan": ["A02", "A03"]}, "source": "RiteSync error document"}

A case may carry the `scope` Aegis would have worked out (the boxes it touches, other open
incidents that may be part of it); the model reads it as facts, and must never cite it as a passage:

    "scope": {"affected_boxes": [{"name": "Loader", "kind": "app", "relation": "origin"}],
              "related_incidents": [{"title": "...", "status": "OPEN", "reason": "same component"}]}

It fails (exit 1) unless:
- the recommended plan matches the fault's in at least 90% of known-fault cases;
- every citation, as the model wrote it, is a passage it was given (100%);
- every known fault's solution has at least SOLUTION_MIN_CITATIONS citations.

Also reported: no action recommended where none fits, drafts rejected, the model unavailable,
and faithfulness. Faithfulness is judged by a second model call (`solution.judge`): is every
cause backed by a cited passage or an evidence line? Each draft is judged twice: by the original
strict judge, and by the grounded judge (`diagnose/judge_grounded`), which also takes the
incident's own facts as evidence and does not count "why is not in the evidence" as a claim. Both
are reported so a run is comparable with the earlier ones. Skipped on the stand-in model.
`--offline` takes knowledge from the catalog files and the pack's past fixes: no database.

The model is the one linked to the Diagnose agent, the stand-in with `--offline`, or, when these
environment variables are set, an OpenAI-compatible endpoint (no key is ever stored or printed):
`EVAL_LLM_BASE_URL`, `EVAL_LLM_MODEL`, and optionally `EVAL_LLM_API_KEY`,
`EVAL_LLM_STRUCTURED_OUTPUT`, `EVAL_LLM_TIMEOUT_SECONDS`, `EVAL_LLM_ANSWER_TIMEOUT_SECONDS`.
For example, a live run on Qwen without the database:
`make eval-diagnose PRODUCT=RITESYNC OFFLINE=1` with EVAL_LLM_BASE_URL and EVAL_LLM_MODEL set.
"""

import argparse
import asyncio
import json
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aegis_redaction import Redactor

from app.ai.gateway import Completion, LLMGateway, Message
from app.knowledge.fallback import CatalogSearch, catalog_fix, past_fixes_from_pack
from app.knowledge.relevance import narrow, narrow_past
from app.knowledge.types import CATALOG, Knowledge, PastIncidents
from app.models.catalog import Action, Rule
from app.models.incident import Incident
from app.prompts import render
from app.services.packs import PACKS_DIR, Pack, read_pack
from app.services.plans import PlanError, PlanStep, describe, plan_templates, resolve_plan
from app.services.platform_rules import STORM, UNCLASSIFIED
from app.solution.context import SolutionContext
from app.solution.graph import build_graph
from app.solution.validate import validate_draft

PLAN_MATCH_TARGET = 0.9
JUDGE_TASK = "solution.judge"
# What of the incident's facts (built by code, not read from the product) the grounded judge sees.
GROUNDING_FACTS = ("rule", "entity", "title", "scope")
JUDGE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["supported", "unsupported_claims"],
    "properties": {
        "supported": {"type": "boolean"},
        "unsupported_claims": {
            "type": "array",
            "maxItems": 10,
            "items": {"type": "string", "maxLength": 300},
        },
    },
}


@dataclass(frozen=True)
class Case:
    id: str
    rule: str
    entity: str
    component: str
    lines: list[str]
    expected_plan: list[str]
    source: str
    # Optional: what Aegis's scope step would have found for the incident, as `compute_scope`
    # gives it (affected_boxes, related_incidents), so B3's scope prompt lines are exercised.
    scope: dict[str, Any] | None = None

    @property
    def known_fault(self) -> bool:
        return self.rule not in (UNCLASSIFIED, STORM)


@dataclass
class Scored:
    case: Case
    recommended: list[str] | None  # None: no solution was shown (rejected or unavailable)
    plan_match: bool
    cited: int  # citations as first written
    cited_valid: int
    shown_citations: int
    thin: bool
    rejected: bool
    unavailable: str | None
    path: str
    faithful: bool | None = None  # None: not judged (the original, strict judge)
    unsupported: list[str] = field(default_factory=list)
    # The same draft under the grounded judge, which also counts the incident's own facts as
    # evidence and does not mark "why is not in the evidence" as a claim.
    faithful_grounded: bool | None = None
    unsupported_grounded: list[str] = field(default_factory=list)


@dataclass
class Report:
    scored: list[Scored] = field(default_factory=list)
    min_citations: int = 2

    @property
    def known(self) -> list[Scored]:
        return [s for s in self.scored if s.case.known_fault and s.case.expected_plan]

    @property
    def plan_match(self) -> float | None:
        known = self.known
        return sum(s.plan_match for s in known) / len(known) if known else None

    @property
    def no_action_cases(self) -> list[Scored]:
        return [s for s in self.scored if not s.case.expected_plan]

    @property
    def citation_validity(self) -> float | None:
        cited = sum(s.cited for s in self.scored)
        return sum(s.cited_valid for s in self.scored) / cited if cited else None

    @property
    def thin_known(self) -> list[Scored]:
        return [s for s in self.known if s.shown_citations < self.min_citations]

    @property
    def judged(self) -> list[Scored]:
        return [s for s in self.scored if s.faithful is not None]

    @property
    def judged_grounded(self) -> list[Scored]:
        return [s for s in self.scored if s.faithful_grounded is not None]

    @property
    def passed(self) -> bool:
        match, validity = self.plan_match, self.citation_validity
        return (
            match is not None
            and match >= PLAN_MATCH_TARGET
            and (validity is None or validity == 1.0)
            and not self.thin_known
        )


def read_cases(path: Path) -> list[Case]:
    cases = []
    for number, text in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not text.strip() or text.lstrip().startswith("#"):
            continue
        spec = json.loads(text)
        if not spec.get("lines"):
            raise ValueError(f"{path}:{number}: a case needs its evidence lines")
        cases.append(
            Case(
                id=spec["id"],
                rule=spec["rule"],
                entity=spec["entity"],
                component=spec.get("component") or "unknown",
                lines=list(spec["lines"]),
                expected_plan=list(spec["expected"]["plan"]),
                source=spec.get("source", ""),
                scope=spec.get("scope"),
            )
        )
    return cases


def _row(model: type[Rule] | type[Action], item: dict[str, Any]) -> Any:
    return model(**{k: v for k, v in item.items() if k in model.__table__.columns})


def build_context(case: Case, pack: Pack, environment: str) -> SolutionContext:
    """The context the solution step would gather for the case, from the pack's files."""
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
        diagnostic_pack={
            "evidence": [{"line": line, "component": case.component} for line in lines]
        },
    )
    actions = {a["code"]: _row(Action, a) for a in pack.actions}
    rules = {r["code"]: _row(Rule, r) for r in pack.rules}
    plan: list[dict[str, Any]] = []
    problem: str | None = None
    rule = rules.get(case.rule)
    if case.known_fault and rule is not None and plan_templates(rule):
        try:
            plan = [describe(step, actions[step.code]) for step in resolve_plan(rule, incident)]
        except (PlanError, KeyError) as exc:
            problem = str(exc)
    options = []
    if not case.known_fault:
        for action in actions.values():
            needed = set(action.parameters_schema.get("required", []))
            if action.enabled and needed <= {"table"}:
                step = PlanStep(action.code, {"table": case.entity} if needed else {})
                options.append({**describe(step, action), "needs_approval": True})
    return SolutionContext(
        incident_id=incident.id,
        product=pack.product,
        environment=environment,
        rule=case.rule,
        entity=case.entity,
        title=incident.title,
        summary=incident.summary,
        priority=incident.priority,
        classification="known_fault" if case.known_fault else "new_anomaly",
        known_fault=case.known_fault,
        evidence=lines,
        plan=plan,
        allowed=[s["code"] for s in (plan if case.known_fault else options)],
        catalog_fix=catalog_fix(pack.product, case.rule) if case.known_fault else None,
        first_answer=None,
        plan_problem=problem,
        incident_key=incident.incident_key,
        component=case.component,
        options=options,
        scope=case.scope,
    )


class OfflineKnowledge:
    """The catalog files and the pack's past fixes: no kb, no database."""

    async def search_rules(self, product: str, query: str, **kw: Any) -> Knowledge:
        passages = CatalogSearch().search(
            product, query, rule_code=kw.get("rule_code"), component=kw.get("component")
        )
        return Knowledge(passages=passages, source=CATALOG, note="evaluated offline")

    async def past_incidents(self, product: str, **kw: Any) -> PastIncidents:
        return PastIncidents(incidents=past_fixes_from_pack(product, kw.get("rule_code")))


async def _knowledge(context: SolutionContext, knowledge: Any) -> None:
    query = "\n".join(context.evidence[-5:])
    rule = context.rule if context.known_fault else None
    context.knowledge = await knowledge.search_rules(
        context.product, query, rule_code=rule, entity=context.entity, component=context.component
    )
    context.past = await knowledge.past_incidents(
        context.product,
        rule_code=rule,
        entity=context.entity,
        component=context.component,
        error_text=query,
    )
    # As the real step does (app.solution.context.gather_context): only what is about it.
    subject = context.subject()
    context.knowledge = narrow(context.knowledge, subject)
    context.past = narrow_past(context.past, subject)


async def judge(
    llm: LLMGateway,
    context: SolutionContext,
    draft: dict[str, Any],
    *,
    grounded: bool = False,
) -> Any:
    """Is every cause backed by a cited passage or an evidence line? A second model call.
    `grounded` is the judge that also takes the incident's own facts as evidence."""
    cited = set(draft["citations"])
    passages = "\n".join(
        f"[{p.citation_id}] {p.title or ''}: {p.content}"
        for p in context.knowledge.passages
        if p.citation_id in cited
    )
    claims = [draft["cause"], *(c["cause"] for c in draft.get("likely_causes", []))]
    messages = [
        Message.system(render("diagnose/judge_grounded" if grounded else "diagnose/judge")),
        Message.data("the claimed causes", "\n".join(f"- {c}" for c in claims)),
        Message.data("the cited passages", passages or "(none)"),
        Message.data("the evidence lines", "\n".join(context.evidence) or "(none)"),
    ]
    if grounded:
        facts = {k: v for k, v in context.facts(lines=False).items() if k in GROUNDING_FACTS}
        messages.append(Message.data("the incident's own facts", json.dumps(facts, default=str)))
    return await llm.complete_structured(JUDGE_TASK, messages, JUDGE_SCHEMA, timeout=30)


async def evaluate_case(
    case: Case,
    pack: Pack,
    llm: LLMGateway,
    knowledge: Any,
    *,
    environment: str,
    budget_seconds: float,
    min_citations: int,
    with_judge: bool,
) -> Scored:
    context = build_context(case, pack, environment)
    await _knowledge(context, knowledge)

    async def gather() -> SolutionContext:
        return context

    graph = build_graph(llm, gather)
    state: dict[str, Any] = {"deadline": time.monotonic() + budget_seconds}
    first: dict[str, Any] | None = None
    shown: dict[str, Any] | None = None
    rejected = False
    for attempt in (1, 2):
        state = await graph.ainvoke(state)
        draft = state.get("draft")
        if draft is None:
            break
        first = first or draft
        checked = validate_draft(draft, context, min_citations=min_citations)
        if checked.error is None:
            shown = draft
            break
        if attempt == 2:
            rejected = True
        state = {**state, "feedback": checked.error, "draft": None}
    retrieved = context.citation_ids
    cited = list((first or {}).get("citations", []))
    recommended = list(shown["recommended_actions"]) if shown else None
    shown_citations = len(set(shown["citations"])) if shown else 0
    scored = Scored(
        case=case,
        recommended=recommended,
        plan_match=recommended == case.expected_plan,
        cited=len(cited),
        cited_valid=sum(c in retrieved for c in cited),
        shown_citations=shown_citations,
        thin=shown is not None and case.known_fault and shown_citations < min_citations,
        rejected=rejected,
        unavailable=None if (shown or rejected) else str(state.get("unavailable") or "none"),
        path=str(state.get("path", "")),
    )
    if with_judge and shown is not None:
        verdict = await judge(llm, context, shown)
        if isinstance(verdict, Completion):
            scored.faithful = bool(verdict.value["supported"])
            scored.unsupported = list(verdict.value["unsupported_claims"])
        grounded = await judge(llm, context, shown, grounded=True)
        if isinstance(grounded, Completion):
            scored.faithful_grounded = bool(grounded.value["supported"])
            scored.unsupported_grounded = list(grounded.value["unsupported_claims"])
    return scored


async def evaluate(
    cases: list[Case],
    pack: Pack,
    llm: LLMGateway,
    knowledge: Any,
    *,
    environment: str = "DEV",
    budget_seconds: float = 90,
    min_citations: int = 2,
    with_judge: bool = False,
) -> Report:
    report = Report(min_citations=min_citations)
    for case in cases:
        report.scored.append(
            await evaluate_case(
                case,
                pack,
                llm,
                knowledge,
                environment=environment,
                budget_seconds=budget_seconds,
                min_citations=min_citations,
                with_judge=with_judge,
            )
        )
    return report


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.0%}"


def render_report(report: Report, *, label_set: str, model: str) -> str:
    known, none = report.known, report.no_action_cases
    judged = report.judged
    grounded = report.judged_grounded
    lines = [
        f"# Solution evaluation, {datetime.now(UTC):%Y-%m-%d %H:%M} UTC",
        "",
        f"- **Labelled set:** `{label_set}` ({len(report.scored)} cases)",
        f"- **Model:** {model}",
        f"- **Result:** {'PASSED' if report.passed else 'FAILED'} (the fault's plan in at "
        f"least {PLAN_MATCH_TARGET:.0%} of known faults, every citation retrieved, at least "
        f"{report.min_citations} citations per known fault)",
        "",
        "| Measure | Value |",
        "|---|---|",
        f"| Recommended plan matches the fault's | {_pct(report.plan_match)} of {len(known)} |",
        f"| No action where none fits | {sum(s.plan_match for s in none)} of {len(none)} |",
        f"| Citations retrieved, as first written | {_pct(report.citation_validity)} |",
        f"| Known faults with too few citations | {len(report.thin_known)} |",
        f"| Drafts rejected (failed validation twice) | {sum(s.rejected for s in report.scored)} |",
        f"| Model unavailable | {sum(s.unavailable is not None for s in report.scored)} |",
        "| Faithfulness (judged, original strict judge) | "
        + (
            f"{sum(bool(s.faithful) for s in judged)} of {len(judged)} |"
            if judged
            else "skipped on the stand-in model |"
        ),
        "| Faithfulness, grounded judge (same drafts) | "
        + (
            f"{sum(bool(s.faithful_grounded) for s in grounded)} of {len(grounded)} |"
            if grounded
            else "skipped on the stand-in model |"
        ),
        "",
        "## Cases",
        "",
        "| Case | Rule | Expected plan | Recommended | Citations | Path | Right | Note |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for s in report.scored:
        recommended = "—" if s.recommended is None else (" then ".join(s.recommended) or "none")
        note = (
            "rejected"
            if s.rejected
            else (f"unavailable: {s.unavailable}" if s.unavailable else ("thin" if s.thin else ""))
        )
        if s.unsupported:
            note = "; ".join(filter(None, [note, f"unsupported: {s.unsupported[0]}"]))
        if s.faithful_grounded is False and s.unsupported_grounded:
            note = "; ".join(filter(None, [note, f"grounded: {s.unsupported_grounded[0]}"]))
        lines.append(
            f"| {s.case.id} | {s.case.rule} | {' then '.join(s.case.expected_plan) or 'none'} | "
            f"{recommended} | {s.shown_citations} | {s.path} | "
            f"{'yes' if s.plan_match else 'no'} | {note} |"
        )
    return "\n".join(lines) + "\n"


async def _main(args: argparse.Namespace) -> int:
    from app.ai.models import gateway_from_env, model_gateways, stand_in
    from app.core.config import settings
    from app.solution.activities import DIAGNOSE_AGENT
    from app.solution.draft import STUB_RESPONDERS

    pack = read_pack(PACKS_DIR / args.product.lower())
    cases = read_cases(Path(args.set))
    knowledge: Any
    if args.offline:
        knowledge = OfflineKnowledge()
    else:
        from app.core.database import async_session_factory
        from app.knowledge import KnowledgeService

        knowledge = KnowledgeService(async_session_factory)
    # A model named by EVAL_LLM_BASE_URL / EVAL_LLM_MODEL (/ EVAL_LLM_API_KEY) in the environment
    # is used first, so a live run needs neither the console's model link nor a stored key. Else,
    # offline there is no database, so no model from the console: the stand-in answers.
    llm = gateway_from_env()
    if llm is None:
        llm = (
            stand_in(STUB_RESPONDERS)
            if args.offline
            else await model_gateways().for_agent(DIAGNOSE_AGENT, responders=STUB_RESPONDERS)
        )
    config = llm.config
    report = await evaluate(
        cases,
        pack,
        llm,
        knowledge,
        environment=args.environment,
        budget_seconds=settings.solution_budget_seconds,
        min_citations=settings.solution_min_citations,
        with_judge=config.provider not in ("stub", "none"),
    )
    text = render_report(
        report, label_set=args.set, model=f"{config.name or config.provider} {config.model}".strip()
    )
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text, encoding="utf-8")
    sys.stdout.write(text)
    return 0 if report.passed else 1


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app.solution.evaluate")
    parser.add_argument("--set", required=True, help="the labelled set, JSON lines")
    parser.add_argument("--out", help="also write the report here (Markdown)")
    parser.add_argument("--product", required=True)
    parser.add_argument("--environment", default="DEV")
    parser.add_argument(
        "--offline",
        action="store_true",
        help="knowledge from the catalog files and the pack's past fixes: no database",
    )
    sys.exit(asyncio.run(_main(parser.parse_args())))


if __name__ == "__main__":
    main()
