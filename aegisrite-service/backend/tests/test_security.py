"""Security (story S-01): Aegis's own checks of each environment, the findings they open, and what
people decide. The checks themselves run anywhere; the sweep and the API need PostgreSQL (CI)."""

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from aegis_connector.events import deterministic_ulid
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.integrations.testers import ConnectionResult, ConnectionTester
from app.models.audit import AuditBlock
from app.models.product import Environment, Product
from app.models.security import SecurityCheck, SecurityFinding
from app.models.signal_state import SignalLine
from app.models.system_map import ComponentProbe, MapVersion
from app.security.detections import (
    DATABASE_CAN_WRITE,
    RISKY_SETTINGS,
    SECRETS_IN_LOGS,
    SIGN_IN_FAILURES,
    database_can_write,
    risky_settings,
    secrets_in_logs,
    sign_in_failures,
)
from app.security.sweep import SecurityActivities, SweepRequest
from app.signals.probes import Probes, probe_targets
from tests.helpers import auth_headers

T0 = datetime(2026, 10, 18, 9, 0, tzinfo=UTC)


@dataclass(frozen=True)
class Line:
    component: str
    time: datetime
    text: str


def lines(component: str, *texts: str) -> list[Line]:
    return [Line(component, T0 + timedelta(seconds=n), t) for n, t in enumerate(texts)]


# --- The checks ---


def test_a_masked_secret_in_a_line_is_a_finding_on_its_component() -> None:
    [found] = secrets_in_logs(
        lines(
            "loader",
            "connect jdbc:oracle://[REDACTED:CREDENTIALS]@db:1521 ok",
            "token=[REDACTED:SECRET] retry",
            "mailed [REDACTED:EMAIL]",  # ordinary in logs: not counted
        )
    )
    assert (found.detection, found.subject, found.severity, found.occurrences) == (
        SECRETS_IN_LOGS,
        "loader",
        "high",
        2,
    )
    assert "Kinds: CREDENTIALS x1, SECRET x1" in found.facts
    # Only masked text is ever kept in a finding.
    assert all("[REDACTED:" in f for f in found.facts if f.startswith("Example"))


def test_a_private_key_is_critical_and_personal_data_medium() -> None:
    by_component = {
        o.subject: o.severity
        for o in secrets_in_logs(
            [*lines("a", "[REDACTED:PRIVATE_KEY]"), *lines("b", "iban [REDACTED:IBAN]")]
        )
    }
    assert by_component == {"a": "critical", "b": "medium"}


def test_contact_details_alone_are_not_a_finding() -> None:
    assert secrets_in_logs(lines("web", "sent to [REDACTED:EMAIL] from [REDACTED:IP]")) == []


def test_failed_sign_ins_open_a_finding_from_the_threshold() -> None:
    failing = lines("api", *["password authentication failed for user app"] * 4, "all good")
    assert sign_in_failures(failing, threshold=5) == []
    [found] = sign_in_failures(failing, threshold=4)
    assert (found.detection, found.subject, found.severity, found.occurrences) == (
        SIGN_IN_FAILURES,
        "api",
        "medium",
        4,
    )
    [many] = sign_in_failures(lines("db", *["ORA-01017: invalid username/password"] * 10), 2)
    assert many.severity == "high"


def test_risky_map_settings() -> None:
    found = risky_settings(
        [
            {"name": "Loki", "type": "loki", "values": {"url": "http://loki:3100", "auth": "None"}},
            {
                "name": "Bus",
                "type": "bus",
                "values": {"security": "Plaintext", "brokers": ["k:9092"]},
            },
            {"name": "Mail", "type": "email", "values": {"security": "None"}},
            {
                "name": "Safe",
                "type": "loki",
                "values": {"url": "https://l", "auth": "Bearer token"},
            },
            {
                "name": "Web",
                "type": "frontend",
                "values": {"url": "http://user:pw@web.internal:8080/app?sig=x"},
            },
        ]
    )
    assert [(o.detection, o.subject, o.severity) for o in found] == [
        (RISKY_SETTINGS, "Loki", "medium"),
        (RISKY_SETTINGS, "Loki (plain http)", "low"),
        (RISKY_SETTINGS, "Bus", "medium"),
        (RISKY_SETTINGS, "Mail", "medium"),
        (RISKY_SETTINGS, "Web (plain http)", "low"),
    ]
    # Never credentials or a query in what a finding shows.
    assert found[-1].facts == ["Its address is http://web.internal:8080/app"]


def test_a_database_account_that_can_write() -> None:
    found = database_can_write("Control DB", "PostgreSQL", "aegis_ro", ["can change 3 tables"])
    assert (found.detection, found.severity) == (DATABASE_CAN_WRITE, "high")
    assert "It can change 3 tables" in found.facts


class FakeTester(ConnectionTester):
    def __init__(self, writes: list[str] | None) -> None:
        super().__init__()
        self._answer = writes
        self.checked = 0

    async def test(
        self, type_key: str, values: Mapping[str, Any], secrets: Mapping[str, str]
    ) -> ConnectionResult:
        return ConnectionResult(True, "Signed in", 5)

    async def database_writes(
        self, values: Mapping[str, Any], secrets: Mapping[str, str]
    ) -> list[str] | None:
        self.checked += 1
        return self._answer


async def test_a_database_box_is_checked_for_writes_with_its_probe_once_per_interval() -> None:
    db = {
        "id": "db",
        "type": "database",
        "name": "Control DB",
        "values": {"engine": "PostgreSQL", "host": "db.example.com", "probe_seconds": 15},
    }
    web = {"id": "web", "type": "frontend", "name": "Web", "values": {"url": "https://w.example"}}
    targets = probe_targets("RITESYNC", "DEV", uuid.uuid4(), {"components": [db, web]})
    tester = FakeTester(["can change 2 tables"])
    p = Probes(
        tester,
        failures_before_incident=3,
        persist_minutes=10,
        group_minutes=30,
        writes_every=timedelta(minutes=15),
    )
    p.set_targets(targets)
    outcomes, _ = await p.run_due(T0)
    writes = {o.target.component_id: o.writes for o in outcomes}
    assert writes["web"] is None and writes["db"] is not None
    assert writes["db"].writes == ["can change 2 tables"]
    # The next probe, a minute later, doesn't check again; one 15 minutes later does.
    await p.run_due(T0 + timedelta(minutes=1))
    await p.run_due(T0 + timedelta(minutes=16))
    assert tester.checked == 2


# --- The sweep and the API (PostgreSQL, in CI) ---


async def _local_stack(session: AsyncSession) -> Environment:
    return (
        await session.execute(
            select(Environment)
            .join(Product, Product.id == Environment.product_id)
            .where(Product.key == "RITESYNC", Environment.key == "LOCAL_STACK")
        )
    ).scalar_one()


async def _seed(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory() as session:
        env = await _local_stack(session)
        session.add(
            MapVersion(
                environment_id=env.id,
                number=1,
                body={
                    "components": [
                        {"id": "aegis", "type": "aegis", "name": "Aegis", "values": {}},
                        {
                            "id": "logs",
                            "type": "loki",
                            "name": "Loki",
                            "values": {"url": "https://loki.example.com", "auth": "None"},
                        },
                        {
                            "id": "db",
                            "type": "database",
                            "name": "Control DB",
                            "values": {"engine": "PostgreSQL", "username": "aegis_ro"},
                        },
                    ],
                    "links": [],
                },
                tests={},
                saved_by="admin@rite.digital",
                saved_at=T0,
                reason="Security test",
            )
        )
        session.add(
            ComponentProbe(
                environment_id=env.id,
                component_id="db",
                ok=True,
                detail="Signed in",
                latency_ms=5,
                failures=0,
                interval_seconds=60,
                checked_at=T0,
                writes=["is a superuser"],
                writes_checked_at=T0,
            )
        )
        for n, text in enumerate(["password=[REDACTED:SECRET] set", "ok", "ok"]):
            session.add(
                SignalLine(
                    id=deterministic_ulid(T0 + timedelta(seconds=n), f"sec-{n}"),
                    product="RITESYNC",
                    environment="LOCAL_STACK",
                    component="ritesync-loader",
                    level="info",
                    time=T0 + timedelta(seconds=n),
                    text=text,
                )
            )
        await session.commit()


def activities(
    session_factory: async_sessionmaker[AsyncSession], now: datetime | None = None
) -> SecurityActivities:
    return SecurityActivities(
        session_factory,
        sign_in_failures=20,
        lines_per_sweep=1000,
        now=(lambda: now) if now else (lambda: datetime.now(UTC)),
    )


async def test_the_sweep_opens_each_finding_once_and_keeps_coverage(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed(session_factory)
    sweep = activities(session_factory, T0)
    assert await sweep.sweep(SweepRequest(product="RITESYNC")) == 3
    # Again: the lines were read already, the map and database still say the same.
    assert await sweep.sweep(SweepRequest(product="RITESYNC")) == 0
    async with session_factory() as session:
        findings = {
            (f.detection, f.subject): (f.severity, f.occurrences)
            for f in (await session.execute(select(SecurityFinding))).scalars()
        }
        checks = {
            c.detection: c.state
            for c in (
                await session.execute(
                    select(SecurityCheck).where(SecurityCheck.environment == "LOCAL_STACK")
                )
            ).scalars()
        }
        opened = (
            await session.execute(
                select(AuditBlock).where(AuditBlock.event_type == "SECURITY_FINDING_OPENED")
            )
        ).scalars()
    assert findings == {
        (SECRETS_IN_LOGS, "ritesync-loader"): ("high", 1),
        (DATABASE_CAN_WRITE, "Control DB"): ("high", 2),
        (RISKY_SETTINGS, "Loki"): ("medium", 2),
    }
    assert checks == {
        SECRETS_IN_LOGS: "running",
        SIGN_IN_FAILURES: "running",
        DATABASE_CAN_WRITE: "running",
        RISKY_SETTINGS: "running",
    }
    assert len(list(opened)) == 3


async def test_people_decide_on_a_finding(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await _seed(session_factory)
    await activities(session_factory).sweep(SweepRequest(product="RITESYNC"))
    # Every role decides, until RBAC permissions (the user's call, 18-Oct).
    oncall = await auth_headers(db_client, "OnCall")
    listed = (
        await db_client.get("/api/v1/security/findings?product=RITESYNC", headers=oncall)
    ).json()["data"]
    # Open first, the most severe first.
    assert [f["severity"] for f in listed] == ["high", "high", "medium"]
    loki = next(f for f in listed if f["subject"] == "Loki")
    url = f"/api/v1/security/findings/{loki['id']}:decide"

    async def act(action: str, text: str | None = None) -> Any:
        body = {"action": action, **({"text": text} if text is not None else {})}
        return await db_client.post(url, json=body, headers=oncall)

    assert (await act("assign")).json()["data"]["assignee"] == "oncall@aegis.test"
    assert (await act("note", "x")).status_code == 422
    assert (await act("note", "Asked the platform team for a token")).status_code == 200
    escalated = (await act("escalate", "It's production logs")).json()["data"]
    assert (escalated["severity"], escalated["escalated"]) == ("high", True)
    closed = (await act("close", "Token added to the Loki box")).json()["data"]
    assert (closed["status"], closed["close_reason"]) == ("closed", "Token added to the Loki box")
    assert (await act("note", "late")).json()["error"]["code"] == "FINDING_CLOSED"

    # Seen again after it was closed, it opens anew; the old one can't be reopened beside it.
    await activities(session_factory).sweep(SweepRequest(product="RITESYNC"))
    assert (await act("reopen", "Not fixed")).json()["error"]["code"] == "FINDING_OPEN_AGAIN"
    detail = (await db_client.get(f"/api/v1/security/findings/{loki['id']}", headers=oncall)).json()
    assert [e["kind"] for e in detail["data"]["events"]] == [
        "opened",
        "assigned",
        "note",
        "escalated",
        "closed",
    ]
    activity = (
        await db_client.get("/api/v1/security/activity?product=RITESYNC", headers=oncall)
    ).json()["data"]
    assert activity[0]["kind"] == "opened"  # the newer finding, opened last
    coverage = (
        await db_client.get("/api/v1/security/coverage?product=RITESYNC", headers=oncall)
    ).json()["data"]
    states = {(c["environment"], c["detection"]): c["state"] for c in coverage}
    assert states[("LOCAL_STACK", RISKY_SETTINGS)] == "running"
    assert states[("STALLION_PROD", RISKY_SETTINGS)] == "no_source"
