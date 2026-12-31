"""Feedback on a suggested solution (story 26, decision G32).

- **Record:** a person marks a solution version Accept, Edit or Reject, with an optional note.
  An edit keeps their text beside the draft, which stays as it was. They may say which plan it
  should have recommended (`expected_plan`). Each is a SOLUTION_FEEDBACK audit block.
- **Export:** feedback becomes labelled cases for the solution evaluation (story 25), like
  dismissal reviews do for detection:

      python -m app.solution.feedback export --product RITESYNC   (make export-solution-feedback)

  An accepted solution's case expects the plan it recommended. An edited or rejected one's
  expects the plan the person gave, and is left out when they gave none.
"""

import argparse
import asyncio
import json
import re
import sys
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.incident import Incident
from app.models.solution import IncidentSolution, SolutionFeedback
from app.repositories.audit_repo import AuditRepository
from app.repositories.catalog_repo import CatalogRepository
from app.schemas.audit import AuditActor
from app.services.plans import evidence_lines

ACTION_CODE = re.compile(r"^A[0-9]{2,3}$")


class FeedbackError(ValueError):
    pass


async def record_feedback(
    session: AsyncSession,
    incident: Incident,
    *,
    version: int,
    verdict: str,
    edited_text: str | None,
    note: str | None,
    expected_plan: list[str] | None,
    actor: AuditActor,
) -> SolutionFeedback:
    solution = (
        await session.execute(
            select(IncidentSolution).where(
                IncidentSolution.incident_id == incident.id,
                IncidentSolution.version == version,
            )
        )
    ).scalar_one_or_none()
    if solution is None or solution.rejected:
        raise LookupError(f"{incident.incident_key} has no shown solution version {version}")
    text = (edited_text or "").strip() or None
    if verdict == "edit" and not text:
        raise FeedbackError("an edit needs your text")
    if expected_plan is not None:
        known = {a.code for a in await CatalogRepository(session).list_actions(incident.product)}
        unknown = [c for c in expected_plan if not ACTION_CODE.match(c) or c not in known]
        if unknown:
            raise FeedbackError(f"{', '.join(unknown)} aren't actions of {incident.product}")
    row = SolutionFeedback(
        id=uuid.uuid4(),
        solution_id=solution.id,
        incident_id=incident.id,
        version=version,
        verdict=verdict,
        edited_text=text if verdict == "edit" else None,
        note=(note or "").strip() or None,
        expected_plan=list(expected_plan) if expected_plan is not None else None,
        given_by=actor.name,
    )
    session.add(row)
    await AuditRepository(session).append_block(
        "SOLUTION_FEEDBACK",
        {
            "version": version,
            "verdict": verdict,
            "edited": row.edited_text is not None,
            "expected_plan": row.expected_plan,
            "source": solution.source,
        },
        actor=actor,
        target_type="incident",
        target_id=str(incident.id),
        reason=row.note,
    )
    await session.commit()
    return row


def evaluation_case(
    feedback: SolutionFeedback, solution: IncidentSolution, incident: Incident
) -> dict[str, Any] | None:
    """The feedback as a labelled case (story 25's format), or None when it says no plan."""
    if feedback.verdict == "accept":
        plan = [str(step["code"]) for step in solution.recommended_plan]
    elif feedback.expected_plan is not None:
        plan = list(feedback.expected_plan)
    else:
        return None
    pack = incident.diagnostic_pack or {}
    evidence = pack.get("evidence") if isinstance(pack.get("evidence"), list) else []
    component = next(
        (str(e["component"]) for e in evidence or [] if isinstance(e, dict) and e.get("component")),
        "unknown",
    )
    note = f": {feedback.note}" if feedback.note else ""
    return {
        "id": f"feedback-{incident.incident_key}-v{feedback.version}",
        "rule": incident.rule_id,
        "entity": incident.entity,
        "component": component,
        "lines": evidence_lines(incident)[-20:] or [incident.summary],
        "expected": {"plan": plan},
        "source": (
            f"solution feedback ({feedback.verdict}) by {feedback.given_by}, "
            f"{feedback.given_at:%Y-%m-%d}{note}"
        ),
    }


async def export_cases(session: AsyncSession, *, product: str) -> list[dict[str, Any]]:
    """The product's feedback as labelled cases, the latest per solution version."""
    rows = await session.execute(
        select(SolutionFeedback, IncidentSolution, Incident)
        .join(IncidentSolution, IncidentSolution.id == SolutionFeedback.solution_id)
        .join(Incident, Incident.id == SolutionFeedback.incident_id)
        .where(Incident.product == product.upper())
        .order_by(SolutionFeedback.given_at)
    )
    latest: dict[uuid.UUID, dict[str, Any]] = {}
    for feedback, solution, incident in rows:
        case = evaluation_case(feedback, solution, incident)
        if case is not None:
            latest[solution.id] = case
        else:
            latest.pop(solution.id, None)
    return list(latest.values())


async def _export(product: str) -> str:
    from app.core.database import async_session_factory

    async with async_session_factory() as session:
        cases = await export_cases(session, product=product)
    return "".join(json.dumps(case, ensure_ascii=False) + "\n" for case in cases)


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app.solution.feedback")
    commands = parser.add_subparsers(dest="command", required=True)
    export = commands.add_parser("export", help="feedback as solution evaluation cases")
    export.add_argument("--product", required=True)
    args = parser.parse_args()
    sys.stdout.write(asyncio.run(_export(args.product)))


if __name__ == "__main__":
    main()
