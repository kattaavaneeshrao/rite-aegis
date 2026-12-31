"""`POST /v1/repositories/register|check|remove`: a client registers its repositories and per-environment app profiles."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.agents.pre_qa.stage import db_app_profile_source
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.integrations.app_http import AppProfile, load_app_profile
from aegis_sdlc.integrations.code_hosts.github_api import CheckRun, CiEvidence, GitHubError
from aegis_sdlc.integrations.code_hosts.port import PublishRefused
from aegis_sdlc.integrations.code_hosts.provider import CodeHost, CodeHosts
from aegis_sdlc.main import create_app
from aegis_sdlc.models.tables import Repository, RepositoryApp, WorkItem
from aegis_sdlc.repositories import clients as clients_repo
from aegis_sdlc.schemas.work_items import WorkItemRequest
from aegis_sdlc.security.keys import LocalKeySigner
from aegis_sdlc.services import step_log
from aegis_sdlc.services.intake import request_hash, submit
from tests.support import CLIENT_ID, auth_headers, to_bytes, valid_request

pytestmark = pytest.mark.integration

GREEN = CiEvidence(check_runs=(CheckRun("ci", "completed", "success"),))


@dataclass
class FakeHost:
    """What `check` asks of a code host; each knob makes one check fail."""

    refuse_access: str | None = None
    branches: dict[str, str] = field(default_factory=lambda: {"main": "a" * 40})
    protected: bool = True
    evidence: CiEvidence = GREEN
    ci_error: bool = False
    asked: list[tuple[str, str]] = field(default_factory=list)

    async def clone_credentials(self, owner: str, repo: str) -> object:
        self.asked.append((owner, repo))
        if self.refuse_access:
            raise PublishRefused("app_not_installed", self.refuse_access)
        return object()

    async def branch_head(self, owner: str, repo: str, branch: str) -> str | None:
        return self.branches.get(branch)

    async def branch_is_protected(self, owner: str, repo: str, branch: str) -> bool:
        return self.protected

    async def ci_evidence(self, owner: str, repo: str, sha: str) -> CiEvidence:
        if self.ci_error:
            raise GitHubError(403, "Resource not accessible by integration")
        return self.evidence


class FakeHosts(CodeHosts):
    def __init__(self, settings: Settings, host: FakeHost) -> None:
        super().__init__(settings)
        self.host = host

    def code_host(self, provider: str, host_url: str | None = None) -> CodeHost | None:
        return self.host  # type: ignore[return-value]


@pytest.fixture
def host() -> FakeHost:
    return FakeHost()


@pytest.fixture
def settings(settings: Settings) -> Settings:
    # the operator lists one self-managed GitLab
    return settings.model_copy(update={"code_host_urls": "https://git.acme.test"})


@pytest.fixture
async def http(settings: Settings, seeded: str, host: FakeHost) -> AsyncIterator[httpx.AsyncClient]:
    app: FastAPI = create_app(settings, None)
    app.state.code_hosts = FakeHosts(settings, host)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client
    finally:
        await app.state.engine.dispose()


def _body(**overrides: JsonValue) -> dict[str, JsonValue]:
    body: dict[str, JsonValue] = {
        "host": "github",
        "owner": "acme",
        "name": "billing",
        "host_url": None,
        "base_branch": "main",
        "environment": "production",
        "app": {"url": "https://billing.acme.test", "version_url": None, "allow_writes": False},
    }
    body.update(overrides)
    return body


async def _call(
    http: httpx.AsyncClient, signer: LocalKeySigner, action: str, payload: dict[str, JsonValue]
) -> httpx.Response:
    body = to_bytes(payload)
    return await http.post(f"/v1/repositories/{action}", content=body, headers=auth_headers(signer, body))


async def _repository(session: AsyncSession, name: str = "billing") -> Repository:
    return (await session.scalars(sa.select(Repository).where(Repository.name == name))).one()


async def _profiles(session: AsyncSession) -> dict[str, tuple[str, str | None, bool]]:
    rows = (await session.scalars(sa.select(RepositoryApp))).all()
    return {r.environment: (r.app_url, r.app_version_url, r.app_write_allowed) for r in rows}


async def test_register_a_github_repository_with_an_environment(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner, db_session: AsyncSession
) -> None:
    response = await _call(http, aegis_signer, "register", _body())

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["registered"] is True
    row = await _repository(db_session)
    assert data["repository_id"] == str(row.id)
    assert (row.client_id, row.provider, row.host_url, row.default_base_branch, row.allowed) == (
        CLIENT_ID,
        "github",
        None,
        "main",
        True,
    )
    assert row.source == "https://github.com/acme/billing"
    assert row.app_url is None  # the default profile is the CLI's; an environment never touches it
    assert await _profiles(db_session) == {"production": ("https://billing.acme.test", None, False)}
    assert list(data["checks"]) == ["access", "base_branch", "base_protected", "ci_visible"]
    assert all(check["ok"] for check in data["checks"].values())


async def test_register_again_updates_and_a_second_environment_is_added(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner, db_session: AsyncSession
) -> None:
    await _call(http, aegis_signer, "register", _body())
    again = await _call(
        http,
        aegis_signer,
        "register",
        _body(
            base_branch="develop",
            app={
                "url": "https://billing.acme.test/v2",
                "version_url": "https://billing.acme.test/v",
                "allow_writes": False,
            },
        ),
    )
    staging = await _call(
        http,
        aegis_signer,
        "register",
        _body(
            base_branch="develop",
            environment="staging",
            app={"url": "https://staging.acme.test", "version_url": None, "allow_writes": False},
        ),
    )

    assert (again.status_code, staging.status_code) == (200, 200)
    assert again.json()["data"]["repository_id"] == staging.json()["data"]["repository_id"]
    assert (
        len((await db_session.scalars(sa.select(Repository).where(Repository.name == "billing"))).all()) == 1
    )
    row = await _repository(db_session)
    await db_session.refresh(row)
    assert row.default_base_branch == "develop"
    assert await _profiles(db_session) == {
        "production": ("https://billing.acme.test/v2", "https://billing.acme.test/v", False),
        "staging": ("https://staging.acme.test", None, False),
    }


async def test_writes_are_an_operators_grant_never_a_clients(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner, db_session: AsyncSession
) -> None:
    asked = await _call(
        http,
        aegis_signer,
        "register",
        _body(app={"url": "https://billing.acme.test", "version_url": None, "allow_writes": True}),
    )
    assert asked.status_code == 422
    assert "operator" in asked.json()["error"]["message"]

    await _call(http, aegis_signer, "register", _body())
    row = await _repository(db_session)
    # the operator grants writes (aegis-sdlc repo set-app --allow-writes --environment production)
    await clients_repo.upsert_repository_app(
        db_session,
        repository_id=row.id,
        environment="production",
        url="https://billing.acme.test",
        version_url=None,
        write_allowed=True,
        auth_env="BILLING_AUTH",
    )
    await db_session.commit()

    # registering again on the same app keeps the grant; moving the app to another host drops it
    same = await _call(
        http,
        aegis_signer,
        "register",
        _body(app={"url": "https://billing.acme.test/v2", "version_url": None, "allow_writes": False}),
    )
    assert same.status_code == 200
    db_session.expire_all()
    assert await _profiles(db_session) == {"production": ("https://billing.acme.test/v2", None, True)}
    moved = await _call(
        http,
        aegis_signer,
        "register",
        _body(app={"url": "https://elsewhere.acme.test", "version_url": None, "allow_writes": False}),
    )
    assert moved.status_code == 200
    db_session.expire_all()
    assert await _profiles(db_session) == {"production": ("https://elsewhere.acme.test", None, False)}
    kept = (await db_session.scalars(sa.select(RepositoryApp))).one()
    assert kept.app_auth_env is None


@pytest.mark.parametrize(
    ("app_url", "fragment"),
    [
        ("http://127.0.0.1:8080", "loopback"),
        ("http://[::1]/", "loopback"),
        ("http://169.254.169.254/latest/meta-data", "metadata"),
        ("http://10.0.0.5", "private address outside SDLC_APP_NETWORKS"),
    ],
)
async def test_an_app_the_service_must_not_reach_is_refused(
    http: httpx.AsyncClient,
    aegis_signer: LocalKeySigner,
    db_session: AsyncSession,
    app_url: str,
    fragment: str,
) -> None:
    response = await _call(
        http,
        aegis_signer,
        "register",
        _body(app={"url": app_url, "version_url": None, "allow_writes": False}),
    )
    assert response.status_code == 422
    assert fragment in response.json()["error"]["message"]
    assert await _profiles(db_session) == {}


async def test_a_code_host_the_operator_did_not_list_is_refused(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner
) -> None:
    no_app: JsonValue = {"url": None, "version_url": None, "allow_writes": False}
    for action in ("register", "check"):
        body = _body(host="gitlab", owner="grp", name="gl", host_url="https://evil.test", app=no_app)
        if action == "check":
            body.pop("app")
            body.pop("environment")
        response = await _call(http, aegis_signer, action, body)
        assert response.status_code == 422, response.text
        assert "not an allowed code host" in response.json()["error"]["message"]


async def test_a_null_app_url_removes_the_environments_profile(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner, db_session: AsyncSession
) -> None:
    await _call(http, aegis_signer, "register", _body())
    cleared = await _call(
        http, aegis_signer, "register", _body(app={"url": None, "version_url": None, "allow_writes": False})
    )

    assert cleared.status_code == 200
    assert await _profiles(db_session) == {}
    assert (await _repository(db_session)).allowed is True


async def test_providers_get_their_host_url_and_source(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner, db_session: AsyncSession
) -> None:
    no_app: JsonValue = {"url": None, "version_url": None, "allow_writes": False}
    cases: list[dict[str, JsonValue]] = [
        _body(host="gitlab", owner="grp/sub", name="gl", host_url="https://git.acme.test/", app=no_app),
        _body(host="gitlab", owner="grp", name="gl2", app=no_app),
        _body(host="bitbucket", owner="ws", name="bb", app=no_app),
        _body(host="azure", owner="org/proj", name="az", app=no_app),
    ]
    for case in cases:
        response = await _call(http, aegis_signer, "register", case)
        assert response.status_code == 200, response.text

    seen = {
        r.name: (r.provider, r.host_url, r.source) for r in await clients_repo.list_repositories(db_session)
    }
    assert seen["gl"] == ("gitlab", "https://git.acme.test", "https://git.acme.test/grp/sub/gl")
    assert seen["gl2"] == ("gitlab", "https://gitlab.com", "https://gitlab.com/grp/gl2")
    assert seen["bb"] == ("bitbucket", "https://bitbucket.org", "https://bitbucket.org/ws/bb")
    assert seen["az"] == ("azure", "https://dev.azure.com", "https://dev.azure.com/org/proj/_git/az")


async def test_registering_a_stopped_repository_allows_it_again(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner, db_session: AsyncSession
) -> None:
    await _call(http, aegis_signer, "register", _body())
    await _call(
        http,
        aegis_signer,
        "remove",
        {"host": "github", "owner": "acme", "name": "billing", "environment": None},
    )
    db_session.expire_all()
    assert (await _repository(db_session)).allowed is False

    await _call(http, aegis_signer, "register", _body())
    db_session.expire_all()
    assert (await _repository(db_session)).allowed is True


@pytest.mark.parametrize(
    ("overrides", "fragment"),
    [
        ({"host_url": "https://github.example"}, "host_url is only for"),
        ({"host": "bitbucket", "host_url": "https://bb.example"}, "Bitbucket Cloud"),
        ({"host": "gitlab", "host_url": "ftp://gl.test"}, "host_url"),
        ({"host": "azure", "owner": "justorg"}, "Azure DevOps owner"),
        (
            {"app": {"url": "https://u:p@app.test", "version_url": None, "allow_writes": False}},
            "username or password",
        ),
        ({"app": {"url": "app.test", "version_url": None, "allow_writes": False}}, "not an http(s) URL"),
        (
            {"app": {"url": None, "version_url": "https://app.test/v", "allow_writes": False}},
            "app.url is needed",
        ),
        ({"environment": "has space"}, "environment"),
        ({"base_branch": "../x"}, "base_branch"),
        ({"owner": "bad owner"}, "owner"),
    ],
)
async def test_validation_is_the_clis(
    http: httpx.AsyncClient,
    aegis_signer: LocalKeySigner,
    db_session: AsyncSession,
    overrides: dict[str, JsonValue],
    fragment: str,
) -> None:
    response = await _call(http, aegis_signer, "register", _body(**overrides))

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert fragment in response.text
    assert (
        await db_session.scalars(sa.select(Repository).where(Repository.name == "billing"))
    ).first() is None


async def test_the_endpoints_are_signed(http: httpx.AsyncClient) -> None:
    for action in ("register", "check", "remove"):
        body = to_bytes(_body())
        unsigned = await http.post(f"/v1/repositories/{action}", content=body)
        assert unsigned.status_code == 401, action


async def test_check_reports_each_thing_in_plain_words(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner, host: FakeHost
) -> None:
    request: dict[str, JsonValue] = {
        "host": "github", "owner": "acme", "name": "billing", "host_url": None, "base_branch": "main",
    }  # fmt: skip
    good = (await _call(http, aegis_signer, "check", request)).json()["data"]
    assert good["ok"] is True
    assert [c["name"] for c in good["checks"]] == ["access", "base_branch", "base_protected", "ci_visible"]

    host.protected = False
    host.branches = {}
    host.ci_error = True
    bad = (await _call(http, aegis_signer, "check", request)).json()["data"]
    assert bad["ok"] is False
    by_name = {c["name"]: c for c in bad["checks"]}
    assert by_name["access"]["ok"] is True
    assert by_name["base_branch"] == {
        "name": "base_branch", "ok": False, "detail": "The repository has no branch called main.",
    }  # fmt: skip
    assert "not protected" in by_name["base_protected"]["detail"]
    assert by_name["ci_visible"]["ok"] is False

    host.refuse_access = "the GitHub App is not installed on the repository"
    refused = (await _call(http, aegis_signer, "check", request)).json()["data"]
    assert refused["ok"] is False
    assert [(c["name"], c["detail"]) for c in refused["checks"]] == [
        ("access", "the GitHub App is not installed on the repository")
    ]


async def test_check_says_when_ci_has_not_reported(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner, host: FakeHost
) -> None:
    host.evidence = CiEvidence()
    request: dict[str, JsonValue] = {
        "host": "gitlab", "owner": "grp", "name": "gl", "host_url": None, "base_branch": "main",
    }  # fmt: skip
    data = (await _call(http, aegis_signer, "check", request)).json()["data"]
    ci = data["checks"][-1]
    assert (ci["name"], ci["ok"]) == ("ci_visible", False)
    assert "No CI results" in ci["detail"]


async def test_check_validates_the_repository(http: httpx.AsyncClient, aegis_signer: LocalKeySigner) -> None:
    response = await _call(
        http,
        aegis_signer,
        "check",
        {"host": "github", "owner": "acme", "name": "x", "host_url": "https://x.test", "base_branch": "main"},
    )
    assert response.status_code == 422


async def test_remove_an_environment_then_the_repository(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner, db_session: AsyncSession
) -> None:
    await _call(http, aegis_signer, "register", _body())
    await _call(
        http,
        aegis_signer,
        "register",
        _body(
            environment="staging",
            app={"url": "https://s.acme.test", "version_url": None, "allow_writes": False},
        ),
    )
    target: dict[str, JsonValue] = {"host": "github", "owner": "acme", "name": "billing"}

    one = await _call(http, aegis_signer, "remove", {**target, "environment": "staging"})
    assert one.status_code == 200
    assert one.json()["data"] == {"removed": True, "scope": "environment"}
    again = await _call(http, aegis_signer, "remove", {**target, "environment": "staging"})
    assert again.json()["data"] == {"removed": False, "scope": "environment"}
    assert list(await _profiles(db_session)) == ["production"]

    whole = await _call(http, aegis_signer, "remove", {**target, "environment": None})
    assert whole.json()["data"] == {"removed": True, "scope": "repository"}
    db_session.expire_all()
    assert (await _repository(db_session)).allowed is False

    missing = await _call(http, aegis_signer, "remove", {**target, "name": "nope", "environment": None})
    assert missing.status_code == 404
    wrong_host = await _call(http, aegis_signer, "remove", {**target, "host": "gitlab", "environment": None})
    assert wrong_host.status_code == 404


async def test_the_environments_profile_wins_and_the_default_is_the_fallback(
    db_session: AsyncSession, session_factory: async_sessionmaker[AsyncSession], seeded: str
) -> None:
    [repository] = await clients_repo.list_repositories(db_session, seeded)
    assert await load_app_profile(db_session, repository.id) is None
    assert await load_app_profile(db_session, repository.id, "staging") is None

    await clients_repo.set_repository_app_profile(
        db_session, client_id=seeded, owner="acme", name="shop", url="https://default.test", version_url=None,
        write_allowed=False, auth_env=None,
    )  # fmt: skip
    await clients_repo.upsert_repository_app(
        db_session, repository_id=repository.id, environment="staging", url="https://staging.test",
        version_url="https://staging.test/v", write_allowed=True, auth_env="STAGING_AUTH",
    )  # fmt: skip
    await db_session.commit()

    default = AppProfile(url="https://default.test", version_url=None, write_allowed=False, auth_env=None)
    staging = AppProfile(
        url="https://staging.test",
        version_url="https://staging.test/v",
        write_allowed=True,
        auth_env="STAGING_AUTH",
    )
    assert await load_app_profile(db_session, repository.id) == default
    assert await load_app_profile(db_session, repository.id, "staging") == staging
    assert await load_app_profile(db_session, repository.id, "production") == default  # no profile of its own

    async with session_factory() as session, session.begin():
        for environment in (None, "staging", "production"):
            request = WorkItemRequest.model_validate(
                valid_request(
                    approval_id=f"APPR-{environment}",
                    **({} if environment is None else {"environment": environment}),
                )
            )
            result = await submit(
                session, client_id=seeded, idempotency_key=f"k-{environment}", request=request
            )
            item = await session.get(WorkItem, result.item.id)
            assert item is not None and item.environment == environment
            item.repository_id = repository.id

    # Pre QA and Post QA read the profile through this source
    async with session_factory() as session:
        rows = (await session.scalars(sa.select(WorkItem).order_by(WorkItem.created_at))).all()
    expected = {None: default, "staging": staging, "production": default}
    source = db_app_profile_source(session_factory)
    for item in rows:
        assert await source(_Ctx(item)) == expected[item.environment]  # type: ignore[arg-type]


@dataclass
class _Ctx:
    """The part of a stage context the profile source reads."""

    work_item: WorkItem


def test_a_request_without_an_environment_hashes_as_before() -> None:
    plain = WorkItemRequest.model_validate(valid_request())
    named = WorkItemRequest.model_validate(valid_request(environment="staging"))

    assert plain.environment is None
    assert request_hash(plain) != request_hash(named)
    dumped = plain.model_dump(mode="json")
    dumped.pop("environment")
    assert request_hash(plain) == hashlib.sha256(step_log.canonical_json(dumped).encode()).hexdigest()


async def _other_client(session: AsyncSession, jwks_url: str) -> None:
    await clients_repo.add(
        session, client_id="other", name="Other", webhook_url="https://other.test/h", jwks_url=jwks_url
    )
    await session.commit()


async def test_a_repository_another_client_registered_cannot_be_registered_or_probed(
    http: httpx.AsyncClient,
    aegis_signer: LocalKeySigner,
    db_session: AsyncSession,
    aegis_jwks_url: str,
    host: FakeHost,
) -> None:
    await _other_client(db_session, aegis_jwks_url)
    body = to_bytes(_body())
    first = await http.post(
        "/v1/repositories/register", content=body, headers=auth_headers(aegis_signer, body, iss="other")
    )
    assert first.status_code == 200
    host.asked.clear()

    # same owner and name in another case, from the first client
    taken = _body(owner="ACME", name="Billing")
    register = await _call(http, aegis_signer, "register", taken)
    check = await _call(
        http,
        aegis_signer,
        "check",
        {"host": "github", "owner": "ACME", "name": "Billing", "host_url": None, "base_branch": "main"},
    )

    for refused in (register, check):
        assert refused.status_code == 409
        assert refused.json()["error"]["code"] == "repository_owned_by_another_client"
    assert host.asked == []  # the code host was never asked about it
    assert (
        await db_session.scalar(
            sa.select(sa.func.count())
            .select_from(Repository)
            .where(Repository.client_id == CLIENT_ID, Repository.name == "billing")
        )
        == 0
    )
    # the owner itself is unaffected
    again = await http.post(
        "/v1/repositories/register", content=body, headers=auth_headers(aegis_signer, body, iss="other")
    )
    assert again.status_code == 200


async def test_the_same_name_on_another_code_host_is_another_repository(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner, db_session: AsyncSession, aegis_jwks_url: str
) -> None:
    await _other_client(db_session, aegis_jwks_url)
    body = to_bytes(_body())
    await http.post(
        "/v1/repositories/register", content=body, headers=auth_headers(aegis_signer, body, iss="other")
    )

    on_gitlab = await _call(
        http,
        aegis_signer,
        "register",
        _body(
            host="gitlab",
            owner="acme",
            name="billing",
            environment="production",
            app={"url": None, "version_url": None, "allow_writes": False},
        ),
    )

    assert on_gitlab.status_code == 200, on_gitlab.text


async def test_a_repository_the_other_client_stopped_allowing_can_be_registered(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner, db_session: AsyncSession, aegis_jwks_url: str
) -> None:
    await _other_client(db_session, aegis_jwks_url)
    body = to_bytes(_body())
    await http.post(
        "/v1/repositories/register", content=body, headers=auth_headers(aegis_signer, body, iss="other")
    )
    gone = to_bytes({"host": "github", "owner": "acme", "name": "billing", "environment": None})
    removed = await http.post(
        "/v1/repositories/remove", content=gone, headers=auth_headers(aegis_signer, gone, iss="other")
    )
    assert removed.status_code == 200

    assert (await _call(http, aegis_signer, "register", _body())).status_code == 200
