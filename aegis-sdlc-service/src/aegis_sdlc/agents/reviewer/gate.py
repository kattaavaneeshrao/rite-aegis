"""The gate between what the reviewer model says and what the service believes (pure, no I/O).

A finding survives only with enough confidence; a CRITICAL or HIGH one also needs a location inside the
diff plus a failure scenario and evidence, otherwise it is kept as MEDIUM. The approve or request-changes
decision is recomputed here from what survived, never taken from the model.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Sequence
from typing import Literal

from aegis_sdlc.agents.reviewer.models import (
    ChangedFile,
    CriterionCheck,
    Decision,
    FinishAction,
    ReviewFinding,
    ReviewSeverity,
)
from aegis_sdlc.pipeline.outcomes import Finding
from aegis_sdlc.workspace import policy

MIN_CONFIDENCE = 80
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_SEVERITY: dict[ReviewSeverity, Literal["blocker", "major", "minor", "info"]] = {
    "CRITICAL": "blocker",
    "HIGH": "major",
    "MEDIUM": "minor",
    "LOW": "info",
}
BLOCKING = frozenset({"blocker", "major"})


def diff_lines(diff: str) -> dict[str, set[int]]:
    """Per file, the new-file line numbers a diff adds or shows (hunk bodies, not headers)."""
    seen: dict[str, set[int]] = {}
    for path, chunk in policy.split_diff(diff):
        lines: set[int] = set()
        current = 0
        for row in chunk.splitlines():
            hunk = _HUNK.match(row)
            if hunk:
                current = int(hunk.group(1))
                continue
            if current == 0 or row.startswith(("---", "+++", "\\")):
                continue
            if row.startswith("-"):
                continue
            lines.add(current)
            current += 1
        seen[path] = lines
    return seen


def changed_files(diff: str) -> list[ChangedFile]:
    """The files of a diff with the lines each adds and removes."""
    out: list[ChangedFile] = []
    for path, chunk in policy.split_diff(diff):
        body = [r for r in chunk.splitlines() if not r.startswith(("+++", "---"))]
        out.append(
            ChangedFile(
                path=path,
                added=sum(1 for r in body if r.startswith("+")),
                removed=sum(1 for r in body if r.startswith("-")),
            )
        )
    return out


def _proven(item: ReviewFinding, placed: dict[str, set[int]]) -> bool:
    return (
        item.line in placed.get(item.path, set())
        and len(item.failure_scenario.strip()) >= 10
        and len(item.evidence.strip()) >= 10
    )


_NUMBERED = re.compile(r"^\s*(?:criterion\s*)?#?(\d{1,2})\s*[.):-]?\s*", re.IGNORECASE)
_MIN_SIMILARITY = 0.9


def _normal(text: str) -> str:
    """Case, punctuation and spacing do not change what a criterion says."""
    return " ".join(re.sub(r"[^\w]+", " ", text.casefold()).split())


def _judged(checks: Sequence[CriterionCheck], number: int, text: str) -> CriterionCheck | None:
    """The reviewer's check of the `number`-th expected criterion, or None.

    Seen live: the reviewer verified every criterion but echoed them without the final full stop, or shortened, so an
    exact-text match found none and turned a clean approve into three blockers. A check counts for a criterion when its
    text is the same up to case, punctuation and spacing, when it names the criterion's number ("2." or "2"), or when
    it is near-identical (similarity of at least `_MIN_SIMILARITY`); a reworded criterion still does not count.
    """
    wanted = _normal(text)
    for check in checks:
        given = check.criterion
        numbered = _NUMBERED.match(given)
        if numbered and int(numbered.group(1)) == number:
            rest = given[numbered.end() :]
            if not rest.strip() or _normal(rest) == wanted or _similar(_normal(rest), wanted):
                return check
        if _normal(given) == wanted:
            return check
    for check in checks:
        if _similar(_normal(_NUMBERED.sub("", check.criterion)), wanted):
            return check
    return None


def _similar(given: str, wanted: str) -> bool:
    return bool(given) and difflib.SequenceMatcher(None, given, wanted).ratio() >= _MIN_SIMILARITY


def gate(
    reply: FinishAction,
    diff: str,
    *,
    expected_criteria: Sequence[str] = (),
    min_confidence: int = MIN_CONFIDENCE,
) -> tuple[list[Finding], list[Finding], Decision, int, int]:
    """Check a review against the diff.

    Args:
        reply: The model's finish action.
        diff: The redacted diff the reviewer was shown.
        expected_criteria: Criteria the reviewer must have judged; one it left out counts as MISSING.
        min_confidence: Findings below this confidence are dropped.

    Returns:
        `(blockers, advisories, decision, dropped, demoted)`. `decision` is `request_changes` when there
        is any blocker, `approve` when there is no finding at all, `comment` otherwise.
    """
    placed = diff_lines(diff)
    blockers: list[Finding] = []
    advisories: list[Finding] = []
    dropped = demoted = 0
    for item in reply.findings:
        if item.confidence < min_confidence:
            dropped += 1
            continue
        severity: ReviewSeverity = item.severity
        note = ""
        if severity in ("CRITICAL", "HIGH") and not _proven(item, placed):
            severity, note = "MEDIUM", " (not proven in the diff; kept as advisory)"
            demoted += 1
        in_diff = item.line in placed.get(item.path, set())
        finding = Finding(
            source="review",
            severity=_SEVERITY[severity],
            path=item.path if item.path in placed else None,
            line=item.line if in_diff else None,
            message=policy.redact(item.message + note)[:1000],
        )
        (blockers if finding.severity in BLOCKING else advisories).append(finding)
    for number, text in enumerate(expected_criteria, 1):
        check = _judged(reply.criteria, number, text)
        if check is None or check.status == "MISSING":
            blockers.append(
                Finding(
                    source="review",
                    severity="blocker",
                    message=f"acceptance criterion not shown: {text[:300]}",
                )
            )
        elif check.status == "PARTIAL":
            advisories.append(
                Finding(
                    source="review",
                    severity="minor",
                    message=f"acceptance criterion only partly shown: {text[:300]}",
                )
            )
    decision: Decision = "request_changes" if blockers else ("comment" if advisories else "approve")
    return blockers, advisories, decision, dropped, demoted
