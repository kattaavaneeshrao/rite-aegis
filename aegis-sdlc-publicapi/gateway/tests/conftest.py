"""Shared fixtures: three key pairs (Aegis, SDLC service, gateway), their JWKS behind respx, fake Redis."""

import hashlib
import json
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import fakeredis.aioredis
import httpx
import pytest
import respx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI

from sdlc_public_api.app import create_app
from sdlc_public_api.jws import make_token
from sdlc_public_api.keys import LocalKeySigner, public_jwks
from sdlc_public_api.settings import Settings

AEGIS_BASE = "https://aegis.test"
AEGIS_JWKS = "https://aegis.test/.well-known/jwks.json"
AEGIS_EVENTS = "https://aegis.test/api/v1/sdlc/events"
SDLC_BASE = "https://sdlc.test"
SDLC_JWKS = "https://sdlc.test/.well-known/jwks.json"
GATEWAY_ID = "public-api"
AEGIS_ID = "aegis"
SDLC_ID = "aegis-sdlc"


def work_item(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "incident_id": "INC-1",
        "diagnosis_id": "D-1",
        "plan_id": "P-1",
        "approval_id": "APR-1",
        "approver": "alice@example.com",
        "requester": "bob@example.com",
        "repository": {"host": "github", "owner": "Acme", "name": "Shop"},
        "base_branch": "main",
        "environment": "PROD",
        "acceptance_check": "The fault is fixed when rule R1 no longer fires.",
    }
    body.update(overrides)
    return body


def approval_envelope(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "approval_id": "APR-1",
        "incident_id": "INC-1",
        "approver": "alice@example.com",
        "requester": "bob@example.com",
        "recorded_in_ledger": True,
        # what was approved: the same facts as `work_item()`
        "repository": {"host": "github", "owner": "Acme", "name": "Shop"},
        "base_branch": "main",
        "plan_id": "P-1",
        "diagnosis_id": "D-1",
        "environment": "PROD",
        "acceptance_check_sha256": hashlib.sha256(work_item()["acceptance_check"].encode()).hexdigest(),
    }
    data.update(overrides)
    return {"success": True, "data": data}


@dataclass
class Env:
    """Everything a test needs to talk to the gateway."""

    client: httpx.AsyncClient
    app: FastAPI
    router: respx.MockRouter
    redis: fakeredis.aioredis.FakeRedis
    settings: Settings
    aegis: LocalKeySigner
    sdlc: LocalKeySigner
    gateway: LocalKeySigner

    def aegis_headers(self, body: bytes = b"", *, extra: dict[str, str] | None = None) -> dict[str, str]:
        token, _ = make_token(self.aegis, iss=AEGIS_ID, aud=GATEWAY_ID, body=body)
        return {"Authorization": f"Bearer {token}", **(extra or {})}

    def sdlc_headers(
        self, body: bytes = b"", *, jti: str | None = None, extra: dict[str, str] | None = None
    ) -> dict[str, str]:
        token, _ = make_token(self.sdlc, iss=SDLC_ID, aud=GATEWAY_ID, body=body, jti=jti)
        return {"Authorization": f"Bearer {token}", **(extra or {})}


@pytest.fixture
def repositories_file(tmp_path: Path) -> Path:
    path = tmp_path / "repositories.json"
    path.write_text(json.dumps({AEGIS_ID: ["github.com/acme/shop"]}), encoding="utf-8")
    return path


@pytest.fixture
def router() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as mock:
        yield mock


@pytest.fixture
async def env(router: respx.MockRouter, repositories_file: Path, tmp_path: Path) -> AsyncIterator[Env]:
    aegis = LocalKeySigner(Ed25519PrivateKey.generate(), "aegis-1")
    sdlc = LocalKeySigner(Ed25519PrivateKey.generate(), "sdlc-1")
    gateway = LocalKeySigner(Ed25519PrivateKey.generate(), "public-api-1")
    router.get(AEGIS_JWKS).mock(return_value=httpx.Response(200, json=public_jwks(aegis)))
    router.get(SDLC_JWKS).mock(return_value=httpx.Response(200, json=public_jwks(sdlc)))
    settings = Settings(
        service_id=GATEWAY_ID,
        signing_key_file=tmp_path / "unused.pem",
        aegis_base_url=AEGIS_BASE,
        aegis_jwks_url=AEGIS_JWKS,
        aegis_client_id=AEGIS_ID,
        aegis_events_url=AEGIS_EVENTS,
        sdlc_base_url=SDLC_BASE,
        sdlc_jwks_url=SDLC_JWKS,
        sdlc_service_id=SDLC_ID,
        repositories_file=repositories_file,
        daily_pr_limit=2,
    )
    redis = fakeredis.aioredis.FakeRedis()
    upstream = httpx.AsyncClient()
    app = create_app(settings, http=upstream, redis=redis, signer=gateway)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway.test") as client:
        yield Env(client, app, router, redis, settings, aegis, sdlc, gateway)
    await upstream.aclose()
    await redis.aclose()
