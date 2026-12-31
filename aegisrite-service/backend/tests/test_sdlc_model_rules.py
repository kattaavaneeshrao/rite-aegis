"""The SDLC Service's four stage agents on the registry, and the two rules on their models (SDLC
Service architecture v7, "Models"; story S2 of project-management/sdlc-aegis-integration):

- only models marked fit for coding can be linked to the Planner, the QA test writer and the Coder;
- the Reviewer using the Coder's model (the same record, or the same server address and model name
  under another entry's name) is saved, but flagged with a warning that its review is not
  independent.

For testing, Qwen is registered twice with different settings; the second entry needs another model
name or address (a model alias), which is what these tests do.
"""

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai import models as ai
from app.api.v1.maps import get_secret_box, get_tester
from app.integrations.secrets import SecretBox
from app.integrations.testers import ConnectionTester
from app.main import app
from app.models.agent import Agent
from app.models.ai_model import AIModel
from app.repositories.agent_repo import HEARTBEAT_STALE_AFTER, agent_status
from tests.helpers import auth_headers

SDLC_KEYS = ("sdlc_planner", "sdlc_pre_qa", "sdlc_coder", "sdlc_reviewer", "sdlc_post_qa")
CODING_KEYS = ("sdlc_planner", "sdlc_pre_qa", "sdlc_coder", "sdlc_post_qa")
QWEN = {
    "name": "Qwen 3.6 (coder)",
    "kind": "vLLM",
    "base_url": "https://qwen.example.com/v1",
    "model": "qwen3.6",
    "timeout_seconds": 20,
    "answer_timeout_seconds": 40,
    "max_input_chars": 24000,
    "reason": "Register Qwen for the SDLC Service",
}


@pytest.fixture
def box() -> Iterator[SecretBox]:
    sealed = SecretBox(Fernet.generate_key())

    def server(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    tester = ConnectionTester(transport=httpx.MockTransport(server), resolve=lambda host: None)
    app.dependency_overrides[get_secret_box] = lambda: sealed
    app.dependency_overrides[get_tester] = lambda: tester
    try:
        yield sealed
    finally:
        app.dependency_overrides.pop(get_secret_box, None)
        app.dependency_overrides.pop(get_tester, None)


async def add_model(client: AsyncClient, admin: dict[str, str], **changes: Any) -> dict[str, Any]:
    added = await client.post("/api/v1/ai-models", json=QWEN | changes, headers=admin)
    assert added.status_code == 201, added.text
    model: dict[str, Any] = added.json()["data"]["model"]
    return model


async def link(
    client: AsyncClient, admin: dict[str, str], agent: str, model_id: str | None
) -> httpx.Response:
    return await client.post(
        f"/api/v1/agents/{agent}:set-model",
        json={"model_id": model_id, "reason": "Choose the model"},
        headers=admin,
    )


def error_code(response: httpx.Response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["code"]


# --- No database ---


def model(url: str, name: str, model_id: uuid.UUID | None = None) -> AIModel:
    return AIModel(id=model_id or uuid.uuid4(), base_url=url, model=name)


def test_two_entries_are_the_same_model_only_by_record_or_by_address_and_model_name() -> None:
    first = model("https://qwen.example.com/v1", "qwen3.6")
    assert ai.is_same_model(first, first)
    # Another record for the same address and model name, spelled differently.
    assert ai.is_same_model(first, model("https://Qwen.example.com/v1/", " Qwen3.6 "))
    # A different model alias on the same server, or the same name on another server, differs.
    assert not ai.is_same_model(first, model("https://qwen.example.com/v1", "qwen3.6-b"))
    assert not ai.is_same_model(first, model("https://qwen-2.example.com/v1", "qwen3.6"))


def test_the_sdlc_agents_are_kept_apart_from_the_agents_that_run_in_aegis() -> None:
    assert not set(ai.SDLC_MODEL_AGENTS) & set(ai.MODEL_AGENTS)
    assert set(ai.SDLC_MODEL_AGENTS) == set(SDLC_KEYS)
    assert set(ai.LINKABLE_AGENTS) == set(ai.MODEL_AGENTS) | set(SDLC_KEYS)


def agent(
    key: str, *, deployed: bool, beat: datetime | None = None, model_id: bool = False
) -> Agent:
    return Agent(
        key=key,
        deployed=deployed,
        last_heartbeat_at=beat,
        ai_model_id=uuid.uuid4() if model_id else None,
    )


def test_an_sdlc_agent_never_shows_a_missing_heartbeat() -> None:
    now = datetime.now(UTC)
    # Not deployed: Planned (like the Coding agent), not "not deployed" or "degraded".
    assert agent_status(agent("sdlc_coder", deployed=False), now, needs_model=True) == "planned"
    # Deployed, no worker beats for it: its model link decides.
    assert agent_status(agent("sdlc_coder", deployed=True), now, needs_model=True) == "no_model"
    linked = agent("sdlc_coder", deployed=True, model_id=True)
    assert agent_status(linked, now, needs_model=True) == "running"
    stale = now - HEARTBEAT_STALE_AFTER * 5
    assert agent_status(agent("detect", deployed=True, beat=stale), now) == "degraded"
    qa = agent("sdlc_pre_qa", deployed=True, beat=stale, model_id=True)
    assert agent_status(qa, now, needs_model=True) == "running"


# --- Against PostgreSQL ---


async def test_the_registry_lists_the_four_sdlc_agents(db_client: AsyncClient) -> None:
    admin = await auth_headers(db_client, "Admin")
    agents = {
        a["key"]: a for a in (await db_client.get("/api/v1/agents", headers=admin)).json()["data"]
    }
    assert {k: agents[k]["name"] for k in SDLC_KEYS} == {
        "sdlc_planner": "SDLC Planner",
        "sdlc_pre_qa": "SDLC Pre QA",
        "sdlc_coder": "SDLC Coder",
        "sdlc_reviewer": "SDLC Reviewer",
        "sdlc_post_qa": "SDLC Post QA",
    }
    for key in SDLC_KEYS:
        card = agents[key]
        assert (card["uses_model"], card["status"], card["ai_model"]) == (True, "planned", None)
        assert card["last_heartbeat_at"] is None and card["description"]
        assert card["requires_coding_fit"] is (key in CODING_KEYS)
    assert agents["sdlc_reviewer"]["must_differ_from"] == "sdlc_coder"
    assert agents["sdlc_coder"]["must_differ_from"] is None
    assert not any(agents[k]["requires_coding_fit"] for k in ("detect", "planning", "coding"))


async def test_a_model_is_not_fit_for_coding_until_an_admin_marks_it(
    db_client: AsyncClient, box: SecretBox, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    admin = await auth_headers(db_client, "Admin")
    plain = await add_model(db_client, admin)
    assert plain["fit_for_coding"] is False
    fit = await add_model(
        db_client, admin, name="Qwen fit", model="qwen3.6-fit", fit_for_coding=True
    )
    assert fit["fit_for_coding"] is True
    listed = {
        m["name"]: m["fit_for_coding"]
        for m in (await db_client.get("/api/v1/ai-models", headers=admin)).json()["data"]
    }
    assert listed["Qwen 3.6 (coder)"] is False and listed["Qwen fit"] is True

    # Changing the settings without saying keeps the flag; saying changes it.
    kept = await db_client.put(
        f"/api/v1/ai-models/{fit['id']}",
        json=QWEN | {"name": "Qwen fit", "model": "qwen3.6-fit"},
        headers=admin,
    )
    assert kept.json()["data"]["model"]["fit_for_coding"] is True
    changed = await db_client.put(
        f"/api/v1/ai-models/{plain['id']}", json=QWEN | {"fit_for_coding": True}, headers=admin
    )
    assert changed.json()["data"]["model"]["fit_for_coding"] is True

    # The switch on its own: no new test of the model, audited, a recent Admin sign-in.
    off = await db_client.post(
        f"/api/v1/ai-models/{plain['id']}:set-fit-for-coding",
        json={"fit_for_coding": False, "reason": "Not good enough at tools"},
        headers=admin,
    )
    assert off.status_code == 200 and off.json()["data"]["fit_for_coding"] is False
    operator = await auth_headers(db_client, "Operator")
    denied = await db_client.post(
        f"/api/v1/ai-models/{plain['id']}:set-fit-for-coding",
        json={"fit_for_coding": True, "reason": "Try"},
        headers=operator,
    )
    assert denied.status_code == 403
    missing = await db_client.post(
        f"/api/v1/ai-models/{uuid.uuid4()}:set-fit-for-coding",
        json={"fit_for_coding": True, "reason": "Try"},
        headers=admin,
    )
    assert error_code(missing) == (404, "MODEL_NOT_FOUND")

    async with session_factory() as session:
        blocks = (
            await session.execute(
                text(
                    "SELECT event_type, payload FROM audit_blocks WHERE target_id = :id "
                    "ORDER BY sequence_number"
                ),
                {"id": plain["id"]},
            )
        ).all()
    assert [b[0] for b in blocks] == ["AI_MODEL_SAVED", "AI_MODEL_SAVED", "AI_MODEL_FIT_CHANGED"]
    assert "fit_for_coding" in blocks[1][1]["changed"]
    assert blocks[2][1] == {"model": "Qwen 3.6 (coder)", "fit_for_coding": False}


async def test_only_models_fit_for_coding_go_to_the_planner_qa_and_coder(
    db_client: AsyncClient, box: SecretBox
) -> None:
    admin = await auth_headers(db_client, "Admin")
    plain = await add_model(db_client, admin)
    for key in CODING_KEYS:
        refused = await link(db_client, admin, key, plain["id"])
        assert error_code(refused) == (422, "MODEL_NOT_FIT_FOR_CODING"), key
        assert refused.json()["error"]["details"] == {"model": plain["name"], "agent": key}
    # The Reviewer and the agents that run in Aegis take any model.
    assert (await link(db_client, admin, "sdlc_reviewer", plain["id"])).status_code == 200
    assert (await link(db_client, admin, "detect", plain["id"])).status_code == 200

    await db_client.post(
        f"/api/v1/ai-models/{plain['id']}:set-fit-for-coding",
        json={"fit_for_coding": True, "reason": "Passed our coding checks"},
        headers=admin,
    )
    for key in CODING_KEYS[:2]:
        linked = await link(db_client, admin, key, plain["id"])
        assert linked.status_code == 200 and linked.json()["data"]["ai_model"] == plain["name"]
    # Taking the model away again (none) is always allowed.
    assert (await link(db_client, admin, "sdlc_pre_qa", None)).status_code == 200


WARNING = (
    "The Code reviewer uses the same model as the Coding agent, so its review is not independent"
)


async def test_the_reviewer_using_the_coders_model_is_warned_about_not_refused(
    db_client: AsyncClient, box: SecretBox
) -> None:
    admin = await auth_headers(db_client, "Admin")
    coder = await add_model(db_client, admin, fit_for_coding=True)
    # A second Qwen entry: another name AND another model alias on the same server.
    reviewer = await add_model(db_client, admin, name="Qwen 3.6 (reviewer)", model="qwen3.6-review")
    # Another record, but the same server address and model name: the same model.
    twin = await add_model(db_client, admin, name="Qwen 3.6 (twin)", fit_for_coding=True)

    first = await link(db_client, admin, "sdlc_coder", coder["id"])
    assert first.status_code == 200 and first.json()["data"]["warnings"] == []
    # The same record, and the same address and model name under another record: saved, with
    # the warning on the agent card.
    for model_id in (coder["id"], twin["id"]):
        same = await link(db_client, admin, "sdlc_reviewer", model_id)
        assert same.status_code == 200, same.text
        assert same.json()["data"]["warnings"] == [WARNING]
    models = (await db_client.get("/api/v1/ai-models", headers=admin)).json()["data"]
    warned = {m["name"]: m["warnings"] for m in models}
    assert warned[coder["name"]] == [WARNING] and warned[reviewer["name"]] == []
    coder_card = (await db_client.get("/api/v1/agents/sdlc_coder", headers=admin)).json()["data"]
    assert coder_card["warnings"] == [WARNING]
    planner_card = (await db_client.get("/api/v1/agents/sdlc_planner", headers=admin)).json()
    assert planner_card["data"]["warnings"] == []

    # A different model for the Reviewer clears it.
    apart = await link(db_client, admin, "sdlc_reviewer", reviewer["id"])
    assert apart.status_code == 200 and apart.json()["data"]["warnings"] == []


async def test_a_change_that_makes_the_models_one_is_saved_with_the_warning(
    db_client: AsyncClient, box: SecretBox
) -> None:
    admin = await auth_headers(db_client, "Admin")
    coder = await add_model(db_client, admin, fit_for_coding=True)
    reviewer = await add_model(db_client, admin, name="Qwen 3.6 (reviewer)", model="qwen3.6-review")
    assert (await link(db_client, admin, "sdlc_coder", coder["id"])).status_code == 200
    assert (await link(db_client, admin, "sdlc_reviewer", reviewer["id"])).status_code == 200

    # Giving the Reviewer's entry the Coder's address and model name makes them one model.
    clash = await db_client.put(
        f"/api/v1/ai-models/{reviewer['id']}",
        json=QWEN | {"name": reviewer["name"]},
        headers=admin,
    )
    assert clash.status_code == 200, clash.text
    assert clash.json()["data"]["warnings"] == [WARNING]
    assert clash.json()["data"]["model"]["warnings"] == [WARNING]
    # A change that keeps them apart has none.
    fine = await db_client.put(
        f"/api/v1/ai-models/{reviewer['id']}",
        json=QWEN | {"name": reviewer["name"], "model": "qwen3.6-review-2"},
        headers=admin,
    )
    assert fine.status_code == 200 and fine.json()["data"]["warnings"] == []

    # A model the Coder uses stays fit for coding, by either way of changing it.
    off = await db_client.post(
        f"/api/v1/ai-models/{coder['id']}:set-fit-for-coding",
        json={"fit_for_coding": False, "reason": "Retire"},
        headers=admin,
    )
    assert error_code(off) == (409, "MODEL_USED_FOR_CODING")
    assert off.json()["error"]["details"] == {"agents": ["sdlc_coder"]}
    unfit = await db_client.put(
        f"/api/v1/ai-models/{coder['id']}", json=QWEN | {"fit_for_coding": False}, headers=admin
    )
    assert error_code(unfit) == (409, "MODEL_USED_FOR_CODING")
    # Once the Coder is unlinked, it can.
    assert (await link(db_client, admin, "sdlc_coder", None)).status_code == 200
    again = await db_client.post(
        f"/api/v1/ai-models/{coder['id']}:set-fit-for-coding",
        json={"fit_for_coding": False, "reason": "Retire"},
        headers=admin,
    )
    assert again.status_code == 200


async def test_the_gateway_serves_the_sdlc_agents_only_to_the_internal_endpoint(
    db_client: AsyncClient, box: SecretBox, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    admin = await auth_headers(db_client, "Admin")
    coder = await add_model(db_client, admin, fit_for_coding=True)
    assert (await link(db_client, admin, "sdlc_coder", coder["id"])).status_code == 200
    gateways = ai.ModelGateways(session_factory, lambda: box)

    llm = await gateways.for_sdlc_agent("sdlc_coder")
    assert (llm.config.name, llm.config.model) == (coder["name"], "qwen3.6")
    # The Planner has no model yet: the gateway answers "no model" at once.
    assert (await gateways.for_sdlc_agent("sdlc_planner")).config.provider == "none"
    # In-process code cannot reach a coding model by an SDLC agent's key, nor the reverse.
    with pytest.raises(ValueError, match="SDLC Service"):
        await gateways.for_agent("sdlc_coder")
    with pytest.raises(ValueError, match="not one of the SDLC"):
        await gateways.for_sdlc_agent("detect")


async def test_linking_an_sdlc_agent_is_audited_like_any_other(
    db_client: AsyncClient, box: SecretBox, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    admin = await auth_headers(db_client, "Admin")
    coder = await add_model(db_client, admin, fit_for_coding=True)
    await link(db_client, admin, "sdlc_coder", coder["id"])
    async with session_factory() as session:
        row = (
            await session.execute(
                text(
                    "SELECT payload FROM audit_blocks WHERE event_type = 'AGENT_MODEL_CHANGED' "
                    "AND target_id = 'sdlc_coder'"
                )
            )
        ).one()
    assert row[0] == {"agent": "sdlc_coder", "from": None, "to": coder["name"]}
