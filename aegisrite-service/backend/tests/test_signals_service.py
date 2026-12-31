"""The signals service's Kafka loops lose nothing when a write fails (review S2-01).

Before the fix a failed write reconnected the consumer and read the records again, but ingest had
already noted their ids (so they came back as repeats and were never written), the pre-filter had
already counted them (so nothing was raised again), and the timed checks dropped their candidates.
Now a failed write is retried in place until it is written; these fakes stand in for Kafka.
"""

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest
from aegis_connector.events import SignalEvent

from app.schemas.rule_detection import RuleDetection
from app.schemas.signals import Candidate
from app.services.packs import PACKS_DIR, read_pack
from app.signals import service
from app.signals.anomaly import AnomalyChecks
from app.signals.ingest import Ingest, SeenIds
from app.signals.mapping import load_mapping
from app.signals.prefilter import CompiledRule, PreFilter
from tests import replay_cases as replay
from tests.test_anomaly_checks import CONFIG

REPLAY_ENV = "LOCAL_STACK"
RULES = [
    CompiledRule("RITESYNC", r["code"], RuleDetection.model_validate(r["detection"]))
    for r in read_pack(PACKS_DIR / "ritesync").rules
]
NOW = datetime(2026, 10, 15, 8, 0, tzinfo=UTC)


class Record:
    def __init__(self, topic: str, offset: int, value: bytes) -> None:
        self.topic, self.partition, self.offset, self.value = topic, 0, offset, value


class FakeConsumer:
    """Hands out one batch, then sets `stop` on the next poll."""

    def __init__(self, records: list[Record], stop: asyncio.Event) -> None:
        self._records, self._stop = records, stop
        self.starts = self.commits = 0
        self._polls = 0

    async def start(self) -> None:
        self.starts += 1

    async def stop(self) -> None:
        return None

    async def getmany(self, **_: Any) -> dict[str, list[Record]]:
        self._polls += 1
        if self._polls == 1:
            return {"tp": self._records}
        self._stop.set()
        return {}

    async def commit(self) -> None:
        self.commits += 1


class FlakyProducer:
    """The first `failures` writes fail (one before it is even queued); the rest are written."""

    def __init__(self, failures: int, *, stop_after: int | None = None) -> None:
        self.failures = failures
        self.written: list[tuple[str, bytes]] = []
        self.stop_after, self.stop = stop_after, asyncio.Event()

    async def send(self, topic: str, value: bytes, key: bytes | None = None) -> Any:
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        if self.failures > 0:
            self.failures -= 1
            if self.failures == 0:
                raise RuntimeError("no metadata for the topic")
            future.set_exception(RuntimeError("broker not available"))
            return future
        self.written.append((topic, value))
        if self.stop_after is not None and len(self.written) >= self.stop_after:
            self.stop.set()
        future.set_result(None)
        return future


@pytest.fixture(autouse=True)
def quick_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service, "FIRST_RETRY_SECONDS", 0.01)


def raw_records(case: str) -> list[Record]:
    events = replay.as_replay(
        replay.read_fixture(replay.fixture_path("RITESYNC", case)),
        environment=REPLAY_ENV,
        start=NOW,
        run="s2-01",
        case=case,
    )
    return [
        Record("signals.raw.ritesync", n, event.to_json().encode())
        for n, event in enumerate(events)
    ]


async def consume(records: list[Record], handle: service.Handler, producer: Any) -> FakeConsumer:
    stop = asyncio.Event()
    consumer = FakeConsumer(records, stop)
    await asyncio.wait_for(
        service._consume(
            "Test", ["t"], "g", handle, producer, stop, make_consumer=lambda *_: consumer
        ),
        timeout=10,
    )
    return consumer


async def test_ingest_writes_every_line_once_when_the_first_writes_fail() -> None:
    records = raw_records("f01")
    ingest = Ingest(
        {"RITESYNC": load_mapping("RITESYNC")}, {("RITESYNC", REPLAY_ENV)}, SeenIds(600)
    )
    producer = FlakyProducer(failures=2)
    consumer = await consume(records, lambda r: service._route(ingest, r), producer)
    # Every line is written, once, without reading the records again; then it is committed.
    assert len(producer.written) == len(records) == 4
    assert len({value for _, value in producer.written}) == 4
    assert {t for t, _ in producer.written} == {"signals.norm.ritesync"}
    assert (consumer.starts, consumer.commits) == (1, 1)


def normalised_records(case: str) -> list[Record]:
    ingest = Ingest(
        {"RITESYNC": load_mapping("RITESYNC")}, {("RITESYNC", REPLAY_ENV)}, SeenIds(600)
    )
    messages = [m for record in raw_records(case) for m in service._route(ingest, record)]
    return [Record("signals.norm.ritesync", n, m.value) for n, m in enumerate(messages)]


async def test_the_prefilter_still_writes_its_candidate_when_the_first_write_fails() -> None:
    normalised = normalised_records("f01")
    prefilter = PreFilter(RULES)
    anomalies = AnomalyChecks.create(CONFIG, {})
    producer = FlakyProducer(failures=1)
    consumer = await consume(normalised, service._prefilter_handler(prefilter, anomalies), producer)
    [(topic, value)] = producer.written
    candidate = Candidate.model_validate_json(value)
    assert (topic, candidate.rule_code, candidate.entity) == (
        "candidates.ritesync",
        "F01",
        "STG_O2C_ORDERS",
    )
    assert (consumer.starts, consumer.commits) == (1, 1)


class OneTick:
    def __init__(self, candidate: Candidate) -> None:
        self._pending = [candidate]

    def tick(self, now: datetime) -> list[Candidate]:
        out, self._pending = self._pending, []
        return out


async def test_a_timed_checks_candidate_is_written_after_a_failed_write() -> None:
    prefilter = PreFilter(RULES)
    [candidate] = [
        c
        for record in normalised_records("f01")
        for c in prefilter.observe(SignalEvent.model_validate_json(record.value))
    ]
    producer = FlakyProducer(failures=2, stop_after=1)
    await asyncio.wait_for(
        service._anomaly_ticks(OneTick(candidate), producer, producer.stop),  # type: ignore[arg-type]
        timeout=10,
    )
    [(_, value)] = producer.written
    assert Candidate.model_validate_json(value).id == candidate.id


async def test_stopping_while_a_write_keeps_failing_commits_nothing() -> None:
    """What wasn't written is read again on the next start, by a fresh process."""
    ingest = Ingest(
        {"RITESYNC": load_mapping("RITESYNC")}, {("RITESYNC", REPLAY_ENV)}, SeenIds(600)
    )
    stop = asyncio.Event()
    consumer = FakeConsumer(raw_records("f01"), stop)
    producer = FlakyProducer(failures=10**6)
    task = asyncio.create_task(
        service._consume(
            "Test",
            ["t"],
            "g",
            lambda r: service._route(ingest, r),
            producer,
            stop,
            make_consumer=lambda *_: consumer,
        )
    )
    await asyncio.sleep(0.05)
    stop.set()
    await asyncio.wait_for(task, timeout=5)
    assert (producer.written, consumer.commits) == ([], 0)
