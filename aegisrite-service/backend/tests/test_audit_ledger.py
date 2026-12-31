import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.activities.incidents import IncidentActivities
from app.core.crypto import (
    CURRENT_HASH_VERSION,
    GENESIS_EVENT_TYPE,
    GENESIS_PREV_HASH,
    LEGACY_HASH_VERSION,
    compute_block_hash,
)
from app.models.audit import AuditBlock
from app.models.incident import Incident
from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor
from app.services.audit_service import verify_block_hash, verify_chain_integrity
from tests.fakes import run_activity
from tests.incident_helpers import detection

TEST_ACTOR = AuditActor.system("ledger-tests")


def build_chain(length: int, legacy_blocks: int = 0) -> list[AuditBlock]:
    """Build a valid in-memory chain of the given length, starting with genesis.

    The first `legacy_blocks` blocks use the version 1 hash and have no actor, as blocks
    written before migration 0003 do; the rest use the current version with an actor.
    """
    blocks: list[AuditBlock] = []
    prev_hash = GENESIS_PREV_HASH
    start = datetime(2026, 10, 11, 12, 0, tzinfo=UTC)
    for seq in range(length):
        timestamp = start + timedelta(seconds=seq)
        event_type = GENESIS_EVENT_TYPE if seq == 0 else f"EVENT_{seq}"
        payload: dict[str, Any] = {"seq": seq}
        legacy = seq < legacy_blocks
        version = LEGACY_HASH_VERSION if legacy else CURRENT_HASH_VERSION
        actor = None if legacy else TEST_ACTOR.name
        actor_type = None if legacy else TEST_ACTOR.type
        target_type = None if legacy else "incident"
        target_id = None if legacy else f"inc-{seq}"
        block_hash = compute_block_hash(
            prev_hash,
            seq,
            timestamp,
            event_type,
            payload,
            hash_version=version,
            actor=actor,
            actor_type=actor_type,
            target_type=target_type,
            target_id=target_id,
        )
        blocks.append(
            AuditBlock(
                id=uuid.uuid4(),
                sequence_number=seq,
                timestamp=timestamp,
                event_type=event_type,
                actor=actor,
                actor_type=actor_type,
                target_type=target_type,
                target_id=target_id,
                reason=None,
                payload=payload,
                hash_version=version,
                prev_hash=prev_hash,
                block_hash=block_hash,
            )
        )
        prev_hash = block_hash
    return blocks


# --- Chain verification (no database) ---


def test_valid_chain_verifies() -> None:
    blocks = build_chain(4)
    result = verify_chain_integrity(blocks)
    assert result.valid is True
    assert result.total_blocks == 4
    assert result.tip_hash == blocks[-1].block_hash


def test_empty_ledger_is_valid() -> None:
    assert verify_chain_integrity([]).valid is True


def test_edited_payload_is_detected() -> None:
    blocks = build_chain(3)
    blocks[1].payload = {"seq": 1, "tampered": True}
    result = verify_chain_integrity(blocks)
    assert result.valid is False
    assert result.corrupted_sequence == 1
    assert "Tamper detected" in result.verification_message


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("actor", "someone-else@aegis.test"),
        ("actor_type", "user"),
        ("target_id", "inc-other"),
        ("reason", "added afterwards"),
    ],
)
def test_edited_actor_target_or_reason_is_detected(field: str, value: str) -> None:
    blocks = build_chain(3)
    setattr(blocks[2], field, value)
    result = verify_chain_integrity(blocks)
    assert result.valid is False
    assert result.corrupted_sequence == 2


def test_broken_link_is_detected() -> None:
    blocks = build_chain(3)
    blocks[2].prev_hash = "f" * 64
    result = verify_chain_integrity(blocks)
    assert result.valid is False
    assert result.corrupted_sequence == 2


def test_sequence_gap_is_detected() -> None:
    blocks = build_chain(3)
    del blocks[1]
    result = verify_chain_integrity(blocks)
    assert result.valid is False
    assert "Sequence gap" in result.verification_message


def test_chain_written_before_and_after_the_upgrade_verifies() -> None:
    blocks = build_chain(5, legacy_blocks=2)
    assert [b.hash_version for b in blocks] == [1, 1, 2, 2, 2]
    assert verify_chain_integrity(blocks).valid is True


def test_relabelling_a_legacy_block_as_current_is_detected() -> None:
    blocks = build_chain(3, legacy_blocks=2)
    blocks[1].hash_version = CURRENT_HASH_VERSION
    result = verify_chain_integrity(blocks)
    assert result.valid is False
    assert result.corrupted_sequence == 1


# --- Ledger writes (PostgreSQL) ---


async def test_first_append_creates_genesis_then_chains(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        repo = AuditRepository(session)
        first = await repo.append_block("RULE_TRIGGERED", {"rule": "F01"}, actor=TEST_ACTOR)
        second = await repo.append_block(
            "DECISION_MADE",
            {"action": "SHADOW"},
            actor=AuditActor.user("operator@aegis.test"),
            target_type="incident",
            target_id="inc-1",
            reason="Shadow mode: recommendation only",
        )
        await session.commit()

    assert first.sequence_number == 1
    assert second.sequence_number == 2
    assert second.prev_hash == first.block_hash

    async with session_factory() as session:
        blocks = await AuditRepository(session).get_all_ordered()
    assert blocks[0].event_type == GENESIS_EVENT_TYPE
    assert blocks[0].actor == "system:aegis-audit"
    assert blocks[2].actor == "operator@aegis.test"
    assert blocks[2].actor_type == "user"
    assert blocks[2].reason == "Shadow mode: recommendation only"
    assert all(b.hash_version == CURRENT_HASH_VERSION for b in blocks)
    assert all(verify_block_hash(b) for b in blocks)
    assert verify_chain_integrity(blocks).valid is True


async def test_concurrent_appends_queue_on_the_ledger_lock(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async def append(n: int) -> None:
        async with session_factory() as session:
            await AuditRepository(session).append_block(
                "CONCURRENT_TEST", {"n": n}, actor=TEST_ACTOR
            )
            await session.commit()

    await asyncio.gather(*(append(n) for n in range(10)))

    async with session_factory() as session:
        blocks = await AuditRepository(session).get_all_ordered()
    assert [b.sequence_number for b in blocks] == list(range(11))
    assert verify_chain_integrity(blocks).valid is True


async def test_database_refuses_a_current_block_without_an_actor(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    timestamp = datetime.now(UTC)
    async with session_factory() as session:
        session.add(
            AuditBlock(
                id=uuid.uuid4(),
                sequence_number=0,
                timestamp=timestamp,
                event_type=GENESIS_EVENT_TYPE,
                payload={},
                hash_version=CURRENT_HASH_VERSION,
                prev_hash=GENESIS_PREV_HASH,
                block_hash=compute_block_hash(
                    GENESIS_PREV_HASH, 0, timestamp, GENESIS_EVENT_TYPE, {}
                ),
            )
        )
        with pytest.raises(IntegrityError, match="ck_audit_blocks_actor_required"):
            await session.commit()


async def test_incident_is_not_saved_when_its_audit_block_fails(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def failing_append(*args: object, **kwargs: object) -> AuditBlock:
        raise RuntimeError("audit write failed")

    monkeypatch.setattr(AuditRepository, "append_block", failing_append)

    with pytest.raises(RuntimeError):
        await run_activity(IncidentActivities(session_factory).create_incident, detection())

    async with session_factory() as session:
        count = (await session.execute(select(func.count()).select_from(Incident))).scalar_one()
    assert count == 0
