"""How long Ask Aegis conversations and the audit ledger are kept (21 Oct): an Admin's choice of
1 week to 1 year, 6 months to start, removed day by day by a daily Celery task; the ledger is still
verified from the checkpoint the removal leaves.

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import uuid
from datetime import UTC, datetime, timedelta

from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.celery_app import RETENTION_TASK, celery_app
from app.core.crypto import GENESIS_PREV_HASH, compute_block_hash
from app.models.ask import AskConversation, AskMessage
from app.models.audit import AuditBlock
from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor
from app.services import retention
from app.services.audit_service import verify_chain_integrity
from tests.helpers import auth_headers

START = datetime(2026, 10, 21, 9, 0, tzinfo=UTC)


def chain(length: int) -> list[AuditBlock]:
    blocks: list[AuditBlock] = []
    prev = GENESIS_PREV_HASH
    for n in range(length):
        at = START + timedelta(days=n)
        payload = {"n": n}
        block = AuditBlock(
            id=uuid.uuid4(),
            sequence_number=n,
            timestamp=at,
            event_type="TEST",
            payload=payload,
            hash_version=1,
            prev_hash=prev,
            block_hash=compute_block_hash(prev, n, at, "TEST", payload, hash_version=1),
        )
        blocks.append(block)
        prev = block.block_hash
    return blocks


# --- No database ---


def test_the_choices_are_a_week_to_a_year_and_six_months_to_start() -> None:
    assert list(retention.OPTIONS.values()) == [
        "1 week",
        "1 month",
        "3 months",
        "6 months",
        "1 year",
    ]
    assert retention.DEFAULT_DAYS == 180


def test_it_runs_on_celery_every_day() -> None:
    import app.tasks.retention  # noqa: F401  (registers the task)

    assert RETENTION_TASK in celery_app.tasks
    schedule = celery_app.conf.beat_schedule["retention-purge"]
    assert schedule["task"] == RETENTION_TASK


def test_after_a_removal_the_chain_is_verified_from_its_checkpoint() -> None:
    blocks = chain(5)
    assert verify_chain_integrity(blocks).valid
    rest = blocks[2:]
    anchor = (1, blocks[1].block_hash)
    kept = verify_chain_integrity(rest, anchor=anchor)
    assert kept.valid and "since checkpoint #1" in kept.verification_message
    # Without the checkpoint the rest looks broken, and a wrong one is caught.
    assert not verify_chain_integrity(rest).valid
    assert not verify_chain_integrity(rest, anchor=(1, "0" * 64)).valid
    assert not verify_chain_integrity(blocks[3:], anchor=anchor).valid  # a block missing


# --- Against PostgreSQL ---


async def _conversation(factory: async_sessionmaker[AsyncSession]) -> uuid.UUID:
    now = datetime.now(UTC)
    conversation_id = uuid.uuid4()
    async with factory() as session:
        session.add(
            AskConversation(
                id=conversation_id,
                owner="ops@aegis.test",
                product="RITESYNC",
                environment="LOCAL_STACK",
                title="What is open?",
                created_at=now,
                updated_at=now,
            )
        )
        for seq, role in ((1, "person"), (2, "agent")):
            session.add(
                AskMessage(
                    conversation_id=conversation_id, seq=seq, role=role, text="x", created_at=now
                )
            )
        await session.commit()
    return conversation_id


async def _blocks(factory: async_sessionmaker[AsyncSession], count: int) -> None:
    async with factory() as session:
        for n in range(count):
            await AuditRepository(session).append_block(
                "TEST_EVENT", {"n": n}, actor=AuditActor.system("tests")
            )
        await session.commit()


async def test_nothing_younger_than_the_period_is_removed(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _conversation(session_factory)
    await _blocks(session_factory, 3)
    done = await retention.purge(session_factory, datetime.now(UTC) + timedelta(days=30))
    assert done == retention.Purged()


async def test_what_has_aged_out_goes_and_the_ledger_still_verifies(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _conversation(session_factory)
    await _blocks(session_factory, 4)  # with the genesis block: 5
    later = datetime.now(UTC) + timedelta(days=181)  # 6 months and a day on

    done = await retention.purge(session_factory, later)

    assert (done.ask_messages, done.ask_conversations) == (2, 1)
    # Every block but the newest, which the chain carries on from.
    assert (done.audit_blocks, done.checkpoint) == (4, 3)
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(AskConversation)) == 0
        blocks = await AuditRepository(session).get_all_ordered()
        checkpoint = await retention.latest_checkpoint(session)
        rows = await retention.settings_of(session)
    assert checkpoint is not None and checkpoint.sequence_number == 3
    # The newest kept block, then the run's own record.
    assert [b.event_type for b in blocks] == ["TEST_EVENT", "RETENTION_PURGED"]
    assert verify_chain_integrity(
        blocks, anchor=(checkpoint.sequence_number, checkpoint.block_hash)
    ).valid
    assert rows["audit_ledger"].last_removed == {"blocks": 4, "checkpoint": 3}

    # New blocks carry on the chain after the removal.
    await _blocks(session_factory, 1)
    async with session_factory() as session:
        blocks = await AuditRepository(session).get_all_ordered()
    assert verify_chain_integrity(blocks, anchor=(3, checkpoint.block_hash)).valid


async def test_an_admin_chooses_how_long_each_is_kept(db_client: AsyncClient) -> None:
    admin = await auth_headers(db_client, "Admin")
    read = (await db_client.get("/api/v1/retention", headers=admin)).json()["data"]
    assert [(r["kind"], r["days"], r["label"]) for r in read] == [
        ("ask_conversations", 180, "6 months"),
        ("audit_ledger", 180, "6 months"),
    ]
    assert [o["label"] for o in read[0]["options"]] == list(retention.OPTIONS.values())

    changed = await db_client.put(
        "/api/v1/retention/ask_conversations",
        json={"days": 30, "reason": "A month is enough for chats"},
        headers=admin,
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["data"][0]["label"] == "1 month"

    wrong = await db_client.put(
        "/api/v1/retention/audit_ledger", json={"days": 45, "reason": "Odd"}, headers=admin
    )
    assert (wrong.status_code, wrong.json()["error"]["code"]) == (422, "RETENTION_NOT_ALLOWED")
    operator = await auth_headers(db_client, "Operator")
    refused = await db_client.put(
        "/api/v1/retention/audit_ledger", json={"days": 7, "reason": "Mine"}, headers=operator
    )
    assert refused.status_code == 403
