"""The signals service reads its Loki sources from each environment's saved System Map, and
follows changes without a restart (story M-04)."""

import asyncio
import uuid
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from aegis_connector.runner import RunnerStatus
from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.v1.maps import get_secret_box
from app.integrations.secrets import SecretBox
from app.integrations.sources import (
    FailedSource,
    MapSources,
    load_sources,
    source_from_component,
)
from app.main import app
from app.models.product import Environment, Product
from app.models.system_map import MapSecret, MapVersion
from app.services.log_settings import no_mapping
from app.settings import LokiSource, SettingsError
from app.signals import service
from app.signals.probes import probe_targets

TOKEN = "glsa_loki_reader_token_7c2e"
VALUES = {
    "url": "https://loki.example.com:3100/",
    "selector": '{job="rite-sync"}',
    "auth": "Bearer token",
    "poll_seconds": 3,
    "tenant": "",
}


def loki(**values: Any) -> dict[str, Any]:
    return {"id": "c-loki", "type": "loki", "name": "Loki", "x": 1, "y": 1, "values": values}


def source(env: str = "DEV", product: str = "RITESYNC", **changes: Any) -> LokiSource:
    built = source_from_component(product, env, loki(**VALUES), {"token": TOKEN}, {"token": "a"})
    return replace(built, **changes)


# --- From a saved component to a source ---


def test_a_saved_loki_becomes_a_source_with_its_secret_in_memory_only() -> None:
    found = source()
    assert (found.url, found.auth, found.poll_seconds, found.tenant) == (
        "https://loki.example.com:3100",
        "bearer",
        3.0,
        None,
    )
    assert found.secrets == {"token": TOKEN} and TOKEN not in repr(found)
    basic = source_from_component(
        "RITESYNC",
        "DEV",
        loki(**{**VALUES, "auth": "Basic", "username": "aegis"}),
        {"password": "p4ss"},
        {},
    )
    assert (basic.username, dict(basic.secrets)) == (
        "aegis",
        {"password": "p4ss", "username": "aegis"},
    )


def test_a_changed_setting_or_secret_changes_the_fingerprint() -> None:
    base = source_from_component("RITESYNC", "DEV", loki(**VALUES), {}, {"token": "live:1"})
    again = source_from_component("RITESYNC", "DEV", loki(**VALUES), {}, {"token": "live:1"})
    new_secret = source_from_component("RITESYNC", "DEV", loki(**VALUES), {}, {"token": "live:2"})
    new_selector = source_from_component(
        "RITESYNC", "DEV", loki(**{**VALUES, "selector": '{job="x"}'}), {}, {"token": "live:1"}
    )
    assert base.fingerprint == again.fingerprint
    assert len({base.fingerprint, new_secret.fingerprint, new_selector.fingerprint}) == 3


def test_the_pipeline_is_rebuilt_only_when_the_products_change() -> None:
    sources = MapSources(
        ("OTHER", "RITESYNC"), (source("DEV"), source("SIT"), source("DEV", "OTHER"))
    )
    assert sources.environments("RITESYNC") == ("DEV", "SIT")
    fewer_readers = MapSources(sources.product_keys, (source("DEV"),))
    assert fewer_readers.shape() == sources.shape()
    another_product = MapSources(("RITESYNC",), (source("DEV"),))
    assert another_product.shape() != sources.shape()


def test_an_environment_without_a_usable_loki_says_why() -> None:
    sources = MapSources(
        ("RITESYNC",), (), (FailedSource("RITESYNC", "SIT", "A secret can't be decrypted"),)
    )
    with pytest.raises(SettingsError, match="RITESYNC/SIT: A secret can't be decrypted"):
        sources.loki("RITESYNC", "SIT")
    with pytest.raises(SettingsError, match="has no Loki on its saved System Map"):
        sources.loki("RITESYNC", "DEV")


def test_a_product_without_a_log_mapping_fails_its_sources_alone() -> None:
    sources = MapSources(("NOPACK", "RITESYNC"), (source("DEV"), source("DEV", "NOPACK")))
    unmapped = {"NOPACK": no_mapping("NOPACK")}
    read, failed = service._readable(sources, unmapped)
    assert [(s.product, s.environment) for s in read] == [("RITESYNC", "DEV")]
    assert [(f.product, f.environment, f.reason, f.needs_setup) for f in failed] == [
        (
            "NOPACK",
            "DEV",
            "NOPACK has no log mapping yet; an Admin sets one under Catalog, Log mapping",
            True,  # Aegis's side is missing, not the Loki: not monitored, not down
        )
    ]
    broken = MapSources(("RITESYNC",), (), (FailedSource("RITESYNC", "SIT", "can't decrypt"),))
    assert [f.needs_setup for f in service._readable(broken, {})[1]] == [False]
    assert service._ingest_sources(read) == {("RITESYNC", "DEV")}


def test_a_product_without_a_log_mapping_is_still_probed() -> None:
    """A box that stops answering is an outage whether or not the product's logs are read: an
    application watched by probes alone still gets its incident."""
    env_id = uuid.uuid4()
    body = {
        "components": [
            {
                "id": "web",
                "type": "frontend",
                "name": "Web",
                "values": {"url": "https://web.example.com"},
            },
            {
                "id": "api",
                "type": "backend",
                "name": "API",
                "values": {"components": ["api"], "health_url": "https://api.example.com/health"},
            },
        ]
    }
    sources = MapSources(
        ("NOPACK", "RITESYNC"),
        (),
        probes=tuple(probe_targets("NOPACK", "DEV", env_id, body)),
    )
    # NOPACK has no log mapping, so none of its Loki sources are read...
    assert service._readable(sources, {"NOPACK": no_mapping("NOPACK")})[0] == []
    # ...but both of its boxes are probed.
    assert [(t.product, t.component_id) for t in service._probed(sources)] == [
        ("NOPACK", "web"),
        ("NOPACK", "api"),
    ]


# --- Readers follow the maps ---


class FakeRunner:
    def __init__(self, source: LokiSource) -> None:
        self.source = source
        self.status = RunnerStatus()
        self.closed = False

    async def run(self, stop: asyncio.Event) -> None:
        await stop.wait()

    async def aclose(self) -> None:
        self.closed = True


async def test_readers_start_restart_and_stop_as_the_maps_change() -> None:
    made: list[FakeRunner] = []

    def make(found: LokiSource) -> Any:
        made.append(FakeRunner(found))
        return made[-1]

    readers = service.Readers(make)
    dev, sit = source("DEV", fingerprint="1"), source("SIT", fingerprint="1")
    await readers.apply([dev, sit])
    assert readers.keys() == {("RITESYNC", "DEV"), ("RITESYNC", "SIT")} and len(made) == 2

    await readers.apply([dev, sit])  # nothing changed: nothing restarted
    assert len(made) == 2

    await readers.apply([replace(dev, fingerprint="2")])  # DEV changed, SIT left its map
    assert readers.keys() == {("RITESYNC", "DEV")}
    assert [r.closed for r in made] == [True, True, False]
    assert readers.statuses()[0][0].fingerprint == "2"

    await readers.stop_all()
    assert readers.keys() == set() and made[-1].closed


# --- From the database ---


@pytest.fixture
def box() -> Iterator[SecretBox]:
    sealed = SecretBox(Fernet.generate_key())
    app.dependency_overrides[get_secret_box] = lambda: sealed
    try:
        yield sealed
    finally:
        app.dependency_overrides.pop(get_secret_box, None)


async def _environment(session: AsyncSession, key: str) -> Environment:
    return (
        await session.execute(
            select(Environment)
            .join(Product, Product.id == Environment.product_id)
            .where(Product.key == "RITESYNC", Environment.key == key)
        )
    ).scalar_one()


async def _save(
    session: AsyncSession, box: SecretBox, env_key: str, values: dict[str, Any]
) -> None:
    env = await _environment(session, env_key)
    session.add(
        MapVersion(
            environment_id=env.id,
            number=1,
            body={"components": [loki(**values)], "links": []},
            tests={},
            saved_by="admin@rite.digital",
            saved_at=datetime.now(UTC),
            reason="Read its logs",
        )
    )
    session.add(
        MapSecret(
            environment_id=env.id,
            component_id="c-loki",
            field="token",
            sealed=box.seal(TOKEN),
            hint="7c2e",
            set_by="admin@rite.digital",
            set_at=datetime.now(UTC),
        )
    )
    await session.commit()


async def test_the_saved_maps_give_the_sources(
    session_factory: async_sessionmaker[AsyncSession], box: SecretBox
) -> None:
    async with session_factory() as session:
        await _save(session, box, "LOCAL_STACK", VALUES)
    sources = await load_sources(session_factory, box)
    assert "RITESYNC" in sources.products()
    found = sources.loki("RITESYNC", "LOCAL_STACK")
    assert found.secrets["token"] == TOKEN
    assert sources.environments("RITESYNC") == ("LOCAL_STACK",)  # no map, not read

    # A key that can't open the secret: not read, and listed with the reason.
    other = await load_sources(session_factory, SecretBox(Fernet.generate_key()))
    assert other.all_sources() == ()
    assert [(f.environment, "decrypted" in f.reason) for f in other.failed] == [
        ("LOCAL_STACK", True)
    ]
