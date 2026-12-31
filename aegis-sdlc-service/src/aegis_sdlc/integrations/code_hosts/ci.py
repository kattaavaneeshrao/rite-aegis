"""Reading CI: one verdict for a commit from its check runs, check suites and commit statuses (pure functions).

The verdict is `none` until something reports, `running` while anything is unfinished, `red` when anything that
finished did not succeed, and `green` only when everything that reported has finished well. A check suite counts as
well as its runs: GitHub creates the suite when the commit arrives, so a workflow that has not started its first run
yet still keeps the verdict at `running` rather than letting an early run turn it green.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from aegis_sdlc.integrations.code_hosts.github_api import CiEvidence
from aegis_sdlc.workspace import policy

CiVerdict = Literal["none", "running", "green", "red"]

_PASSING = frozenset({"success", "neutral", "skipped"})
_UNFINISHED = frozenset({"queued", "in_progress", "waiting", "pending", "requested"})
_STATUS_PENDING = "pending"
_STATUS_FAILING = frozenset({"failure", "error"})
_DETAIL_CHARS = 400
_NAMES_SHOWN = 8


@dataclass(frozen=True)
class CiSummary:
    """The verdict and, for `red`, the names of what failed (names only: logs and output are never read)."""

    verdict: CiVerdict
    detail: str = ""


def summarize(evidence: CiEvidence) -> CiSummary:
    """One verdict for a commit.

    Args:
        evidence: What GitHub reported for the commit.
    """
    failed: list[str] = []
    running = False
    seen = False
    for run in evidence.check_runs:
        seen = True
        if run.status != "completed":
            running = running or run.status in _UNFINISHED or run.status == ""
        elif run.conclusion not in _PASSING:
            failed.append(f"{run.name} ({run.conclusion or 'no conclusion'})")
    failed_runs = bool(failed)
    for suite in evidence.suites:
        seen = True
        if suite.status != "completed":
            # a suite that is still queued or running means more results are coming
            running = True
        elif suite.conclusion is not None and suite.conclusion not in _PASSING and not failed_runs:
            # a suite that failed without a failed run of its own (a startup failure, say) is named by its app
            failed.append(f"{suite.app or 'check suite'} ({suite.conclusion})")
    for status in evidence.statuses:
        seen = True
        if status.state == _STATUS_PENDING:
            running = True
        elif status.state in _STATUS_FAILING:
            failed.append(f"{status.context} ({status.state})")
    if not seen:
        return CiSummary("none")
    if failed:
        # a failure is a result even while other checks still run: waiting would only delay the rework
        return CiSummary("red", _detail(failed))
    if running:
        return CiSummary("running")
    return CiSummary("green")


def _detail(failed: list[str]) -> str:
    shown = ", ".join(failed[:_NAMES_SHOWN])
    extra = f" and {len(failed) - _NAMES_SHOWN} more" if len(failed) > _NAMES_SHOWN else ""
    return policy.redact(f"failed checks: {shown}{extra}")[:_DETAIL_CHARS]
