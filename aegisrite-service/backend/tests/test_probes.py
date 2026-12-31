"""Probes of the monitored components on a saved System Map (story M-07): a frontend, backend,
application service, database... in any combination, each asked whether it answers; one that
stops answering becomes an `unreachable` candidate on its own box."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.integrations.document import MapDocument, check_document
from app.integrations.testers import ConnectionResult, ConnectionTester
from app.integrations.types import TYPES, clean_values
from app.models.product import Environment, Product
from app.models.system_map import MapVersion
from app.schemas.signals import Candidate
from app.signals.probes import Probes, ProbeTarget, probe_targets, save_probes, shown_address
from tests.helpers import auth_headers

ENV_ID = uuid.uuid4()
T0 = datetime(2026, 10, 18, 9, 0, tzinfo=UTC)


def component(cid: str, type_: str, **values: Any) -> dict[str, Any]:
    return {"id": cid, "type": type_, "name": cid.title(), "x": 1, "y": 1, "values": values}


def targets(*components: dict[str, Any]) -> list[ProbeTarget]:
    body = {"components": [component("aegis", "aegis"), *components], "links": []}
    return probe_targets("RITESYNC", "DEV", ENV_ID, body)


# --- Any combination of boxes is a valid map ---


def test_a_product_can_be_drawn_split_combined_or_mixed() -> None:
    split = [
        component("web", "frontend", url="https://app.example.com"),
        component("api", "backend", components=["ritesync-api"]),
        component("db", "database", engine="Oracle"),
    ]
    combined = [component("all", "app", covers="Frontend, backend and database")]
    mixed = [
        component("svc", "app", covers="Backend only", components=["ritesync-loader"]),
        component("db", "database", engine="PostgreSQL"),
        component("web", "frontend", url="https://app.example.com"),
    ]
    for boxes in (split, combined, mixed):
        document = MapDocument.model_validate(
            {"components": [component("aegis", "aegis"), *boxes], "links": []}
        )
        check_document(document)  # no shape is required, none refused


def test_the_new_types_fill_their_defaults_and_keep_probes_reasonable() -> None:
    values, problems = clean_values(TYPES["app"], {})
    assert (values["covers"], values["probe_seconds"], problems) == (
        "Frontend and backend",
        60,
        [],
    )
    _, too_often = clean_values(
        TYPES["frontend"], {"url": "https://app.example.com", "probe_seconds": 2}
    )
    assert too_often == ["Probe every (seconds): at least 15"]


# --- What is probed ---


def test_only_monitored_boxes_with_an_address_are_probed() -> None:
    found = targets(
        component("web", "frontend", url="https://app.example.com", probe_seconds=30),
        component("api", "backend", components=["ritesync-api"]),  # no health URL: logs only
        component("svc", "app", health_url="https://svc.example.com/healthz"),
        component("db", "database", engine="Oracle", host="db.example.com"),
        component("logs", "loki", url="https://loki.example.com"),  # an integration, not probed
    )
    assert [(t.component_id, t.interval_seconds) for t in found] == [
        ("web", 30),
        ("svc", 60),
        ("db", 60),
    ]


def test_evidence_shows_the_address_without_its_query() -> None:
    [web] = targets(component("web", "frontend", url="https://app.example.com/login?sig=abc123"))
    assert shown_address(web) == "https://app.example.com/login"


# --- When a failure becomes a candidate ---


def probes(failures: int = 3) -> Probes:
    return Probes(
        ConnectionTester(), failures_before_incident=failures, persist_minutes=10, group_minutes=30
    )


FAIL = ConnectionResult(False, "The address answered HTTP 503", 120)
OK = ConnectionResult(True, "The address answered HTTP 200", 80)


def test_repeated_failures_raise_one_candidate_then_again_if_it_persists() -> None:
    p = probes()
    [web] = targets(component("web", "frontend", url="https://app.example.com"))
    p.set_targets([web])
    raised = [p.record(web, FAIL, T0 + timedelta(minutes=n))[1] for n in range(3)]
    assert raised[:2] == [None, None]
    candidate = raised[2]
    assert isinstance(candidate, Candidate)
    assert (candidate.kind, candidate.component, candidate.count) == (
        "unreachable",
        "map/web",
        3,
    )
    assert candidate.first_seen == T0 and candidate.persisted_minutes == 2
    assert candidate.evidence[0].component == "map/web"
    assert "The address answered HTTP 503" in candidate.evidence[0].line
    Candidate.model_validate_json(candidate.model_dump_json())  # it is a valid contract

    # Still failing: quiet until ANOMALY_PERSIST_MINUTES have passed, then raised again,
    # grouped with the first.
    assert p.record(web, FAIL, T0 + timedelta(minutes=5))[1] is None
    again = p.record(web, FAIL, T0 + timedelta(minutes=12))[1]
    assert again is not None and again.group_key == candidate.group_key

    # Answering again resets it.
    outcome, nothing = p.record(web, OK, T0 + timedelta(minutes=13))
    assert nothing is None and (outcome.state.failures, outcome.state.failing_since) == (0, None)


def test_a_changed_box_starts_its_history_again() -> None:
    p = probes(failures=2)
    [web] = targets(component("web", "frontend", url="https://app.example.com"))
    p.set_targets([web])
    p.record(web, FAIL, T0)
    [moved] = targets(component("web", "frontend", url="https://new.example.com"))
    p.set_targets([moved])
    assert p.record(moved, FAIL, T0 + timedelta(minutes=1))[1] is None  # 1 failure, not 2


async def test_due_probes_run_with_the_test_connection_request() -> None:
    asked: list[str] = []

    def site(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return httpx.Response(503 if request.url.host == "down.example.com" else 200)

    tester = ConnectionTester(transport=httpx.MockTransport(site), resolve=lambda host: None)
    p = Probes(tester, failures_before_incident=1, persist_minutes=10, group_minutes=30)
    p.set_targets(
        targets(
            component("up", "frontend", url="https://up.example.com"),
            component("down", "backend", components=["x"], health_url="https://down.example.com/h"),
        )
    )
    outcomes, candidates = await p.run_due(T0)
    assert sorted(asked) == ["https://down.example.com/h", "https://up.example.com"]
    assert {o.target.component_id: o.result.ok for o in outcomes} == {"up": True, "down": False}
    assert [c.component for c in candidates] == ["map/down"]
    # Not due again until its interval has passed.
    assert p.due(T0 + timedelta(seconds=30)) == []
    assert len(p.due(T0 + timedelta(seconds=60))) == 2


# --- The map shows what the probes found (PostgreSQL, in CI) ---


async def test_a_saved_probe_result_is_the_boxs_status_on_the_map(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    web = component("web", "frontend", url="https://app.example.com", probe_seconds=30)
    async with session_factory() as session:
        env = (
            await session.execute(
                select(Environment)
                .join(Product, Product.id == Environment.product_id)
                .where(Product.key == "RITESYNC", Environment.key == "LOCAL_STACK")
            )
        ).scalar_one()
        session.add(
            MapVersion(
                environment_id=env.id,
                number=1,
                body={"components": [component("aegis", "aegis"), web], "links": []},
                tests={},
                saved_by="admin@rite.digital",
                saved_at=datetime.now(UTC),
                reason="Watch the web app",
            )
        )
        await session.commit()
        [target] = probe_targets("RITESYNC", "LOCAL_STACK", env.id, {"components": [web]})

    p = probes(failures=1)
    p.set_targets([target])
    now = datetime.now(UTC)
    outcome, _ = p.record(target, FAIL, now)
    await save_probes(session_factory, [outcome])

    headers = await auth_headers(db_client, "Operator")
    live = (await db_client.get("/api/v1/maps/RITESYNC/LOCAL_STACK", headers=headers)).json()
    box = next(c for c in live["data"]["components"] if c["id"] == "web")
    assert box["status"] == "down"
    assert any("The address answered HTTP 503" in reason for reason in box["reasons"])

    answered, _ = p.record(target, OK, now + timedelta(seconds=30))
    await save_probes(session_factory, [answered])
    live = (await db_client.get("/api/v1/maps/RITESYNC/LOCAL_STACK", headers=headers)).json()
    box = next(c for c in live["data"]["components"] if c["id"] == "web")
    assert (box["status"], box["reasons"]) == (
        "connected",
        ["Answers its probe: The address answered HTTP 200"],
    )
