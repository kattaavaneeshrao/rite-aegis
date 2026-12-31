import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.crypto import (
    CURRENT_HASH_VERSION,
    GENESIS_EVENT_TYPE,
    GENESIS_PREV_HASH,
    compute_block_hash,
)
from app.models.audit import AuditBlock
from app.schemas.audit import AuditActor

# Key of the transaction-level Postgres advisory lock that every ledger writer takes, so
# appends from any process or replica queue up and always build on the latest tip.
LEDGER_LOCK_KEY = 7_352_001


def ledger_lock() -> Any:
    """The SELECT that takes the ledger lock. Advisory locks are per database, so the lock is
    keyed by the current schema too: environments sharing a database (POSTGRES_SCHEMA) each
    lock only their own ledger."""
    return select(func.pg_advisory_xact_lock(LEDGER_LOCK_KEY, func.hashtext(func.current_schema())))


GENESIS_PAYLOAD: dict[str, Any] = {"message": "Aegis Audit Ledger Initialized"}
LEDGER_ACTOR = AuditActor.system("aegis-audit")
REASON_CHARS = 500  # audit_blocks.reason is VARCHAR(500)
CUT_MARK = " [cut]"


class AuditRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_tip(self) -> AuditBlock | None:
        """Fetch the most recent block at the tip of the chain."""
        stmt = select(AuditBlock).order_by(desc(AuditBlock.sequence_number)).limit(1)
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def append_block(
        self,
        event_type: str,
        payload: dict[str, Any],
        *,
        actor: AuditActor,
        target_type: str | None = None,
        target_id: str | None = None,
        reason: str | None = None,
    ) -> AuditBlock:
        """Append a block inside the caller's transaction, creating the genesis block first
        if the ledger is empty. The caller commits or rolls back; the lock is held until then.

        A reason longer than the column is cut, with a note, rather than failing the caller's
        transaction: inside a workflow that failure would be retried for ever (review S1-02).
        The full text stays wherever the caller keeps it (the payload, the timeline).
        """
        if reason is not None and len(reason) > REASON_CHARS:
            reason = reason[: REASON_CHARS - len(CUT_MARK)] + CUT_MARK
        await self.session.execute(ledger_lock())
        tip = await self.get_tip()
        if tip is None:
            tip = self._add_block(
                GENESIS_PREV_HASH, 0, GENESIS_EVENT_TYPE, GENESIS_PAYLOAD, actor=LEDGER_ACTOR
            )
        block = self._add_block(
            tip.block_hash,
            tip.sequence_number + 1,
            event_type,
            payload,
            actor=actor,
            target_type=target_type,
            target_id=target_id,
            reason=reason,
        )
        await self.session.flush()
        return block

    def _add_block(
        self,
        prev_hash: str,
        sequence_number: int,
        event_type: str,
        payload: dict[str, Any],
        *,
        actor: AuditActor,
        target_type: str | None = None,
        target_id: str | None = None,
        reason: str | None = None,
    ) -> AuditBlock:
        now = datetime.now(UTC)
        block = AuditBlock(
            id=uuid.uuid4(),
            sequence_number=sequence_number,
            timestamp=now,
            event_type=event_type,
            actor=actor.name,
            actor_type=actor.type,
            target_type=target_type,
            target_id=target_id,
            reason=reason,
            payload=payload,
            hash_version=CURRENT_HASH_VERSION,
            prev_hash=prev_hash,
            block_hash=compute_block_hash(
                prev_hash=prev_hash,
                sequence_number=sequence_number,
                timestamp=now,
                event_type=event_type,
                payload=payload,
                hash_version=CURRENT_HASH_VERSION,
                actor=actor.name,
                actor_type=actor.type,
                target_type=target_type,
                target_id=target_id,
                reason=reason,
            ),
        )
        self.session.add(block)
        return block

    async def list_blocks(self, limit: int = 50, offset: int = 0) -> list[AuditBlock]:
        """List blocks ordered by sequence number descending."""
        stmt = (
            select(AuditBlock)
            .order_by(desc(AuditBlock.sequence_number))
            .limit(limit)
            .offset(offset)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def list_for_target(self, target_type: str, target_id: str) -> list[AuditBlock]:
        """Every block about one target, oldest first: an incident's audit trail (BR-INC-03)."""
        stmt = (
            select(AuditBlock)
            .where(AuditBlock.target_type == target_type, AuditBlock.target_id == target_id)
            .order_by(AuditBlock.sequence_number.asc())
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def get_all_ordered(self) -> list[AuditBlock]:
        """Fetch all blocks in chronological order from sequence 0 upward for verification."""
        stmt = select(AuditBlock).order_by(AuditBlock.sequence_number.asc())
        result = await self.session.execute(stmt)
        return list(result.scalars().all())
