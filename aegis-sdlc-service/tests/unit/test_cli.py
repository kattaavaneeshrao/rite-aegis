from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from aegis_sdlc.cli import app
from aegis_sdlc.security.keys import LocalKeySigner

runner = CliRunner()


def test_generate_signing_key_writes_a_loadable_private_key(tmp_path: Path) -> None:
    out = tmp_path / "sdlc.pem"
    result = runner.invoke(app, ["generate-signing-key", "--out", str(out)])
    assert result.exit_code == 0
    assert LocalKeySigner.from_file(out, "sdlc-1", "local").key_id == "sdlc-1"


def test_generate_signing_key_never_overwrites(tmp_path: Path) -> None:
    out = tmp_path / "sdlc.pem"
    out.write_text("keep me")
    result = runner.invoke(app, ["generate-signing-key", "--out", str(out)])
    assert result.exit_code == 1
    assert out.read_text() == "keep me"


def test_repo_set_app_refuses_a_bad_url_or_auth_name_before_the_database() -> None:
    base = ["repo", "set-app", "aegis", "acme", "shop"]
    not_http = runner.invoke(app, [*base, "--url", "ftp://app.example.test"])
    assert not_http.exit_code == 2
    with_password = runner.invoke(app, [*base, "--url", "https://user:pw@app.example.test"])
    assert with_password.exit_code == 2
    bad_version = runner.invoke(app, [*base, "--url", "https://app.example.test", "--version-url", "nope"])
    assert bad_version.exit_code == 2
    bad_env = runner.invoke(app, [*base, "--url", "https://app.example.test", "--auth-env", "1 BAD"])
    assert bad_env.exit_code == 1
    assert "--auth-env must be an environment variable name" in bad_env.output


def test_beat_keeps_its_schedule_outside_the_working_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    # the runtime image's working directory is not writable for the unprivileged user: beat died on its schedule file
    from aegis_sdlc.celery_app import celery_app

    started: list[list[str]] = []
    monkeypatch.setattr(celery_app, "start", started.append)
    monkeypatch.delenv("SDLC_BEAT_SCHEDULE_FILE", raising=False)
    assert runner.invoke(app, ["beat"]).exit_code == 0
    assert started == [["beat", "--loglevel=INFO", "--schedule", "/tmp/celerybeat-schedule"]]
    started.clear()
    monkeypatch.setenv("SDLC_BEAT_SCHEDULE_FILE", "/var/run/beat.db")
    assert runner.invoke(app, ["beat"]).exit_code == 0
    assert started == [["beat", "--loglevel=INFO", "--schedule", "/var/run/beat.db"]]
