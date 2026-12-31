"""The hosts Aegis may reach over plain http, allowed by an Admin in the console and kept in the
database (19 Oct); .env's list stays for Aegis's own services.

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

from collections.abc import Iterator

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.integrations.addresses import check_url, set_admin_http_hosts
from app.models.audit import AuditBlock
from app.services import http_hosts
from tests.helpers import auth_headers

URL = "/api/v1/network/http-hosts"
LOKI = "http://132.145.153.37:3100"


@pytest.fixture(autouse=True)
def nothing_allowed(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(settings, "integration_http_allowed_hosts", "kb-api")
    http_hosts.forget()
    yield
    http_hosts.forget()


# --- No database ---


@pytest.mark.parametrize(
    ("host", "refused_because"),
    [
        ("132.145.153.37", None),
        ("loki.internal", None),
        ("10.0.4.12", None),
        ("http://132.145.153.37", "without http://"),
        ("132.145.153.37:3100", "without http://"),
        ("", "a host name"),
        ("localhost", "loopback"),
        ("127.0.0.1", "loopback"),
        ("169.254.169.254", "that kind of address"),
        ("metadata.google.internal", "cloud metadata"),
    ],
)
def test_only_a_plain_host_off_loopback_can_be_allowed(
    host: str, refused_because: str | None
) -> None:
    problem = http_hosts.problem(http_hosts.normal(host))
    if refused_because is None:
        assert problem is None
    else:
        assert problem is not None and refused_because in problem


def test_an_allowed_host_passes_the_address_check_alongside_envs() -> None:
    assert check_url(LOKI) is not None and "an Admin allows plain http" in (check_url(LOKI) or "")
    set_admin_http_hosts(["132.145.153.37"])
    assert check_url(LOKI) is None
    assert check_url("http://kb-api:8000") is None  # Aegis's own, from .env
    assert check_url("http://other.example.com") is not None


# --- Against PostgreSQL ---


async def test_an_admin_allows_a_host_and_then_removes_it(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    admin = await auth_headers(db_client, "Admin")
    empty = await db_client.get(URL, headers=admin)
    assert empty.json()["data"] == {"from_env": ["kb-api"], "hosts": []}

    added = await db_client.post(
        URL, json={"host": " 132.145.153.37 ", "reason": "Dev Loki has no TLS yet"}, headers=admin
    )
    assert added.status_code == 201, added.text
    [row] = added.json()["data"]["hosts"]
    assert (row["host"], row["reason"], row["added_by"]) == (
        "132.145.153.37",
        "Dev Loki has no TLS yet",
        "admin@aegis.test",
    )
    # In use at once, without a restart.
    assert check_url(LOKI) is None

    again = await db_client.post(
        URL, json={"host": "132.145.153.37", "reason": "Twice"}, headers=admin
    )
    assert (again.status_code, again.json()["error"]["code"]) == (409, "HOST_LISTED")

    removed = await db_client.post(
        f"{URL}/132.145.153.37:delete", json={"reason": "TLS is on now"}, headers=admin
    )
    assert removed.status_code == 200 and removed.json()["data"]["hosts"] == []
    assert check_url(LOKI) is not None

    async with session_factory() as session:
        # Signing in writes its own blocks; these are the list's.
        changes = (
            select(AuditBlock)
            .where(AuditBlock.event_type.like("HTTP_HOST_%"))
            .order_by(AuditBlock.sequence_number)
        )
        blocks = (await session.execute(changes)).scalars().all()
    assert [(b.event_type, b.payload["host"], b.reason) for b in blocks] == [
        ("HTTP_HOST_ALLOWED", "132.145.153.37", "Dev Loki has no TLS yet"),
        ("HTTP_HOST_REMOVED", "132.145.153.37", "TLS is on now"),
    ]


async def test_loopback_is_refused_and_only_an_admin_changes_the_list(
    db_client: AsyncClient,
) -> None:
    admin = await auth_headers(db_client, "Admin")
    loopback = await db_client.post(
        URL, json={"host": "127.0.0.1", "reason": "Try it"}, headers=admin
    )
    assert (loopback.status_code, loopback.json()["error"]["code"]) == (422, "HOST_REFUSED")

    operator = await auth_headers(db_client, "Operator")
    assert (await db_client.get(URL, headers=operator)).status_code == 200
    refused = await db_client.post(
        URL, json={"host": "132.145.153.37", "reason": "Not mine to do"}, headers=operator
    )
    assert refused.status_code == 403

    missing = await db_client.post(
        f"{URL}/loki.internal:delete", json={"reason": "Never added"}, headers=admin
    )
    assert (missing.status_code, missing.json()["error"]["code"]) == (404, "HOST_NOT_LISTED")
