from __future__ import annotations

import logging
from collections.abc import Callable

from fastapi.testclient import TestClient

from aegis_auth.config import Settings
from aegis_auth.store import Store
from tests.conftest import CLIENT, PNG, TENANT, FakeMicrosoft, make_token

JSON = {"Content-Type": "application/json"}


def sign_in(client: TestClient, token: str | None = None, **headers: str):
    return client.post("/auth/microsoft", json={"access_token": token or make_token()}, headers={**JSON, **headers})


def bearer(login) -> dict[str, str]:
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


# ---------------------------------------------------------------- config


def test_config_says_unconfigured_when_the_registration_is_missing(make_client: Callable[..., TestClient]) -> None:
    c = make_client(Settings(_env_file=None, database_path=":memory:"))  # type: ignore[arg-type]
    assert c.get("/auth/config").json() == {"mode": "unconfigured"}
    assert c.post("/auth/microsoft", json={"access_token": "x"}).status_code == 503


def test_config_gives_the_browser_what_msal_needs_and_never_a_secret(client: TestClient) -> None:
    r = client.get("/auth/config")
    body = r.json()
    assert body["mode"] == "microsoft" and body["client_id"] == CLIENT and body["tenant_id"] == TENANT
    assert body["authority"].endswith(f"/{TENANT}") and body["scopes"] == ["User.Read"]
    assert "not-a-real-secret" not in r.text and "test-secret-at-least" not in r.text


# ---------------------------------------------------------------- the happy path


def test_sign_in_returns_the_aegis_token_response_and_the_profile(client: TestClient) -> None:
    r = sign_in(client)
    assert r.status_code == 200, r.text
    b = r.json()
    # the backend's TokenResponse
    assert b["token_type"] == "bearer" and b["expires_in_minutes"] == 60
    assert b["user_email"] == "asha.rao@rite.digital" and b["roles"] == ["Operator"] and b["access_token"]
    p = b["profile"]
    assert p["name"] == "Asha Rao" and p["job_title"] == "Site Reliability Engineer" and p["department"] == "Platform"
    assert p["office_location"] == "Hyderabad" and p["employee_id"] == "RD-1042" and p["has_photo"] is True
    assert p["manager"] == {"name": "Ravi Kumar", "email": "ravi.kumar@rite.digital"}
    assert (
        "set-cookie" not in r.headers
    )  # bearer tokens only: nothing to steal from a cookie jar, nothing to forge cross-site


def test_roles_come_from_the_lists_and_a_person_can_hold_several(client: TestClient, ms: FakeMicrosoft) -> None:
    for mail, roles in (
        ("Admin@rite.digital", ["Admin"]),
        ("ops@rite.digital", ["Operator"]),
        ("owner@rite.digital", ["CodeOwner"]),
        ("both@rite.digital", ["Operator", "CodeOwner"]),
        ("someone@rite.digital", ["Operator"]),  # the default role
    ):
        ms.me = {**ms.me, "mail": mail}
        assert sign_in(client).json()["roles"] == roles, mail


def test_me_needs_the_token_and_returns_the_profile(client: TestClient) -> None:
    assert client.get("/auth/me").status_code == 401
    assert client.get("/auth/me", headers={"Authorization": "Bearer nonsense"}).status_code == 401
    login = sign_in(client)
    me = client.get("/auth/me", headers=bearer(login))
    assert me.status_code == 200 and me.json()["name"] == "Asha Rao" and me.json()["roles"] == ["Operator"]


def test_a_wider_profile_refused_by_microsoft_falls_back_to_the_core_fields(
    client: TestClient, ms: FakeMicrosoft
) -> None:
    ms.wide_refused = True
    r = sign_in(client)
    assert r.status_code == 200 and r.json()["profile"]["job_title"] == "Site Reliability Engineer"


def test_no_manager_is_just_no_manager(client: TestClient, ms: FakeMicrosoft) -> None:
    ms.manager = None
    assert sign_in(client).json()["profile"]["manager"] is None


# ---------------------------------------------------------------- photo


def test_photo_is_stored_served_and_cached(client: TestClient) -> None:
    assert client.get("/auth/photo").status_code == 401
    login = sign_in(client)
    r = client.get("/auth/photo", headers=bearer(login))
    assert r.status_code == 200 and r.content == PNG and r.headers["content-type"] == "image/png"
    assert "private" in r.headers["cache-control"]
    again = client.get("/auth/photo", headers={**bearer(login), "If-None-Match": r.headers["etag"]})
    assert again.status_code == 304


def test_a_person_without_a_photo_gets_no_photo(client: TestClient, ms: FakeMicrosoft) -> None:
    ms.photo = None
    login = sign_in(client)
    assert login.json()["profile"]["has_photo"] is False
    assert client.get("/auth/photo", headers=bearer(login)).status_code == 404


def test_the_photo_is_not_fetched_again_within_the_refresh_window(client: TestClient, ms: FakeMicrosoft) -> None:
    login = sign_in(client)
    sign_in(client)
    client.get("/auth/me", headers=bearer(login))
    assert ms.photo_calls == 1


def test_a_failed_photo_fetch_keeps_the_old_photo() -> None:
    store = Store(":memory:")
    store.upsert_user("a@rite.digital", {"object_id": "x", "display_name": "A"})
    store.set_photo("a@rite.digital", (PNG, "image/png"))
    store.set_photo("a@rite.digital", None)  # a later fetch that found nothing
    u = store.get_user("a@rite.digital")
    assert u and u["photo"] == PNG


# ---------------------------------------------------------------- refusals


def test_other_domains_are_refused_and_get_no_token(client: TestClient, ms: FakeMicrosoft) -> None:
    ms.me = {**ms.me, "mail": "x@gmail.com", "userPrincipalName": "x@gmail.com"}
    r = sign_in(client)
    assert r.status_code == 403 and "rite.digital" in r.json()["detail"] and "access_token" not in r.text


def test_a_disabled_account_is_refused(client: TestClient, ms: FakeMicrosoft) -> None:
    ms.directory = {**ms.directory, "accountEnabled": False}
    r = sign_in(client)
    assert r.status_code == 403 and "disabled" in r.json()["detail"]


def test_a_person_missing_from_the_directory_is_refused(client: TestClient, ms: FakeMicrosoft) -> None:
    ms.directory_status = 404
    assert sign_in(client).status_code == 403


def test_a_directory_record_for_another_object_is_refused(client: TestClient, ms: FakeMicrosoft) -> None:
    ms.directory = {**ms.directory, "id": "99999999-9999-9999-9999-999999999999"}
    assert sign_in(client).status_code == 403


def test_a_token_for_another_tenant_or_app_is_refused_without_asking_microsoft(
    client: TestClient, ms: FakeMicrosoft
) -> None:
    assert sign_in(client, make_token(tid="00000000-0000-0000-0000-000000000000")).status_code == 401
    assert sign_in(client, make_token(azp="00000000-0000-0000-0000-000000000000")).status_code == 401
    assert sign_in(client, "not-a-jwt").status_code == 401
    assert ms.token_calls == 0


def test_a_token_microsoft_rejects_is_refused(client: TestClient, ms: FakeMicrosoft) -> None:
    ms.me_status = 401
    assert sign_in(client).status_code == 401


def test_microsoft_being_down_is_a_retryable_503_not_a_refusal(client: TestClient, ms: FakeMicrosoft) -> None:
    ms.down = True
    r = sign_in(client)
    assert r.status_code == 503 and "try again" in r.json()["detail"].lower()


def test_a_wrong_client_secret_is_a_503_and_no_secret_is_ever_logged(
    client: TestClient, ms: FakeMicrosoft, caplog
) -> None:
    ms.token_status = 401
    with caplog.at_level(logging.DEBUG):
        r = sign_in(client)
    assert r.status_code == 503
    for secret in ("not-a-real-secret", "test-secret-at-least"):
        assert secret not in caplog.text and secret not in r.text


def test_every_attempt_is_recorded_in_the_audit(make_client: Callable[..., TestClient], ms: FakeMicrosoft) -> None:
    store = Store(":memory:")
    c = make_client(store=store)
    login = sign_in(c)
    c.post("/auth/logout", json={}, headers={**JSON, **bearer(login)})
    ms.directory = {**ms.directory, "accountEnabled": False}
    sign_in(c)
    outcomes = [(r["outcome"], r["reason"]) for r in store.sign_ins()]
    assert ("ok", None) in outcomes and ("sign-out", None) in outcomes and ("denied", "account disabled") in outcomes


# ---------------------------------------------------------------- abuse


def test_posts_must_be_json_and_same_site(client: TestClient) -> None:
    assert client.post("/auth/microsoft", data={"access_token": "x"}).status_code == 415
    assert sign_in(client, Origin="http://evil.example").status_code == 403
    assert sign_in(client, Origin="http://console.test").status_code == 200


def test_sign_in_attempts_are_rate_limited(make_client: Callable[..., TestClient], settings: Settings) -> None:
    c = make_client(settings.model_copy(update={"sign_in_limit_per_minute": 3}))
    assert [sign_in(c, "not-a-jwt").status_code for _ in range(5)] == [401, 401, 401, 429, 429]


def test_the_limit_is_per_client_address(make_client: Callable[..., TestClient], settings: Settings) -> None:
    c = make_client(settings.model_copy(update={"sign_in_limit_per_minute": 1}))
    assert sign_in(c, "x", **{"X-Forwarded-For": "10.0.0.1"}).status_code == 401
    assert sign_in(c, "x", **{"X-Forwarded-For": "10.0.0.1"}).status_code == 429
    assert sign_in(c, "x", **{"X-Forwarded-For": "10.0.0.2"}).status_code == 401
