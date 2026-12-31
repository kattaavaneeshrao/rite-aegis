"""The publisher stage: turns a reviewed change into a merge request through a `MergeRequestHost`.

It runs only for an item whose latest review said `no_blockers`, so nothing unreviewed is published. The
host never merges. A rework round publishes again to the same branch and answers `first=False`.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable

from aegis_sdlc.agents.reviewer import prompts
from aegis_sdlc.core.domain import Stage
from aegis_sdlc.integrations.code_hosts.port import MergeRequestHost, MergeRequestSpec, PublishRefused
from aegis_sdlc.pipeline.base import StageContext
from aegis_sdlc.pipeline.outcomes import (
    ChangeReady,
    Failed,
    NoBlockers,
    PlanReady,
    Published,
    StageOutcome,
    TestWritten,
)
from aegis_sdlc.workspace import policy
from aegis_sdlc.workspace.tools import WorkspaceTools

type ToolsFactory = Callable[[uuid.UUID], WorkspaceTools]


def _latest[T](ctx: StageContext, kind: type[T]) -> T | None:
    found = [p.outcome for p in ctx.previous_outcomes if isinstance(p.outcome, kind)]
    return found[-1] if found else None


class PublisherStage:
    """Builds the merge-request text and asks the host to open or update the request.

    Args:
        host: The merge-request host (the GitHub App adapter when configured, else `LocalMergeRequestHost`).
        labels: Labels the host puts on the request.
        tools_factory: Builds the workspace tools of a work item (the diff is read through them).
    """

    stage = Stage.PUBLISHER

    def __init__(
        self, host: MergeRequestHost, tools_factory: ToolsFactory, labels: tuple[str, ...] = ("aegis-sdlc",)
    ) -> None:
        self._host = host
        self._tools_factory = tools_factory
        self._labels = labels

    async def run(self, ctx: StageContext) -> StageOutcome:
        """Publish the change.

        Raises:
            Exception: Whatever the host raises; the task turns it into an `error` outcome.
        """
        item = ctx.work_item
        review = _latest(ctx, NoBlockers)
        if review is None:
            return Failed(reason="not_reviewed")
        diff = await self._tools_factory(item.id).diff()
        if not diff.strip():
            return Failed(reason="empty_change")
        plan = _latest(ctx, PlanReady)
        change = _latest(ctx, ChangeReady)
        written = _latest(ctx, TestWritten)
        reproduced = written is not None and item.reproducible is not False
        evidence = ""
        if review.result is not None and review.result.get("tests"):
            evidence = f"Test runs: {review.result['tests']}"
        title, commit, body = prompts.merge_request_text(
            incident_id=item.incident_id,
            approval_id=item.plan_id,
            plan=plan.plan if plan else "See the incident.",
            change_summary=change.summary if change else "",
            files=change.files if change else [],
            test_evidence=policy.redact(evidence)[:1500],
            reproduced=reproduced,
            not_reproduced_reason=None if reproduced else "no failing test could be written",
            advisories=review.findings,
            round=ctx.round,
        )
        # a text that changes under redaction held a credential: refuse rather than publish a masked one
        if any(policy.redact(text) != text for text in (title, commit, body)):
            return Failed(reason="secret_in_message")
        branch = item.branch_name or prompts.safe_branch(item.incident_id, str(item.id))
        # the push carries exactly the files of the reviewed (and not hidden) diff
        paths = tuple(dict.fromkeys(path for path, _ in policy.split_diff(diff)))
        try:
            ref = await self._host.open_or_update(
                MergeRequestSpec(
                    work_item_id=str(item.id),
                    repo_full_name=item.repo_full_name,
                    base_branch=item.base_branch,
                    branch_name=branch,
                    title=title,
                    commit_message=commit,
                    body=body,
                    diff=diff,
                    labels=self._labels,
                    incident_id=item.incident_id,
                    paths=paths,
                    previous_head_sha=item.head_sha,
                    round=ctx.round,
                )
            )
        except PublishRefused as refused:
            return Failed(reason=refused.reason)
        if not ref.head_sha:
            # without the head commit a stale CI result could not be told from a current one
            return Failed(reason="no_head_sha")
        return Published(
            branch=ref.branch,
            pr_number=ref.number,
            pr_url=ref.url,
            first=item.pr_number is None,
            head_sha=ref.head_sha,
        )
