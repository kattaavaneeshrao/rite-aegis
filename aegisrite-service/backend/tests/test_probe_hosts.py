"""The signals service reads the hosts an Admin allowed over plain http before it probes.

Those hosts are held in memory per process and the API reads them on its requests. The signals
service never did, so a box on the map at an Admin-allowed host (a RiteSync UI at
http://host.docker.internal:8080/) was refused as "only https" and shown Down although it
answered."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

import pytest

from app.integrations import addresses
from app.services import http_hosts
from app.signals import service

URL = "http://host.docker.internal:8080/"


@pytest.fixture(autouse=True)
def _no_admin_hosts() -> Any:
    addresses.set_admin_http_hosts(())
    yield
    addresses.set_admin_http_hosts(())


class FakeProbes:
    def __init__(self, stop: asyncio.Event) -> None:
        self.stop = stop
        self.problem_when_probed: str | None = "not probed"
        self.ticks = 0

    targets: list[Any] = []

    def set_usual(self, usual: Any) -> None:
        pass

    async def run_due(self, now: datetime) -> tuple[list[Any], list[Any]]:
        self.ticks += 1
        self.problem_when_probed = addresses.check_url(URL)
        self.stop.set()
        return [], []


def wire(monkeypatch: pytest.MonkeyPatch, stop: asyncio.Event, hosts: list[str]) -> list[str]:
    calls: list[str] = []

    @asynccontextmanager
    async def session() -> AsyncIterator[object]:
        yield object()

    async def refresh(_session: object, *, force: bool = False) -> None:
        calls.append("refresh")
        addresses.set_admin_http_hosts(hosts)

    async def save(*_: object, **__: object) -> None:
        return None

    async def usual(*_: object, **__: object) -> dict[Any, Any]:
        return {}

    async def sent(*_: object, **__: object) -> bool:
        return True

    async def stopped(*_: object, **__: object) -> bool:
        return True

    monkeypatch.setattr(service, "async_session_factory", session)
    monkeypatch.setattr(http_hosts, "refresh", refresh)
    monkeypatch.setattr(service, "save_probes", save)
    monkeypatch.setattr(service, "load_usual", usual)
    monkeypatch.setattr(service, "send_all", sent)
    monkeypatch.setattr(service, "_stopped", stopped)
    return calls


async def test_a_host_an_admin_allowed_is_probed_not_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stop = asyncio.Event()
    probes = FakeProbes(stop)
    calls = wire(monkeypatch, stop, ["host.docker.internal"])

    await service._probe_loop(probes, object(), stop)  # type: ignore[arg-type]

    assert calls == ["refresh"]
    assert probes.ticks == 1
    assert probes.problem_when_probed is None


async def test_a_host_nobody_allowed_is_still_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    stop = asyncio.Event()
    probes = FakeProbes(stop)
    wire(monkeypatch, stop, [])

    await service._probe_loop(probes, object(), stop)  # type: ignore[arg-type]

    assert probes.problem_when_probed is not None
    assert "only https" in probes.problem_when_probed
