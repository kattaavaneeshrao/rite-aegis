"""Per-application settings and the "Add an app" checklist (one Settings area).

Without a database: the override rules, silence detection and the probe->incident count using an
application's own value. Against PostgreSQL (skipped without TEST_DATABASE_URL): the Admin API,
its audit, the readiness checklist and its tests.
"""

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.v1.code_fix import get_sdlc_client
from app.api.v1.maps import get_secret_box, get_tester
from app.core.config import SdlcRepository, settings
from app.integrations.secrets import SecretBox
from app.integrations.testers import ConnectionResult, ConnectionTester
from app.main import app
from app.models.audit import AuditBlock
from app.models.log_settings import LogMapping
from app.models.product import Product
from app.models.signal_state import SignalSource
from app.sdlc.client import SdlcClient
from app.services import app_settings
from app.services.app_settings import AppOverrides
from app.signals.probes import Probes, ProbeTarget
from tests.helpers import auth_headers
from tests.test_anomaly_checks import LOADER, T0, checks, line
from tests.test_health_probes import PRODUCT, component, environment_of, probed, save_map

ENV = "LOCAL_STACK"
BASE = "/api/v1/settings/apps"


# --- No database ---


def test_an_environments_override_beats_the_products_which_beats_the_server() -> None:
    o = AppOverrides(
        {
            ("A", "", "silence_seconds"): 50,
            ("A", "PROD", "silence_seconds"): 20,
            ("A", "", "probe_failures_before_incident"): 7,
        }
    )
    assert o.find("A", "PROD", "silence_seconds") == 20
    assert o.find("A", "DEV", "silence_seconds") == 50
    assert o.find("B", "PROD", "silence_seconds") is None
    assert o.get("A", "DEV", "probe_failures_before_incident") == 7
    assert o.get("B", "DEV", "silence_seconds") == settings.silence_seconds


def test_the_defaults_are_the_servers_env_values() -> None:
    assert app_settings.defaults() == {
        "silence_seconds": settings.silence_seconds,
        "probe_failures_before_incident": settings.probe_failures_before_incident,
        "new_error_quiet_hours": settings.new_error_quiet_hours,
        "new_error_min_lines": settings.new_error_min_lines,
        "sdlc_watch_seconds": settings.sdlc_watch_seconds,
        "sdlc_watch_check_seconds": settings.sdlc_watch_check_seconds,
    }


def test_the_quiet_start_needs_no_env_setting() -> None:
    # Optional, so an existing .env or deployment is unchanged: unset alerts from the first error.
    from app.core.config import Settings

    assert Settings.model_fields["new_error_quiet_hours"].default == 0


def test_silence_uses_the_applications_own_timeout() -> None:
    c = checks()
    c.observe(line("heartbeat ok", level="info"))
    # The server's timeout in these tests is 120 s: 130 s of silence is silent...
    assert [x for x in c.tick(T0 + timedelta(seconds=130)) if x.kind == "silence"]

    longer = checks()
    longer.rates.set_overrides(AppOverrides({(LOADER[0], LOADER[1], "silence_seconds"): 600}))
    longer.observe(line("heartbeat ok", level="info"))
    # ...but not when this application waits 10 minutes, until it has.
    assert [x for x in longer.tick(T0 + timedelta(seconds=130)) if x.kind == "silence"] == []
    assert [x for x in longer.tick(T0 + timedelta(seconds=620)) if x.kind == "silence"]

    other = checks()
    other.rates.set_overrides(AppOverrides({("OTHERAPP", "", "silence_seconds"): 600}))
    other.observe(line("heartbeat ok", level="info"))
    assert [x for x in other.tick(T0 + timedelta(seconds=130)) if x.kind == "silence"]


def test_a_ticket_after_the_applications_own_number_of_failed_probes() -> None:
    target = ProbeTarget(
        "RITESYNC",
        "DEV",
        uuid.uuid4(),
        "web",
        "Web",
        "frontend",
        {"url": "https://app.example.com"},
    )
    fail = ConnectionResult(False, "HTTP 503", 10)

    def run(overrides: AppOverrides | None) -> int:
        p = Probes(
            ConnectionTester(), failures_before_incident=3, persist_minutes=10, group_minutes=30
        )
        if overrides:
            p.set_overrides(overrides)
        p.set_targets([target])
        for n in range(1, 10):
            if p.record(target, fail, T0 + timedelta(minutes=n))[1] is not None:
                return n
        return 0

    assert run(None) == 3
    assert run(AppOverrides({("RITESYNC", "", "probe_failures_before_incident"): 5})) == 5
    assert run(AppOverrides({("RITESYNC", "DEV", "probe_failures_before_incident"): 1})) == 1
    assert run(AppOverrides({("OTHER", "", "probe_failures_before_incident"): 1})) == 3


# --- Against PostgreSQL ---


async def test_an_admin_overrides_a_setting_and_it_is_audited(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    admin = await auth_headers(db_client, "Admin")
    read = (await db_client.get(f"{BASE}/{PRODUCT}", headers=admin)).json()["data"]
    silence = next(s for s in read["settings"] if s["key"] == "silence_seconds")
    assert silence["default"] == settings.silence_seconds
    assert (silence["product_value"], silence["environment_values"]) == (None, {})
    assert ENV in read["environments"]

    put = await db_client.put(
        f"{BASE}/{PRODUCT}/silence_seconds",
        json={"value": 900, "reason": "A quiet batch product"},
        headers=admin,
    )
    assert put.status_code == 200, put.text
    put = await db_client.put(
        f"{BASE}/{PRODUCT}/silence_seconds",
        json={"value": 60, "environment": ENV, "reason": "Here it must be quick"},
        headers=admin,
    )
    data = put.json()["data"]
    silence = next(s for s in data["settings"] if s["key"] == "silence_seconds")
    assert silence["product_value"] == 900 and silence["environment_values"] == {ENV: 60}

    async with session_factory() as session:
        env = await environment_of(session)
        product = await session.scalar(select(Product).where(Product.key == PRODUCT))
        assert product is not None
        assert (await app_settings.effective(session, product.id, env.id))["silence_seconds"] == 60
        assert (await app_settings.effective(session, product.id, None))["silence_seconds"] == 900
        assert (await app_settings.effective_by_key(session, PRODUCT, ENV))["silence_seconds"] == 60
        loaded = await app_settings.load_overrides(session)
        assert loaded.get(PRODUCT, ENV, "silence_seconds") == 60
        assert loaded.get(PRODUCT, "OTHER_ENV", "silence_seconds") == 900
        blocks = (
            await session.execute(
                select(AuditBlock).where(AuditBlock.event_type == "APP_SETTING_CHANGED")
            )
        ).scalars()
        payloads = [b.payload for b in blocks]
    assert [(p["environment"], p["from"], p["to"]) for p in payloads] == [
        (None, None, 900),
        (ENV, None, 60),
    ]

    # Back to the server's value.
    cleared = await db_client.put(
        f"{BASE}/{PRODUCT}/silence_seconds",
        json={"value": None, "environment": ENV, "reason": "Back to the product's"},
        headers=admin,
    )
    silence = next(s for s in cleared.json()["data"]["settings"] if s["key"] == "silence_seconds")
    assert silence["environment_values"] == {}


async def test_a_setting_is_checked_and_only_an_admin_changes_it(db_client: AsyncClient) -> None:
    admin = await auth_headers(db_client, "Admin")
    wrong = await db_client.put(
        f"{BASE}/{PRODUCT}/sdlc_watch_check_seconds",
        json={"value": 10_000_000, "reason": "Too big"},
        headers=admin,
    )
    assert (wrong.status_code, wrong.json()["error"]["code"]) == (422, "SETTING_OUT_OF_RANGE")
    unknown = await db_client.put(
        f"{BASE}/{PRODUCT}/nothing_here", json={"value": 5, "reason": "Odd"}, headers=admin
    )
    assert (unknown.status_code, unknown.json()["error"]["code"]) == (404, "SETTING_NOT_FOUND")
    nobody = await db_client.get(f"{BASE}/NOPE", headers=admin)
    assert nobody.status_code == 404
    operator = await auth_headers(db_client, "Operator")
    assert (await db_client.get(f"{BASE}/{PRODUCT}", headers=operator)).status_code == 403
    refused = await db_client.put(
        f"{BASE}/{PRODUCT}/silence_seconds", json={"value": 5, "reason": "Mine"}, headers=operator
    )
    assert refused.status_code == 403


async def test_the_probes_page_shows_the_applications_failure_count(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    env = await save_map(
        session_factory, component("web", "frontend", name="Web", url="https://app.example.com")
    )
    await probed(session_factory, env, "web", ok=True)
    admin = await auth_headers(db_client, "Admin")
    await db_client.put(
        f"{BASE}/{PRODUCT}/probe_failures_before_incident",
        json={"value": 9, "reason": "Flaky network"},
        headers=admin,
    )
    resp = await db_client.get(
        "/api/v1/health/probes", params={"product": PRODUCT, "environment": ENV}, headers=admin
    )
    assert [p["failures_before_incident"] for p in resp.json()["data"]] == [9]


# --- The checklist ---


class FakeTester:
    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.asked: list[str] = []

    async def test(self, type_key: str, values: Any, secrets: Any) -> ConnectionResult:
        self.asked.append(type_key)
        return ConnectionResult(self.ok, "Fine" if self.ok else "Refused", 5)


@pytest.fixture
def tester() -> Iterator[FakeTester]:
    t = FakeTester()
    app.dependency_overrides[get_tester] = lambda: t
    app.dependency_overrides[get_secret_box] = lambda: SecretBox(Fernet.generate_key())
    yield t
    app.dependency_overrides.pop(get_tester, None)
    app.dependency_overrides.pop(get_secret_box, None)
    app.dependency_overrides.pop(get_sdlc_client, None)


async def steps_of(client: AsyncClient, headers: dict[str, str]) -> dict[str, dict[str, Any]]:
    resp = await client.get(f"{BASE}/{PRODUCT}/{ENV}/readiness", headers=headers)
    assert resp.status_code == 200, resp.text
    return {s["key"]: s for s in resp.json()["data"]["steps"]}


async def test_a_bare_environment_has_every_step_missing_but_the_product(
    db_client: AsyncClient,
) -> None:
    admin = await auth_headers(db_client, "Admin")
    steps = await steps_of(db_client, admin)
    assert [s for s in steps if steps[s]["status"] == "done"] == ["product"]
    assert steps["log_mapping"]["status"] == "missing"
    assert "no log mapping" in steps["log_mapping"]["detail"]
    assert steps["sdlc"]["status"] == "missing" and "Not set up" in steps["sdlc"]["detail"]
    assert steps["loki"]["fix"] == "map" and steps["log_mapping"]["fix"] == "log_mapping"
    assert steps["loki"]["testable"] and not steps["product"]["testable"]
    assert (
        await db_client.get(f"{BASE}/{PRODUCT}/NOPE/readiness", headers=admin)
    ).status_code == 404
    operator = await auth_headers(db_client, "Operator")
    denied = await db_client.get(f"{BASE}/{PRODUCT}/{ENV}/readiness", headers=operator)
    assert denied.status_code == 403


async def test_a_set_up_environment_is_done_and_a_failure_is_shown(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = await save_map(
        session_factory,
        component("loki", "loki", name="Loki", url="https://loki.example.com"),
        component("web", "frontend", name="Web", url="https://app.example.com"),
        component("db", "database", name="Orders DB", engine="Oracle", host="db", username="ro"),
        component("teams", "teams", name="Ops channel"),
    )
    async with session_factory() as session:
        product = await session.scalar(select(Product).where(Product.key == PRODUCT))
        assert product is not None
        session.add(
            LogMapping(
                product_id=product.id,
                body={
                    "product": PRODUCT,
                    "component": {"label": "component"},
                    "level": {"label": "level"},
                    "message": {"from": "line"},
                },
                revision=1,
                updated_by="admin@rite.digital",
                updated_at=datetime.now(UTC),
            )
        )
        session.add(
            SignalSource(
                product=PRODUCT,
                environment=ENV,
                state="running",
                events_published=3,
                consecutive_failures=0,
                last_success_at=datetime.now(UTC),
                checked_at=datetime.now(UTC),
            )
        )
        await session.commit()
    await probed(session_factory, env, "web", ok=False, failures=2)
    monkeypatch.setattr(settings, "sdlc_service_url", "https://sdlc.example.com")
    monkeypatch.setattr(
        settings, "sdlc_repositories", {PRODUCT: SdlcRepository(owner="rite", name="ritesync")}
    )
    admin = await auth_headers(db_client, "Admin")

    steps = await steps_of(db_client, admin)
    assert steps["loki"]["status"] == "done"
    assert steps["log_mapping"]["status"] in ("done", "failing")  # the mapping's own rules
    assert steps["components"]["status"] == "failing" and "Web" in steps["components"]["detail"]
    assert steps["database"]["status"] == "missing"  # signed in, but not checked yet
    assert steps["sdlc"]["status"] == "done" and "rite/ritesync" in steps["sdlc"]["detail"]
    assert steps["notifications"]["status"] == "done"

    # The same component answering again.
    async with session_factory() as session:
        from app.models.system_map import ComponentProbe

        for row in (await session.execute(select(ComponentProbe))).scalars():
            row.ok, row.failures, row.checked_at = True, 0, datetime.now(UTC)
        await session.commit()
    assert (await steps_of(db_client, admin))["components"]["status"] == "done"


async def test_a_failing_loki_is_shown_with_the_reason(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await save_map(session_factory, component("loki", "loki", name="Loki", url="https://l.example"))
    async with session_factory() as session:
        session.add(
            SignalSource(
                product=PRODUCT,
                environment=ENV,
                state="failed",
                events_published=0,
                consecutive_failures=4,
                last_error="401 from Loki",
                checked_at=datetime.now(UTC),
            )
        )
        await session.commit()
    steps = await steps_of(db_client, await auth_headers(db_client, "Admin"))
    assert (steps["loki"]["status"], steps["loki"]["detail"]) == ("failing", "401 from Loki")


async def test_a_step_is_tested_on_demand(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], tester: FakeTester
) -> None:
    await save_map(
        session_factory,
        component("loki", "loki", name="Loki", url="https://loki.example.com"),
        component("web", "frontend", name="Web", url="https://app.example.com"),
    )
    admin = await auth_headers(db_client, "Admin")
    loki = await db_client.post(f"{BASE}/{PRODUCT}/{ENV}/readiness/loki:test", headers=admin)
    assert loki.json()["data"] == [{"name": "Loki", "ok": True, "detail": "Fine", "latency_ms": 5}]
    web = await db_client.post(f"{BASE}/{PRODUCT}/{ENV}/readiness/components:test", headers=admin)
    assert [c["name"] for c in web.json()["data"]] == ["Web"]
    assert tester.asked == ["loki", "frontend"]
    none = await db_client.post(f"{BASE}/{PRODUCT}/{ENV}/readiness/database:test", headers=admin)
    assert none.json()["data"] == []
    odd = await db_client.post(f"{BASE}/{PRODUCT}/{ENV}/readiness/product:test", headers=admin)
    assert (odd.status_code, odd.json()["error"]["code"]) == (422, "NOT_TESTABLE")


async def test_the_sdlc_test_says_not_set_up_or_asks_the_service(
    db_client: AsyncClient, tester: FakeTester
) -> None:
    admin = await auth_headers(db_client, "Admin")
    url = f"{BASE}/{PRODUCT}/{ENV}/readiness/sdlc:test"
    off = await db_client.post(url, headers=admin)
    assert off.json()["data"][0]["ok"] is False
    assert "Not set up" in off.json()["data"][0]["detail"]

    seen: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, json={"success": True, "data": {"status": "ready"}})

    from tests.mock_product import make_signer

    client = SdlcClient(
        base_url="https://sdlc.example.com",
        client_id="aegis",
        service_id="aegis-sdlc",
        timeout=5,
        signer=lambda: make_signer(),
        transport=httpx.MockTransport(answer),
    )
    app.dependency_overrides[get_sdlc_client] = lambda: client
    on = await db_client.post(url, headers=admin)
    assert on.json()["data"][0]["ok"] is True and seen == ["/readyz"]


@pytest.mark.usefixtures("seeded_catalog")
async def test_the_watch_uses_the_applications_own_length_and_interval(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    from app.models.incident import Incident
    from app.models.sdlc import SdlcWorkItem
    from app.repositories.incident_event_repo import IncidentTimeline
    from app.sdlc import watch as watching
    from tests.sdlc_s7_helpers import approved_fix

    fix = await approved_fix(session_factory, status="RESOLVED")
    admin = await auth_headers(db_client, "Admin")
    async with session_factory() as session:
        incident = await session.get(Incident, uuid.UUID(fix.incident_id))
        assert incident is not None
        product, environment = incident.product, incident.environment
    for key, value in (("sdlc_watch_seconds", 7200), ("sdlc_watch_check_seconds", 600)):
        resp = await db_client.put(
            f"{BASE}/{product}/{key}",
            json={"value": value, "environment": environment, "reason": "A short watch here"},
            headers=admin,
        )
        assert resp.status_code == 200, resp.text

    async with session_factory() as session:
        locked = await IncidentTimeline(session).lock(uuid.UUID(fix.incident_id))
        item = await session.get(SdlcWorkItem, fix.item_id)
        assert locked is not None and item is not None
        now = datetime.now(UTC)
        row = await watching.begin(session, locked, item, {}, now)
        await session.commit()
    assert (row.watch_until - row.started_at).total_seconds() == 7200
    assert row.check_every_seconds == 600
