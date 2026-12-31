"""Assembling the work-item result that the service reports to Aegis.

The result rides in the item's `summary.result` (so the `done` and `merged` events carry it) and its
findings are the item's `findings`. The diff is the redacted one the reviewer saw, cut at `DIFF_CHARS`;
the full revisions stay in the service's database.
"""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.agents.reviewer.gate import changed_files
from aegis_sdlc.agents.reviewer.models import ReviewVerdict, WorkItemResult
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.pipeline.outcomes import Finding
from aegis_sdlc.repositories import step_log as step_log_repo
from aegis_sdlc.repositories import test_runs as runs_repo
from aegis_sdlc.repositories import work_items as work_items_repo

DIFF_CHARS = 100_000


async def _tests_of(
    session: AsyncSession, work_item_id: uuid.UUID, reproduction: list[str]
) -> dict[str, JsonValue]:
    out: dict[str, JsonValue] = {"reproduction_tests": list(reproduction)}
    for side in ("base", "work"):
        run = await runs_repo.latest_of_side(session, work_item_id, side)
        out[side] = (
            None
            if run is None
            else {
                "summary": run.summary,
                "exit_code": run.exit_code,
                "timed_out": run.timed_out,
                "revision": run.revision_number,
            }
        )
    return out


async def assemble_result(
    factory: async_sessionmaker[AsyncSession],
    *,
    work_item_id: uuid.UUID,
    round: int,
    diff: str,
    verdict: ReviewVerdict | None,
    findings: list[Finding],
    reproduction_tests: list[str],
    scan: dict[str, JsonValue],
) -> WorkItemResult:
    """Collect the diff, test runs, findings, reproduction state and step-log digest of one item."""
    async with factory() as session:
        item = await work_items_repo.get(session, work_item_id)
        if item is None:
            raise LookupError("work item not found")
        tests = await _tests_of(session, work_item_id, reproduction_tests)
        digest = await step_log_repo.digest_for_work_item(session, work_item_id)
        repository, base_branch, branch = item.repo_full_name, item.base_branch, item.branch_name
        not_reproduced = item.reproducible is False
        reason = item.not_reproducible_reason
    review: dict[str, JsonValue] = {"scan": scan}
    if verdict is not None:
        review.update(
            {
                "decision": verdict.decision,
                "model_decision": verdict.model_decision,
                "summary": verdict.summary,
                "model": verdict.model,
                "prompt_version": verdict.prompt_version,
                "dropped": verdict.dropped,
                "demoted": verdict.demoted,
                "criteria": [c.model_dump(mode="json") for c in verdict.criteria],
            }
        )
    return WorkItemResult(
        work_item_id=str(work_item_id),
        round=round,
        repository=repository,
        base_branch=base_branch,
        branch_name=branch,
        diff=diff[:DIFF_CHARS],
        diff_truncated=len(diff) > DIFF_CHARS,
        files=changed_files(diff),
        tests=tests,
        findings=findings,
        not_reproduced=not_reproduced,
        not_reproduced_reason=reason,
        review=review,
        step_log=digest,
    )
