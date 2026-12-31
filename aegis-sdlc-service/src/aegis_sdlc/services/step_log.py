"""Hash-chained step log: every decision the service takes, in an order nobody can quietly rewrite.

Each row stores the hash of the row before it, and its own hash covers that value plus its
content. Changing or removing a row breaks the chain from that point, and `verify_chain` names
the first row that no longer matches. Inputs are stored as given: redaction is the caller's job.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_sdlc.core.domain import StepKind
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.models.tables import StepLogRow, WorkItem

GENESIS_HASH = "0" * 64
# One fixed key serialises writers, so the chain stays linear. Arbitrary but unique to this log.
_CHAIN_LOCK_KEY = 7_262_024_001


def canonical_json(value: JsonValue) -> str:
    """Return JSON with sorted keys and no spaces, the same bytes for the same data."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def entry_hash(prev_hash: str, entry: Mapping[str, JsonValue]) -> str:
    """Return the hex SHA-256 of `prev_hash` followed by the canonical form of `entry`."""
    return hashlib.sha256((prev_hash + canonical_json(dict(entry))).encode()).hexdigest()


def _entry(
    *,
    work_item_id: uuid.UUID | None,
    stage: str,
    round: int,
    kind: str,
    input: Mapping[str, JsonValue],
    rationale: str,
    decision: str,
    output: Mapping[str, JsonValue],
    at: datetime,
) -> dict[str, JsonValue]:
    return {
        "work_item_id": str(work_item_id) if work_item_id is not None else None,
        "stage": stage,
        "round": round,
        "kind": kind,
        "input": dict(input),
        "rationale": rationale,
        "decision": decision,
        "output": dict(output),
        # the database keeps microseconds in UTC, so this reads back identically
        "at": at.astimezone(UTC).isoformat(),
    }


async def append(
    session: AsyncSession,
    *,
    work_item_id: uuid.UUID | None,
    stage: str,
    round: int,
    kind: StepKind,
    input: Mapping[str, JsonValue],
    rationale: str,
    decision: str,
    output: Mapping[str, JsonValue],
    at: datetime | None = None,
    incident_key: str | None = None,
) -> StepLogRow:
    """Add one entry to the chain inside the caller's transaction.

    The advisory lock is released when that transaction ends, so concurrent writers queue up
    behind each other and each reads the previous writer's hash. The caller commits.

    Args:
        session: Open session; its transaction holds the chain lock until commit or rollback.
        work_item_id: The work item this step belongs to, or None for service-level steps.
        stage: Pipeline stage that took the step (for example `intake`).
        round: Rework round, 0 to 3.
        kind: What sort of step this was.
        input: What the step looked at, already redacted.
        rationale: Why the step decided what it did.
        decision: The outcome in a few words.
        output: What the step produced.
        at: Time of the step, timezone-aware; defaults to now (UTC).
        incident_key: The Aegis incident key; defaults to the work item incident id. It is an index column for the
            per-incident ledger and is NOT part of the hashed entry, so older chains still verify.

    Returns:
        The new, flushed row.

    Raises:
        ValueError: If `at` is naive.
    """
    moment = at or datetime.now(UTC)
    if moment.tzinfo is None:
        raise ValueError("`at` must be timezone-aware")
    await session.execute(sa.select(sa.func.pg_advisory_xact_lock(_CHAIN_LOCK_KEY)))
    last = await session.scalar(sa.select(StepLogRow.hash).order_by(StepLogRow.id.desc()).limit(1))
    prev_hash = last or GENESIS_HASH
    entry = _entry(
        work_item_id=work_item_id,
        stage=stage,
        round=round,
        kind=kind.value,
        input=input,
        rationale=rationale,
        decision=decision,
        output=output,
        at=moment,
    )
    if incident_key is None and work_item_id is not None:
        incident_key = await session.scalar(
            sa.select(WorkItem.incident_id).where(WorkItem.id == work_item_id)
        )
    row = StepLogRow(
        incident_key=incident_key,
        work_item_id=work_item_id,
        stage=stage,
        round=round,
        kind=kind.value,
        input=dict(input),
        rationale=rationale,
        decision=decision,
        output=dict(output),
        at=moment,
        prev_hash=prev_hash,
        hash=entry_hash(prev_hash, entry),
    )
    session.add(row)
    await session.flush()
    return row


async def verify_chain(session: AsyncSession) -> tuple[bool, int | None]:
    """Recompute the whole chain.

    Returns:
        `(True, None)` if every row links to its predecessor and matches its hash, otherwise
        `(False, id)` with the id of the first row that does not.
    """
    expected_prev = GENESIS_HASH
    rows = await session.stream_scalars(
        sa.select(StepLogRow).order_by(StepLogRow.id).execution_options(yield_per=500)
    )
    async for row in rows:
        entry = _entry(
            work_item_id=row.work_item_id,
            stage=row.stage,
            round=row.round,
            kind=row.kind,
            input=row.input,
            rationale=row.rationale,
            decision=row.decision,
            output=row.output,
            at=row.at,
        )
        if row.prev_hash != expected_prev or row.hash != entry_hash(row.prev_hash, entry):
            return False, row.id
        expected_prev = row.hash
    return True, None
