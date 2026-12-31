from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from aegis_sdlc.core.domain import StepKind
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.services.step_log import GENESIS_HASH, append, verify_chain

pytestmark = pytest.mark.integration

START = datetime(2026, 11, 2, 9, 0, 0, 123456, tzinfo=UTC)


async def _append(session: AsyncSession, n: int) -> None:
    await append(
        session,
        work_item_id=None,
        stage="intake",
        round=0,
        kind=StepKind.CHECK,
        input={"n": n, "nested": {"é": [1, 2.5, None, True]}},
        rationale=f"step {n}",
        decision=f"decision-{n}",
        output={"ok": True},
        at=START + timedelta(seconds=n),
    )


async def test_three_appends_chain_and_verify(db_session: AsyncSession) -> None:
    for n in range(3):
        await _append(db_session, n)
    await db_session.commit()

    stored = (await db_session.execute(sa.text("SELECT prev_hash, hash FROM step_log ORDER BY id"))).all()
    assert stored[0].prev_hash == GENESIS_HASH
    assert stored[1].prev_hash == stored[0].hash
    assert stored[2].prev_hash == stored[1].hash
    assert len({row.hash for row in stored}) == 3
    assert await verify_chain(db_session) == (True, None)


async def test_empty_log_is_intact(db_session: AsyncSession) -> None:
    assert await verify_chain(db_session) == (True, None)


async def test_tampering_with_a_middle_row_is_reported(db_session: AsyncSession) -> None:
    for n in range(3):
        await _append(db_session, n)
    await db_session.commit()
    middle = await db_session.scalar(sa.text("SELECT id FROM step_log ORDER BY id OFFSET 1 LIMIT 1"))

    await db_session.execute(
        sa.text("UPDATE step_log SET decision = 'approved by mallory' WHERE id = :id"), {"id": middle}
    )
    await db_session.commit()

    assert await verify_chain(db_session) == (False, middle)


async def test_deleting_a_middle_row_is_reported(db_session: AsyncSession) -> None:
    for n in range(3):
        await _append(db_session, n)
    await db_session.commit()
    ids = (await db_session.scalars(sa.text("SELECT id FROM step_log ORDER BY id"))).all()

    await db_session.execute(sa.text("DELETE FROM step_log WHERE id = :id"), {"id": ids[1]})
    await db_session.commit()

    assert await verify_chain(db_session) == (False, ids[2])


async def test_naive_timestamp_is_refused(db_session: AsyncSession) -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        await append(
            db_session,
            work_item_id=None,
            stage="intake",
            round=0,
            kind=StepKind.EVENT,
            input={},
            rationale="r",
            decision="d",
            output={},
            at=datetime(2026, 11, 2),
        )


async def test_concurrent_appends_keep_one_linear_chain(db_engine: AsyncEngine) -> None:
    factory = async_sessionmaker(db_engine, expire_on_commit=False)

    async def writer(n: int) -> None:
        async with factory() as session:
            await _append(session, n)
            await session.commit()

    await asyncio.gather(*(writer(n) for n in range(8)))

    async with factory() as session:
        assert await verify_chain(session) == (True, None)
        count = await session.scalar(sa.text("SELECT count(*) FROM step_log"))
        assert count == 8


async def test_json_values_survive_the_round_trip(db_session: AsyncSession) -> None:
    payload: dict[str, JsonValue] = {"unicode": "naïve ☃", "float": 0.1, "deep": {"a": [{"b": None}]}}
    row = await append(
        db_session,
        work_item_id=None,
        stage="plan",
        round=1,
        kind=StepKind.MODEL_CALL,
        input=payload,
        rationale="r",
        decision="d",
        output={},
        at=START,
    )
    await db_session.commit()
    db_session.expunge(row)
    assert await verify_chain(db_session) == (True, None)
