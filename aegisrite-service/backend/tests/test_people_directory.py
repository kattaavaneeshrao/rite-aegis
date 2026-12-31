"""Adding people from the company directory (Microsoft Graph, with the app's own Entra sign-in).

Without a database: the directory client against a stand-in for Entra and Graph. With one (skipped
without TEST_DATABASE_URL, run in CI): the People API searches the directory, and only adds
someone who is in it, with the directory's name and address.
"""

from collections.abc import Iterator

import httpx
import pytest
from httpx import AsyncClient

from app.api.v1.people import get_app_directory
from app.main import app
from app.services.directory import (
    AppDirectory,
    DirectoryUnavailableError,
    DirectoryUser,
    user_from_graph,
)
from tests.helpers import auth_headers

GRAPH_USERS = {
    "value": [
        {
            "displayName": "Zed Zimmer",
            "mail": "Zed.Zimmer@rite.digital",
            "jobTitle": "Engineer",
            "department": "AI",
            "accountEnabled": True,
        },
        {
            "displayName": "Amy Adams",
            "mail": None,
            "userPrincipalName": "amy.adams@rite.digital",
            "accountEnabled": True,
        },
        {"displayName": "Gone Away", "mail": "gone@rite.digital", "accountEnabled": False},
    ]
}


class FakeEntra:
    """Entra's token endpoint and Graph's users, as the directory client calls them."""

    def __init__(self, *, graph_status: int = 200, token_status: int = 200) -> None:
        self.graph_status = graph_status
        self.token_status = token_status
        self.tokens = 0
        self.graph_calls: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "login.microsoftonline.com":
            self.tokens += 1
            form = request.content.decode()
            assert "grant_type=client_credentials" in form and "graph.microsoft.com" in form
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "invalid_client"})
            return httpx.Response(200, json={"access_token": "app-token", "expires_in": 3600})
        self.graph_calls.append(request)
        assert request.headers["authorization"] == "Bearer app-token"
        if self.graph_status != 200:
            return httpx.Response(self.graph_status, json={})
        if request.url.path.startswith("/v1.0/users/"):
            who = request.url.path.rsplit("/", 1)[1]
            known = {"zed.zimmer@rite.digital": GRAPH_USERS["value"][0]}
            return httpx.Response(200, json=known[who]) if who in known else httpx.Response(404)
        return httpx.Response(200, json=GRAPH_USERS)

    def directory(self, secret: str = "s3cret") -> AppDirectory:
        return AppDirectory(
            tenant_id="tenant",
            client_id="client",
            client_secret=secret,
            transport=httpx.MockTransport(self.handler),
        )


# --- The directory client, no database ---


async def test_a_search_finds_enabled_people_sorted_by_name() -> None:
    fake = FakeEntra()
    found = await fake.directory().search("a")
    assert [(u.name, u.email) for u in found] == [
        ("Amy Adams", "amy.adams@rite.digital"),  # the address falls back to the sign-in name
        ("Zed Zimmer", "zed.zimmer@rite.digital"),  # lower-cased; the disabled account is left out
    ]
    query = fake.graph_calls[0].url.params
    assert "startswith(displayName,'a')" in query["$filter"]
    assert (
        "accountEnabled eq true" in query["$filter"] and "userType eq 'Member'" in query["$filter"]
    )


async def test_what_is_typed_cannot_break_out_of_the_filter() -> None:
    fake = FakeEntra()
    await fake.directory().search("o'brien' or 1 eq 1 or '")
    sent = fake.graph_calls[0].url.params["$filter"]
    assert "startswith(displayName,'o''brien'' or 1 eq 1 or ''')" in sent


async def test_the_apps_token_is_asked_for_once_and_kept() -> None:
    fake = FakeEntra()
    directory = fake.directory()
    await directory.search("zed")
    await directory.lookup("zed.zimmer@rite.digital")
    assert fake.tokens == 1


async def test_a_lookup_finds_one_person_or_nobody() -> None:
    directory = FakeEntra().directory()
    found = await directory.lookup("Zed.Zimmer@rite.digital ")
    assert found == DirectoryUser("Zed Zimmer", "zed.zimmer@rite.digital", "Engineer", "AI")
    assert await directory.lookup("nobody@rite.digital") is None


@pytest.mark.parametrize(
    "fake",
    [FakeEntra(token_status=401), FakeEntra(graph_status=403), FakeEntra(graph_status=500)],
)
async def test_a_directory_that_cannot_be_read_says_so(fake: FakeEntra) -> None:
    with pytest.raises(DirectoryUnavailableError):
        await fake.directory().search("zed")


async def test_a_directory_with_no_credentials_is_not_set_up() -> None:
    directory = AppDirectory(tenant_id="", client_id="", client_secret="")
    assert not directory.configured
    with pytest.raises(DirectoryUnavailableError):
        await directory.search("zed")


def test_a_disabled_account_or_one_without_an_address_is_not_a_person_to_add() -> None:
    assert user_from_graph({"displayName": "X", "accountEnabled": False, "mail": "x@y.z"}) is None
    assert user_from_graph({"displayName": "X"}) is None


# --- The People API, with a database ---


class FakeDirectory:
    """What the People API sees: a directory that is set up, empty or broken."""

    def __init__(self, *, configured: bool = True, broken: bool = False) -> None:
        self.configured = configured
        self.broken = broken
        self.users = {
            "zed.zimmer@rite.digital": DirectoryUser(
                "Zed Zimmer", "zed.zimmer@rite.digital", None, None
            )
        }

    async def search(self, text: str) -> list[DirectoryUser]:
        if self.broken:
            raise DirectoryUnavailableError("Entra did not give the app a token")
        return [u for u in self.users.values() if u.name.lower().startswith(text.lower())]

    async def lookup(self, email: str) -> DirectoryUser | None:
        if self.broken:
            raise DirectoryUnavailableError("Entra did not give the app a token")
        return self.users.get(email.strip().lower())


@pytest.fixture
def directory() -> Iterator[FakeDirectory]:
    fake = FakeDirectory()
    app.dependency_overrides[get_app_directory] = lambda: fake
    try:
        yield fake
    finally:
        app.dependency_overrides.pop(get_app_directory, None)


def new_person(email: str, name: str = "Typed Name") -> dict[str, object]:
    return {"email": email, "name": name, "roles": ["Operator"], "reason": "Joins the rota"}


async def test_an_admin_searches_the_directory_and_others_cannot(
    db_client: AsyncClient, directory: FakeDirectory
) -> None:
    admin = await auth_headers(db_client, "Admin")
    found = await db_client.get("/api/v1/people/directory?q=ze", headers=admin)
    assert found.json()["data"] == {
        "enabled": True,
        "people": [
            {
                "name": "Zed Zimmer",
                "email": "zed.zimmer@rite.digital",
                "job_title": None,
                "department": None,
            }
        ],
    }
    short = await db_client.get("/api/v1/people/directory?q=z", headers=admin)
    assert short.json()["data"]["people"] == []  # one letter searches nothing
    operator = await auth_headers(db_client, "Operator")
    assert (
        await db_client.get("/api/v1/people/directory?q=ze", headers=operator)
    ).status_code == 403
    directory.broken = True
    down = await db_client.get("/api/v1/people/directory?q=ze", headers=admin)
    assert (down.status_code, down.json()["error"]["code"]) == (503, "DIRECTORY_UNAVAILABLE")


async def test_with_a_directory_only_people_in_it_are_added_under_its_name_and_address(
    db_client: AsyncClient, directory: FakeDirectory
) -> None:
    admin = await auth_headers(db_client, "Admin")
    stranger = await db_client.post(
        "/api/v1/people", json=new_person("stranger@rite.digital"), headers=admin
    )
    assert (stranger.status_code, stranger.json()["error"]["code"]) == (422, "NOT_IN_DIRECTORY")

    added = await db_client.post(
        "/api/v1/people",
        json=new_person("ZED.Zimmer@rite.digital", "Whatever I typed"),
        headers=admin,
    )
    assert added.status_code == 201, added.text
    person = added.json()["data"]["person"]
    assert (person["email"], person["name"]) == ("zed.zimmer@rite.digital", "Zed Zimmer")

    directory.broken = True
    down = await db_client.post(
        "/api/v1/people", json=new_person("zed.zimmer@rite.digital"), headers=admin
    )
    assert (down.status_code, down.json()["error"]["code"]) == (503, "DIRECTORY_UNAVAILABLE")


async def test_without_a_directory_an_address_is_typed_in_by_hand(
    db_client: AsyncClient, directory: FakeDirectory
) -> None:
    directory.configured = False
    admin = await auth_headers(db_client, "Admin")
    found = await db_client.get("/api/v1/people/directory?q=ze", headers=admin)
    assert found.json()["data"] == {"enabled": False, "people": []}
    added = await db_client.post(
        "/api/v1/people", json=new_person("typed@rite.digital", "Typed Name"), headers=admin
    )
    assert added.status_code == 201, added.text
    assert added.json()["data"]["person"]["name"] == "Typed Name"
