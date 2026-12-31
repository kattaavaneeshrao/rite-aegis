"""The fix record Verify drafts once an incident is verified (Aegis v2 B6).

One model call, with the model an Admin linked to the Verify agent, answers (title, root cause,
resolution, evidence summary, and why) from the incident's own facts: what Diagnose found, the
plan, the actions that ran, and the checks that passed. The incident, its evidence and Diagnose's
explanation go in as quoted data. The action codes and the outcome are not the model's to say:
they are recorded from what ran. The answer is validated with a JSON Schema in
`LLMGateway.complete_structured`.

With no model linked, the model down, too slow or an answer that can't be used, the record is
drafted from the incident's own data instead (the cause is Diagnose's, the resolution is what the
plan and the action runs say) and `drafted_by` says `fallback` with the reason. Either way it is
stored `pending`: a person approves it into the knowledge base, or rejects it.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.gateway import LLMGateway, Message
from app.ai.providers import ProviderRequest
from app.ai.structured import structured_call
from app.models.action_run import ActionRun
from app.models.catalog import Action
from app.models.incident import Incident
from app.models.solution import IncidentSolution
from app.models.verification import IncidentVerification
from app.prompts import render
from app.remediation.fit import evidence_lines
from app.sdlc.repository import SdlcRepository
from app.services.packs import render_preview

TASK = "verify.fix_record"
INCIDENT_HEADER = "Incident, the actions that ran and the checks:\n"

DRAFT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["title", "root_cause", "resolution", "evidence_summary", "reasoning"],
    "properties": {
        "title": {"type": "string", "minLength": 5, "maxLength": 200},
        "root_cause": {"type": "string", "minLength": 10, "maxLength": 1500},
        "resolution": {"type": "string", "minLength": 10, "maxLength": 1500},
        "evidence_summary": {"type": "string", "minLength": 10, "maxLength": 1000},
        "reasoning": {"type": "string", "minLength": 10, "maxLength": 600},
    },
}
RESOLUTION_TYPE = "action"
# A merged pull request that Verify confirmed (Aegis v2 Phase 6); the knowledge base takes it.
CODE_FIX_RESOLUTION_TYPE = "code_fix"
OUTCOME = "verified"


@dataclass(frozen=True)
class FixFacts:
    """What the record is written from."""

    product: str
    environment: str
    incident_ref: str
    incident: dict[str, Any]
    evidence: list[str]
    # Diagnose's latest explanation of the cause, if one is written (it may be the catalog's).
    explanation: str | None
    # The actions of the verified attempt: {code, name, parameters, preview}.
    actions: list[dict[str, Any]]
    checks: list[dict[str, str]]
    window_seconds: int
    attempt: int
    # What an earlier attempt that Verify found had not worked, if there was one.
    earlier_failure: str | None = None
    # "action", or "code_fix" when the verified attempt was a merged pull request: then `actions`
    # holds the one code fix.
    resolution_type: str = RESOLUTION_TYPE

    @property
    def action_lines(self) -> list[str]:
        """The record's `actions`: "A08 service=ui", one per step that ran."""
        found = []
        for action in self.actions:
            parameters = " ".join(f"{k}={v}" for k, v in sorted(action["parameters"].items()))
            found.append(f"{action['code']} {parameters}".strip())
        return found


@dataclass(frozen=True)
class Draft:
    title: str
    root_cause: str
    resolution: str
    evidence_summary: str
    drafted_by: str  # verify or fallback
    # The model's name for a model draft; why there was none for the fallback.
    note: str | None = None
    reasoning: str | None = None
    latency_ms: int = 0
    flagged_lines: list[str] = field(default_factory=list)


def _passed_checks(checks: list[dict[str, str]]) -> list[str]:
    return [f"{c['name']}: {c['detail']}" for c in checks if c["status"] == "ok"]


def _fact_header(facts: FixFacts) -> dict[str, Any]:
    return {
        "incident": facts.incident,
        "actions_that_ran": [
            {"code": a["code"], "name": a["name"], "does": a["preview"]} for a in facts.actions
        ],
        "verification": {
            "attempt": facts.attempt,
            "quiet_window_seconds": facts.window_seconds,
            "checks": facts.checks,
        },
        "earlier_attempt_that_did_not_work": facts.earlier_failure,
    }


def build_messages(facts: FixFacts) -> list[Message]:
    return [
        Message.system(render("verify/draft_system", product=facts.product)),
        Message.user(INCIDENT_HEADER + json.dumps(_fact_header(facts), indent=1, default=str)),
        Message.data("the incident's evidence lines", "\n".join(facts.evidence) or "(none)"),
        Message.data("Diagnose's explanation", facts.explanation or "(none written)"),
    ]


def fallback_draft(facts: FixFacts, why: str) -> Draft:
    """The record from the incident's own data, when the model could not write it: the cause is
    Diagnose's (or what the incident said), the resolution is what the actions and the checks
    say. The record says it was drafted this way."""
    cause = (facts.explanation or "").strip()
    if not cause:
        cause = (
            f"{facts.incident.get('summary') or facts.incident.get('title')}. "
            "The cause was not established beyond that."
        )
    steps = [a["preview"] or a["name"] for a in facts.actions]
    ran = "; ".join(steps) if steps else "an action"
    if facts.resolution_type == CODE_FIX_RESOLUTION_TYPE:
        resolution = f"{ran}. A person merged it and Verify's checks passed."
    else:
        resolution = f"Ran: {ran}. The product reported success and Verify's checks passed."
    if facts.earlier_failure:
        resolution += f" An earlier attempt had not worked: {facts.earlier_failure}"
    passed = _passed_checks(facts.checks)
    evidence = (
        f"After a quiet window of {facts.window_seconds} seconds: " + " ".join(passed)
        if passed
        else f"The rule did not fire again within {facts.window_seconds} seconds."
    )
    return Draft(
        title=str(facts.incident.get("title") or facts.incident_ref)[:200],
        root_cause=cause[:1500],
        resolution=resolution[:1500],
        evidence_summary=evidence[:1000],
        drafted_by="fallback",
        note=f"Drafted from the incident's own data: {why}",
    )


def validate(answer: dict[str, Any]) -> str | None:
    """Why the answer can't be used, in a sentence the model can fix; None when it can."""
    for name in ("title", "root_cause", "resolution", "evidence_summary"):
        if len(" ".join(str(answer.get(name, "")).split())) < 5:
            return f"`{name}` says something"
    return None


async def draft_with_model(
    llm: LLMGateway, facts: FixFacts, *, budget_seconds: float
) -> tuple[Draft | None, str | None]:
    """Ask the linked model: (the draft, None), or (None, why not): no_model, model_down,
    timeout, invalid, or the gateway's reason. Never raises for the model."""
    outcome = await structured_call(
        llm,
        TASK,
        build_messages(facts),
        DRAFT_SCHEMA,
        budget_seconds=budget_seconds,
        validate=validate,
        retry_prompt="verify/draft_retry",
        precheck=True,
    )
    if not outcome.ok:
        return None, outcome.skipped
    if outcome.completion is None:
        raise RuntimeError("a valid model outcome has no completion")
    value = outcome.value
    return (
        Draft(
            title=" ".join(value["title"].split()),
            root_cause=value["root_cause"].strip(),
            resolution=value["resolution"].strip(),
            evidence_summary=value["evidence_summary"].strip(),
            drafted_by="verify",
            note=outcome.completion.model,
            reasoning=value["reasoning"],
            latency_ms=outcome.latency_ms,
            flagged_lines=list(outcome.completion.flagged),
        ),
        None,
    )


async def gather_facts(
    session: AsyncSession, incident: Incident, verification: IncidentVerification
) -> FixFacts:
    """Read what the record is written from."""
    explanation: str | None = await session.scalar(
        select(IncidentSolution.cause)
        .where(IncidentSolution.incident_id == incident.id, IncidentSolution.rejected.is_(False))
        .order_by(IncidentSolution.version.desc())
        .limit(1)
    )
    earlier = list(
        (
            await session.execute(
                select(IncidentVerification)
                .where(
                    IncidentVerification.incident_id == incident.id,
                    IncidentVerification.attempt < verification.attempt,
                )
                .order_by(IncidentVerification.attempt)
            )
        ).scalars()
    )
    # The actions of this attempt: the runs after the last one an earlier verification judged.
    floor = 0
    failure: str | None = None
    for old in earlier:
        run = await session.get(ActionRun, old.action_run_id) if old.action_run_id else None
        floor = max(floor, run.attempt if run else 0)
        failed = [c for c in old.checks if c.get("status") == "failed"]
        if failed:
            failure = "; ".join(str(c.get("detail", "")) for c in failed)[:500]
    runs = list(
        (
            await session.execute(
                select(ActionRun)
                .where(
                    ActionRun.incident_id == incident.id,
                    ActionRun.status == "succeeded",
                    ActionRun.attempt > floor,
                )
                .order_by(ActionRun.attempt)
            )
        ).scalars()
        # A verification that started from a merged code fix has no action runs of its own.
        if verification.work_item_id is None
        else []
    )
    catalog = {
        a.code: a
        for a in (
            await session.execute(
                select(Action).where(
                    Action.product_id == incident.product_id,
                    Action.code.in_([r.action_code for r in runs]),
                )
            )
        ).scalars()
    }
    actions: list[dict[str, Any]] = []
    for run in runs:
        action = catalog.get(run.action_code)
        parameters = {str(k): v for k, v in (run.parameters or {}).items()}
        actions.append(
            {
                "code": run.action_code,
                "name": action.name if action else run.action_code,
                "parameters": parameters,
                "preview": render_preview(
                    (action.preview or action.name) if action else run.action_code, parameters
                ),
            }
        )
    code_fix = await _code_fix(session, verification)
    if code_fix is not None:
        actions = [code_fix]
    return FixFacts(
        product=incident.product,
        environment=incident.environment,
        incident_ref=incident.incident_key,
        incident={
            "rule": incident.rule_id,
            "title": incident.title,
            "entity": incident.entity,
            "summary": incident.summary,
            "priority": incident.priority,
        },
        evidence=evidence_lines(incident.diagnostic_pack),
        explanation=explanation,
        actions=actions,
        checks=[
            {k: str(c.get(k, "")) for k in ("name", "kind", "status", "detail")}
            for c in verification.checks
        ],
        window_seconds=verification.window_seconds,
        attempt=verification.attempt,
        earlier_failure=failure,
        resolution_type=CODE_FIX_RESOLUTION_TYPE if code_fix is not None else RESOLUTION_TYPE,
    )


async def _code_fix(
    session: AsyncSession, verification: IncidentVerification
) -> dict[str, Any] | None:
    """The merged code fix a verification started from, shaped like an action that ran."""
    if verification.work_item_id is None:
        return None
    item = await SdlcRepository(session).by_work_item_id(verification.work_item_id)
    if item is None:
        return None
    summary = item.summary or {}
    changed = " ".join(str(summary.get("change_summary") or "").split())
    pull_request = item.mr_url or "(no link)"
    return {
        "code": "CODE_FIX",
        "name": "Code fix",
        "parameters": {"pull_request": pull_request},
        "preview": f"Merged pull request {pull_request}" + (f": {changed}" if changed else ""),
    }


def stub_fix(request: ProviderRequest) -> dict[str, Any]:
    """The stand-in model's answer, for tests and the demo: plainly labelled."""
    header: dict[str, Any] = {}
    for message in request.messages:
        content = message["content"]
        if content.startswith(INCIDENT_HEADER):
            header = json.loads(content[len(INCIDENT_HEADER) :])
    incident = header.get("incident", {})
    return {
        "title": f"Stand-in model (stub): {incident.get('title', 'incident')}"[:200],
        "root_cause": "Stand-in model (stub): the cause is as Diagnose explained it.",
        "resolution": "Stand-in model (stub): the actions that ran fixed it and the checks passed.",
        "evidence_summary": "Stand-in model (stub): the checks passed after the quiet window.",
        "reasoning": "Stand-in model (stub): nothing to reason about without a linked model.",
    }


STUB_RESPONDERS: dict[str, Callable[[ProviderRequest], Any]] = {TASK: stub_fix}

__all__ = [
    "CODE_FIX_RESOLUTION_TYPE",
    "DRAFT_SCHEMA",
    "OUTCOME",
    "RESOLUTION_TYPE",
    "Draft",
    "FixFacts",
    "draft_with_model",
    "fallback_draft",
    "gather_facts",
]
