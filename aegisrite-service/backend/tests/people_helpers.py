"""People with passwords, for the sign-in tests (story A-02)."""

import uuid
from datetime import UTC, datetime

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.person import Person
from app.services.passwords import hash_password
from app.services.sessions import CSRF_HEADER, SESSION_COOKIE

PASSWORD = "correct horse battery staple"


async def add_with_password(
    session_factory: async_sessionmaker[AsyncSession],
    email: str,
    roles: list[str],
    password: str = PASSWORD,
    *,
    must_change: bool = False,
) -> uuid.UUID:
    """Someone an Admin added who has chosen `password`."""
    now = datetime.now(UTC)
    person = Person(
        id=uuid.uuid4(),
        email=email.lower(),
        name=email.split("@", 1)[0].capitalize(),
        roles=roles,
        password_hash=hash_password(password),
        must_change_password=must_change,
        active=True,
        failed_sign_ins=0,
        created_by="admin@aegis.test",
        created_at=now,
        updated_by="admin@aegis.test",
        updated_at=now,
    )
    async with session_factory() as session:
        session.add(person)
        await session.commit()
    return person.id


async def password_headers(
    client: AsyncClient, email: str, password: str = PASSWORD
) -> dict[str, str]:
    """Sign in with a password through the API; the session as request headers."""
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text
    session = resp.json()["data"]["session"]
    # Read from the header: the client may not keep a Secure cookie over plain http.
    raw = resp.headers["set-cookie"].split(";", 1)[0].split("=", 1)[1]
    return {"Cookie": f"{SESSION_COOKIE}={raw}", CSRF_HEADER: session["csrf_token"]}
