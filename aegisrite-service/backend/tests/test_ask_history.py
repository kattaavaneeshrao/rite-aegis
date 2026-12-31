"""Ask Aegis's conversation history (21 Oct): each person finds, renames and deletes their own
conversations, as in other AI assistants; nobody else's.

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import uuid
from datetime import UTC, datetime

from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.ask import AskConversation, AskMessage
from app.models.audit import AuditBlock
from tests.helpers import auth_headers

URL = "/api/v1/ask"


async def _conversation(
    factory: async_sessionmaker[AsyncSession], owner: str, title: str, answer: str
) -> str:
    now = datetime.now(UTC)
    conversation_id = uuid.uuid4()
    async with factory() as session:
        session.add(
            AskConversation(
                id=conversation_id,
                owner=owner,
                product="RITESYNC",
                environment="LOCAL_STACK",
                title=title,
                created_at=now,
                updated_at=now,
            )
        )
        session.add(
            AskMessage(
                conversation_id=conversation_id, seq=1, role="person", text=title, created_at=now
            )
        )
        session.add(
            AskMessage(
                conversation_id=conversation_id, seq=2, role="agent", text=answer, created_at=now
            )
        )
        await session.commit()
    return str(conversation_id)


async def test_a_person_searches_renames_and_deletes_their_own(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    me = await auth_headers(db_client, "Operator")
    rules = await _conversation(
        session_factory, "operator@aegis.test", "What rules apply?", "F01 is a 502 on a table."
    )
    await _conversation(session_factory, "operator@aegis.test", "Is anything open?", "Nothing.")

    listed = (await db_client.get(URL, params={"product": "RITESYNC"}, headers=me)).json()["data"]
    assert len(listed) == 2
    # By its title, and by what was said in it.
    by_title = await db_client.get(URL, params={"q": "rules"}, headers=me)
    by_answer = await db_client.get(URL, params={"q": "502"}, headers=me)
    assert [c["id"] for c in by_title.json()["data"]] == [rules]
    assert [c["id"] for c in by_answer.json()["data"]] == [rules]
    # %, _ and \\ match themselves, not anything.
    assert (await db_client.get(URL, params={"q": "%"}, headers=me)).json()["data"] == []

    renamed = await db_client.patch(f"{URL}/{rules}", json={"title": "RISY rules"}, headers=me)
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["data"]["title"] == "RISY rules"

    deleted = await db_client.delete(f"{URL}/{rules}", headers=me)
    assert deleted.status_code == 200, deleted.text
    async with session_factory() as session:
        left = await session.scalar(
            select(func.count())
            .select_from(AskMessage)
            .where(AskMessage.conversation_id == uuid.UUID(rules))
        )
        events = [
            b.event_type
            for b in (
                await session.execute(select(AuditBlock).where(AuditBlock.target_id == rules))
            ).scalars()
        ]
    assert left == 0
    assert events == ["ASK_CONVERSATION_RENAMED", "ASK_CONVERSATION_DELETED"]
    gone = await db_client.get(f"{URL}/{rules}", headers=me)
    assert (gone.status_code, gone.json()["error"]["code"]) == (404, "CONVERSATION_NOT_FOUND")


async def test_nobody_finds_renames_or_deletes_someone_elses(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    theirs = await _conversation(
        session_factory, "oncall@aegis.test", "Private question", "Private answer"
    )
    admin = await auth_headers(db_client, "Admin")
    assert (await db_client.get(URL, params={"q": "Private"}, headers=admin)).json()["data"] == []
    for response in (
        await db_client.patch(f"{URL}/{theirs}", json={"title": "Mine now"}, headers=admin),
        await db_client.delete(f"{URL}/{theirs}", headers=admin),
    ):
        assert (response.status_code, response.json()["error"]["code"]) == (
            404,
            "CONVERSATION_NOT_FOUND",
        )
