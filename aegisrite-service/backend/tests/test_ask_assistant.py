"""Ask Aegis as an assistant (21 Oct): it answers about Aegis itself, the application's setup and
its catalog, for the role of whoever asks, and says what is missing and who sets it up.

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai import LLMGateway
from app.ai.models import stand_in
from app.ai.providers import StubProvider
from app.ask import assistant
from app.ask.tools import TOOLS
from app.ask.turn import run_turn


class NoTools:
    async def run(
        self, name: str, arguments: dict[str, object], product: str, environment: str
    ) -> str:
        return ""


# --- No database ---


def test_it_can_look_up_aegis_itself_the_setup_and_the_catalog() -> None:
    assert {"aegis_guide", "project_setup", "catalog"} <= set(TOOLS)


def test_the_guide_answers_how_to_questions() -> None:
    found = assistant.guide("how do I allow plain http to my Loki")
    assert found.startswith("## Plain http") or "## Plain http" in found
    assert "Governance" in found
    assert "Pages" in assistant.guide("")  # no topic: its sections


def test_who_asks_and_what_their_roles_let_them_do() -> None:
    operator = assistant.asker("Ravi", "ravi@rite.digital", ["Operator"])
    assert operator.startswith("Ravi, signed in as Operator")
    assert "approve or reject fixes" in operator and "ask an Admin" in operator
    admin = assistant.asker(None, "admin@aegis.local", ["Admin"])
    assert "set up everything" in admin and "ask an Admin" not in admin


async def test_the_prompt_says_who_is_asking() -> None:
    provider = StubProvider(replies=[{"action": "answer", "arguments": {}, "answer": "Hello."}])
    llm = LLMGateway(stand_in().config, provider=provider)
    events = [
        e
        async for e in run_turn(
            llm,
            NoTools(),
            product="RITESYNC",
            environment="LOCAL_STACK",
            question="What should I set up next?",
            history=[],
            max_steps=2,
            seconds=10,
            asker=assistant.asker("Ravi", "ravi@rite.digital", ["Operator"]),
        )
    ]
    # The stand-in cannot write the answer, so the step's own line is it (marked partial).
    assert events[-1] == {"type": "answer", "text": "Hello.", "tools": [], "partial": True}
    request = provider.requests[0]
    system = "\n".join(m["content"] for m in request.messages if m["role"] == "system")
    assert "Who is asking: Ravi, signed in as Operator" in system
    assert "ask whether they want help" in system


# --- Against PostgreSQL ---


async def test_the_setup_says_what_is_missing_and_who_sets_it(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        text = await assistant.setup(session, "RITESYNC", "LOCAL_STACK")
    assert "LOCAL_STACK (the one selected)" in text
    # Nothing saved on its map, no rules or mapping of its own in a fresh test database.
    assert "has no Loki on a saved map" in text
    assert "an Admin" in text and "Missing: (1)" in text
    async with session_factory() as session:
        unknown = await assistant.setup(session, "NOPE", "LOCAL_STACK")
    assert "isn't registered" in unknown


async def test_the_catalog_lists_rules_and_actions_and_one_in_full(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    async with session_factory() as session:
        listing = await assistant.catalog(session, "RITESYNC", "")
        rule = await assistant.catalog(session, "RITESYNC", "f01")
        missing = await assistant.catalog(session, "RITESYNC", "F99")
    assert listing.startswith("Rules:") and "- F01 " in listing and "Actions:" in listing
    assert rule.startswith("Rule F01:") and "Fix: A01" in rule
    assert missing == "No rule or action F99 in RITESYNC's catalog."
