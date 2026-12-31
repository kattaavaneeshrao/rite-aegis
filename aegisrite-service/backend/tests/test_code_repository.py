"""The code repository of an application, per environment, on any code host.

Without a database: the names are checked the way the SDLC Service checks them (GitHub account,
GitLab group/subgroup, Bitbucket workspace, Azure DevOps organization/project). Against PostgreSQL
(skipped without TEST_DATABASE_URL): the Admin API, its registration with the SDLC service (a mock
transport), the audit, the fallback to SDLC_REPOSITORIES, and the code fix going to the right host
and branch.
"""

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.v1.code_fix import get_sdlc_client
from app.core.config import SdlcRepository, settings
from app.main import app
from app.models.audit import AuditBlock
from app.sdlc.client import SdlcClient
from app.services import code_repository
from app.services.code_repository import CodeRepositoryError, validate
from tests.helpers import auth_headers
from tests.mock_product import make_signer
from tests.sdlc_s5_helpers import (  # noqa: F401  (the fixtures)
    FakeSdlcService,
    approve_path,
    awaiting_code_fix,
    code_fix_wiring,
    fake_service,
    sdlc_settings,
)

PRODUCT, ENV = "RITESYNC", "LOCAL_STACK"
BASE = f"/api/v1/settings/apps/{PRODUCT}/repository"
ENV_URL = f"{BASE}/environments/{ENV}"
REASON = "Code fixes for this app go to GitLab"


# --- No database ---


@pytest.mark.parametrize(
    ("provider", "owner", "name"),
    [
        ("github", "rite-digital", "ritesync"),
        ("gitlab", "rite/platform/tools", "aegis.web"),
        ("gitlab", "rite", "aegis"),
        ("bitbucket", "rite-workspace", "aegis"),
        ("azure", "rite-org/Platform", "aegis"),
    ],
)
def test_names_that_each_host_accepts(provider: str, owner: str, name: str) -> None:
    repository = validate(provider, owner, name)
    assert (repository.provider, repository.owner, repository.name) == (provider, owner, name)


@pytest.mark.parametrize(
    ("provider", "owner", "name"),
    [
        ("github", "rite/digital", "x"),  # a GitHub account has no subgroup
        ("github", "-rite", "x"),
        ("bitbucket", "ws/sub", "x"),  # a workspace alone
        ("azure", "just-org", "x"),  # organization/project
        ("azure", "a/b/c", "x"),
        ("gitlab", "rite/../x", "x"),
        ("gitlab", "rite", "bad name"),
        ("gitlab", "rite", ".."),
        ("svn", "rite", "x"),
        ("gitlab", "", "x"),
    ],
)
def test_names_that_a_host_refuses(provider: str, owner: str, name: str) -> None:
    with pytest.raises(CodeRepositoryError) as caught:
        validate(provider, owner, name)
    assert caught.value.code == "REPOSITORY_INVALID"


def test_only_a_gitlab_has_a_host_address_and_it_is_a_bare_https_address() -> None:
    assert validate("gitlab", "g", "r", host_url="https://GitLab.Example.com/").host_url == (
        "https://gitlab.example.com"
    )
    assert validate("gitlab", "g", "r", host_url="").host_url is None
    for bad in ("http://gitlab.example.com", "https://x.com/path", "gitlab.example.com"):
        with pytest.raises(CodeRepositoryError):
            validate("gitlab", "g", "r", host_url=bad)
    with pytest.raises(CodeRepositoryError):
        validate("github", "g", "r", host_url="https://github.example.com")


def test_a_base_branch_must_be_a_real_branch_name() -> None:
    assert code_repository.validate_branch(" release/1.2 ") == "release/1.2"
    for bad in ("", "-x", "a..b", "a//b", "x.lock", "/x"):
        with pytest.raises(CodeRepositoryError):
            code_repository.validate_branch(bad)


# --- Against PostgreSQL ---


class Sdlc:
    """The SDLC service's repository calls, as a transport."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.down = False
        # Answers to give a path before its normal one: (status, error code or None, data).
        self.script: dict[str, list[tuple[int, str | None, dict[str, Any]]]] = {}
        self.check: dict[str, Any] = {
            "ok": True,
            "checks": [{"name": "Base branch", "ok": True, "detail": "develop exists"}],
        }

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("refused")
        body = json.loads(request.content or b"{}")
        self.calls.append((request.url.path, body))
        if self.script.get(request.url.path):
            status, code, data = self.script[request.url.path].pop(0)
            if code:
                error = {"code": code, "message": f"The service said {code}"}
                return httpx.Response(status, json={"success": False, "error": error})
            return httpx.Response(status, json={"success": True, "data": data})
        if request.url.path == "/v1/repositories/check":
            return httpx.Response(200, json={"success": True, "data": self.check})
        if request.url.path == "/v1/repositories/register":
            return httpx.Response(
                200, json={"success": True, "data": {"registered": True, "repository_id": "r1"}}
            )
        return httpx.Response(200, json={"success": True, "data": {}})

    def paths(self) -> list[str]:
        return [path for path, _ in self.calls]


@pytest.fixture
def sdlc(monkeypatch: pytest.MonkeyPatch) -> Iterator[Sdlc]:
    monkeypatch.setattr(settings, "sdlc_service_url", "https://sdlc.example.com")
    monkeypatch.setattr(settings, "sdlc_repositories", {})
    fake = Sdlc()
    client = SdlcClient(
        base_url="https://sdlc.example.com",
        client_id="aegis",
        service_id="aegis-sdlc",
        timeout=5,
        signer=lambda: make_signer(),
        transport=httpx.MockTransport(fake.handle),
    )
    app.dependency_overrides[get_sdlc_client] = lambda: client
    yield fake
    app.dependency_overrides.pop(get_sdlc_client, None)


GITLAB = {
    "provider": "gitlab",
    "owner": "rite/platform",
    "name": "ritesync",
    "host_url": "https://gitlab.example.com",
}
DEV = {
    "enabled": True,
    "base_branch": "develop",
    "app_url": "https://dev.example.com",
    "version_url": "https://dev.example.com/version",
    "allow_writes": True,
}


async def put_repository(client: AsyncClient, admin: dict[str, str]) -> Any:
    return await client.put(BASE, json=GITLAB | {"reason": REASON}, headers=admin)


async def put_environment(client: AsyncClient, admin: dict[str, str], **changes: Any) -> Any:
    return await client.put(
        ENV_URL, json=DEV | changes | {"reason": "Dev builds from develop"}, headers=admin
    )


@pytest.mark.usefixtures("seeded_catalog")
async def test_saving_registers_the_environment_with_the_sdlc_service(
    db_client: AsyncClient, sdlc: Sdlc, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    admin = await auth_headers(db_client, "Admin")
    empty = (await db_client.get(BASE, headers=admin)).json()["data"]
    assert empty["configured"] is False and empty["source"] is None
    assert ENV in [e["environment"] for e in empty["environments"]]

    saved = await put_repository(db_client, admin)
    assert saved.status_code == 200, saved.text
    assert saved.json()["data"]["source"] == "app"
    assert sdlc.calls == []  # no environment is set up yet: nothing to register

    done = await put_environment(db_client, admin)
    assert done.status_code == 200, done.text
    env = next(e for e in done.json()["data"]["environments"] if e["environment"] == ENV)
    assert env["registered"] is True and env["base_branch"] == "develop"
    assert sdlc.calls == [
        (
            "/v1/repositories/register",
            {
                "host": "gitlab",
                "owner": "rite/platform",
                "name": "ritesync",
                "host_url": "https://gitlab.example.com",
                "base_branch": "develop",
                "environment": ENV,
                "app": {
                    "url": "https://dev.example.com",
                    "version_url": "https://dev.example.com/version",
                    "allow_writes": True,
                },
            },
        )
    ]
    async with session_factory() as session:
        events = (await session.execute(select(AuditBlock.event_type))).scalars().all()
        assert "APP_REPOSITORY_CHANGED" in events and "APP_REPOSITORY_ENV_CHANGED" in events


@pytest.mark.usefixtures("seeded_catalog")
async def test_an_unreachable_sdlc_service_keeps_the_setting_and_retry_registers_it(
    db_client: AsyncClient, sdlc: Sdlc
) -> None:
    admin = await auth_headers(db_client, "Admin")
    await put_repository(db_client, admin)
    sdlc.down = True
    saved = await put_environment(db_client, admin)
    env = next(e for e in saved.json()["data"]["environments"] if e["environment"] == ENV)
    assert saved.status_code == 200
    assert env["configured"] is True and env["registered"] is False
    assert "could not be reached" in env["sdlc_message"]

    sdlc.down = False
    retried = await db_client.post(f"{ENV_URL}/register", headers=admin)
    env = next(e for e in retried.json()["data"]["environments"] if e["environment"] == ENV)
    assert env["registered"] is True and sdlc.paths() == ["/v1/repositories/register"]


@pytest.mark.usefixtures("seeded_catalog")
async def test_turning_an_environment_off_and_removing_the_repository_tell_the_service(
    db_client: AsyncClient, sdlc: Sdlc
) -> None:
    admin = await auth_headers(db_client, "Admin")
    await put_repository(db_client, admin)
    await put_environment(db_client, admin)
    off = await put_environment(db_client, admin, enabled=False)
    env = next(e for e in off.json()["data"]["environments"] if e["environment"] == ENV)
    assert env["enabled"] is False and env["registered"] is True
    assert sdlc.calls[-1][0] == "/v1/repositories/remove"
    assert sdlc.calls[-1][1]["environment"] == ENV

    gone = await db_client.request("DELETE", BASE, json={"reason": "Moved away"}, headers=admin)
    assert gone.json()["data"]["configured"] is False
    assert sdlc.calls[-1][0] == "/v1/repositories/remove"
    assert all(not e["configured"] for e in gone.json()["data"]["environments"])


@pytest.mark.usefixtures("seeded_catalog")
async def test_changing_the_repository_moves_the_registrations(
    db_client: AsyncClient, sdlc: Sdlc
) -> None:
    admin = await auth_headers(db_client, "Admin")
    await put_repository(db_client, admin)
    await put_environment(db_client, admin)
    sdlc.calls.clear()
    moved = await db_client.put(
        BASE,
        json={"provider": "bitbucket", "owner": "rite-ws", "name": "ritesync", "reason": "Moved"},
        headers=admin,
    )
    assert moved.status_code == 200
    assert sdlc.paths() == ["/v1/repositories/remove", "/v1/repositories/register"]
    assert sdlc.calls[0][1]["owner"] == "rite/platform"
    assert sdlc.calls[1][1]["host"] == "bitbucket" and sdlc.calls[1][1]["owner"] == "rite-ws"


@pytest.mark.usefixtures("seeded_catalog")
async def test_the_test_button_asks_the_service_and_shows_plain_results(
    db_client: AsyncClient, sdlc: Sdlc
) -> None:
    admin = await auth_headers(db_client, "Admin")
    unset = await db_client.post(f"{BASE}/test", headers=admin)
    assert unset.json()["data"][0]["ok"] is False

    sdlc.check = {
        "ok": False,
        "checks": [
            {"name": "Access", "ok": True, "detail": "The app is installed"},
            {"name": "Base branch", "ok": False, "detail": "develop does not exist"},
        ],
    }
    body = {"repository": GITLAB, "base_branch": "develop"}
    result = await db_client.post(f"{BASE}/test", json=body, headers=admin)
    assert [(c["name"], c["ok"]) for c in result.json()["data"]] == [
        ("Access", True),
        ("Base branch", False),
    ]
    assert sdlc.calls[0][0] == "/v1/repositories/check"
    assert sdlc.calls[0][1]["base_branch"] == "develop" and sdlc.calls[0][1]["host"] == "gitlab"

    bad = await db_client.post(
        f"{BASE}/test", json={"repository": GITLAB | {"owner": ""}}, headers=admin
    )
    assert bad.json()["data"][0]["ok"] is False
    sdlc.down = True
    down = await db_client.post(f"{BASE}/test", json=body, headers=admin)
    assert down.json()["data"][0]["name"] == "SDLC service" and not down.json()["data"][0]["ok"]


@pytest.mark.usefixtures("seeded_catalog")
async def test_everyone_reads_it_only_an_admin_changes_it_and_names_are_checked(
    db_client: AsyncClient, sdlc: Sdlc
) -> None:
    admin = await auth_headers(db_client, "Admin")
    operator = await auth_headers(db_client, "Operator")
    assert (await db_client.get(BASE, headers=operator)).status_code == 200
    assert (await put_repository(db_client, operator)).status_code == 403
    assert (await put_environment(db_client, operator)).status_code == 403
    assert (await db_client.post(f"{BASE}/test", headers=operator)).status_code == 403

    wrong = await db_client.put(
        BASE, json=GITLAB | {"provider": "azure", "reason": "Odd"}, headers=admin
    )
    assert (wrong.status_code, wrong.json()["error"]["code"]) == (422, "REPOSITORY_INVALID")
    no_repository = await put_environment(db_client, admin)
    assert (no_repository.status_code, no_repository.json()["error"]["code"]) == (
        409,
        "REPOSITORY_NOT_SET",
    )
    await put_repository(db_client, admin)
    odd_env = await db_client.put(
        f"{BASE}/environments/NOPE", json=DEV | {"reason": "Odd"}, headers=admin
    )
    assert odd_env.status_code == 404
    odd_url = await put_environment(db_client, admin, app_url="ftp://x")
    assert odd_url.status_code == 422
    assert (
        await db_client.get(f"{BASE.replace(PRODUCT, 'NOPE')}", headers=admin)
    ).status_code == 404


@pytest.mark.usefixtures("seeded_catalog")
async def test_the_server_setting_is_the_fallback_and_the_console_replaces_it(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        settings,
        "sdlc_repositories",
        {PRODUCT: SdlcRepository(owner="rite", name="ritesync", base_branch="trunk")},
    )
    admin = await auth_headers(db_client, "Admin")
    read = (await db_client.get(BASE, headers=admin)).json()["data"]
    assert (read["source"], read["provider"], read["owner"]) == ("env", "github", "rite")
    async with session_factory() as session:
        found = await code_repository.resolve(session, PRODUCT, ENV)
        assert found is not None and (found.provider, found.base_branch) == ("github", "trunk")
        await code_repository.set_repository(
            session,
            PRODUCT,
            validate("gitlab", "g", "r"),
            actor="a@aegis.test",
            reason="Own setting",
            now=datetime.now(UTC),
        )
        await session.commit()
        # The console's setting wins; an environment not set up there has no repository.
        assert await code_repository.resolve(session, PRODUCT, ENV) is None
        assert await code_repository.product_keys_for(session, "G/R") == {PRODUCT}


@pytest.mark.usefixtures("seeded_catalog")
async def test_a_code_fix_goes_to_the_environments_host_and_branch(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    code_fix_wiring: FakeSdlcService,  # noqa: F811
) -> None:
    incident_id = await awaiting_code_fix(session_factory)
    async with session_factory() as session:
        await code_repository.set_repository(
            session,
            PRODUCT,
            validate("azure", "rite-org/Platform", "ritesync"),
            actor="a@aegis.test",
            reason="Azure",
            now=datetime.now(UTC),
        )
        await code_repository.set_environment(
            session,
            PRODUCT,
            ENV,
            code_repository.validate_environment(
                enabled=False,
                base_branch="develop",
                app_url=None,
                version_url=None,
                allow_writes=False,
            ),
            actor="a@aegis.test",
            reason="Off",
            now=datetime.now(UTC),
        )
        await session.commit()
    headers = await auth_headers(db_client, "Operator", email="approver@aegis.test")
    off = await db_client.post(
        approve_path(incident_id), json={"reason": "Fix it now"}, headers=headers
    )
    assert off.status_code == 409 and off.json()["error"]["code"] == "NO_REPOSITORY"
    assert "Code repository" in off.json()["error"]["message"]

    async with session_factory() as session:
        await code_repository.set_environment(
            session,
            PRODUCT,
            ENV,
            code_repository.validate_environment(
                enabled=True,
                base_branch="develop",
                app_url=None,
                version_url=None,
                allow_writes=False,
            ),
            actor="a@aegis.test",
            reason="On",
            now=datetime.now(UTC),
        )
        await session.commit()
    sent = await db_client.post(
        approve_path(incident_id), json={"reason": "Fix it now"}, headers=headers
    )
    assert sent.status_code == 202, sent.text
    request = code_fix_wiring.posts()[0].json
    assert request["repository"] == {
        "host": "azure",
        "owner": "rite-org/Platform",
        "name": "ritesync",
    }
    assert request["base_branch"] == "develop" and request["environment"] == ENV


@pytest.mark.usefixtures("seeded_catalog")
async def test_a_conflict_is_tried_again_an_unknown_removal_is_done_and_failed_checks_are_shown(
    db_client: AsyncClient, sdlc: Sdlc
) -> None:
    admin = await auth_headers(db_client, "Admin")
    await put_repository(db_client, admin)
    sdlc.script["/v1/repositories/register"] = [
        (409, "conflict", {}),
        (
            200,
            None,
            {
                "registered": True,
                "repository_id": "r1",
                "checks": {
                    "access": {"ok": True, "detail": "installed"},
                    "base_branch": {"ok": False, "detail": "develop is missing"},
                },
            },
        ),
    ]
    done = await put_environment(db_client, admin)
    env = next(e for e in done.json()["data"]["environments"] if e["environment"] == ENV)
    assert env["registered"] is True
    assert "base branch: develop is missing" in env["sdlc_message"]
    assert sdlc.paths().count("/v1/repositories/register") == 2

    sdlc.script["/v1/repositories/remove"] = [(404, "not_found", {})]
    off = await put_environment(db_client, admin, enabled=False)
    env = next(e for e in off.json()["data"]["environments"] if e["environment"] == ENV)
    assert env["registered"] is True and "removed" in env["sdlc_message"]

    sdlc.script["/v1/repositories/register"] = [(503, "allow_list_unavailable", {})]
    unavailable = await put_environment(db_client, admin)
    env = next(e for e in unavailable.json()["data"]["environments"] if e["environment"] == ENV)
    assert env["registered"] is False and env["configured"] is True


def test_app_and_version_addresses_may_not_point_at_the_server_itself() -> None:
    def check(url: str) -> None:
        code_repository.validate_environment(
            enabled=True, base_branch="main", app_url=url, version_url=None, allow_writes=False
        )

    for bad in (
        "http://localhost:8000/x",
        "http://app.localhost/",
        "http://127.0.0.1/",
        "http://[::1]/",
        "http://169.254.169.254/latest/meta-data",
        "http://0.0.0.0/",
        "http://224.0.0.1/",
    ):
        with pytest.raises(CodeRepositoryError):
            check(bad)
    for good in ("http://10.1.2.3:8080/v", "https://192.168.1.5/", "https://app.example.com/x"):
        check(good)
