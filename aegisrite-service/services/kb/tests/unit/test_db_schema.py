"""AEGIS_KB_DB_SCHEMA: the metadata tables in a schema of their own, so environments can share one database."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest
from pydantic import ValidationError

from aegis_kb.config import ENV_PREFIX, Settings
from aegis_kb.db import tables

SHOW = (
    "from aegis_kb.db import tables; "
    "print(tables.SCHEMA, tables.metadata.schema, tables.kb_document.c.source_id.foreign_keys.pop().target_fullname)"
)


def _import_with(schema: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, f"{ENV_PREFIX}DB_SCHEMA": schema}
    return subprocess.run([sys.executable, "-c", SHOW], env=env, capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("name", ["ai", "aegis_dev_kb", "_kb", "k" * 63])
def test_plain_names_are_accepted(name: str) -> None:
    assert tables.check_schema(name) == name


@pytest.mark.parametrize("name", ["", "Aegis", "aegis-dev", "1kb", "pg_kb", "kb;drop schema ai", "k" * 64])
def test_unsafe_names_are_refused(name: str) -> None:
    with pytest.raises(ValueError):
        tables.check_schema(name)


def test_the_default_is_ai() -> None:
    if os.environ.get(f"{ENV_PREFIX}DB_SCHEMA"):
        pytest.skip("the schema is set in this environment")
    assert tables.SCHEMA == "ai" and tables.metadata.schema == "ai"


def test_the_environment_moves_every_table_and_reference() -> None:
    done = _import_with("aegis_dev_kb")
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["aegis_dev_kb", "aegis_dev_kb", "aegis_dev_kb.kb_source.source_id"]


def test_an_unsafe_name_stops_the_import() -> None:
    done = _import_with("Aegis-Dev")
    assert done.returncode != 0 and f"{ENV_PREFIX}DB_SCHEMA" in done.stderr


def test_settings_must_agree_with_the_tables() -> None:
    assert Settings(db_schema=tables.SCHEMA).db_schema == tables.SCHEMA
    with pytest.raises(ValidationError, match="process environment"):
        Settings(db_schema="somewhere_else")
