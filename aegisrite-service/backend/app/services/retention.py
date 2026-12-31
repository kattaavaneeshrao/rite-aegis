"""How long Aegis keeps Ask Aegis conversations and the audit ledger (the user's call, 21 Oct).

An Admin chooses each from 1 week, 1 month, 3 months, 6 months (to start) or 1 year, under
Governance. Every day the Celery task (app.tasks.retention) removes what has aged out, day by day:
with 6 months, each day's oldest day goes.

- Ask Aegis: messages older than the period, then conversations left with none.
- The audit ledger: blocks older than the period, never the newest, so the chain carries on. The
  last block removed is kept as a checkpoint (`audit_checkpoints`); verifying the ledger starts
  from it (app.services.audit_service). The database lets these deletes through only in the
  transaction that set `aegis.audit_prune` (migration 0048).

Each change of a period, and each run that removed something, is written to the audit ledger.
"""

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, exists, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.ask import AskConversation, AskMessage
from app.models.audit import AuditBlock
from app.models.retention import AuditCheckpoint, RetentionSetting
from app.repositories.audit_repo import AuditRepository, ledger_lock
from app.schemas.audit import AuditActor

ASK_CONVERSATIONS = "ask_conversations"
AUDIT_LEDGER = "audit_ledger"
KINDS = (ASK_CONVERSATIONS, AUDIT_LEDGER)
# The choices an Admin has, in days, as the console names them.
OPTIONS: dict[int, str] = {
    7: "1 week",
    30: "1 month",
    90: "3 months",
    180: "6 months",
    365: "1 year",
}
DEFAULT_DAYS = 180
RETENTION_ACTOR = AuditActor.system("aegis-retention")


class RetentionError(Exception):
    """A change that can't be made; `code` is the API's error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Purged:
    ask_messages: int = 0
    ask_conversations: int = 0
    audit_blocks: int = 0
    # The last block removed, where the ledger's verification now starts.
    checkpoint: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


async def settings_of(session: AsyncSession) -> dict[str, RetentionSetting]:
    rows = await session.execute(select(RetentionSetting))
    return {row.kind: row for row in rows.scalars()}


async def days_of(session: AsyncSession, kind: str) -> int:
    found = (await settings_of(session)).get(kind)
    return found.days if found else DEFAULT_DAYS


async def set_days(
    session: AsyncSession, kind: str, days: int, *, actor: str, reason: str, now: datetime
) -> RetentionSetting:
    """Change how long `kind` is kept. Audited; the caller commits."""
    if kind not in KINDS:
        raise RetentionError("RETENTION_NOT_FOUND", f"Nothing called {kind} is kept")
    if days not in OPTIONS:
        raise RetentionError(
            "RETENTION_NOT_ALLOWED", f"Keep it for one of: {', '.join(OPTIONS.values())}"
        )
    row = await session.get(RetentionSetting, kind)
    if row is None:
        row = RetentionSetting(kind=kind, days=DEFAULT_DAYS, updated_by=actor, updated_at=now)
        session.add(row)
    before = row.days
    row.days, row.updated_by, row.updated_at = days, actor, now
    await AuditRepository(session).append_block(
        "RETENTION_CHANGED",
        {"kind": kind, "from_days": before, "to_days": days},
        actor=AuditActor.user(actor),
        target_type="retention",
        target_id=kind,
        reason=reason,
    )
    await session.flush()
    return row


async def latest_checkpoint(session: AsyncSession) -> AuditCheckpoint | None:
    found: AuditCheckpoint | None = await session.scalar(
        select(AuditCheckpoint).order_by(AuditCheckpoint.sequence_number.desc()).limit(1)
    )
    return found


async def _purge_ask(session: AsyncSession, before: datetime) -> tuple[int, int]:
    messages = await session.execute(delete(AskMessage).where(AskMessage.created_at < before))
    empty = await session.execute(
        delete(AskConversation).where(
            ~exists().where(AskMessage.conversation_id == AskConversation.id),
            AskConversation.updated_at < before,
        )
    )
    return messages.rowcount or 0, empty.rowcount or 0  # type: ignore[attr-defined]


async def _purge_ledger(
    session: AsyncSession, before: datetime, now: datetime
) -> tuple[int, int | None]:
    # No block is appended while blocks are removed.
    await session.execute(ledger_lock())
    tip = await AuditRepository(session).get_tip()
    if tip is None:
        return 0, None
    last: AuditBlock | None = await session.scalar(
        select(AuditBlock)
        .where(AuditBlock.timestamp < before, AuditBlock.sequence_number < tip.sequence_number)
        .order_by(AuditBlock.sequence_number.desc())
        .limit(1)
    )
    if last is None:
        return 0, None
    await session.execute(text("SET LOCAL aegis.audit_prune = 'on'"))
    removed = await session.execute(
        delete(AuditBlock).where(AuditBlock.sequence_number <= last.sequence_number)
    )
    count = removed.rowcount or 0  # type: ignore[attr-defined]
    session.add(
        AuditCheckpoint(
            sequence_number=last.sequence_number,
            block_hash=last.block_hash,
            blocks_removed=count,
            removed_before=before,
            created_at=now,
        )
    )
    await session.execute(text("SET LOCAL aegis.audit_prune = 'off'"))
    return count, last.sequence_number


async def purge(factory: async_sessionmaker[AsyncSession], now: datetime) -> Purged:
    """Remove what each setting says has aged out, as of `now`. Safe to run again."""
    async with factory() as session:
        periods = {kind: await days_of(session, kind) for kind in KINDS}
    async with factory() as session:
        messages, conversations = await _purge_ask(
            session, now - timedelta(days=periods[ASK_CONVERSATIONS])
        )
        await session.commit()
    async with factory() as session:
        blocks, checkpoint = await _purge_ledger(
            session, now - timedelta(days=periods[AUDIT_LEDGER]), now
        )
        await session.commit()
    done = Purged(messages, conversations, blocks, checkpoint)
    async with factory() as session:
        rows = await settings_of(session)
        removed: dict[str, dict[str, Any]] = {
            ASK_CONVERSATIONS: {"messages": messages, "conversations": conversations},
            AUDIT_LEDGER: {"blocks": blocks, "checkpoint": checkpoint},
        }
        for kind, row in rows.items():
            row.last_run_at, row.last_removed = now, removed.get(kind, {})
        if messages or conversations or blocks:
            await AuditRepository(session).append_block(
                "RETENTION_PURGED",
                {**done.as_dict(), "days": periods},
                actor=RETENTION_ACTOR,
                target_type="retention",
                target_id="daily",
            )
        await session.commit()
    return done
