"""Tests against a real Loki. They are skipped unless these are set:

    AEGIS_TEST_LOKI_URL       a Loki with auth_enabled: false, e.g. http://127.0.0.1:3131
    AEGIS_TEST_LOKI_AUTH_URL  a Loki with auth_enabled: true (multi-tenant), e.g. http://127.0.0.1:3132

``docker/observability/loki/loki.yml`` suits the first; set ``auth_enabled: true`` in a copy for the second.
Every test writes to its own label value, so tests do not see each other's lines.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from aegis_connector import (
    AuthError,
    ConfigError,
    InstanceIdentity,
    SourceUnavailableError,
    StepStatus,
    with_defaults,
)

from aegis_connector_loki import LokiTailConnector

LOKI_URL = os.environ.get("AEGIS_TEST_LOKI_URL")
AUTH_URL = os.environ.get("AEGIS_TEST_LOKI_AUTH_URL")

pytestmark = pytest.mark.integration

NS = 1_000_000_000
VERIFY_SCRIPT = Path(__file__).resolve().parent.parent / "examples" / "verify_against_loki.py"
IDENTITY = InstanceIdentity(id="it-loki", product="ritesync", environment="LOCAL_STACK")
MANIFEST = LokiTailConnector.describe()

needs_loki = pytest.mark.skipif(not LOKI_URL, reason="AEGIS_TEST_LOKI_URL is not set")
needs_auth_loki = pytest.mark.skipif(not AUTH_URL, reason="AEGIS_TEST_LOKI_AUTH_URL is not set")


async def push(
    url: str, run: str, lines: list[tuple[int, str]], *, tenant: str | None = None, **labels: str
) -> None:
    body = {
        "streams": [
            {"stream": {"app": "it", "run": run, **labels}, "values": [[str(ts), text] for ts, text in lines]}
        ]
    }
    headers = {"X-Scope-OrgID": tenant} if tenant else {}
    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.post(f"{url}/loki/api/v1/push", json=body, headers=headers)
    assert response.status_code == 204, response.text


async def connect(url: str, run: str, **config: Any) -> LokiTailConnector:
    connector = LokiTailConnector()
    document = with_defaults(
        MANIFEST,
        {
            "url": url,
            "selector": f'{{run="{run}"}}',
            "lag": "1s",
            "overlap": "5s",
            "firstRunLookback": "2m",
            **config,
        },
    )
    await connector.configure(document, {}, IDENTITY)
    return connector


def new_run() -> str:
    return uuid.uuid4().hex[:12]


async def drain(connector: LokiTailConnector, cursor: str | None) -> tuple[list[str], str | None]:
    texts: list[str] = []
    for _ in range(200):
        result = await connector.poll(cursor)
        texts += [str(event.data["message"]) for event in result.events]
        cursor = result.next_cursor or cursor
        if not result.has_more:
            return texts, cursor
    raise AssertionError("never finished draining")


@needs_loki
class TestAgainstARealLoki:
    @pytest.fixture
    def url(self) -> str:
        assert LOKI_URL
        return LOKI_URL

    async def test_the_connection_test_passes_and_names_what_it_found(self, url: str) -> None:
        run = new_run()
        now = time.time_ns()
        await push(url, run, [(now - 5 * NS, "hello"), (now - 4 * NS, "world")])
        report = await (await connect(url, run)).test()
        assert report.ok, report
        assert [s.status for s in report.steps] == [StepStatus.OK] * 3
        assert "run" in report.steps[1].detail or "found lines" in report.steps[1].detail

    async def test_every_line_is_delivered_once_across_polls(self, url: str) -> None:
        run = new_run()
        connector = await connect(url, run)
        now = time.time_ns()
        await push(url, run, [(now - (10 - i) * NS, f"first {i}") for i in range(5)])
        first, cursor = await drain(connector, None)
        assert first == [f"first {i}" for i in range(5)]

        again, cursor = await drain(connector, cursor)
        assert again == []  # the overlap re-read repeats nothing

        later = time.time_ns()
        await push(url, run, [(later, "second 0"), (later + 1, "second 1")])
        await asyncio.sleep(2.5)  # the connector reads up to 1 s before now
        second, cursor = await drain(connector, cursor)
        assert second == ["second 0", "second 1"]

    async def test_a_line_that_reaches_loki_late_is_delivered_once(self, url: str) -> None:
        run = new_run()
        connector = await connect(url, run)
        now = time.time_ns()
        await push(url, run, [(now - 3 * NS, "on time")])
        first, cursor = await drain(connector, None)
        assert first == ["on time"]

        await push(url, run, [(now - 4 * NS, "late")])  # stamped before what we read, arrived afterwards
        second, cursor = await drain(connector, cursor)
        third, cursor = await drain(connector, cursor)
        assert second == ["late"]
        assert third == []

    async def test_a_backlog_larger_than_one_batch_is_drained_completely(self, url: str) -> None:
        run = new_run()
        now = time.time_ns()
        await push(url, run, [(now - 30 * NS + i * 1_000_000, f"line {i:03d}") for i in range(120)])
        delivered, _ = await drain(await connect(url, run, batchLimit=25), None)
        assert delivered == [f"line {i:03d}" for i in range(120)]

    async def test_more_lines_on_one_timestamp_than_the_batch_are_all_delivered(self, url: str) -> None:
        """Real Loki orders lines that share a timestamp; the connector must not loop or lose any of them."""
        run = new_run()
        stamp = time.time_ns() - 20 * NS
        await push(url, run, [(stamp, f"same second {i:02d}") for i in range(30)])
        delivered, _ = await drain(await connect(url, run, batchLimit=10), None)
        assert sorted(delivered) == [f"same second {i:02d}" for i in range(30)]

    async def test_a_busy_stream_and_a_quiet_one_are_both_delivered_in_full(self, url: str) -> None:
        """The shape that broke paging on a real product Loki: one chatty stream next to quiet ones."""
        run = new_run()
        now = time.time_ns()
        await push(
            url, run, [(now - 200 * NS + i * 400_000_000, f"busy {i:03d}") for i in range(300)], stream="busy"
        )
        await push(
            url, run, [(now - 190 * NS + i * 11 * NS, f"quiet {i:02d}") for i in range(10)], stream="quiet"
        )
        await push(url, run, [(now - 100 * NS, "rare 0")], stream="rare")
        delivered, _ = await drain(await connect(url, run, batchLimit=20, firstRunLookback="5m"), None)
        expected = [f"busy {i:03d}" for i in range(300)] + [f"quiet {i:02d}" for i in range(10)] + ["rare 0"]
        assert sorted(delivered) == sorted(expected)

    async def test_the_verification_script_passes_against_a_real_loki(self, url: str) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location("verify_against_loki", VERIFY_SCRIPT)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        run = new_run()
        now = time.time_ns()
        await push(
            url, run, [(now - 120 * NS + i * 300_000_000, f"line {i:03d}") for i in range(150)], stream="a"
        )
        await push(url, run, [(now - 110 * NS + i * 7 * NS, f"other {i:02d}") for i in range(12)], stream="b")
        exit_code = await asyncio.to_thread(
            module.main, ["--url", url, "--selector", f'{{run="{run}"}}', "--lookback", "10m", "--show", "0"]
        )
        assert exit_code == 0

    async def test_lokis_own_message_is_shown_for_a_selector_it_cannot_parse(self, url: str) -> None:
        connector = await connect(url, "x", selector="{app=}")
        report = await connector.test()
        step = report.first_failure
        assert step is not None
        assert step.name == "selector matches logs"
        assert "parse error" in step.detail

    async def test_a_selector_that_matches_nothing_warns_and_lists_real_labels(self, url: str) -> None:
        run = new_run()
        await push(url, run, [(time.time_ns() - 5 * NS, "x")])  # make sure Loki knows some labels
        report = await (await connect(url, "no-such-run-" + new_run())).test()
        assert report.ok
        assert report.steps[1].status is StepStatus.WARN
        assert "app" in report.steps[1].detail  # the labels Loki knows are listed

    async def test_the_health_report_reflects_a_loki_that_answers(self, url: str) -> None:
        health = await (await connect(url, new_run())).health()
        assert health.state.value == "healthy"

    async def test_a_wrong_path_prefix_is_reported_as_a_url_problem(self, url: str) -> None:
        connector = await connect(url + "/not-loki", new_run())
        with pytest.raises(ConfigError, match="404"):
            await connector.poll(None)


class TestAgainstAnUnreachableLoki:
    async def test_the_test_fails_at_the_first_step_and_a_poll_is_retryable(self) -> None:
        connector = await connect("http://127.0.0.1:9", new_run(), requestTimeout="2s")
        report = await connector.test()
        assert not report.ok
        assert report.first_failure is not None
        assert report.first_failure.name == "reach Loki and log in"
        with pytest.raises(SourceUnavailableError):
            await connector.poll(None)


@needs_auth_loki
class TestAgainstAMultiTenantLoki:
    @pytest.fixture
    def url(self) -> str:
        assert AUTH_URL
        return AUTH_URL

    async def test_without_a_tenant_loki_refuses_and_the_connector_says_so(self, url: str) -> None:
        connector = await connect(url, new_run())
        report = await connector.test()
        step = report.first_failure
        assert step is not None
        assert step.name == "reach Loki and log in"
        assert step.hint is not None
        assert "tenant" in step.hint
        with pytest.raises(AuthError):
            await connector.poll(None)

    async def test_with_the_tenant_it_reads_that_tenants_lines(self, url: str) -> None:
        run = new_run()
        now = time.time_ns()
        await push(url, run, [(now - 5 * NS, "tenant a line")], tenant="tenant-a")
        delivered, _ = await drain(await connect(url, run, tenant="tenant-a"), None)
        assert delivered == ["tenant a line"]

    async def test_another_tenant_cannot_see_the_lines(self, url: str) -> None:
        run = new_run()
        now = time.time_ns()
        await push(url, run, [(now - 5 * NS, "tenant a only")], tenant="tenant-a")
        delivered, _ = await drain(await connect(url, run, tenant="tenant-b"), None)
        assert delivered == []
