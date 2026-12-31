import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient

from app.core.config import settings
from app.core.redaction import REDACTED_PLACEHOLDER, redact_sensitive_data
from tests.events import generate_f01_event
from tests.fake_secrets import fake_api_key
from tests.helpers import auth_headers


async def test_health_check_endpoint(client: AsyncClient) -> None:
    resp = await client.get("/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "healthy"
    assert "Aegis" in data["service"]


def test_sensitive_data_redaction() -> None:
    raw_payload = {
        "user": "alice",
        "password": "super_secret_password",
        "api_key": fake_api_key(),
        "nested": {
            "token": "bearer xyz",
            "safe_field": 42,
        },
        "items": [
            {"secret_value": "hide_me"},
            {"public_value": "show_me"},
        ],
    }

    sanitized = redact_sensitive_data(raw_payload)

    assert sanitized["user"] == "alice"
    assert sanitized["password"] == REDACTED_PLACEHOLDER
    assert sanitized["api_key"] == REDACTED_PLACEHOLDER
    assert sanitized["nested"]["token"] == REDACTED_PLACEHOLDER
    assert sanitized["nested"]["safe_field"] == 42
    assert sanitized["items"][0]["secret_value"] == REDACTED_PLACEHOLDER
    assert sanitized["items"][1]["public_value"] == "show_me"


@pytest.mark.parametrize(
    ("raw", "redacted"),
    [
        ("ERROR login failed password=hunter2 for user x", "password=[REDACTED] for user x"),
        ("pwd: 's3cr3t' retrying", "pwd: [REDACTED] retrying"),
        ("api_key=AKIA123;region=eu", "api_key=[REDACTED];region=eu"),
        ("dsn postgresql://aegis:topsecret@db:5432/aegis", "postgresql://aegis:[REDACTED]@db"),
        ("Authorization header: Bearer eyJhbGciOi.x.y", "Bearer [REDACTED]"),
        # Review of 16 Oct: names past the keyword, @ in a password, cookies, URL-encoded
        ("SECRET_KEY=hunter2 boot", "SECRET_KEY=[REDACTED] boot"),
        ("secretKey: s3cr3t ok", "secretKey: [REDACTED] ok"),
        ("dsn postgresql://aegis:top@secret@db:5432/aegis", "postgresql://aegis:[REDACTED]@db"),
        ("Cookie: JSESSIONID=AKIA123abcdef", "Cookie: [REDACTED]"),
        ("body=password%3Dhunter2", "password%3D[REDACTED]"),
    ],
)
def test_secrets_inside_log_lines_are_redacted(raw: str, redacted: str) -> None:
    pack = redact_sensitive_data({"evidence_logs": [raw]})
    assert redacted in pack["evidence_logs"][0]
    assert not any(
        secret in pack["evidence_logs"][0]
        for secret in ("hunter2", "s3cr3t", "AKIA123", "topsecret", "top@secret", "eyJhbGciOi")
    )


def test_a_long_dotted_line_is_redacted_in_linear_time() -> None:
    import time

    started = time.perf_counter()
    redact_sensitive_data({"evidence_logs": ["a." * 50_000]})
    assert time.perf_counter() - started < 1.0


def test_ordinary_text_is_left_alone() -> None:
    line = "WARN [Worker-4] Timeout waiting for lock on table STG_O2C_ORDERS"
    assert redact_sensitive_data(line) == line


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/v1/incidents"),
        ("POST", "/api/v1/incidents/events"),
        ("GET", "/api/v1/audit/blocks"),
        ("GET", "/api/v1/audit/verify"),
        ("GET", "/api/v1/products"),
    ],
)
async def test_routes_require_sign_in(client: AsyncClient, method: str, path: str) -> None:
    resp = await client.request(method, path, json={})
    assert resp.status_code == 401
    data = resp.json()
    assert data["success"] is False
    assert data["error"]["code"] == "MISSING_CREDENTIALS"


async def test_audit_ledger_has_no_public_append(client: AsyncClient) -> None:
    headers = await auth_headers(client, "Admin")
    resp = await client.post(
        "/api/v1/audit/append",
        json={"event_type": "ACTION_APPROVED", "payload": {}},
        headers=headers,
    )
    assert resp.status_code == 404


async def test_code_owner_cannot_raise_incidents(client: AsyncClient) -> None:
    headers = await auth_headers(client, "CodeOwner")
    resp = await client.post(
        "/api/v1/incidents/events",
        json=generate_f01_event().model_dump(mode="json"),
        headers=headers,
    )
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "INSUFFICIENT_PERMISSIONS"


async def test_mock_sign_in_and_bearer_tokens_are_gone(client: AsyncClient) -> None:
    """Only a console session from a password or Microsoft sign-in lets anyone in (A-02)."""
    for path in ("/api/v1/auth/dev-token", "/api/v1/auth/dev-login"):
        resp = await client.post(path, json={"user_email": "x@aegis.test", "role": "Admin"})
        assert resp.status_code in (404, 405)
    resp = await client.get("/api/v1/incidents", headers={"Authorization": "Bearer anything"})
    assert (resp.status_code, resp.json()["error"]["code"]) == (401, "MISSING_CREDENTIALS")


async def test_auth_config_is_public(client: AsyncClient) -> None:
    resp = await client.get("/api/v1/auth/config")
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["methods"] == list(settings.sign_in_methods)
    assert data["password_min_length"] == settings.password_min_length
    assert {"Admin", "Operator", "OnCall", "SecOps", "CodeOwner"} == set(data["roles"])


@pytest.mark.parametrize(
    ("role", "path"),
    [
        ("CodeOwner", "/api/v1/killswitch:activate"),
        ("Operator", "/api/v1/killswitch:release"),
        ("SecOps", "/api/v1/agents/remediation:resume"),
    ],
)
async def test_governance_commands_check_roles(client: AsyncClient, role: str, path: str) -> None:
    headers = await auth_headers(client, role)
    resp = await client.post(path, json={"reason": "testing roles"}, headers=headers)
    assert (resp.status_code, resp.json()["error"]["code"]) == (403, "INSUFFICIENT_PERMISSIONS")


async def test_releasing_the_kill_switch_needs_a_recent_sign_in(client: AsyncClient) -> None:
    stale = await auth_headers(client, "Admin", auth_time=datetime.now(UTC) - timedelta(hours=1))
    resp = await client.post(
        "/api/v1/killswitch:release", json={"reason": "all clear"}, headers=stale
    )
    assert (resp.status_code, resp.json()["error"]["code"]) == (401, "STEP_UP_REQUIRED")


async def test_approving_needs_a_role_approval_roles_names(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """G29: every role approves for now; narrowing it is APPROVAL_ROLES."""
    from app.core.config import settings

    monkeypatch.setattr(settings, "approval_roles", "Admin,Operator,OnCall")
    headers = await auth_headers(client, "SecOps")
    resp = await client.post(
        f"/api/v1/approvals/{uuid.uuid4()}:approve", json={"reason": "looks fine"}, headers=headers
    )
    assert (resp.status_code, resp.json()["error"]["code"]) == (403, "INSUFFICIENT_PERMISSIONS")


async def test_someone_signed_in_with_microsoft_is_not_asked_to_confirm_while_the_session_lives(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "step_up_for_sso", False)  # the default is on
    old = datetime.now(UTC) - timedelta(hours=1)
    sso = await auth_headers(client, "Admin", auth_time=old, provider="entra")
    released = await client.post(
        "/api/v1/killswitch:release", json={"reason": "all clear"}, headers=sso
    )
    assert released.status_code != 401, released.text  # not STEP_UP_REQUIRED

    # a password sign-in that old is still asked
    password = await auth_headers(client, "Admin", auth_time=old, email="pw@aegis.test")
    asked = await client.post(
        "/api/v1/killswitch:release", json={"reason": "all clear"}, headers=password
    )
    assert (asked.status_code, asked.json()["error"]["code"]) == (401, "STEP_UP_REQUIRED")

    # unless the deployment wants Microsoft sign-ins asked too (the default)
    monkeypatch.setattr(settings, "step_up_for_sso", True)
    again = await client.post(
        "/api/v1/killswitch:release", json={"reason": "all clear"}, headers=sso
    )
    assert (again.status_code, again.json()["error"]["code"]) == (401, "STEP_UP_REQUIRED")
