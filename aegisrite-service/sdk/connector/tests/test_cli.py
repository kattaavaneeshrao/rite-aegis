from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from aegis_connector import PollResult, cli, registry
from aegis_connector.testing import StaticLogConnector

from .support import instance_document, lines


@pytest.fixture(autouse=True)
def static_log_type(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(registry, "entry_points", lambda group, name=None: [])
    registry.register("static-log", StaticLogConnector)
    yield
    registry.unregister("static-log")


def write_instance(tmp_path: Path, **kwargs: Any) -> Path:
    kwargs.setdefault("config", {"lines": lines(3), "batchLimit": 2})
    path = tmp_path / "instance.yaml"
    path.write_text(yaml.safe_dump(instance_document(**kwargs)), encoding="utf-8")
    return path


def event_ids(captured: str) -> list[str]:
    return [json.loads(line)["id"] for line in captured.splitlines() if line.strip()]


class TestList:
    def test_lists_installed_types(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert cli.main(["list"]) == 0
        assert capsys.readouterr().out.split() == ["static-log"]

    def test_says_so_when_nothing_is_installed(
        self, capsys: pytest.CaptureFixture[str], static_log_type: None
    ) -> None:
        registry.unregister("static-log")
        assert cli.main(["list"]) == 1
        assert "no connector types" in capsys.readouterr().out


class TestValidate:
    def test_a_valid_instance(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        assert cli.main(["validate", str(write_instance(tmp_path))]) == 0
        out = capsys.readouterr().out
        assert "demo-local" in out
        assert "will reach: nothing" in out
        assert "secrets: none" in out

    def test_secrets_are_resolved_but_never_shown(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AEGIS_CLI_TOKEN", "do-not-print-me")
        path = write_instance(tmp_path, secrets={"token": "env://AEGIS_CLI_TOKEN"})
        assert cli.main(["validate", str(path)]) == 0
        captured = capsys.readouterr()
        assert "token (resolved, not shown)" in captured.out
        assert "do-not-print-me" not in captured.out + captured.err

    def test_a_missing_secret_is_reported_by_name(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("AEGIS_CLI_TOKEN", raising=False)
        path = write_instance(tmp_path, secrets={"token": "env://AEGIS_CLI_TOKEN"})
        assert cli.main(["validate", str(path)]) == 2
        assert "AEGIS_CLI_TOKEN" in capsys.readouterr().err

    def test_an_unknown_type_exits_with_a_hint(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert cli.main(["validate", str(write_instance(tmp_path, type_="loki-tail"))]) == 2
        err = capsys.readouterr().err
        assert "no connector of type 'loki-tail'" in err
        assert "hint:" in err
        assert "static-log" in err

    def test_an_invalid_config_lists_the_problem(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert cli.main(["validate", str(write_instance(tmp_path, config={"lines": 5}))]) == 2
        assert "lines" in capsys.readouterr().err

    def test_a_missing_file_exits_with_an_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert cli.main(["validate", str(tmp_path / "nope.yaml")]) == 2
        assert "cannot read" in capsys.readouterr().err


class TestTest:
    def test_a_passing_connection_test(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        assert cli.main(["test", str(write_instance(tmp_path))]) == 0
        out = capsys.readouterr().out
        assert "OK   configuration is loaded" in out
        assert "3 line(s) available" in out
        assert "connection test passed" in out

    def test_a_bad_config_exits_with_an_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert cli.main(["test", str(write_instance(tmp_path, config={}))]) == 2
        assert "hint:" in capsys.readouterr().err

    def test_a_failing_step_is_shown_with_its_hint_and_exits_one(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def failing(self: StaticLogConnector) -> Any:
            from aegis_connector import ConnectionTestReport, StepResult, StepStatus

            return ConnectionTestReport(
                steps=[
                    StepResult(
                        name="reach the server",
                        status=StepStatus.FAIL,
                        detail="timed out",
                        hint="check the firewall",
                    ),
                    StepResult(
                        name="log in", status=StepStatus.SKIPPED, detail="not run: an earlier step failed"
                    ),
                ]
            )

        monkeypatch.setattr(StaticLogConnector, "test", failing)
        assert cli.main(["test", str(write_instance(tmp_path))]) == 1
        out = capsys.readouterr().out
        assert "FAIL reach the server: timed out" in out
        assert "hint: check the firewall" in out
        assert "SKIP log in" in out
        assert "FAILED" in out


class TestRun:
    def test_once_publishes_one_batch_to_stdout(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert cli.main(["run", str(write_instance(tmp_path)), "--once"]) == 0
        captured = capsys.readouterr()
        assert len(event_ids(captured.out)) == 2  # batchLimit
        assert "published 2 event(s)" in captured.err

    def test_once_says_when_more_is_waiting_so_nobody_mistakes_a_partial_read_for_done(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        path = write_instance(tmp_path)  # 3 lines, batchLimit 2
        state = tmp_path / "state"
        messages = []
        for _ in range(3):
            assert cli.main(["run", str(path), "--once", "--state-dir", str(state)]) == 0
            messages.append(capsys.readouterr().err.strip())
        assert messages[0] == "published 2 event(s), more pending (run again to continue)"
        assert messages[1] == "published 1 event(s)"
        assert messages[2] == "published 0 event(s)"

    def test_a_state_dir_makes_a_restart_resume(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        path = write_instance(tmp_path)
        state = tmp_path / "state"
        seen: list[str] = []
        for expected in (2, 1, 0):
            assert cli.main(["run", str(path), "--once", "--state-dir", str(state)]) == 0
            ids = event_ids(capsys.readouterr().out)
            assert len(ids) == expected
            seen.extend(ids)
        assert len(set(seen)) == 3  # every line exactly once across the three runs
        assert (state / "demo-local.cursor.json").exists()

    def test_without_a_state_dir_every_run_starts_fresh(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        path = write_instance(tmp_path)
        cli.main(["run", str(path), "--once"])
        first = event_ids(capsys.readouterr().out)
        cli.main(["run", str(path), "--once"])
        assert event_ids(capsys.readouterr().out) == first

    def test_a_jsonl_sink_writes_a_file(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        out = tmp_path / "events.jsonl"
        assert cli.main(["run", str(write_instance(tmp_path)), "--once", "--sink", f"jsonl:{out}"]) == 0
        assert capsys.readouterr().out == ""
        assert len(event_ids(out.read_text(encoding="utf-8"))) == 2

    @pytest.mark.parametrize("sink", ["kafka", "jsonl:", ""])
    def test_an_unknown_sink_is_an_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], sink: str
    ) -> None:
        assert cli.main(["run", str(write_instance(tmp_path)), "--once", "--sink", sink]) == 2
        assert "unknown sink" in capsys.readouterr().err

    def test_continuous_mode_runs_until_stopped(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        stop = asyncio.Event()

        class StopsAfterDraining(StaticLogConnector):
            async def poll(self, cursor: str | None) -> PollResult:
                result = await super().poll(cursor)
                if not result.has_more:
                    stop.set()
                return result

        registry.register("static-log", StopsAfterDraining)
        path = write_instance(tmp_path)
        exit_code = asyncio.run(cli._run(path, "stdout", None, False, stop))
        assert exit_code == 0
        assert len(event_ids(capsys.readouterr().out)) == 3  # both batches were drained

    def test_continuous_mode_exits_one_when_the_instance_fails(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from aegis_connector import AuthError

        async def rejected(self: StaticLogConnector, cursor: str | None) -> PollResult:
            raise AuthError("the token was rejected")

        monkeypatch.setattr(StaticLogConnector, "poll", rejected)
        exit_code = asyncio.run(cli._run(write_instance(tmp_path), "stdout", None, False))
        assert exit_code == 1
        assert "the token was rejected" in capsys.readouterr().err

    def test_ctrl_c_exits_cleanly(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def interrupted(*_: Any, **__: Any) -> int:
            raise KeyboardInterrupt

        monkeypatch.setattr(asyncio, "run", lambda coroutine: (coroutine.close(), interrupted())[1])
        assert cli.main(["run", str(write_instance(tmp_path))]) == 0
