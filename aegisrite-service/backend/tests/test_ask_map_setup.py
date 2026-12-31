"""Ask Aegis helps an Admin set up the System Map (story C-11): it reads the map, answers, and
proposes draft changes that are checked before they are shown; the Admin applies one to the
draft. Secrets never travel in a proposal, and Aegis never saves."""

import json
from collections.abc import Iterator
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.gateway import LLMGateway
from app.ai.models import stand_in
from app.ai.providers import StubProvider
from app.api.v1.ask import (
    get_ask_gateway,
    get_ask_lock,
    get_ask_sessions,
    get_map_setup_tools,
)
from app.ask.map_tools import MapSetupTools, describe_map, describe_types
from app.ask.proposals import ProposalError, apply_changes, check_proposals
from app.ask.turn import MAP_SETUP, run_turn
from app.integrations.document import empty_document
from app.main import app
from app.models.audit import AuditBlock
from tests.helpers import auth_headers


def proposal(label: str, *changes: dict[str, Any]) -> dict[str, Any]:
    return {"label": label, "changes": list(changes)}


SPLIT = proposal(
    "Frontend, Backend and Database",
    {
        "op": "add_box",
        "type": "frontend",
        "name": "Web",
        "values": {"owner": "Web team", "owner_contact": "web@rite.digital"},
    },
    {"op": "add_box", "type": "backend", "name": "API", "connect_to": "Web", "label": "Calls"},
    {"op": "add_box", "type": "database", "name": "Control DB", "connect_to": "API"},
)


def test_a_proposal_is_made_concrete_against_the_map() -> None:
    checked = check_proposals([SPLIT], empty_document())
    assert checked.notes == []
    [made] = checked.proposals
    added = [c for c in made["changes"] if c["op"] == "add_box"]
    assert [c["name"] for c in added] == ["Web", "API", "Control DB"]
    assert len({(c["x"], c["y"]) for c in added}) == 3  # each in a place of its own
    links = [c for c in made["changes"] if c["op"] == "connect"]
    assert [(link["a"], link["b"]) for link in links] == [
        (added[1]["id"], added[0]["id"]),
        (added[2]["id"], added[1]["id"]),
    ]
    assert made["summary"][0] == "Add Frontend “Web”"
    # Applied as it is, it is a map the editor accepts.
    applied = apply_changes(empty_document(), made["changes"])
    assert [c["name"] for c in applied["components"]] == ["Aegis", "Web", "API", "Control DB"]


def test_secrets_and_unknown_settings_never_travel_in_a_proposal() -> None:
    loki = proposal(
        "Read the logs",
        {
            "op": "add_box",
            "type": "loki",
            "name": "Loki (DEV)",
            "values": {"url": "https://loki.example.com", "token": "abc123", "colour": "red"},
        },
    )
    [made] = check_proposals([loki], empty_document()).proposals
    assert made["changes"][0]["values"] == {"url": "https://loki.example.com"}
    assert made["left_out"] == [
        "Bearer token (a secret: the Admin types it)",
        "colour (not a setting of Loki)",
    ]
    assert "abc123" not in json.dumps(made)


def test_a_proposal_that_doesnt_hold_is_left_out_with_why() -> None:
    body = apply_changes(
        empty_document(),
        check_proposals(
            [proposal("Loki", {"op": "add_box", "type": "loki"})], empty_document()
        ).proposals[0]["changes"],
    )
    checked = check_proposals(
        [
            proposal("Second Loki", {"op": "add_box", "type": "loki", "name": "Another"}),
            proposal("Nowhere", {"op": "set_values", "box": "Nope", "values": {"url": "x"}}),
            proposal("Odd", {"op": "add_box", "type": "spaceship"}),
            proposal("Logs on Loki", {"op": "place_log_name", "box": "Loki", "log_name": "x"}),
        ],
        body,
    )
    assert checked.proposals == []
    assert checked.notes == [
        "“Second Loki” was left out: a map has at most one Loki",
        "“Nowhere” was left out: there is no box 'Nope' on the map",
        "“Odd” was left out: no box type 'spaceship'",
    ]


def test_log_names_land_on_their_box_once() -> None:
    [made] = check_proposals([SPLIT], empty_document()).proposals
    body = apply_changes(empty_document(), made["changes"])
    [placed] = check_proposals(
        [
            proposal(
                "Place the scheduler",
                {"op": "place_log_name", "box": "api", "log_name": "ritesync-scheduler"},
                {"op": "place_log_name", "box": "API", "log_name": "ritesync-scheduler"},
            )
        ],
        body,
    ).proposals
    after = apply_changes(body, placed["changes"])
    api = next(c for c in after["components"] if c["name"] == "API")
    assert api["values"]["components"] == ["ritesync-scheduler"]


def test_a_stale_proposal_is_refused_when_applied() -> None:
    [made] = check_proposals([SPLIT], empty_document()).proposals
    body = apply_changes(empty_document(), made["changes"])
    [connect] = check_proposals(
        [proposal("Link", {"op": "connect", "a": "Web", "b": "Control DB", "label": "Reads"})], body
    ).proposals
    with pytest.raises(ProposalError, match="no box"):
        apply_changes(empty_document(), connect["changes"])
    with pytest.raises(ProposalError, match="already on the map"):
        apply_changes(body, made["changes"])


def test_the_tools_describe_types_and_the_map_without_secret_values() -> None:
    loki = describe_types("loki")
    assert "token: Bearer token (secret; required; only when auth is Bearer token" in loki
    assert "a secret: the Admin types it in the editor, never you" in loki
    assert "No box type 'nope'" in describe_types("nope")
    assert "- actions: An action endpoint" in describe_types()

    [made] = check_proposals([SPLIT], empty_document()).proposals
    text = describe_map(apply_changes(empty_document(), made["changes"]), "a draft", {})
    assert "Frontend “Web”: owner='Web team'; still missing: Owner's contact" not in text
    assert "Backend service “API”" in text
    assert "- A log source: missing (Nothing is detected in this environment.)" in text


def scripted(*steps: dict[str, Any]) -> LLMGateway:
    return LLMGateway(stand_in().config, provider=StubProvider(replies=list(steps)))


def look(name: str) -> dict[str, Any]:
    return {"action": name, "arguments": {}, "answer": "", "proposals": []}


def answer(text: str, *proposals: dict[str, Any]) -> dict[str, Any]:
    return {"action": "answer", "arguments": {}, "answer": text, "proposals": list(proposals)}


class MapLooks:
    async def run(self, name: str, arguments: dict[str, Any], product: str, env: str) -> str:
        return "This is an empty map: only Aegis on it."


async def test_a_map_setup_turn_answers_with_checked_proposals() -> None:
    async def check(raw: Any) -> Any:
        return check_proposals(raw, empty_document())

    events = [
        e
        async for e in run_turn(
            scripted(
                look("current_map"),
                answer("Start with the three parts.", SPLIT, proposal("Odd", {"op": "fly"})),
            ),
            MapLooks(),
            product="RITESYNC",
            environment="LOCAL_STACK",
            question="Help me draw this map",
            history=[],
            max_steps=3,
            seconds=30,
            mode=MAP_SETUP,
            check=check,
        )
    ]
    final = events[-1]
    assert (final["type"], final["tools"]) == ("answer", ["current_map"])
    assert [p["label"] for p in final["proposals"]] == ["Frontend, Backend and Database"]
    assert final["notes"][0].startswith("“Odd” was left out: unknown change 'fly'")


# --- The API, against PostgreSQL ---


class MemoryLock:
    async def acquire(self, owner: str, seconds: int) -> bool:
        return True

    async def release(self, owner: str) -> None:
        return None


@pytest.fixture
def map_setup(session_factory: async_sessionmaker[AsyncSession]) -> Iterator[None]:
    app.dependency_overrides[get_ask_lock] = MemoryLock
    app.dependency_overrides[get_ask_sessions] = lambda: session_factory
    app.dependency_overrides[get_map_setup_tools] = lambda: MapSetupTools(session_factory)
    app.dependency_overrides[get_ask_gateway] = lambda: scripted(
        look("current_map"),
        answer(
            "Add a Loki so Aegis reads the logs; you type its URL and token.",
            proposal("Add a Loki", {"op": "add_box", "type": "loki", "connect_to": "Aegis"}),
        ),
    )
    try:
        yield
    finally:
        for dep in (get_ask_lock, get_ask_sessions, get_map_setup_tools, get_ask_gateway):
            app.dependency_overrides.pop(dep, None)


QUESTION = {
    "question": "How do I connect Loki?",
    "product": "RITESYNC",
    "environment": "LOCAL_STACK",
    "mode": "map_setup",
}


async def test_only_an_admin_asks_for_help_with_the_map(
    db_client: AsyncClient, map_setup: None
) -> None:
    operator = await auth_headers(db_client, "Operator")
    refused = await db_client.post("/api/v1/ask/stream", json=QUESTION, headers=operator)
    assert (refused.status_code, refused.json()["error"]["code"]) == (403, "ADMINS_ONLY")


async def test_an_admin_applies_a_proposal_to_the_draft_once(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    map_setup: None,
) -> None:
    admin = await auth_headers(db_client, "Admin")
    streamed = await db_client.post("/api/v1/ask/stream", json=QUESTION, headers=admin)
    events = [json.loads(line) for line in streamed.text.splitlines() if line.strip()]
    final = events[-1]
    assert final["type"] == "answer"
    assert [p["summary"] for p in final["proposals"]] == [
        ["Add Loki “Loki”", "Connect Loki and Aegis (“Connected”)"]
    ]
    conversation_id = events[0]["id"]
    kept = (await db_client.get(f"/api/v1/ask/{conversation_id}", headers=admin)).json()["data"]
    assert kept["mode"] == "map_setup"
    assert kept["messages"][1]["proposals"][0]["label"] == "Add a Loki"

    url = f"/api/v1/ask/{conversation_id}/messages/2/proposals/0:apply"
    applied = await db_client.post(url, headers=admin)
    assert applied.status_code == 200
    draft = applied.json()["data"]
    assert [c["type"] for c in draft["components"]] == ["aegis", "loki"]
    assert any("Loki" in b for b in draft["blockers"])  # its URL and test are the Admin's

    again = await db_client.post(url, headers=admin)
    assert (again.status_code, again.json()["error"]["code"]) == (409, "PROPOSAL_APPLIED")
    missing = await db_client.post(
        f"/api/v1/ask/{conversation_id}/messages/2/proposals/2:apply", headers=admin
    )
    assert missing.json()["error"]["code"] == "PROPOSAL_NOT_FOUND"
    async with session_factory() as session:
        block = await session.scalar(
            select(AuditBlock).where(AuditBlock.event_type == "ASK_PROPOSAL_APPLIED")
        )
    assert block is not None and block.payload["label"] == "Add a Loki"
