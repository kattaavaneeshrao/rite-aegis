"""Cost and usage per incident: the gateway records each call that reached a model
(app.ai.usage), and GET /incidents/{id}/usage and /ai-models/usage/monthly read it back.

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.gateway import LLMGateway, Message
from app.ai.providers import ProviderReply, ProviderRequest
from app.ai.usage import incident_usage, sink_for
from app.models.llm_call import LlmCall
from app.settings.model import ModelConfig
from tests.helpers import auth_headers
from tests.incident_helpers import raise_incident

pytestmark = pytest.mark.usefixtures("seeded_catalog")

SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}


class CountingProvider:
    name = "openai"

    async def complete(self, request: ProviderRequest) -> ProviderReply:
        return ProviderReply(
            text='{"ok": true}', model="qwen3.6", input_tokens=120, output_tokens=30
        )


def gateway(agent_key: str, factory: async_sessionmaker[AsyncSession]) -> LLMGateway:
    config = ModelConfig(
        provider="openai",
        base_url="https://m.example.com/v1",
        model="qwen3.6",
        api_key=None,
        timeout_seconds=20,
        answer_timeout_seconds=40,
        max_input_chars=24_000,
        breaker_failures=3,
        breaker_seconds=30,
    )
    return LLMGateway(
        config,
        provider=CountingProvider(),
        agent_key=agent_key,
        usage_sink=sink_for(factory),
        provider_label="vLLM",
    )


async def ask(llm: LLMGateway) -> None:
    result = await llm.complete_structured("t.task", [Message.user("hi")], SCHEMA, 5)
    assert not hasattr(result, "reason")


async def rows(factory: async_sessionmaker[AsyncSession]) -> list[LlmCall]:
    async with factory() as session:
        return list((await session.scalars(select(LlmCall).order_by(LlmCall.created_at))).all())


async def test_a_call_is_recorded_against_the_incident_and_its_app(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    incident_id, _ = await raise_incident(session_factory)
    with incident_usage(uuid.UUID(incident_id)):
        await ask(gateway("planning", session_factory))
    await ask(gateway("detect", session_factory))  # outside any incident

    first, second = await rows(session_factory)
    assert (first.agent_key, str(first.incident_id), first.product) == (
        "planning",
        incident_id,
        "RITESYNC",
    )
    assert (first.provider, first.model, first.input_tokens, first.output_tokens) == (
        "vLLM",
        "qwen3.6",
        120,
        30,
    )
    assert (second.agent_key, second.incident_id, second.product) == ("detect", None, None)


async def test_a_gateway_without_an_agent_records_nothing(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    llm = gateway("planning", session_factory)
    llm.agent_key = None
    await ask(llm)
    assert await rows(session_factory) == []


async def test_the_usage_endpoint_sums_per_agent(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    admin = await auth_headers(db_client, "Admin")
    incident_id, _ = await raise_incident(session_factory)
    other_id, _ = await raise_incident(session_factory, entity="OTHER", event_id="evt-other")
    with incident_usage(uuid.UUID(incident_id)):
        await ask(gateway("planning", session_factory))
        await ask(gateway("planning", session_factory))
        await ask(gateway("sdlc_coder", session_factory))
    with incident_usage(uuid.UUID(other_id)):
        await ask(gateway("planning", session_factory))

    response = await db_client.get(f"/api/v1/incidents/{incident_id}/usage", headers=admin)
    assert response.status_code == 200, response.text
    data: dict[str, Any] = response.json()["data"]
    assert (data["calls"], data["input_tokens"], data["output_tokens"]) == (3, 360, 90)
    assert data["estimated_cost_usd"] is None
    by_agent = {a["agent_key"]: a for a in data["agents"]}
    assert set(by_agent) == {"planning", "sdlc_coder"}
    planning = by_agent["planning"]
    assert (planning["calls"], planning["input_tokens"], planning["output_tokens"]) == (2, 240, 60)
    assert planning["models"] == ["vLLM qwen3.6"]
    assert planning["agent_name"] and planning["total_ms"] >= 0

    none = await db_client.get(f"/api/v1/incidents/{uuid.uuid4()}/usage", headers=admin)
    assert none.status_code == 404


async def test_a_call_that_reported_no_tokens_shows_them_as_unknown(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    admin = await auth_headers(db_client, "Admin")
    incident_id, _ = await raise_incident(session_factory)
    async with session_factory() as session:
        session.add(
            LlmCall(
                agent_key="verify",
                incident_id=uuid.UUID(incident_id),
                product="RITESYNC",
                latency_ms=40,
            )
        )
        await session.commit()
    data = (await db_client.get(f"/api/v1/incidents/{incident_id}/usage", headers=admin)).json()[
        "data"
    ]
    assert data["calls"] == 1 and data["input_tokens"] is None
    assert data["agents"][0]["output_tokens"] is None


async def test_the_monthly_total_is_per_app_and_this_month_only(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    admin = await auth_headers(db_client, "Admin")
    incident_id, _ = await raise_incident(session_factory)
    with incident_usage(uuid.UUID(incident_id)):
        await ask(gateway("planning", session_factory))
    await ask(gateway("detect", session_factory))  # no app: left out
    async with session_factory() as session:
        session.add(
            LlmCall(
                agent_key="planning",
                product="RITESYNC",
                input_tokens=999,
                output_tokens=1,
                created_at=datetime(2020, 1, 5, tzinfo=UTC),
            )
        )
        await session.commit()
    response = await db_client.get("/api/v1/ai-models/usage/monthly", headers=admin)
    assert response.status_code == 200, response.text
    apps = response.json()["data"]["apps"]
    assert apps == [{"product": "RITESYNC", "calls": 1, "input_tokens": 120, "output_tokens": 30}]
