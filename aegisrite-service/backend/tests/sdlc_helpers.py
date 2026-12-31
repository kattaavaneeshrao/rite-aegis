"""Builders and fixtures for the SDLC endpoint tests: a signing key standing in for the service, a
client that signs each request, the model gateway behind a stub, and the four agents' rows.

Fixtures are imported by the test files (`# noqa: F401`), as the other helper modules do.
"""

import asyncio
import hashlib
import hmac
import json
import time
import uuid
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey as SigningKey
from httpx import ASGITransport, AsyncClient, Response
from redis.asyncio import Redis
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai import LLMGateway
from app.ai.providers import ProviderReply, ProviderRequest, StubProvider
from app.api.deps import get_db
from app.api.v1.sdlc import get_agent_rate_limiter, get_sdlc_gateways
from app.main import app
from app.models.agent import Agent, AgentControl, AgentRun
from app.sdlc.auth import RedisReplayStore, get_jwks_source, get_replay_store
from app.sdlc.jws import b64url_encode, body_hash
from app.sdlc.limits import AgentRateLimiter
from app.sdlc.schemas import LLM_AGENTS
from app.settings.model import ModelConfig

ISSUER = "aegis-sdlc"
AUDIENCE = "aegis"
KID = "sdlc-test-1"
GENERATED = object()  # a claim the builder fills in itself
ABSENT = object()  # a claim or header field left out


def _segment(value: dict[str, Any]) -> str:
    return b64url_encode(json.dumps(value, separators=(",", ":"), sort_keys=True).encode())


@dataclass
class Signing:
    """A key pair standing in for the SDLC service, with its published key set."""

    key: SigningKey = field(default_factory=SigningKey.generate)
    kid: str = KID

    @property
    def public_raw(self) -> bytes:
        return self.key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
        )

    def jwks(self) -> dict[str, Any]:
        return {
            "keys": [
                {
                    "kty": "OKP",
                    "crv": "Ed25519",
                    "x": b64url_encode(self.public_raw),
                    "kid": self.kid,
                    "alg": "EdDSA",
                    "use": "sig",
                }
            ]
        }

    def token(
        self,
        body: bytes = b"",
        *,
        claims: dict[str, Any] | None = None,
        header: dict[str, Any] | None = None,
        now: float | None = None,
        key: SigningKey | None = None,
    ) -> str:
        """A token for `body`. `claims` and `header` override the good ones; a value of `ABSENT`
        removes the field."""
        issued = int(time.time() if now is None else now)
        good_claims: dict[str, Any] = {
            "iss": ISSUER,
            "aud": AUDIENCE,
            "iat": issued,
            "exp": issued + 60,
            "jti": uuid.uuid4().hex,
            "bh": body_hash(body),
        }
        good_header: dict[str, Any] = {"alg": "EdDSA", "typ": "JWT", "kid": self.kid}
        merged_claims = {k: v for k, v in (good_claims | (claims or {})).items() if v is not ABSENT}
        merged_header = {k: v for k, v in (good_header | (header or {})).items() if v is not ABSENT}
        signing_input = f"{_segment(merged_header)}.{_segment(merged_claims)}"
        signature = (key or self.key).sign(signing_input.encode("ascii"))
        return f"{signing_input}.{b64url_encode(signature)}"

    def hmac_token(self, body: bytes = b"", *, secret: bytes | None = None) -> str:
        """The classic downgrade: HS256, MACed with the public key as the secret."""
        issued = int(time.time())
        claims = {
            "iss": ISSUER,
            "aud": AUDIENCE,
            "iat": issued,
            "exp": issued + 60,
            "jti": uuid.uuid4().hex,
            "bh": body_hash(body),
        }
        signing_input = (
            f"{_segment({'alg': 'HS256', 'typ': 'JWT', 'kid': self.kid})}.{_segment(claims)}"
        )
        mac = hmac.new(secret or self.public_raw, signing_input.encode(), hashlib.sha256).digest()
        return f"{signing_input}.{b64url_encode(mac)}"

    def unsigned_token(self, body: bytes = b"") -> str:
        issued = int(time.time())
        claims = {
            "iss": ISSUER,
            "aud": AUDIENCE,
            "iat": issued,
            "exp": issued + 60,
            "jti": uuid.uuid4().hex,
            "bh": body_hash(body),
        }
        return f"{_segment({'alg': 'none', 'typ': 'JWT', 'kid': self.kid})}.{_segment(claims)}."


class StaticJwksSource:
    """The service's key set, as a fixed document; counts how often it was asked for a fresh one."""

    def __init__(self, document: dict[str, Any]) -> None:
        self.document = document
        self.refreshes = 0
        self.fail = False

    async def get(self, *, refresh: bool = False) -> dict[str, Any]:
        from app.sdlc.jwks import JwksUnavailableError

        if self.fail:
            raise JwksUnavailableError("down")
        self.refreshes += int(refresh)
        return self.document


class BrokenReplayStore:
    async def claim(self, jti: str, ttl_seconds: int) -> bool:
        from app.sdlc.auth import StoreUnavailableError

        raise StoreUnavailableError("ConnectionError")


class FakeGateways:
    """The gateway each agent's model is reached through: a stub that records what it was sent."""

    def __init__(self) -> None:
        self.stubs: dict[str, StubProvider] = {}
        self.gateways: dict[str, LLMGateway] = {}
        for agent in LLM_AGENTS:
            self.use(agent, StubProvider())

    def use(
        self,
        agent: str,
        provider: Any,
        *,
        cap: int = 24_000,
        provider_kind: str = "stub",
        breaker_failures: int = 3,
    ) -> None:
        config = ModelConfig(
            provider=provider_kind,  # type: ignore[arg-type]
            base_url="",
            model="stub",
            api_key=None,
            timeout_seconds=5,
            answer_timeout_seconds=5,
            max_input_chars=cap,
            breaker_failures=breaker_failures,
            breaker_seconds=45,
            name=f"Test model for {agent}",
            unavailable="No AI model is linked" if provider_kind == "none" else "",
        )
        if isinstance(provider, StubProvider):
            self.stubs[agent] = provider
        self.gateways[agent] = LLMGateway(config, provider=provider)

    async def for_sdlc_agent(self, agent_key: str) -> LLMGateway:
        return self.gateways[agent_key]

    async def for_agent(self, agent_key: str) -> LLMGateway:
        # like `ModelGateways`: an SDLC agent's model is never served to in-process code
        raise ValueError(f"{agent_key} runs in the SDLC Service: use for_sdlc_agent")

    def sent(self, agent: str) -> str:
        """Everything the agent's model was sent, as one text."""
        return "\n".join(
            m["content"] for request in self.stubs[agent].requests for m in request.messages
        )


class FailingProvider:
    """A model server that cannot be reached."""

    name = "stub"

    async def complete(self, request: ProviderRequest) -> ProviderReply:
        raise httpx.ConnectError("refused")


class TimingOutProvider:
    name = "stub"

    async def complete(self, request: ProviderRequest) -> ProviderReply:
        raise httpx.ReadTimeout("slow")


class SdlcClient:
    """Calls Aegis as the SDLC service: every request is signed unless told otherwise."""

    def __init__(self, http: AsyncClient, signing: Signing) -> None:
        self.http = http
        self.signing = signing

    async def call(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        raw: bytes | None = None,
        token: str | None = None,
        headers: dict[str, str] | None = None,
        sign: bool = True,
    ) -> Response:
        body = (
            raw
            if raw is not None
            else (b"" if json_body is None else json.dumps(json_body).encode())
        )
        sent = dict(headers or {})
        if json_body is not None or raw is not None:
            sent.setdefault("content-type", "application/json")
        if sign:
            sent["authorization"] = f"Bearer {token or self.signing.token(body)}"
        return await self.http.request(method, path, content=body or None, headers=sent)

    async def complete(self, agent: str, body: dict[str, Any], **kwargs: Any) -> Response:
        return await self.call(
            "POST", f"/api/v1/internal/llm/{agent}/complete", json_body=body, **kwargs
        )

    async def context(self, incident_ref: str, **kwargs: Any) -> Response:
        return await self.call("GET", f"/api/v1/sdlc/work-context/{incident_ref}", **kwargs)


def llm_body(**changes: Any) -> dict[str, Any]:
    """A good model call: one instruction, one data part, text asked for."""
    body: dict[str, Any] = {
        "messages": [
            {"role": "system", "content": "You plan code changes. Answer with one action."},
            {"role": "user", "content": "Plan the change.", "label": None},
            {"role": "user", "content": "def f():\n    return 1\n", "label": "file src/app.py"},
        ],
        "timeout_seconds": 20,
    }
    return body | changes


ACTION_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["read_file", "finish"]},
        "path": {"type": "string"},
    },
    "required": ["action"],
    "additionalProperties": False,
}


@pytest.fixture
def signing() -> Signing:
    return Signing()


@pytest.fixture
def jwks_source(signing: Signing) -> StaticJwksSource:
    return StaticJwksSource(signing.jwks())


@pytest.fixture
def gateways() -> FakeGateways:
    return FakeGateways()


@pytest.fixture
async def sdlc_agents(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[dict[str, uuid.UUID], None]:
    """The four SDLC agents' registry rows (another branch adds them to the registry; here only
    the tests do), removed again with their runs."""
    created: dict[str, uuid.UUID] = {}
    async with session_factory() as session:
        for key in LLM_AGENTS:
            row = (
                await session.execute(select(Agent).where(Agent.key == key))
            ).scalar_one_or_none()
            if row is None:
                row = Agent(
                    key=key,
                    name=key.replace("_", " ").title(),
                    identity=f"agent:{key}",
                    kind="internal",
                    autonomy_max="L0",
                    deployed=True,
                    description="test",
                    triggered_by="the SDLC service",
                    tools=[],
                    guardrails=[],
                )
                session.add(row)
                await session.flush()
                created[key] = row.id
        await session.commit()
        ids: dict[str, uuid.UUID] = {}
        for k in LLM_AGENTS:
            row = (await session.execute(select(Agent).where(Agent.key == k))).scalar_one()
            ids[k] = row.id
    yield ids
    async with session_factory() as session:
        agent_ids = list(ids.values())
        await session.execute(delete(AgentRun).where(AgentRun.agent_id.in_(agent_ids)))
        await session.execute(delete(AgentControl).where(AgentControl.agent_id.in_(agent_ids)))
        for created_key in created:
            await session.execute(delete(Agent).where(Agent.key == created_key))
        await session.commit()


@pytest.fixture
async def sdlc(
    db_client: AsyncClient,
    redis_client: Redis,
    signing: Signing,
    jwks_source: StaticJwksSource,
    gateways: FakeGateways,
) -> AsyncGenerator[SdlcClient, None]:
    """A client for the SDLC endpoints: keys, Redis, models and the limit are the test's own."""
    app.dependency_overrides[get_jwks_source] = lambda: jwks_source
    app.dependency_overrides[get_replay_store] = lambda: RedisReplayStore(redis_client)
    app.dependency_overrides[get_sdlc_gateways] = lambda: gateways
    app.dependency_overrides[get_agent_rate_limiter] = lambda: AgentRateLimiter(redis_client, 1000)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            yield SdlcClient(http, signing)
    finally:
        for dependency in (
            get_jwks_source,
            get_replay_store,
            get_sdlc_gateways,
            get_agent_rate_limiter,
        ):
            app.dependency_overrides.pop(dependency, None)
        app.dependency_overrides.pop(get_db, None)


def limiter(redis_client: Redis, per_minute: int, clock: Callable[[], float] = time.time) -> None:
    """Set the calls-per-minute limit for the rest of the test."""
    app.dependency_overrides[get_agent_rate_limiter] = lambda: AgentRateLimiter(
        redis_client, per_minute, clock
    )


async def pause(
    session_factory: async_sessionmaker[AsyncSession],
    agent_id: uuid.UUID,
    *,
    product_id: uuid.UUID | None = None,
    environment_id: uuid.UUID | None = None,
) -> None:
    async with session_factory() as session:
        session.add(
            AgentControl(
                id=uuid.uuid4(),
                agent_id=agent_id,
                product_id=product_id,
                environment_id=environment_id,
                paused=True,
                forced_shadow=False,
                allow_list=[],
                limits={},
                updated_by="tests",
            )
        )
        await session.commit()


async def settle() -> None:
    """Let tasks that were started run."""
    await asyncio.sleep(0)
