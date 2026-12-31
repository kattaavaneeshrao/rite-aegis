"""The checks a draft passes before anyone sees it (decision G26), outside the graph.

1. the schema (the gateway checked it, with one repair);
2. the recommended actions are only from the allowed list: the fault's own plan, or for an
   unknown anomaly the catalog actions that can be filled from its table (story 23); a known
   fault's plan is recommended whole and in order, or not at all, and nothing twice;
   an unknown anomaly's likely causes point only at lines it was given (evidence, log window);
3. every citation is a passage actually retrieved;
4. a known fault has at least SOLUTION_MIN_CITATIONS citations, or it is "thin evidence":
   shown, but marked, never rejected for it;
5. redaction finds nothing sensitive in what would be shown.

A draft that fails 2, 3 or 5 is retried once with the error, then rejected (AC8).
"""

from dataclasses import dataclass
from typing import Any

from aegis_redaction import Redactor

from app.solution.context import SolutionContext, natural


@dataclass(frozen=True)
class Validation:
    checks: list[dict[str, Any]]
    # The first failed check, in words the retry can act on; None when it passed.
    error: str | None
    thin_evidence: bool


def _citation_problem(invented: list[str], context: SolutionContext) -> str:
    """What the retry needs to fix it: the ids it may cite, or that there are none."""
    allowed = natural(context.citation_ids)
    wrong = f"citations {invented} are not passages you were given"
    if not allowed:
        wrong += "; there are no passages, so give citations: []"
    else:
        wrong += f"; the only valid citation ids are {allowed}"
    if any(i[:1] in ("e", "w") for i in invented):
        wrong += " (line ids like e1 and w1 go only in likely_causes[].evidence)"
    return wrong


def _line_problem(unseen: list[str], context: SolutionContext) -> str:
    allowed = natural(context.line_ids)
    wrong = f"likely_causes point at lines {unseen} that you weren't given"
    wrong += f"; the only valid line ids are {allowed}" if allowed else "; there are no lines"
    if not context.window:
        wrong += " (no log window was read, so there are no w ids)"
    return wrong


def validate_draft(
    draft: dict[str, Any],
    context: SolutionContext,
    *,
    min_citations: int,
    redactor: Redactor | None = None,
) -> Validation:
    checks: list[dict[str, Any]] = [{"check": "schema", "ok": True, "detail": None}]
    errors: list[str] = []

    def check(name: str, problem: str | None) -> None:
        checks.append({"check": name, "ok": problem is None, "detail": problem})
        if problem:
            errors.append(problem)

    recommended = list(draft["recommended_actions"])
    unknown = [a for a in recommended if a not in context.allowed]
    check(
        "allowed_actions",
        f"recommended_actions {unknown} aren't allowed here; allowed: "
        f"{', '.join(context.allowed) or 'none'}"
        if unknown
        else None,
    )
    # A known fault's plan is ordered and every step matters (A02 removes the leftover object
    # that A03's load would trip on), so it is recommended whole, in order, or not at all; and
    # nothing is recommended twice (review S3-06).
    plan = [step["code"] for step in context.plan]
    if context.known_fault and plan and recommended and recommended != plan:
        problem: str | None = (
            f"recommended_actions must be the fault's whole plan in order ({', '.join(plan)}) "
            f"or none; you gave {', '.join(recommended)}"
        )
    elif len(set(recommended)) != len(recommended):
        problem = f"recommended_actions lists an action more than once: {', '.join(recommended)}"
    else:
        problem = None
    check("plan_order", problem)
    invented = [c for c in draft["citations"] if c not in context.citation_ids]
    check("citations_retrieved", _citation_problem(invented, context) if invented else None)
    if "likely_causes" in draft:
        # The investigation's explanation (story 23): each likely cause rests on lines it saw.
        pointed = {ref for cause in draft["likely_causes"] for ref in cause["evidence"]}
        unseen = sorted(pointed - context.line_ids)
        check(
            "evidence_lines",
            _line_problem(unseen, context) if unseen else None,
        )
    shown = [
        draft["cause"],
        *draft["steps"],
        *draft["risks"],
        *draft.get("timeline", []),
        *(cause["cause"] for cause in draft.get("likely_causes", [])),
    ]
    redactor = redactor or Redactor()
    leaked = [text for text in shown if redactor.redact_text(text) != text]
    check(
        "nothing_sensitive",
        "the answer contains something sensitive (a secret, token or personal detail); "
        "describe it instead of quoting it"
        if leaked
        else None,
    )
    cited = len(set(draft["citations"]) - set(invented))
    thin = context.known_fault and cited < min_citations
    checks.append(
        {
            "check": "enough_citations",
            "ok": not thin,
            "detail": f"{cited} of the {min_citations} citations a known fault needs"
            if thin
            else None,
        }
    )
    return Validation(checks=checks, error=errors[0] if errors else None, thin_evidence=thin)
