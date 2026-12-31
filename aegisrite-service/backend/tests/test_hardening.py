"""Story 08 against PostgreSQL: the ledger refuses edits, and sign-ins are audited."""

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.audit import AuditBlock
from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor
from tests.people_helpers import add_with_password, password_headers


async def ledger_with_one_block(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory() as session:
        await AuditRepository(session).append_block(
            "TEST_EVENT", {"n": 1}, actor=AuditActor.system("tests")
        )
        await session.commit()


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE audit_blocks SET event_type = 'FORGED'",
        "DELETE FROM audit_blocks",
        "TRUNCATE audit_blocks",
    ],
)
async def test_the_ledger_refuses_edits_and_deletes(
    session_factory: async_sessionmaker[AsyncSession], statement: str
) -> None:
    await ledger_with_one_block(session_factory)

    async with session_factory() as session:
        with pytest.raises(DBAPIError, match="append-only"):
            await session.execute(text(statement))

    async with session_factory() as session:
        types = (await session.execute(select(AuditBlock.event_type))).scalars().all()
    assert "FORGED" not in types
    assert "TEST_EVENT" in types


async def events(
    session_factory: async_sessionmaker[AsyncSession],
) -> list[tuple[str, str | None]]:
    async with session_factory() as session:
        rows = await session.execute(
            select(AuditBlock.event_type, AuditBlock.actor)
            .where(AuditBlock.event_type.like("AUTH_%"))
            .order_by(AuditBlock.sequence_number)
        )
        return [(row[0], row[1]) for row in rows.all()]


async def test_sign_in_sign_out_and_denials_are_audited(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await add_with_password(session_factory, "operator@aegis.test", ["Operator"])
    await add_with_password(session_factory, "codeowner@aegis.test", ["CodeOwner"])
    operator = await password_headers(db_client, "operator@aegis.test")
    code_owner = await password_headers(db_client, "codeowner@aegis.test")

    await db_client.get("/api/v1/incidents")
    await db_client.get("/api/v1/agents", headers=code_owner)
    await db_client.post("/api/v1/auth/logout", headers=operator)

    assert await events(session_factory) == [
        ("AUTH_SIGN_IN", "operator@aegis.test"),
        ("AUTH_SIGN_IN", "codeowner@aegis.test"),
        ("AUTH_ACCESS_DENIED", "anonymous"),
        ("AUTH_ACCESS_DENIED", "codeowner@aegis.test"),
        ("AUTH_SIGN_OUT", "operator@aegis.test"),
    ]
