"""The sub ledger: one consolidated JSON record per incident, rebuilt from the audit ledger and work items.

Nothing reads the audit ledger while work runs; this step distils it after each committed decision so the
Planner (and the incident views) can read one small document instead. A closure status set through the
closure route is kept until a newer work item for the incident starts.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.models.tables import StepLogRow, SubLedger, WorkItem

logger = logging.getLogger(__name__)

CLOSURE_STATUSES = frozenset({"closed", "reopened"})
_FAILED = frozenset({"FAILED", "NOT_REPRODUCIBLE"})
_DEPLOY_STAGE = "deploy_checker"
_POST_QA_STAGE = "post_qa"


@dataclass(frozen=True)
class StepFacts:
    """The parts of a step-log row the consolidation needs."""

    stage: str
    decision: str
    at: datetime
    output: Mapping[str, JsonValue]


def ledger_status(latest_item_status: str | None) -> str:
    """Map the newest work item's status to a sub-ledger status."""
    if latest_item_status == "RESOLVED":
        return "resolved"
    if latest_item_status in _FAILED:
        return "failed"
    if latest_item_status == "CLOSED":
        return "closed"
    return "open"


def merge_status(
    computed: str,
    *,
    previous_status: str | None,
    previous_updated_at: datetime | None,
    latest_item_created_at: datetime | None,
) -> str:
    """Keep a closure status unless a work item newer than it exists, in which case the incident is open again."""
    if previous_status in CLOSURE_STATUSES:
        newer = (
            previous_updated_at is not None
            and latest_item_created_at is not None
            and latest_item_created_at > previous_updated_at
        )
        return "open" if newer else str(previous_status)
    return computed


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


def build_stages(steps: Sequence[StepFacts]) -> list[JsonValue]:
    """Stage outcomes in order: each step becomes `{stage, outcome, at}`."""
    return [{"stage": s.stage, "outcome": s.decision, "at": _iso(s.at)} for s in steps]


def _text(value: JsonValue | None) -> str | None:
    return value if isinstance(value, str) and value else None


def _last_output(steps: Sequence[StepFacts], stage: str) -> dict[str, JsonValue] | None:
    for step in reversed(steps):
        if step.stage == stage:
            return {"outcome": step.decision, "at": _iso(step.at), **dict(step.output)}
    return None


def build_attempt(
    *,
    work_item_id: str,
    round: int,
    status: str,
    pr_url: str | None,
    pr_number: int | None,
    summary: Mapping[str, JsonValue] | None,
    steps: Sequence[StepFacts],
) -> dict[str, JsonValue]:
    """One attempt (work item) of the incident."""
    merged_sha = _text((summary or {}).get("merged_sha"))
    # what the orchestrator really records at the deployment check is `summary.deployed.head_sha`: the merge commit
    deployed = (summary or {}).get("deployed")
    if merged_sha is None and isinstance(deployed, Mapping):
        merged_sha = _text(deployed.get("head_sha"))
    for step in steps:
        merged_sha = _text(step.output.get("merged_sha")) or merged_sha
    attempt: dict[str, JsonValue] = {
        "work_item_id": work_item_id,
        "round": round,
        "stages": build_stages(steps),
        "final_status": status,
    }
    if pr_url is not None or pr_number is not None:
        pull_request: dict[str, JsonValue] = {"url": pr_url, "number": pr_number, "merged_sha": merged_sha}
        attempt["pull_request"] = pull_request
    deployment = _last_output(steps, _DEPLOY_STAGE)
    if deployment is not None:
        attempt["deployment"] = deployment
    post_qa = _last_output(steps, _POST_QA_STAGE)
    if post_qa is not None:
        attempt["post_qa"] = post_qa
    return attempt


async def consolidate(session: AsyncSession, client_id: str, incident_key: str) -> None:
    """Rebuild the client's sub-ledger row for the incident from its step-log entries and work items.

    Only this client's work items are gathered: another client may use the same incident key.
    Runs inside the caller's transaction; the caller commits.
    """
    items = list(
        (
            await session.scalars(
                sa.select(WorkItem)
                .where(WorkItem.client_id == client_id, WorkItem.incident_id == incident_key)
                .order_by(WorkItem.created_at, WorkItem.id)
            )
        ).all()
    )
    if not items:
        return
    rows = (
        await session.scalars(
            sa.select(StepLogRow)
            .where(
                StepLogRow.incident_key == incident_key, StepLogRow.work_item_id.in_([i.id for i in items])
            )
            .order_by(StepLogRow.id)
        )
    ).all()
    by_item: dict[str, list[StepFacts]] = {}
    for row in rows:
        if row.work_item_id is None or row.kind not in ("decision", "event"):
            continue
        by_item.setdefault(str(row.work_item_id), []).append(
            StepFacts(stage=row.stage, decision=row.decision, at=row.at, output=row.output)
        )
    attempts: list[JsonValue] = [
        build_attempt(
            work_item_id=str(item.id),
            round=item.round,
            status=item.status,
            pr_url=item.pr_url,
            pr_number=item.pr_number,
            summary=item.summary,
            steps=by_item.get(str(item.id), []),
        )
        for item in items
    ]
    latest = items[-1]
    existing = await session.get(SubLedger, (latest.client_id, incident_key), with_for_update=True)
    status = merge_status(
        ledger_status(latest.status),
        previous_status=existing.status if existing else None,
        previous_updated_at=existing.updated_at if existing else None,
        latest_item_created_at=latest.created_at,
    )
    data: dict[str, JsonValue] = {
        "incident_key": incident_key,
        "problem": items[0].acceptance_check,
        "attempts": attempts,
        "status": status,
    }
    if existing is not None and status in CLOSURE_STATUSES and "closure" in existing.data:
        data["closure"] = existing.data["closure"]
    if existing is None:
        session.add(
            SubLedger(incident_key=incident_key, client_id=latest.client_id, data=data, status=status)
        )
    else:
        existing.data = data
        existing.status = status
        existing.updated_at = datetime.now(UTC)
    await session.flush()


async def consolidate_safely(session: AsyncSession, client_id: str, incident_key: str) -> None:
    """Consolidate inside a savepoint; a failure is logged and never breaks the decision that triggered it."""
    try:
        async with session.begin_nested():
            await consolidate(session, client_id, incident_key)
    except Exception:
        logger.exception("sub ledger consolidation failed for incident %s", incident_key)
