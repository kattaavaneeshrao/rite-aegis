"""The signals service's tasks (story 03, detection plan section 5):

- one Loki reader (a connector runner) per environment whose saved System Map has a Loki:
  Loki -> redact -> `signals.raw.<product>`. The maps are read again every
  SIGNALS_SOURCES_REFRESH_SECONDS: a saved Loki change starts, restarts or stops its reader, with
  no restart of the service (story M-04). A new product rebuilds the whole pipeline in place;
- ingest: `signals.raw.<product>` -> map and check -> `signals.norm.<product>`, or the
  dead-letter topic with the reason;
- a status task that publishes each source's health as `aegis_signal_source_up`, and writes it
  for the console (a Loki that can't be read says why).

- the pre-filter: `signals.norm.<product>` -> rule conditions -> `candidates.<product>`,
  reloading the rules the pack sync wrote every SIGNALS_RULES_REFRESH_SECONDS.

Each consumer commits its Kafka offsets only after what it produced is written, so a crash
repeats messages but never loses one; ingest drops repeats by id, and the Detection workflow
groups repeated candidates. A write that fails is retried in place, with backoff, until it is
written or the service stops: ingest and the pre-filter have already counted those records, so
reading them again would drop them as repeats (review S2-01).
- the rule-free checks (story 07) read the same signals as the pre-filter, plus a tick every
  ANOMALY_TICK_SECONDS for silence and freshness; what they learn is saved every
  ANOMALY_FLUSH_SECONDS.
- the console's log stream (console plan C2): every normalised line the pre-filter reads is
  written to `signal_lines` every SIGNAL_LINES_FLUSH_SECONDS and kept
  SIGNAL_LINES_RETENTION_HOURS.
- probes (story M-07): each monitored component on a saved map with an address is asked
  whether it answers, every `probe_seconds`; one that stops answering becomes an `unreachable`
  candidate (app.signals.probes). Probes don't need a log mapping or a Loki: an application
  watched by probes alone still gets an incident when a box goes down.
"""

import asyncio
import contextlib
import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from aegis_connector import ConnectorRunner, FileCursorStore, RunnerState, registry
from aegis_connector.events import SignalEvent
from aegis_connector.runner import RunnerStatus
from aiokafka import AIOKafkaConsumer, AIOKafkaProducer
from aiokafka.structs import ConsumerRecord

from app.core.config import settings
from app.core.database import async_session_factory
from app.core.metrics import CANDIDATES, INGEST_LAG, SIGNAL_SOURCE_UP, SIGNALS, SIGNALS_DLQ
from app.integrations.db_monitor import DbThresholds
from app.integrations.secrets import SecretBox, secret_box
from app.integrations.sources import FailedSource, MapSources, load_sources
from app.integrations.testers import ConnectionTester
from app.schemas.signals import Candidate, topic
from app.services import http_hosts
from app.services.app_settings import load_overrides
from app.services.error_patterns import muted_patterns
from app.services.log_settings import read_freshness, read_mappings, revisions
from app.services.system_health import SOURCE_NEEDS_SETUP
from app.settings import LokiSource
from app.signals.anomaly import AnomalyChecks, AnomalySettings
from app.signals.anomaly.store import (
    load_state,
    prune_template_counts,
    save_baselines,
    save_last_loads,
    save_source_states,
    save_template_counts,
    save_templates,
)
from app.signals.anomaly.templates import HourCount
from app.signals.connectors import CONNECTOR_TYPE, build_instance, resolver_for
from app.signals.ingest import Duplicate, Ingest, Normalised, Rejected, SeenIds
from app.signals.kafka import KafkaSink, make_producer
from app.signals.lines import LineBuffer, prune_lines, save_lines
from app.signals.prefilter import PreFilter, load_rules
from app.signals.probes import Probes, ProbeTarget, Recovery, load_usual, save_probes
from app.signals.recovery import close_recovered
from app.signals.redaction import SignalRedactor
from app.signals.topics import ensure_topics

logger = logging.getLogger(__name__)
STATUS_INTERVAL_SECONDS = 15
MAX_RECONNECT_DELAY_SECONDS = 30.0
FIRST_RETRY_SECONDS = 1.0  # a failed write is tried again after this, then twice as long, ...
READER_STOP_SECONDS = 10.0  # a reader being replaced finishes its poll within this, or is cut
REBUILD_DELAY_SECONDS = 10.0  # after a pipeline failed to start, before trying again
USUAL_REFRESH = timedelta(minutes=5)  # how often databases' usual responses are read again
PROBE_TICK_SECONDS = 5.0  # how often due probes are looked for; each has its own interval


async def run(stop: asyncio.Event) -> None:
    """Run until `stop` is set. The integrations key is checked first: without it no map's
    secrets can be opened, and start-up stops saying so."""
    box = secret_box()
    producer = make_producer()
    await producer.start()
    try:
        while not stop.is_set():
            try:
                sources = await load_sources(async_session_factory, box)
                await _run_pipeline(sources, box, producer, stop)
            except Exception:
                logger.exception(
                    "The signals pipeline stopped; starting it again in %.0fs",
                    REBUILD_DELAY_SECONDS,
                )
                await _stopped(stop, REBUILD_DELAY_SECONDS)
    finally:
        await producer.stop()


def _readable(
    sources: MapSources, unmapped: dict[str, str]
) -> tuple[list[LokiSource], tuple[FailedSource, ...]]:
    read = [s for s in sources.all_sources() if s.product not in unmapped]
    failed = [
        FailedSource(s.product, s.environment, unmapped[s.product], needs_setup=True)
        for s in sources.all_sources()
        if s.product in unmapped
    ]
    return read, (*sources.failed, *failed)


def _probed(sources: MapSources) -> list[ProbeTarget]:
    """Every saved map's probes, whether or not the product has a log mapping: a box that stops
    answering is an outage however its logs are read, or if they aren't read at all. Its
    candidates have a topic because the pipeline makes every registered product's topics."""
    return list(sources.probes)


def _ingest_sources(read: Iterable[LokiSource]) -> set[tuple[str, str]]:
    return {(s.product, s.environment) for s in read}


async def _run_pipeline(
    sources: MapSources, box: SecretBox, producer: AIOKafkaProducer, stop: asyncio.Event
) -> None:
    """Run every task for this set of products until `stop`, or until the maps change what the
    pipeline is built for (then it returns, to be built again)."""
    # Each product's log mapping and freshness schedule, as an Admin set them (story A-04). A
    # product without a usable mapping can't be read, and says so on its sources rather than
    # stopping the others.
    async with async_session_factory() as session:
        mappings, unmapped = await read_mappings(session, list(sources.products()))
        freshness = await read_freshness(session, list(mappings))
        built = await revisions(session)
    for product, problem in unmapped.items():
        logger.error("%s can't be read: %s", product, problem)
    products = tuple(mappings)
    # Every registered product's topics, not only the mapped ones': probes run without a log
    # mapping, and their candidates go to `candidates.<product>`, which the worker consumes.
    await ensure_topics(sources.products())
    read, failed = _readable(sources, unmapped)

    redactor = SignalRedactor()
    cursors = FileCursorStore(Path(settings.signals_state_dir))
    connector_class = registry.load(CONNECTOR_TYPE)

    def make_runner(source: LokiSource) -> ConnectorRunner:
        return ConnectorRunner(
            connector_class(),
            build_instance(source),
            sink=KafkaSink(producer, topic(settings.signals_raw_topic_prefix, source.product)),
            cursors=cursors,
            resolver=resolver_for(source),
            redactor=redactor,
        )

    ingest = Ingest(mappings, _ingest_sources(read), SeenIds(settings.signals_dedupe_minutes * 60))
    prefilter = PreFilter(await load_rules(async_session_factory, products))
    logger.info("Pre-filter loaded %d rules", prefilter.rule_count)
    anomalies = AnomalyChecks.create(AnomalySettings.from_settings(settings), freshness)
    anomalies.load(*await load_state(async_session_factory, products))
    logger.info(
        "Signals: products %s; spike and silence warm for %s; %d freshness tables",
        ", ".join(products) or "none",
        ", ".join(f"{p}/{e}" for p, e in sorted(anomalies.warm_environments())) or "none",
        anomalies.freshness.table_count,
    )

    readers = Readers(make_runner)
    readers.failed = failed
    await readers.apply(read)
    probes = Probes(
        ConnectionTester(),
        failures_before_incident=settings.probe_failures_before_incident,
        persist_minutes=settings.anomaly_persist_minutes,
        group_minutes=settings.anomaly_group_minutes,
        writes_every=timedelta(minutes=settings.security_sweep_minutes),
        db=DbThresholds(
            slow_factor=settings.db_slow_factor,
            slow_min_extra_ms=settings.db_slow_min_extra_ms,
            slow_probes=settings.db_slow_probes,
            pool_warn_pct=settings.db_pool_warn_pct,
        ),
    )
    probes.set_targets(_probed(sources))
    async with async_session_factory() as session:
        overrides = await load_overrides(session)
        muted = await muted_patterns(session)
    anomalies.set_overrides(overrides)
    anomalies.templates.set_muted(muted)
    probes.set_overrides(overrides)
    rebuild = asyncio.Event()
    lines = LineBuffer(settings.signal_lines_buffer)
    tasks: list[asyncio.Task[Any]] = []
    if products:
        tasks.append(asyncio.create_task(_ingest_loop(ingest, producer, products, stop)))
        tasks.append(
            asyncio.create_task(
                _prefilter_loop(prefilter, anomalies, producer, products, stop, lines=lines)
            )
        )
    tasks.append(asyncio.create_task(_save_lines(lines, stop)))
    tasks.append(asyncio.create_task(_anomaly_ticks(anomalies, producer, stop)))
    tasks.append(asyncio.create_task(_save_learned(anomalies, stop)))
    tasks.append(asyncio.create_task(_refresh_rules(prefilter, products, stop)))
    tasks.append(asyncio.create_task(_report_status(readers, stop)))
    tasks.append(asyncio.create_task(_probe_loop(probes, producer, stop)))
    tasks.append(
        asyncio.create_task(
            _watch_sources(
                sources, built, box, readers, ingest, probes, anomalies, unmapped, rebuild, stop
            )
        )
    )
    try:
        waiting = [asyncio.create_task(stop.wait()), asyncio.create_task(rebuild.wait())]
        await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
        for task in waiting:
            task.cancel()
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await readers.stop_all()
        # What was learned since the last save survives the rebuild.
        with contextlib.suppress(Exception):
            await _flush_learned(anomalies, prune=False)


async def _watch_sources(
    running: MapSources,
    built: tuple[tuple[str, str, int], ...],
    box: SecretBox,
    readers: "Readers",
    ingest: Ingest,
    probes: Probes,
    anomalies: AnomalyChecks,
    unmapped: dict[str, str],
    rebuild: asyncio.Event,
    stop: asyncio.Event,
) -> None:
    """Read the saved maps again and again: start, restart or stop readers as their Loki
    changes; ask for a rebuild when the products, or their log mappings or freshness
    schedules, change."""
    while not await _stopped(stop, settings.signals_sources_refresh_seconds):
        try:
            latest = await load_sources(async_session_factory, box)
            async with async_session_factory() as session:
                now_built = await revisions(session)
                overrides = await load_overrides(session)
                muted = await muted_patterns(session)
        except Exception:
            logger.exception("Could not read the System Maps; keeping the sources as they are")
            continue
        if latest.shape() != running.shape() or now_built != built:
            logger.info("The products or their log settings changed; rebuilding the pipeline")
            rebuild.set()
            return
        read, failed = _readable(latest, unmapped)
        readers.failed = failed
        await readers.apply(read)
        ingest.set_sources(_ingest_sources(read))
        probes.set_targets(_probed(latest))
        # An Admin's per-application settings, and muted patterns, take effect without a rebuild.
        anomalies.set_overrides(overrides)
        anomalies.templates.set_muted(muted)
        probes.set_overrides(overrides)


@dataclass
class _Reader:
    source: LokiSource
    runner: ConnectorRunner
    stop: asyncio.Event
    task: "asyncio.Task[None]"


class Readers:
    """The running Loki readers, one per environment, kept in step with the saved maps."""

    def __init__(self, make_runner: Callable[[LokiSource], ConnectorRunner]) -> None:
        self._make = make_runner
        self._running: dict[tuple[str, str], _Reader] = {}
        # Lokis on saved maps that can't be read, with the reason, for the console.
        self.failed: tuple[FailedSource, ...] = ()

    async def apply(self, sources: Iterable[LokiSource]) -> None:
        """Stop readers whose Loki left its map or changed; start one for each new or changed
        Loki. A changed one carries on from its cursor."""
        wanted = {(s.product, s.environment): s for s in sources}
        for key, reader in list(self._running.items()):
            now = wanted.get(key)
            if now is None or now.fingerprint != reader.source.fingerprint:
                await self._stop(key)
                logger.info(
                    "Stopped reading %s/%s: %s",
                    *key,
                    "its Loki changed" if now else "no Loki on its map now",
                )
        for key, source in wanted.items():
            if key in self._running:
                continue
            runner = self._make(source)
            stop = asyncio.Event()
            self._running[key] = _Reader(
                source, runner, stop, asyncio.create_task(runner.run(stop))
            )
            logger.info("Reading %s/%s every %gs", *key, source.poll_seconds)

    async def _stop(self, key: tuple[str, str]) -> None:
        reader = self._running.pop(key)
        reader.stop.set()
        _, pending = await asyncio.wait({reader.task}, timeout=READER_STOP_SECONDS)
        for task in pending:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        with contextlib.suppress(Exception):
            await reader.runner.aclose()

    async def stop_all(self) -> None:
        for key in list(self._running):
            await self._stop(key)

    def statuses(self) -> list[tuple[LokiSource, RunnerStatus]]:
        return [(r.source, r.runner.status) for r in self._running.values()]

    def keys(self) -> set[tuple[str, str]]:
        return set(self._running)


@dataclass(frozen=True, slots=True)
class Outgoing:
    """A message a stage produced, written before the record it came from is committed."""

    topic: str
    value: bytes
    key: bytes | None = None


Handler = Callable[[ConsumerRecord[bytes, bytes]], list[Outgoing]]
ConsumerFactory = Callable[[list[str], str], AIOKafkaConsumer]


def _kafka_consumer(topics: list[str], group: str) -> AIOKafkaConsumer:
    return AIOKafkaConsumer(
        *topics,
        bootstrap_servers=settings.kafka_bootstrap_servers,
        group_id=group,
        enable_auto_commit=False,
        auto_offset_reset="earliest",
    )


async def _stopped(stop: asyncio.Event, seconds: float) -> bool:
    """Wait `seconds`, or less if `stop` is set; True if it was."""
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    return stop.is_set()


async def send_all(
    producer: AIOKafkaProducer, messages: list[Outgoing], stop: asyncio.Event
) -> bool:
    """Write every message, in order. Those that fail are written again, with backoff, until all
    are written (True) or `stop` is set (False). Nothing is dropped while the service runs."""
    pending, delay = messages, FIRST_RETRY_SECONDS
    while pending:
        # Queued one after another, so a partition keeps the order; then all are awaited.
        queued = [await _queue(producer, message) for message in pending]
        results = await asyncio.gather(*queued, return_exceptions=True)
        failed = [
            (message, result)
            for message, result in zip(pending, results, strict=True)
            if isinstance(result, BaseException)
        ]
        if not failed:
            return True
        pending = [message for message, _ in failed]
        logger.warning(
            "Could not write %d message(s) to %s (%s); trying again in %.1fs",
            len(pending),
            ", ".join(sorted({m.topic for m in pending})),
            failed[0][1],
            delay,
        )
        if await _stopped(stop, delay):
            return False
        delay = min(delay * 2, MAX_RECONNECT_DELAY_SECONDS)
    return True


async def _queue(producer: AIOKafkaProducer, message: Outgoing) -> asyncio.Future[Any]:
    """send() queues the message and returns the write's future. A message it couldn't queue
    (no metadata, a full buffer) becomes a failed future, retried like any other."""
    try:
        future: asyncio.Future[Any] = await producer.send(
            message.topic, value=message.value, key=message.key
        )
    except Exception as error:
        future = asyncio.get_running_loop().create_future()
        future.set_exception(error)
    return future


async def _consume(
    name: str,
    topics: list[str],
    group: str,
    handle: Handler,
    producer: AIOKafkaProducer,
    stop: asyncio.Event,
    *,
    make_consumer: ConsumerFactory = _kafka_consumer,
) -> None:
    """Consume `topics`, hand each record to `handle`, write what it produced, then commit.

    A failed write is retried in place (`send_all`), never by reading the records again: by then
    ingest has noted their ids and the pre-filter has counted them. A failure of the consumer
    itself reconnects with backoff, and uncommitted records are read again."""
    delay = 2.0
    while not stop.is_set():
        consumer = make_consumer(topics, group)
        try:
            await consumer.start()
            logger.info("%s consuming %s", name, ", ".join(topics))
            delay = 2.0
            while not stop.is_set():
                batches = await consumer.getmany(timeout_ms=1000, max_records=500)
                messages = [
                    message
                    for records in batches.values()
                    for record in records
                    for message in handle(record)
                ]
                if not await send_all(producer, messages, stop):
                    return  # stopping: what wasn't written is read again on the next start
                if batches:
                    await consumer.commit()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.warning("%s error (%s); reconnecting in %.1fs", name, error, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 1.5, MAX_RECONNECT_DELAY_SECONDS)
        finally:
            with contextlib.suppress(Exception):
                await consumer.stop()


async def _ingest_loop(
    ingest: Ingest, producer: AIOKafkaProducer, products: tuple[str, ...], stop: asyncio.Event
) -> None:
    def handle(record: ConsumerRecord[bytes, bytes]) -> list[Outgoing]:
        return _route(ingest, record)

    raw_topics = [topic(settings.signals_raw_topic_prefix, p) for p in products]
    await _consume("Ingest", raw_topics, settings.signals_ingest_group, handle, producer, stop)


def _prefilter_handler(
    prefilter: PreFilter, anomalies: AnomalyChecks, lines: LineBuffer | None = None
) -> Handler:
    def handle(record: ConsumerRecord[bytes, bytes]) -> list[Outgoing]:
        try:
            event = SignalEvent.model_validate_json(record.value or b"")
        except ValueError:
            # Ingest only writes valid signals; anything else here is not ours to judge.
            logger.warning("Skipping an unreadable normalised signal at offset %s", record.offset)
            return []
        if lines is not None:
            lines.add(event)
        raised = [*prefilter.observe(event), *anomalies.observe(event)]
        return [_candidate_message(c) for c in raised]

    return handle


async def _prefilter_loop(
    prefilter: PreFilter,
    anomalies: AnomalyChecks,
    producer: AIOKafkaProducer,
    products: tuple[str, ...],
    stop: asyncio.Event,
    *,
    lines: LineBuffer | None = None,
) -> None:
    norm_topics = [topic(settings.signals_norm_topic_prefix, p) for p in products]
    await _consume(
        "Pre-filter",
        norm_topics,
        settings.signals_prefilter_group,
        _prefilter_handler(prefilter, anomalies, lines),
        producer,
        stop,
    )


async def _save_lines(
    lines: LineBuffer,
    stop: asyncio.Event,
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    """Write waiting lines for the console's log stream, and prune old ones once a minute. A
    failed write keeps its lines for the next try (the oldest go first if it keeps failing)."""
    last_prune: datetime | None = None
    reported_drops = 0
    while not await _stopped(stop, settings.signal_lines_flush_seconds):
        rows = lines.take()
        try:
            await save_lines(async_session_factory, rows)
            moment = now()
            if last_prune is None or moment - last_prune >= timedelta(minutes=1):
                keep = timedelta(hours=settings.signal_lines_retention_hours)
                await prune_lines(async_session_factory, moment - keep)
                last_prune = moment
        except Exception:
            logger.exception("Could not write %d console log line(s); will retry", len(rows))
            lines.put_back(rows)
        if lines.dropped > reported_drops:
            logger.warning(
                "Dropped %d log line(s) for the console: Postgres is behind",
                lines.dropped - reported_drops,
            )
            reported_drops = lines.dropped


def _candidate_message(candidate: Candidate) -> Outgoing:
    CANDIDATES.labels(candidate.product, candidate.kind, candidate.match or "-").inc()
    return Outgoing(
        topic(settings.candidates_topic_prefix, candidate.product),
        candidate.model_dump_json().encode("utf-8"),
        candidate.group_key.encode("utf-8"),
    )


async def _anomaly_ticks(
    anomalies: AnomalyChecks,
    producer: AIOKafkaProducer,
    stop: asyncio.Event,
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    """Time-based checks: silence, freshness, and minutes nobody else will close. A tick's
    candidates are written before the next tick runs, however long that takes."""
    while not stop.is_set():
        messages: list[Outgoing] = []
        try:
            messages = [_candidate_message(c) for c in anomalies.tick(now())]
        except Exception:
            logger.exception("Rule-free checks tick failed; trying again next tick")
        if not await send_all(producer, messages, stop):
            return
        if await _stopped(stop, settings.anomaly_tick_seconds):
            return


async def _save_learned(
    anomalies: AnomalyChecks,
    stop: asyncio.Event,
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    """Save new templates and updated baselines, so a restart keeps what was learned; and the
    hourly template counts for the console's Log Patterns view, pruned once an hour."""
    last_prune: datetime | None = None
    while not stop.is_set():
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=settings.anomaly_flush_seconds)
        moment = now()
        prune = last_prune is None or moment - last_prune >= timedelta(hours=1)
        try:
            await _flush_learned(anomalies, prune=prune, moment=moment)
        except Exception:
            logger.exception("Could not save what the rule-free checks learned; will retry")
            continue
        if prune:
            last_prune = moment


async def _flush_learned(
    anomalies: AnomalyChecks, *, prune: bool, moment: datetime | None = None
) -> None:
    moment = moment or datetime.now(UTC)
    templates, baselines = anomalies.templates.dirty(), anomalies.rates.dirty()
    hours = anomalies.templates.dirty_hours()
    # Lines keep arriving while this awaits: save a snapshot, and only clear what it wrote.
    written = [(key, HourCount(count.template, count.count)) for key, count in hours]
    loads = anomalies.freshness.unsaved()
    await save_templates(async_session_factory, templates)
    await save_baselines(async_session_factory, baselines)
    await save_template_counts(async_session_factory, written)
    await save_last_loads(async_session_factory, loads)
    if prune:
        await prune_template_counts(async_session_factory, moment)
    for _, record in templates:
        record.dirty = False
    for _, baseline in baselines:
        baseline.dirty = False
    for (_, count), (_, saved) in zip(hours, written, strict=True):
        count.dirty = count.count != saved.count
    anomalies.templates.forget_hours_before(moment)
    for key, at in loads:
        anomalies.freshness.mark_saved(key, at)


async def _refresh_rules(
    prefilter: PreFilter, products: tuple[str, ...], stop: asyncio.Event
) -> None:
    """Reload the rules the pack sync wrote, so a sync takes effect without a restart."""
    while not stop.is_set():
        try:
            prefilter.set_rules(await load_rules(async_session_factory, products))
            logger.debug("Pre-filter has %d rules", prefilter.rule_count)
        except Exception:
            logger.exception("Could not reload rules; keeping the ones loaded")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=settings.signals_rules_refresh_seconds)


def _route(ingest: Ingest, record: ConsumerRecord[bytes, bytes]) -> list[Outgoing]:
    outcome = ingest.process(
        record.value, topic=record.topic, partition=record.partition, offset=record.offset
    )
    if isinstance(outcome, Normalised):
        event = outcome.event
        SIGNALS.labels(event.product, event.environment, "normalised").inc()
        INGEST_LAG.observe(max((datetime.now(UTC) - event.time).total_seconds(), 0.0))
        return [
            Outgoing(
                topic(settings.signals_norm_topic_prefix, event.product),
                event.to_json().encode("utf-8"),
                event.partition_key.encode("utf-8"),
            )
        ]
    if isinstance(outcome, Rejected):
        SIGNALS_DLQ.labels(outcome.code).inc()
        product = record.topic.rsplit(".", 1)[-1]
        SIGNALS.labels(product.upper(), "-", "dead_letter").inc()
        return [
            Outgoing(
                topic(settings.signals_dlq_topic_prefix, product),
                outcome.dead_letter.model_dump_json().encode("utf-8"),
            )
        ]
    if isinstance(outcome, Duplicate):
        SIGNALS.labels("-", "-", "duplicate").inc()
    return []


async def _probe_loop(
    probes: Probes,
    producer: AIOKafkaProducer,
    stop: asyncio.Event,
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    """Probe what is due, write the results for the map, then write any candidates."""
    usual_at: datetime | None = None
    # Components that answer again whose incident couldn't be closed yet (Core unreachable).
    closing: list[Recovery] = []
    while not stop.is_set():
        messages: list[Outgoing] = []
        try:
            # The hosts an Admin allowed over plain http are held per process and the API reads
            # them on its requests; this process must read them too, or a probe of a box at such
            # a host is refused ("only https") however the Admin allowed it.
            async with async_session_factory() as session:
                await http_hosts.refresh(session)
            at = now()
            if usual_at is None or at - usual_at >= USUAL_REFRESH:
                usual_at = at  # tried; a failure waits for the next refresh, probing goes on
                try:
                    # A database box's usual response, from its samples of the last 7 days.
                    probes.set_usual(await load_usual(async_session_factory, probes.targets, at))
                except Exception:
                    logger.exception("Reading databases' usual responses failed")
            outcomes, candidates = await probes.run_due(at)
            messages = [_candidate_message(c) for c in candidates]
            closing += await save_probes(async_session_factory, outcomes)
        except Exception:
            logger.exception("Probing failed; trying again next tick")
        if closing:
            closing = await close_recovered(async_session_factory, closing)
        if not await send_all(producer, messages, stop):
            return
        if await _stopped(stop, PROBE_TICK_SECONDS):
            return


async def _report_status(readers: Readers, stop: asyncio.Event) -> None:
    """Publish each source's health as a metric, and write it for the console's Services view
    (console plan C5); the API calls a state older than a few ticks unknown. A Loki on a saved
    map that can't be read is written as failed, with the reason, or as needing setup when only
    Aegis's side is missing (its product has no log mapping)."""
    while not stop.is_set():
        checked_at = datetime.now(UTC)
        states: list[dict[str, object]] = []
        for failed in readers.failed:
            SIGNAL_SOURCE_UP.labels(failed.product, failed.environment).set(0)
            states.append(
                {
                    "product": failed.product,
                    "environment": failed.environment,
                    "state": SOURCE_NEEDS_SETUP if failed.needs_setup else str(RunnerState.FAILED),
                    "events_published": 0,
                    "consecutive_failures": 0,
                    "last_success_at": None,
                    "last_error": failed.reason[:500],
                    "checked_at": checked_at,
                }
            )
        for source, status in readers.statuses():
            up = status.state in (RunnerState.RUNNING, RunnerState.STARTING)
            SIGNAL_SOURCE_UP.labels(source.product, source.environment).set(1 if up else 0)
            if status.state == RunnerState.FAILED:
                logger.error(
                    "Signal source %s/%s stopped: %s",
                    source.product,
                    source.environment,
                    status.last_error,
                )
            states.append(
                {
                    "product": source.product,
                    "environment": source.environment,
                    "state": str(status.state),
                    "events_published": status.events_published,
                    "consecutive_failures": status.consecutive_failures,
                    "last_success_at": status.last_success_at,
                    "last_error": status.last_error[:500] if status.last_error else None,
                    "checked_at": checked_at,
                }
            )
        try:
            await save_source_states(async_session_factory, states)
        except Exception:
            logger.exception("Could not write the signal sources' state; will retry")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=STATUS_INTERVAL_SECONDS)
