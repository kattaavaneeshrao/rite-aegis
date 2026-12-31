"""Suggest from Loki (Catalog, Log mapping): code drafts a log mapping from a sample of the
application's own lines, the model is asked only about what code left thin, and nothing is saved.

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.gateway import LLMGateway
from app.ai.providers import StubProvider
from app.api.v1.catalog import get_loki_sampler, get_mapping_gateway
from app.api.v1.maps import get_secret_box
from app.core.errors import AppError
from app.integrations.secrets import SecretBox
from app.integrations.sources import source_from_component
from app.main import app
from app.models.log_settings import LogMapping
from app.models.product import Environment, Product
from app.models.system_map import MapVersion
from app.services.log_mapping_suggest import sample, suggest
from app.settings import LokiSource
from app.settings.model import ModelConfig
from app.signals.mapping_suggest import (
    SampleLine,
    check_regex,
    draft,
    judge,
    logfmt_regex,
    thin_fields,
)
from tests.helpers import auth_headers

REQUEST_IDS = [f"7f3c2a9e-{i:04d}-4b1e-9c55-1d2e3f4a5b6c" for i in range(200)]


def gateway(*replies: Any, provider: str = "stub") -> tuple[LLMGateway, StubProvider]:
    stub = StubProvider(replies=list(replies))
    config = ModelConfig(
        provider=provider,  # type: ignore[arg-type]
        base_url="",
        model="stub",
        api_key=None,
        timeout_seconds=5,
        answer_timeout_seconds=5,
        max_input_chars=24_000,
        breaker_failures=3,
        breaker_seconds=45,
        name="Test model",
        unavailable="No AI model is linked" if provider == "none" else "",
    )
    return LLMGateway(config, provider=stub), stub


def json_lines(count: int = 200) -> list[SampleLine]:
    levels = ["info", "info", "warning", "error", "debug"]
    events = ["order.created", "order.paid", "load.finished"]
    return [
        SampleLine(
            labels={"service_name": ["orders", "billing"][i % 2], "env": "dev"},
            text=json.dumps(
                {
                    "time": f"2026-11-20T10:{i % 60:02d}:00Z",
                    "level": levels[i % len(levels)],
                    "msg": f"handled order {i}",
                    "request_id": REQUEST_IDS[i],
                    "event": events[i % len(events)],
                    "table": ["ORDERS", "INVOICES", "PAYMENTS"][i % 3],
                }
            ),
        )
        for i in range(count)
    ]


def logfmt_lines(count: int = 100) -> list[SampleLine]:
    return [
        SampleLine(
            labels={"job": "scheduler"},
            text=(
                f"ts=2026-11-20T10:00:{i % 60:02d}Z level={['info', 'warn', 'err'][i % 3]} "
                f'component={["db", "queue"][i % 2]} req_id={REQUEST_IDS[i]} msg="tick {i}"'
            ),
        )
        for i in range(count)
    ]


def plain_lines(count: int = 100) -> list[SampleLine]:
    return [
        SampleLine(
            labels={"filename": "/var/log/app.log"},
            text=(
                f"2026-11-20 10:00:{i % 60:02d} {['INFO', 'ERROR', 'WARN'][i % 3]} "
                f"[{['scheduler', 'mailer'][i % 2]}] job {i} done"
            ),
        )
        for i in range(count)
    ]


def field(suggestion: Any, name: str) -> Any:
    return next(f for f in suggestion.fields if f.field == name)


# --- Code's draft ---


def test_json_logs_get_every_field_from_their_keys_and_labels() -> None:
    made = draft(json_lines(), "ORDERS", "DEV")
    fields = made.body["fields"]
    assert fields["level"] == {"json": ["level"]}
    assert fields["component"] == {"labels": ["service_name"]}
    assert fields["request_id"] == {"json": ["request_id"]}
    assert fields["entity"] == {"json": ["table"]}
    assert made.body["levels"] == {"warning": "warn"}
    assert made.body["attributes"] == {"event": {"json": ["event"]}}
    # `env` has one value, `msg` and `time` are never attributes.
    assert set(made.body["attributes"]) == {"event"}

    report = made.report("not_asked")
    assert report.formats == {"json": 200}
    assert {f.field: f.filled for f in report.fields} == {
        "level": 1.0,
        "component": 1.0,
        "entity": 1.0,
        "request_id": 1.0,
    }
    assert field(report, "level").examples[0] == "info"
    assert report.samples[0].level == "error"  # errors are shown first
    assert report.samples[0].attributes == {"event": report.samples[0].attributes["event"]}
    assert thin_fields(made.shares()) == []


def test_logfmt_logs_get_regexes_that_read_their_keys() -> None:
    made = draft(logfmt_lines(), "SCHED", "DEV")
    fields = made.body["fields"]
    assert fields["level"] == {"regex": logfmt_regex("level")}
    # A `job` label with one value would do as a component too, but the logfmt key says more
    # and fills as many lines: the better name wins.
    assert fields["component"] == {"regex": logfmt_regex("component")}
    assert fields["request_id"] == {"regex": logfmt_regex("req_id")}
    assert made.body["levels"] == {"err": "error"}
    shares = made.shares()
    assert shares["level"] == shares["component"] == shares["request_id"] == 1.0


def test_plain_text_gets_its_level_and_leaves_the_rest_to_the_model() -> None:
    made = draft(plain_lines(), "MAILER", "DEV")
    level = made.body["fields"]["level"]["regex"]
    assert "ERROR" in level and made.shares()["level"] == 1.0
    assert made.body["fields"].get("component") is None
    assert thin_fields(made.shares()) == ["component", "entity", "request_id"]
    report = made.report("not_asked")
    assert field(report, "component").note == "Not found in the sample"


def test_pino_numbers_are_levels() -> None:
    lines = [
        SampleLine({"app": "web"}, json.dumps({"level": [30, 40, 50][i % 3], "msg": "x"}))
        for i in range(30)
    ]
    made = draft(lines, "WEB", "DEV")
    assert made.body["levels"] == {"30": "info", "40": "warn", "50": "error"}
    assert made.shares()["level"] == 1.0


def test_the_better_name_wins_a_run_id_is_a_request_id_and_span_ids_are_not_kept() -> None:
    # A Celery worker's JSON lines, with a few plain lines that only have `service_name`.
    lines = [
        SampleLine(
            {"component": "worker", "service_name": "worker", "level": "INFO"},
            json.dumps(
                {
                    "msg": "task done",
                    "taskId": REQUEST_IDS[i // 6],  # a run logs several lines
                    "taskName": ["app.tasks.scrape", "app.tasks.sync"][i % 2],
                    "spanId": f"{i % 40:016x}",
                    "event": ["task.started", "task.finished"][i % 2],
                }
            ),
        )
        for i in range(97)
    ]
    lines += [SampleLine({"service_name": "unknown_service", "level": "info"}, "killed")] * 3
    made = draft(lines, "WORKER", "PROD")
    fields = made.body["fields"]
    # `component` wins where it is set; `service_name` only fills the lines it leaves.
    assert fields["component"] == {"labels": ["component", "service_name"]}
    assert fields["request_id"] == {"json": ["taskId"]}
    assert fields["entity"] == {"json": ["taskName"]}
    assert set(made.body["attributes"]) == {"event"}


def test_a_label_that_changes_on_every_line_is_not_a_component() -> None:
    lines = [SampleLine({"container": f"c-{i}"}, "INFO started") for i in range(100)]
    made = draft(lines, "WEB", "DEV")
    assert "component" not in made.body["fields"]
    report = made.report("not_asked")
    assert "stream label container: it has a different value on almost every line" in (
        field(report, "component").note or ""
    )


def test_unknown_level_spellings_are_listed() -> None:
    lines = [SampleLine({}, json.dumps({"level": "info", "msg": "x"})) for _ in range(30)]
    lines.append(SampleLine({}, json.dumps({"level": "loud", "msg": "x"})))
    report = draft(lines, "WEB", "DEV").report("not_asked")
    assert report.unknown_levels == ["loud"]


@pytest.mark.parametrize(
    ("name", "values", "problem"),
    [
        ("level", ["info", "banana", "apple"], "don't read as log levels"),
        ("request_id", ["a", "b"], "don't look like ids"),
        ("request_id", ["abcdef12"] * 20, "repeat too often"),
        ("entity", ["ORDERS"] * 20, "same value on every line"),
        ("level", ["INFO", "Warning", "crit"], None),
    ],
)
def test_values_are_judged_for_the_field(name: str, values: list[str], problem: str | None) -> None:
    found = judge(name, values)
    assert (found is None) if problem is None else (problem in (found or ""))


@pytest.mark.parametrize(
    ("regex", "problem"),
    [
        (r"\[(?P<value>\w+)\]", None),
        (r"\[(\w+)\]", "no named group 'value'"),
        (r"(?P<value>(a+)+)", "repeated group inside a repeat"),
        (r"(?P<value>\w+) \1", "back-reference"),
        (r"(?P<value>[", "doesn't compile"),
        ("x" * 300, "longer than"),
    ],
)
def test_a_regex_for_every_line_is_checked(regex: str, problem: str | None) -> None:
    found = check_regex(regex)
    assert (found is None) if problem is None else (problem in (found or ""))


# --- The model, for what code left thin ---

PLAIN_COMPONENT = {
    "fields": {
        "level": None,
        "component": {"labels": [], "json": [], "regex": r"\] ?\[?(?P<value>[a-z]+)\]"},
        "entity": None,
        "request_id": None,
    },
    "levels": {},
    "note": "The component is the word in brackets after the level.",
}


async def test_the_model_fills_a_gap_and_its_answer_is_kept_when_it_helps() -> None:
    answer = json.loads(json.dumps(PLAIN_COMPONENT))
    answer["fields"]["component"]["regex"] = r"(?:INFO|ERROR|WARN) \[(?P<value>[a-z]+)\]"
    llm, stub = gateway(answer)
    report = await suggest(plain_lines(), "MAILER", "DEV", llm=llm)
    assert report.model == "used"
    component = field(report, "component")
    assert (component.filled, component.by_model) == (1.0, True)
    assert set(component.examples) == {"scheduler", "mailer"}
    assert report.notes == ["Model: The component is the word in brackets after the level."]
    [request] = stub.requests
    assert "Fields to improve: component, entity, request_id" in json.dumps(request.messages)


async def test_a_model_answer_that_fills_nothing_more_changes_nothing() -> None:
    answer = json.loads(json.dumps(PLAIN_COMPONENT))
    answer["fields"]["component"]["regex"] = r"never (?P<value>here)"
    llm, _ = gateway(answer)
    report = await suggest(plain_lines(), "MAILER", "DEV", llm=llm)
    assert report.model == "no_change"
    assert "component" not in report.body["fields"] and report.notes == []


async def test_a_dangerous_regex_is_refused_even_after_a_retry() -> None:
    answer = json.loads(json.dumps(PLAIN_COMPONENT))
    answer["fields"]["component"]["regex"] = r"(?P<value>(\w+)+)"
    llm, stub = gateway(answer, answer)
    report = await suggest(plain_lines(), "MAILER", "DEV", llm=llm)
    assert report.model == "invalid_answer"
    assert len(stub.requests) == 2  # asked once more, with the reason
    assert "component" not in report.body["fields"]


async def test_without_a_model_or_with_it_off_code_draft_comes_back() -> None:
    llm, stub = gateway(provider="none")
    report = await suggest(plain_lines(), "MAILER", "DEV", llm=llm)
    assert report.model == "no_model" and not stub.requests
    off = await suggest(plain_lines(), "MAILER", "DEV", llm=llm, model_off="off")
    assert off.model == "off"
    paused = await suggest(plain_lines(), "MAILER", "DEV", llm=llm, model_off="paused")
    assert paused.model == "paused" and "paused" in paused.notes[0]


async def test_logs_code_reads_fully_never_reach_the_model() -> None:
    llm, stub = gateway(PLAIN_COMPONENT)
    report = await suggest(json_lines(), "ORDERS", "DEV", llm=llm)
    assert report.model == "not_asked" and not stub.requests


async def test_no_lines_is_said_plainly() -> None:
    llm, _ = gateway()
    with pytest.raises(AppError) as raised:
        await suggest([], "ORDERS", "DEV", llm=llm)
    assert raised.value.code == "NO_LINES"


# --- The sample, from the environment's Loki ---


def loki_source(**values: Any) -> LokiSource:
    component = {
        "id": "c-loki",
        "type": "loki",
        "name": "Loki",
        "values": {
            "url": "http://loki.example.com:3100",
            "selector": '{service="scheduler-service"}',
            "auth": "None",
            "poll_seconds": 15,
            **values,
        },
    }
    return source_from_component("SCHED", "DEV", component, {}, {})


def loki_answer(lines: list[str]) -> dict[str, Any]:
    return {
        "status": "success",
        "data": {
            "resultType": "streams",
            "result": [
                {
                    "stream": {"service": "scheduler-service"},
                    "values": [
                        [str(1_700_000_000_000_000_000 + i), line] for i, line in enumerate(lines)
                    ],
                }
            ],
        },
    }


async def test_the_sample_is_read_newest_first_redacted_and_widened_when_quiet() -> None:
    asked: list[httpx.Request] = []

    def server(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        quiet = len(asked) == 1
        lines = ["level=info msg=hi"] * (3 if quiet else 60)
        lines[0] = 'level=error msg="mail to jane.doe@example.com failed"'
        return httpx.Response(200, json=loki_answer(lines))

    found = await sample(
        loki_source(),
        now=datetime(2026, 11, 20, 10, tzinfo=UTC),
        transport=httpx.MockTransport(server),
    )
    assert len(asked) == 2  # an hour had 3 lines, so the last day was read
    params = [dict(r.url.params) for r in asked]
    assert {p["direction"] for p in params} == {"backward"}
    assert params[0]["query"] == '{service="scheduler-service"}'
    assert len(found) == 60
    assert "jane.doe@example.com" not in found[0].text
    assert found[0].labels == {"service": "scheduler-service"}


async def test_a_loki_that_sends_to_a_login_page_is_said_plainly() -> None:
    def grafana(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "/login"})

    with pytest.raises(AppError) as raised:
        await sample(loki_source(), transport=httpx.MockTransport(grafana))
    assert raised.value.code == "LOKI_UNREACHABLE"


# --- Against PostgreSQL ---


@pytest.fixture
def overrides() -> Iterator[dict[str, Any]]:
    box = SecretBox(Fernet.generate_key())
    llm, stub = gateway(provider="none")
    seen: dict[str, Any] = {"lines": json_lines(), "sources": [], "stub": stub}

    async def sampler(source: LokiSource) -> list[SampleLine]:
        seen["sources"].append(source)
        lines: list[SampleLine] = seen["lines"]
        return lines

    app.dependency_overrides[get_secret_box] = lambda: box
    app.dependency_overrides[get_loki_sampler] = lambda: sampler
    app.dependency_overrides[get_mapping_gateway] = lambda: llm
    try:
        yield seen
    finally:
        for dependency in (get_secret_box, get_loki_sampler, get_mapping_gateway):
            app.dependency_overrides.pop(dependency, None)


async def _save_loki(session_factory: async_sessionmaker[AsyncSession], env_key: str) -> None:
    async with session_factory() as session:
        env = (
            await session.execute(
                select(Environment)
                .join(Product, Product.id == Environment.product_id)
                .where(Product.key == "RITESYNC", Environment.key == env_key)
            )
        ).scalar_one()
        session.add(
            MapVersion(
                environment_id=env.id,
                number=1,
                body={
                    "components": [
                        {
                            "id": "c-loki",
                            "type": "loki",
                            "name": "Loki",
                            "x": 1,
                            "y": 1,
                            "values": {
                                "url": "http://loki.example.com:3100/",
                                "selector": '{job="rite-sync"}',
                                "auth": "None",
                                "poll_seconds": 15,
                            },
                        }
                    ],
                    "links": [],
                },
                tests={},
                saved_by="admin@rite.digital",
                saved_at=datetime.now(UTC),
                reason="Read its logs",
            )
        )
        await session.commit()


async def test_an_admin_gets_a_draft_from_the_environments_saved_loki_and_nothing_is_saved(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    overrides: dict[str, Any],
) -> None:
    url = "/api/v1/products/RITESYNC/log-mapping:suggest"
    admin = await auth_headers(db_client, "Admin")
    operator = await auth_headers(db_client, "Operator")

    no_loki = await db_client.post(url, json={"environment": "LOCAL_STACK"}, headers=admin)
    assert (no_loki.status_code, no_loki.json()["error"]["code"]) == (422, "NO_LOKI")
    missing = await db_client.post(url, json={"environment": "NOPE"}, headers=admin)
    assert (missing.status_code, missing.json()["error"]["code"]) == (404, "ENVIRONMENT_NOT_FOUND")

    await _save_loki(session_factory, "LOCAL_STACK")
    body = {"environment": "local_stack"}
    assert (await db_client.post(url, json=body, headers=operator)).status_code == 403
    answer = await db_client.post(url, json=body, headers=admin)
    assert answer.status_code == 200, answer.text
    data = answer.json()["data"]
    assert data["body"]["fields"]["level"] == {"json": ["level"]}
    assert [f["field"] for f in data["fields"]] == ["level", "component", "entity", "request_id"]
    assert data["model"] == "not_asked" and data["lines"] == 200
    [source] = overrides["sources"]
    assert (source.url, source.selector, source.environment) == (
        "http://loki.example.com:3100",
        '{job="rite-sync"}',
        "LOCAL_STACK",
    )
    async with session_factory() as session:
        assert (await session.execute(select(LogMapping))).first() is None

    # The draft saves as it is, through the usual save.
    saved = await db_client.put(
        "/api/v1/products/RITESYNC/log-mapping",
        json={"body": data["body"], "reason": "Drafted from DEV's logs"},
        headers=admin,
    )
    assert saved.status_code == 200, saved.text


async def test_unticking_the_model_keeps_it_out(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    overrides: dict[str, Any],
) -> None:
    await _save_loki(session_factory, "LOCAL_STACK")
    overrides["lines"] = plain_lines()
    admin = await auth_headers(db_client, "Admin")
    answer = await db_client.post(
        "/api/v1/products/RITESYNC/log-mapping:suggest",
        json={"environment": "LOCAL_STACK", "use_model": False},
        headers=admin,
    )
    assert answer.status_code == 200, answer.text
    assert answer.json()["data"]["model"] == "off"
    assert not overrides["stub"].requests
