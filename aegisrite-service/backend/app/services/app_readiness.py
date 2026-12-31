"""The "Add an app" checklist: how far one product's environment is set up, step by step, from what
Aegis already knows (its saved System Map, log mapping, probes, the SDLC configuration).

Each step is `done`, `missing` (nothing yet) or `failing` (set, but it does not work), with a plain
detail and where to fix it (`fix`, a place in the console the web turns into a link). Steps that
have a live check (`testable`) can be run again on demand: `run_test`. Reads only; a test changes
nothing but what it asks of the outside world (Teams and Email tests send what the map editor's
Test connection sends).
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.integrations import maps
from app.integrations.secrets import SecretBox
from app.integrations.testers import ConnectionTester
from app.integrations.types import TYPES, needs_connection_test
from app.models.log_settings import LogMapping
from app.models.product import Environment, Product
from app.models.signal_state import SignalSource
from app.sdlc.client import SdlcClient, SdlcError
from app.services import code_repository
from app.services.db_health import database_reads
from app.services.log_settings import LogSettingsError, mapping_from, no_mapping
from app.services.probe_reads import probe_reads
from app.services.system_health import SOURCE_NEEDS_SETUP

Status = Literal["done", "missing", "failing"]

STEPS = ("product", "loki", "log_mapping", "components", "database", "sdlc", "notifications")
TESTABLE = ("loki", "components", "database", "sdlc", "notifications")
# What the web links each fix to.
FIX_APPS = "apps"
FIX_MAP = "map"
FIX_LOG_MAPPING = "log_mapping"
FIX_SDLC = "sdlc"


@dataclass(frozen=True)
class Step:
    key: str
    label: str
    status: Status
    detail: str
    fix: str
    testable: bool = False


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str
    latency_ms: int


@dataclass(frozen=True)
class Readiness:
    product: str
    environment: str
    steps: list[Step]
    ready: bool = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "ready", all(s.status == "done" for s in self.steps))


def _box(body: dict[str, object] | None, *, need: str | None = None, type_key: str | None = None):  # type: ignore[no-untyped-def]
    raw = body.get("components", []) if body else []
    components = raw if isinstance(raw, list) else []
    return [
        c
        for c in components
        if (need is None or getattr(TYPES.get(c["type"]), "need", None) == need)
        and (type_key is None or c["type"] == type_key)
    ]


def _step(key: str, label: str, status: Status, detail: str, fix: str) -> Step:
    return Step(key, label, status, detail, fix, testable=key in TESTABLE)


async def readiness_of(
    session: AsyncSession,
    product: Product,
    environment: Environment,
    *,
    now: datetime | None = None,
) -> Readiness:
    now = now or datetime.now(UTC)
    version = await maps.latest(session, environment.id)
    body = version.body if version else None
    steps: list[Step] = [
        _step(
            "product", "Application registered", "done", f"{product.name} ({product.key})", FIX_APPS
        )
    ]

    # Loki: on the saved map, and as the signals service last found it.
    lokis = _box(body, need="log")
    source = await session.scalar(
        select(SignalSource).where(
            SignalSource.product == product.key, SignalSource.environment == environment.key
        )
    )
    if not lokis:
        steps.append(
            _step(
                "loki",
                "Loki connected and reachable",
                "missing",
                "No Loki on this environment's System Map: nothing is detected here.",
                FIX_MAP,
            )
        )
    elif source is not None and source.state == "failed":
        steps.append(
            _step(
                "loki",
                "Loki connected and reachable",
                "failing",
                (source.last_error or "Aegis could not read this Loki.")[:300],
                FIX_MAP,
            )
        )
    else:
        said = (
            "Aegis is reading it"
            if source is not None and source.state in ("running", "degraded")
            else "On the map and tested when saved; Aegis has not reported reading it yet"
        )
        steps.append(_step("loki", "Loki connected and reachable", "done", said, FIX_MAP))

    # The log mapping, per product.
    stored = await session.scalar(select(LogMapping).where(LogMapping.product_id == product.id))
    if stored is None or (source is not None and source.state == SOURCE_NEEDS_SETUP):
        steps.append(
            _step(
                "log_mapping",
                "Log mapping present",
                "missing",
                no_mapping(product.key),
                FIX_LOG_MAPPING,
            )
        )
    else:
        try:
            mapping_from(product.key, stored.body)
            steps.append(
                _step(
                    "log_mapping",
                    "Log mapping present",
                    "done",
                    f"Revision {stored.revision}, set by {stored.updated_by}",
                    FIX_LOG_MAPPING,
                )
            )
        except LogSettingsError as exc:
            steps.append(
                _step(
                    "log_mapping",
                    "Log mapping present",
                    "failing",
                    f"It can't be used: {exc}",
                    FIX_LOG_MAPPING,
                )
            )

    # The monitored components with an address, and the state of their last probe.
    probes = await probe_reads(session, product.key, environment, now)
    targets = [
        c
        for c in _box(body)
        if TYPES.get(c["type"]) is not None
        and TYPES[c["type"]].group == "monitored"
        and c["type"] != "database"
        and needs_connection_test(TYPES[c["type"]], c.get("values", {}))
    ]
    if not targets:
        steps.append(
            _step(
                "components",
                "System Map components with addresses",
                "missing",
                "No frontend, backend or service with an address to probe on the map.",
                FIX_MAP,
            )
        )
    else:
        down = [p for p in probes if p.status == "down"]
        unchecked = [p for p in probes if p.status == "not_checked"]
        if down:
            steps.append(
                _step(
                    "components",
                    "System Map components with addresses",
                    "failing",
                    f"{len(down)} of {len(targets)} not answering: "
                    + ", ".join(p.name for p in down[:3]),
                    FIX_MAP,
                )
            )
        elif unchecked:
            steps.append(
                _step(
                    "components",
                    "System Map components with addresses",
                    "missing",
                    f"{len(targets)} on the map; {len(unchecked)} not probed yet.",
                    FIX_MAP,
                )
            )
        else:
            steps.append(
                _step(
                    "components",
                    "System Map components with addresses",
                    "done",
                    f"{len(targets)} on the map, all answering",
                    FIX_MAP,
                )
            )

    # The database login.
    boxes = _box(body, type_key="database")
    if not boxes:
        steps.append(
            _step(
                "database",
                "Database login working",
                "missing",
                "No database on the map, so its login can't be checked.",
                FIX_MAP,
            )
        )
    else:
        reads = await database_reads(session, product.key, environment, now)
        no_login = [b for b in boxes if not b.get("values", {}).get("username")]
        bad = [r for r in reads if r.status == "down"]
        waiting = [r for r in reads if r.status == "waiting"]
        if no_login:
            steps.append(
                _step(
                    "database",
                    "Database login working",
                    "missing",
                    f"{no_login[0].get('name')} has no read-only login saved.",
                    FIX_MAP,
                )
            )
        elif bad:
            steps.append(
                _step(
                    "database",
                    "Database login working",
                    "failing",
                    f"{bad[0].name}: {(bad[0].detail or 'not answering')[:200]}",
                    FIX_MAP,
                )
            )
        elif waiting or not reads:
            steps.append(
                _step(
                    "database",
                    "Database login working",
                    "missing",
                    "Saved, but no check has run yet.",
                    FIX_MAP,
                )
            )
        else:
            steps.append(
                _step(
                    "database",
                    "Database login working",
                    "done",
                    f"{len(reads)} database{'s' if len(reads) != 1 else ''} signed in to",
                    FIX_MAP,
                )
            )

    # The SDLC repository (set under Apps, per environment, and registered with the SDLC service)
    # and the app URL it will be tested against.
    label = "SDLC repository and app URL"
    repository = await code_repository.resolve(session, product.key, environment.key)
    env_row = (await code_repository.environment_rows(session, product.key)).get(environment.key)
    app_urls = [
        c["values"]["url"]
        for c in _box(body)
        if TYPES.get(c["type"]) is not None
        and TYPES[c["type"]].group == "monitored"
        and c.get("values", {}).get("url")
    ]
    app_url = (env_row.app_url if env_row and env_row.app_url else None) or (
        app_urls[0] if app_urls else None
    )
    if not settings.sdlc_service_url:
        steps.append(
            _step(
                "sdlc",
                label,
                "missing",
                "Not set up: the SDLC service is not configured.",
                FIX_SDLC,
            )
        )
    elif repository is None:
        steps.append(
            _step(
                "sdlc",
                label,
                "missing",
                f"No code repository is set for {product.key} {environment.key}: add it under "
                "Apps, Code repository.",
                FIX_SDLC,
            )
        )
    elif repository.source == "app" and env_row is not None and not env_row.sdlc_registered_at:
        why = f" ({env_row.sdlc_message})" if env_row.sdlc_message else ""
        steps.append(
            _step(
                "sdlc",
                label,
                "missing",
                f"{repository.full_name} is saved, not yet registered with the SDLC service{why}. "
                "Open Apps, Code repository and press Retry.",
                FIX_SDLC,
            )
        )
    elif app_url is None:
        steps.append(
            _step(
                "sdlc",
                label,
                "missing",
                f"{repository.full_name} ({repository.provider}) is set; no app URL yet "
                "(add it under Apps, Code repository).",
                FIX_SDLC,
            )
        )
    else:
        steps.append(
            _step(
                "sdlc",
                label,
                "done",
                f"{repository.full_name} ({repository.provider}, {repository.base_branch}); app at "
                f"{app_url}",
                FIX_SDLC,
            )
        )

    # Who to tell.
    channels = _box(body, need="notify")
    steps.append(
        _step(
            "notifications",
            "Notifications channel set",
            "done" if channels else "missing",
            ", ".join(str(c["name"]) for c in channels)
            if channels
            else "No Teams or Email box on the map: nobody is told about incidents here.",
            FIX_MAP,
        )
    )
    return Readiness(product.key, environment.key, steps)


async def run_test(
    session: AsyncSession,
    product: Product,
    environment: Environment,
    step: str,
    *,
    box: SecretBox,
    tester: ConnectionTester,
    sdlc: SdlcClient,
) -> list[Check]:
    """Run the step's live check now. Never saved."""
    if step == "sdlc":
        if not sdlc.configured:
            return [
                Check("SDLC service", False, "Not set up: the SDLC service is not configured.", 0)
            ]
        started = datetime.now(UTC)
        try:
            await sdlc.get("/readyz")
        except SdlcError as exc:
            took = int((datetime.now(UTC) - started).total_seconds() * 1000)
            return [Check("SDLC service", False, exc.message[:300], took)]
        took = int((datetime.now(UTC) - started).total_seconds() * 1000)
        return [Check("SDLC service", True, "The service answered", took)]
    if step not in TESTABLE:
        return []
    version = await maps.latest(session, environment.id)
    body = version.body if version else None
    if step == "loki":
        wanted = {c["id"] for c in _box(body, need="log")}
    elif step == "notifications":
        wanted = {c["id"] for c in _box(body, need="notify")}
    elif step == "database":
        wanted = {c["id"] for c in _box(body, type_key="database")}
    else:
        wanted = {
            c["id"]
            for c in _box(body)
            if TYPES.get(c["type"]) is not None
            and TYPES[c["type"]].group == "monitored"
            and c["type"] != "database"
            and needs_connection_test(TYPES[c["type"]], c.get("values", {}))
        }
    if not wanted:
        return []
    types = {c["type"] for c in (body or {}).get("components", []) if c["id"] in wanted}
    out: list[Check] = []
    for component, secrets in await maps.saved_components(
        session, environment.id, box, types=types
    ):
        if component["id"] not in wanted:
            continue
        result = await tester.test(component["type"], component.get("values", {}), secrets)
        out.append(Check(str(component["name"]), result.ok, result.detail, result.latency_ms))
    return out
