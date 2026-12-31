"""The rule-free checks (story 07): new error type, error-rate spike, freshness, silence."""

import json
from datetime import UTC, datetime, timedelta

import jsonschema
from aegis_connector.events import EventFactory, InstanceIdentity, SignalEvent
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.schemas.signals import Candidate, json_schemas
from app.services.app_settings import AppOverrides
from app.signals.anomaly import AnomalyChecks, AnomalySettings
from app.signals.anomaly.freshness import FreshnessConfig, FreshnessTable, load_freshness
from app.signals.anomaly.rates import Baseline
from app.signals.anomaly.store import load_state, save_baselines, save_templates
from app.signals.anomaly.templates import TemplateRecord, template_id
from app.signals.mapping import load_mapping
from tests import replay_cases as replay

T0 = datetime(2026, 10, 14, 9, 0, 5, tzinfo=UTC)
CONFIG = AnomalySettings(
    new_error_lookback=timedelta(hours=24),
    new_error_min_lines=3,
    new_error_quiet=timedelta(0),
    spike_factor=3,
    spike_min_per_minute=10,
    silence=timedelta(seconds=120),
    min_baseline_days=3,
    persist=timedelta(minutes=10),
    group_minutes=30,
)
FACTORY = EventFactory(InstanceIdentity("ritesync-dev-loki", "RITESYNC", "DEV"))
MAPPING = load_mapping("RITESYNC")
WARM = Baseline(lines_per_minute=10, errors_per_minute=1, samples=7)
LOADER = ("RITESYNC", "DEV", "ritesync-loader")


def line(
    message: str,
    *,
    at: datetime = T0,
    level: str = "error",
    component: str = "ritesync-loader",
    **labels: str,
) -> SignalEvent:
    event = FACTORY.log(
        time=at,
        key=f"{message}|{at.isoformat()}|{component}",
        message=message,
        labels={"component": component, "level": level, **labels},
    )
    return MAPPING.apply(event)


def checks(
    *, warm: bool = True, freshness: dict[str, FreshnessConfig] | None = None
) -> AnomalyChecks:
    c = AnomalyChecks.create(CONFIG, freshness or {})
    if warm:
        c.load([], [((*LOADER, hour), Baseline(10, 1, 7)) for hour in range(24)])
    return c


def contract(candidate: Candidate) -> None:
    jsonschema.validate(
        json.loads(candidate.model_dump_json()), json_schemas()["candidate.v1.json"]
    )


ORA = "ORA-04031: unable to allocate {} bytes of shared memory"


# ---- new error type -------------------------------------------------------------------------


def test_a_new_error_type_is_raised_at_its_third_line_with_all_three() -> None:
    c = checks()
    assert c.observe(line(ORA.format(4096))) == []
    assert c.observe(line(ORA.format(8192), at=T0 + timedelta(seconds=5))) == []
    [candidate] = c.observe(line(ORA.format(512), at=T0 + timedelta(seconds=9)))
    assert (candidate.kind, candidate.component, candidate.match) == (
        "new_error_type",
        "ritesync-loader",
        None,
    )
    assert len(candidate.evidence) == 3 and candidate.persisted_minutes == 0
    assert "<*>" in str(candidate.details["template"]) or "<NUM>" in str(
        candidate.details["template"]
    )
    assert candidate.group_key.startswith("anomaly:ritesync-loader:")
    contract(candidate)


def test_a_new_error_type_is_raised_again_once_it_has_held_ten_minutes() -> None:
    c = checks()
    raised = [
        x for n in range(3) for x in c.observe(line(ORA.format(n), at=T0 + timedelta(seconds=n)))
    ]
    assert len(raised) == 1
    assert c.observe(line(ORA.format(7), at=T0 + timedelta(minutes=5))) == []
    [again] = c.observe(line(ORA.format(8), at=T0 + timedelta(minutes=10, seconds=5)))
    assert again.persisted_minutes == 10
    assert again.group_key == raised[0].group_key
    assert c.observe(line(ORA.format(9), at=T0 + timedelta(minutes=15))) == []


def test_info_lines_and_known_templates_are_not_new() -> None:
    c = checks()
    assert all(
        c.observe(line(f"loaded {n} rows", level="info", at=T0 + timedelta(seconds=n))) == []
        for n in range(5)
    )
    known = checks()
    tid = template_id("ORA-04031: unable to allocate <NUM> bytes of shared memory")
    known.load(
        [
            (
                (*LOADER, tid),
                TemplateRecord(
                    "ORA-04031: unable to allocate <NUM> bytes of shared memory",
                    T0 - timedelta(days=3),
                    T0 - timedelta(days=1),
                    40,
                ),
            )
        ],
        [],
    )
    assert all(
        known.observe(line(ORA.format(n), at=T0 + timedelta(seconds=n))) == [] for n in range(5)
    )


def test_a_new_error_type_needs_no_learned_history() -> None:
    c = checks(warm=False)  # no baseline, no templates: an application's first day
    raised = [
        x for n in range(3) for x in c.observe(line(ORA.format(n), at=T0 + timedelta(seconds=n)))
    ]
    assert [x.kind for x in raised] == ["new_error_type"]
    assert len(c.templates.dirty()) == 1


def test_warnings_are_recorded_but_never_raised() -> None:
    c = checks()
    out = [
        x
        for n in range(5)
        for x in c.observe(line(ORA.format(n), level="warn", at=T0 + timedelta(seconds=n)))
    ]
    assert out == []
    assert len(c.templates.dirty()) == 1


def quiet(hours: int, *, lines: int | None = None) -> AnomalyChecks:
    c = checks(warm=False)
    values = {("RITESYNC", "", "new_error_quiet_hours"): hours}
    if lines is not None:
        values[("RITESYNC", "DEV", "new_error_min_lines")] = lines
    c.set_overrides(AppOverrides(values))
    return c


def test_a_quiet_start_learns_the_usual_errors_then_raises_only_new_ones() -> None:
    c = quiet(24)
    usual = [
        x for n in range(5) for x in c.observe(line(ORA.format(n), at=T0 + timedelta(hours=n)))
    ]
    assert usual == []  # first seen in the quiet start: the environment's usual errors
    # After the quiet start the usual error stays quiet, and a new one is raised.
    after = T0 + timedelta(hours=25)
    assert c.observe(line(ORA.format(9), at=after)) == []
    new = [
        x
        for n in range(3)
        for x in c.observe(line(f"KUP-04040: file {n} not found", at=after + timedelta(seconds=n)))
    ]
    assert [x.kind for x in new] == ["new_error_type"]


def test_an_application_can_raise_a_new_error_at_its_first_line() -> None:
    c = quiet(0, lines=1)
    [raised] = c.observe(line(ORA.format(1)))
    assert raised.kind == "new_error_type" and len(raised.evidence) == 1


# ---- error-rate spike -----------------------------------------------------------------------


def burst(c: AnomalyChecks, minute: int, errors: int) -> list[Candidate]:
    out: list[Candidate] = []
    start = T0.replace(second=0) + timedelta(minutes=minute)
    for n in range(errors):
        out += c.observe(line(f"merge failed {n}", at=start + timedelta(seconds=n % 50)))
    return out


def test_a_minute_over_three_times_its_baseline_is_a_spike() -> None:
    c = checks()
    # The minute isn't over yet. (Its lines are a new error type too; that's another check.)
    assert [x for x in burst(c, 0, 12) if x.kind == "rate_spike"] == []
    spikes = [x for x in burst(c, 1, 1) if x.kind == "rate_spike"]
    assert len(spikes) == 1
    spike = spikes[0]
    assert spike.details["errors_per_minute"] == 12
    assert spike.details["baseline_per_minute"] == 1
    contract(spike)


def test_a_minute_under_the_floor_is_not_a_spike() -> None:
    c = checks()
    burst(c, 0, 8)  # over 3 x 1, but under 10 a minute
    assert [x for x in burst(c, 1, 1) if x.kind == "rate_spike"] == []


def test_a_cold_baseline_raises_no_spike() -> None:
    c = AnomalyChecks.create(CONFIG, {})
    c.load([], [((*LOADER, T0.hour), Baseline(10, 1, samples=2))])
    burst(c, 0, 50)
    assert [x for x in burst(c, 1, 1) if x.kind == "rate_spike"] == []


def a_usual_morning(c: AnomalyChecks, day: int) -> None:
    """Five minutes of hour 9 with one error a minute, on day `day`."""
    start = T0.replace(second=0) + timedelta(days=day)
    for minute in range(5):
        c.observe(line("merge failed", at=start + timedelta(minutes=minute)))


def test_baselines_are_learned_while_running_and_warm_up_after_three_days() -> None:
    c = AnomalyChecks.create(CONFIG, {})  # nothing learned, no `learn` run
    for day in range(3):
        a_usual_morning(c, day)
    [((_, _, _, hour), baseline)] = [
        (k, b) for k, b in c.rates.baselines.items() if k[:3] == LOADER
    ]
    assert hour == 9 and baseline.dirty
    assert baseline.samples == 3  # three days seen: warm
    # The minutes it sent nothing count too: one error in five minutes isn't one a minute.
    assert baseline.errors_per_minute < 1
    # Day four: a burst over the floor is a spike, with no `learn` ever run.
    burst_start = 3 * 24 * 60 + 10
    assert [x for x in burst(c, burst_start, 15) if x.kind == "rate_spike"] == []
    assert [x for x in burst(c, burst_start + 1, 1) if x.kind == "rate_spike"]


def test_two_days_of_traffic_are_not_enough_for_a_spike() -> None:
    c = AnomalyChecks.create(CONFIG, {})
    for day in range(2):
        a_usual_morning(c, day)
    burst_start = 2 * 24 * 60 + 10
    burst(c, burst_start, 15)
    assert [x for x in burst(c, burst_start + 1, 1) if x.kind == "rate_spike"] == []


def test_a_spike_that_lasts_is_raised_again_for_the_fallback() -> None:
    c = checks()
    raised = [x for minute in range(12) for x in burst(c, minute, 15) if x.kind == "rate_spike"]
    assert [x.persisted_minutes for x in raised] == [0, 10]


def test_a_minute_nobody_closes_is_closed_by_the_tick() -> None:
    c = checks()
    burst(c, 0, 12)
    spikes = [x for x in c.tick(T0 + timedelta(minutes=3)) if x.kind == "rate_spike"]
    assert len(spikes) == 1


# ---- silence --------------------------------------------------------------------------------


def test_a_component_that_usually_logs_and_goes_quiet_is_silent() -> None:
    c = checks()
    c.observe(line("heartbeat ok", level="info"))
    assert c.tick(T0 + timedelta(seconds=60)) == []
    [silent] = [x for x in c.tick(T0 + timedelta(seconds=130)) if x.kind == "silence"]
    assert silent.details["silent_seconds"] == 130
    assert silent.evidence[0].line == "heartbeat ok"
    assert [x for x in c.tick(T0 + timedelta(seconds=140)) if x.kind == "silence"] == []
    contract(silent)
    # It speaks again: the silence is over, and a later one is a new candidate.
    c.observe(line("heartbeat ok", level="info", at=T0 + timedelta(seconds=150)))
    later = [x for x in c.tick(T0 + timedelta(seconds=300)) if x.kind == "silence"]
    assert len(later) == 1


def test_a_quiet_component_is_not_expected_to_log() -> None:
    c = AnomalyChecks.create(CONFIG, {})
    c.load([], [((*LOADER, T0.hour), Baseline(0.2, 0, 7))])
    c.observe(line("rare line", level="info"))
    assert c.tick(T0 + timedelta(minutes=10)) == []


# ---- freshness ------------------------------------------------------------------------------

FRESHNESS = {
    "RITESYNC": FreshnessConfig(
        tables=[FreshnessTable(entity="INV_SUPPLY", every_minutes=60, grace_minutes=15)]
    )
}


def load_finished(at: datetime) -> SignalEvent:
    return line(
        "load.finished INV_SUPPLY",
        level="info",
        at=at,
        event="load.finished",
        entity_id="INV_SUPPLY",
    )


def test_a_table_late_past_its_grace_has_breached() -> None:
    c = checks(freshness=FRESHNESS)
    c.observe(load_finished(T0))
    assert [x for x in c.tick(T0 + timedelta(minutes=70)) if x.kind == "freshness_breach"] == []
    [breach] = [x for x in c.tick(T0 + timedelta(minutes=80)) if x.kind == "freshness_breach"]
    assert (breach.entity, breach.details["late_minutes"]) == ("INV_SUPPLY", 5)
    contract(breach)
    c.observe(load_finished(T0 + timedelta(minutes=81)))
    assert [x for x in c.tick(T0 + timedelta(minutes=90)) if x.kind == "freshness_breach"] == []


def test_a_table_never_seen_loading_is_not_late() -> None:
    c = checks(freshness=FRESHNESS)
    assert [x for x in c.tick(T0 + timedelta(hours=5)) if x.kind == "freshness_breach"] == []


def test_ritesync_has_no_freshness_tables_until_the_ritesync_team_names_them() -> None:
    assert load_freshness("RITESYNC").tables == []


# ---- on real data: a day already watched, then replay ---------------------------------------


def learned_from_clean_day() -> AnomalyChecks:
    """DEV's clean day, watched live days ago: its error patterns are known (as the database
    keeps them across restarts), LOCAL_STACK's are not."""
    watched = AnomalyChecks.create(CONFIG, {})
    for event in replayed("clean-day"):
        watched.observe(event)
    templates = list(watched.templates.templates.items())
    for _, record in templates:
        record.first_seen -= timedelta(days=3)
    c = AnomalyChecks.create(CONFIG, {})
    c.load(templates, [])
    return c


def replayed(case: str, environment: str = "DEV") -> list[SignalEvent]:
    events = replay.as_replay(
        replay.read_fixture(replay.fixture_path("RITESYNC", case)),
        environment=environment,
        start=T0,
        run="t",
        case=case,
    )
    return [MAPPING.apply(e) for e in events]


def test_a_learned_day_replayed_raises_nothing_new() -> None:
    c = learned_from_clean_day()
    raised = [x for e in replayed("clean-day") for x in c.observe(e)]
    assert [x for x in raised if x.kind == "new_error_type"] == []


def test_an_unknown_anomaly_is_raised_once_as_a_new_error_type() -> None:
    c = learned_from_clean_day()
    raised = [x for e in replayed("unknown-anomaly") for x in c.observe(e)]
    [new] = [x for x in raised if x.kind == "new_error_type"]
    assert "ORA-04031" in new.evidence[0].line
    assert new.environment == "DEV"


def test_a_new_environment_reports_its_errors_from_the_first_day() -> None:
    c = learned_from_clean_day()  # DEV learned; LOCAL_STACK has learned nothing of its own
    raised = [x for e in replayed("unknown-anomaly", "LOCAL_STACK") for x in c.observe(e)]
    new = [x for x in raised if x.kind == "new_error_type"]
    assert any("ORA-04031" in x.evidence[0].line for x in new)
    assert {x.environment for x in new} == {"LOCAL_STACK"}


def test_a_new_environment_with_a_quiet_start_only_learns_at_first() -> None:
    c = learned_from_clean_day()
    c.set_overrides(AppOverrides({("RITESYNC", "LOCAL_STACK", "new_error_quiet_hours"): 24}))
    raised = [x for e in replayed("unknown-anomaly", "LOCAL_STACK") for x in c.observe(e)]
    assert [x for x in raised if x.kind == "new_error_type"] == []


# ---- PostgreSQL -----------------------------------------------------------------------------


async def test_learned_state_survives_a_restart(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    tid = template_id("ORA <NUM>")
    record = TemplateRecord("ORA <NUM>", T0, T0, 5)
    await save_templates(session_factory, [((*LOADER, tid), record)])
    await save_baselines(session_factory, [((*LOADER, 9), WARM)])
    # Saving again keeps the earliest first sighting and the larger count.
    later = TemplateRecord("ORA <NUM>", T0 + timedelta(hours=1), T0 + timedelta(hours=2), 9)
    await save_templates(session_factory, [((*LOADER, tid), later)])
    templates, baselines = await load_state(session_factory, ["RITESYNC"])
    [(key, loaded)] = [t for t in templates if t[0][3] == tid]
    assert (loaded.first_seen, loaded.last_seen, loaded.count) == (
        T0,
        T0 + timedelta(hours=2),
        9,
    )
    assert any(k == (*LOADER, 9) and b.samples == 7 for k, b in baselines)
