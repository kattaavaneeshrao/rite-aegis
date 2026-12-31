from datetime import UTC, datetime
from typing import Literal

from httpx import AsyncClient

from app.api.deps import get_session_store
from app.main import app
from app.services.sessions import CSRF_HEADER, SESSION_COOKIE, SessionStore, csrf_token_for


def sessions_in_use() -> SessionStore:
    """The session store the test's client uses (conftest's `client` and `db_client` set it)."""
    store = app.dependency_overrides[get_session_store]()
    assert isinstance(store, SessionStore)
    return store


async def auth_headers(
    client: AsyncClient,
    role: str = "Operator",
    *,
    email: str | None = None,
    auth_time: datetime | None = None,
    provider: Literal["password", "entra"] = "password",
) -> dict[str, str]:
    """Sign in as someone with `role`, as a password sign-in leaves them (or `provider="entra"`,
    as a Microsoft sign-in does): a console session, as request headers (its cookie and CSRF
    token). `auth_time` makes the sign-in older."""
    address = (email or f"{role.lower()}@aegis.test").lower()
    raw, _ = await sessions_in_use().create(
        provider=provider,
        subject=address,
        email=address,
        name=address.split("@", 1)[0].capitalize(),
        roles=[role],
        auth_time=auth_time or datetime.now(UTC),
    )
    return {"Cookie": f"{SESSION_COOKIE}={raw}", CSRF_HEADER: csrf_token_for(raw)}
