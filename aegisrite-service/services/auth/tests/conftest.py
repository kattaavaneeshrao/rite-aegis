"""Fixtures: the app wired to a fake Microsoft (httpx MockTransport), an in-memory store and fixed settings."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from aegis_auth.app import create_app
from aegis_auth.config import Settings
from aegis_auth.graph import GraphClient
from aegis_auth.store import Store

TENANT = "11111111-1111-1111-1111-111111111111"
CLIENT = "22222222-2222-2222-2222-222222222222"
USER_ID = "33333333-3333-3333-3333-333333333333"
PNG = b"\x89PNG\r\n\x1a\n" + b"fake-photo-bytes"


def make_token(**claims: Any) -> str:
    """A token shaped like an Entra access token (Graph, not us, is the authority on whether it is valid)."""

    def part(d: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()

    body = {"tid": TENANT, "azp": CLIENT, **claims}
    return f"{part({'alg': 'RS256'})}.{part(body)}.sig"


class FakeMicrosoft:
    """Answers the handful of Microsoft calls the service makes. Tests change the attributes to change the answers."""

    def __init__(self) -> None:
        self.me_status = 200
        self.me = {
            "id": USER_ID,
            "displayName": "Asha Rao",
            "mail": "Asha.Rao@rite.digital",
            "userPrincipalName": "asha.rao@rite.digital",
        }
        self.directory_status = 200
        self.directory: dict[str, Any] = {
            "id": USER_ID, "displayName": "Asha Rao", "mail": "asha.rao@rite.digital", "accountEnabled": True,
            "jobTitle": "Site Reliability Engineer", "department": "Platform", "officeLocation": "Hyderabad",
            "mobilePhone": "+91 90000 00000", "employeeId": "RD-1042", "givenName": "Asha", "surname": "Rao",
            "companyName": "Rite Digital", "city": "Hyderabad", "country": "India", "businessPhones": ["+91 40 0000 0000"],
            "employeeType": "Employee",
        }  # fmt: skip
        self.wide_refused = False
        self.manager: dict[str, Any] | None = {"displayName": "Ravi Kumar", "mail": "ravi.kumar@rite.digital"}
        self.photo: bytes | None = PNG
        self.token_status = 200
        self.token_calls = 0
        self.photo_calls = 0
        self.down = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("no route")
        url = request.url
        path = url.path
        if path.endswith("/oauth2/v2.0/token"):
            self.token_calls += 1
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "invalid_client"})
            return httpx.Response(200, json={"access_token": "app-token", "expires_in": 3600})
        if path.endswith("/me"):
            return httpx.Response(self.me_status, json=self.me if self.me_status == 200 else {"error": {}})
        if path.endswith("/manager"):
            if self.manager is None:
                return httpx.Response(404, json={})
            return httpx.Response(200, json=self.manager)
        if path.endswith("/photo/$value"):
            self.photo_calls += 1
            if self.photo is None:
                return httpx.Response(404, json={})
            return httpx.Response(200, content=self.photo, headers={"content-type": "image/png"})
        if "/users/" in path:
            if self.wide_refused and "givenName" in url.params.get("$select", ""):
                return httpx.Response(403, json={"error": {}})
            if self.directory_status != 200:
                return httpx.Response(self.directory_status, json={})
            return httpx.Response(200, json=self.directory)
        return httpx.Response(404)


@pytest.fixture
def ms() -> FakeMicrosoft:
    return FakeMicrosoft()


@pytest.fixture
def settings() -> Settings:
    return Settings(
        _env_file=None,
        azure_tenant_id=TENANT,
        azure_client_id=CLIENT,
        azure_client_secret=SecretStr("not-a-real-secret"),
        allowed_domain="rite.digital",
        admin_emails="admin@rite.digital",
        operator_emails="ops@rite.digital, both@rite.digital",
        codeowner_emails="owner@rite.digital;both@rite.digital",
        default_role="Operator",
        jwt_secret=SecretStr("test-secret-at-least-16-characters"),
        database_path=":memory:",  # type: ignore[arg-type]
        trust_proxy_headers=True,
    )


@pytest.fixture
def make_client(ms: FakeMicrosoft, settings: Settings) -> Callable[..., TestClient]:
    def build(s: Settings | None = None, store: Store | None = None) -> TestClient:
        cfg = s or settings
        graph = GraphClient(cfg, httpx.Client(transport=httpx.MockTransport(ms.handler)))
        return TestClient(create_app(cfg, graph, store or Store(":memory:")), base_url="http://console.test")

    return build


@pytest.fixture
def client(make_client: Callable[..., TestClient]) -> TestClient:
    return make_client()
