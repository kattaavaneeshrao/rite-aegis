"""The migration runs on a scratch database, so it can be taken down to base without touching the
database the other tests share."""

from __future__ import annotations

import asyncio
import importlib.util
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from aegis_sdlc.core.domain import EventType, Stage, StageRunStatus, StepKind, WorkItemStatus
from aegis_sdlc.db import migrate
from aegis_sdlc.db.migrate import MIGRATIONS_DIR
from aegis_sdlc.models.tables import Base

pytestmark = pytest.mark.integration

SCRATCH_DB = "aegis_sdlc_migration_test"
EXPECTED_TABLES = {
    "clients",
    "repositories",
    "work_items",
    "work_item_events",
    "request_nonces",
    "step_log",
    "control",
    "stage_runs",
    "questions",
    "workspaces",
    "revisions",
    "test_runs",
    "github_deliveries",
    "sub_ledger",
    "screenshots",
    "repository_apps",
    "item_inbox",
    "supervisor_memory",
}
# the app profile columns on repositories, added by 0007
APP_PROFILE_COLUMNS = {"app_url", "app_version_url", "app_write_allowed", "app_auth_env"}
# the graph's inbox and the Supervisor's memory, added by 0015
FOURTEENTH_TABLES = EXPECTED_TABLES - {"item_inbox", "supervisor_memory"}
THIRTEENTH_TABLES = FOURTEENTH_TABLES - {"repository_apps"}
TWELFTH_TABLES = THIRTEENTH_TABLES - {"screenshots"}
SIXTH_TABLES = TWELFTH_TABLES - {"sub_ledger"}
THIRD_TABLES = SIXTH_TABLES - {"test_runs", "github_deliveries"}
SECOND_TABLES = THIRD_TABLES - {"workspaces", "revisions"}
FIRST_TABLES = SECOND_TABLES - {"stage_runs", "questions"}


_OPEN_QUESTION = (
    "INSERT INTO questions (work_item_id, stage, round, question, resume_status, asked_at)"
    " SELECT id, 'planner', 0, 'which?', 'PLANNING', now() FROM work_items"
)
_TEST_RUN = (
    "INSERT INTO test_runs (work_item_id, side, base_commit, plan, status, summary, started_at, finished_at)"
    " SELECT id, '{side}', 'c', '{{}}', '{status}', '{{}}', now(), now() FROM work_items"
)


def _run_with_connection[T](url: str, work: Callable[[AsyncConnection], Awaitable[T]]) -> T:
    async def go() -> T:
        engine = create_async_engine(url, poolclass=NullPool)
        try:
            async with engine.begin() as conn:
                return await work(conn)
        finally:
            await engine.dispose()

    return asyncio.run(go())


async def _admin(database_url: str, statement: str) -> None:
    admin_url = make_url(database_url).set(database="postgres")
    engine = create_async_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            await conn.execute(sa.text(statement))
    finally:
        await engine.dispose()


@pytest.fixture
def scratch_url(database_url: str) -> Iterator[str]:
    asyncio.run(_admin(database_url, f"DROP DATABASE IF EXISTS {SCRATCH_DB}"))
    asyncio.run(_admin(database_url, f"CREATE DATABASE {SCRATCH_DB}"))
    try:
        yield make_url(database_url).set(database=SCRATCH_DB).render_as_string(hide_password=False)
    finally:
        asyncio.run(_admin(database_url, f"DROP DATABASE IF EXISTS {SCRATCH_DB}"))


async def _tables(conn: AsyncConnection) -> set[str]:
    names = await conn.run_sync(lambda sync: set(sa.inspect(sync).get_table_names()))
    return names - {"alembic_version"}


async def _work_item_columns(conn: AsyncConnection) -> set[str]:
    return await conn.run_sync(
        lambda sync: {column["name"] for column in sa.inspect(sync).get_columns("work_items")}
    )


async def _repository_columns(conn: AsyncConnection) -> set[str]:
    return await conn.run_sync(
        lambda sync: {column["name"] for column in sa.inspect(sync).get_columns("repositories")}
    )


async def _step_log_columns(conn: AsyncConnection) -> set[str]:
    return await conn.run_sync(
        lambda sync: {column["name"] for column in sa.inspect(sync).get_columns("step_log")}
    )


def test_upgrade_downgrade_upgrade(scratch_url: str) -> None:
    migrate.upgrade(scratch_url)
    assert _run_with_connection(scratch_url, _tables) == EXPECTED_TABLES
    assert APP_PROFILE_COLUMNS.issubset(_run_with_connection(scratch_url, _repository_columns))
    assert "incident_key" in _run_with_connection(scratch_url, _step_log_columns)
    assert "preview" in _run_with_connection(scratch_url, _repository_columns)

    assert {"wait_until", "last_decision_id"}.issubset(_run_with_connection(scratch_url, _work_item_columns))
    migrate.downgrade(scratch_url, "0014_repository_apps")
    assert _run_with_connection(scratch_url, _tables) == FOURTEENTH_TABLES
    assert "wait_until" not in _run_with_connection(scratch_url, _work_item_columns)

    assert "environment" in _run_with_connection(scratch_url, _work_item_columns)
    migrate.downgrade(scratch_url, "0013_screenshots")
    assert _run_with_connection(scratch_url, _tables) == THIRTEENTH_TABLES
    assert "environment" not in _run_with_connection(scratch_url, _work_item_columns)

    migrate.downgrade(scratch_url, "0012_revert_opened")
    assert _run_with_connection(scratch_url, _tables) == TWELFTH_TABLES
    assert "preview" not in _run_with_connection(scratch_url, _repository_columns)

    migrate.downgrade(scratch_url, "0006_github_adapter")
    assert _run_with_connection(scratch_url, _tables) == SIXTH_TABLES
    assert APP_PROFILE_COLUMNS.isdisjoint(_run_with_connection(scratch_url, _repository_columns))
    assert "incident_key" not in _run_with_connection(scratch_url, _step_log_columns)

    migrate.downgrade(scratch_url, "0003_workspaces")
    assert _run_with_connection(scratch_url, _tables) == THIRD_TABLES
    assert "build_override" not in _run_with_connection(scratch_url, _repository_columns)
    assert "build_plan" not in _run_with_connection(scratch_url, _work_item_columns)

    migrate.downgrade(scratch_url, "0002")
    assert _run_with_connection(scratch_url, _tables) == SECOND_TABLES
    assert "source" not in _run_with_connection(scratch_url, _repository_columns)

    migrate.downgrade(scratch_url, "0001")
    assert _run_with_connection(scratch_url, _tables) == FIRST_TABLES
    assert "next_status" not in _run_with_connection(scratch_url, _work_item_columns)

    migrate.downgrade(scratch_url, "base")
    assert _run_with_connection(scratch_url, _tables) == set()

    migrate.upgrade(scratch_url)
    assert _run_with_connection(scratch_url, _tables) == EXPECTED_TABLES


def test_global_control_row_is_inserted_and_running(scratch_url: str) -> None:
    migrate.upgrade(scratch_url)

    async def read(conn: AsyncConnection) -> list[tuple[str, bool]]:
        rows = await conn.execute(sa.text("SELECT key, stopped FROM control"))
        return [(r.key, r.stopped) for r in rows]

    assert _run_with_connection(scratch_url, read) == [("global", False)]


def test_migration_matches_orm_metadata(scratch_url: str) -> None:
    migrate.upgrade(scratch_url)

    async def diff(conn: AsyncConnection) -> list[object]:
        def compare(sync: sa.Connection) -> list[object]:
            context = MigrationContext.configure(sync, opts={"compare_type": True})
            return list(compare_metadata(context, Base.metadata))

        return await conn.run_sync(compare)

    assert _run_with_connection(scratch_url, diff) == []


def test_check_constraints_reject_bad_values(scratch_url: str) -> None:
    migrate.upgrade(scratch_url)

    async def insert_bad_rows(conn: AsyncConnection) -> None:
        await conn.execute(
            sa.text("INSERT INTO clients (id, name, webhook_url, jwks_url) VALUES ('c', 'C', 'u', 'u')")
        )
        await conn.execute(
            sa.text(
                "INSERT INTO work_items (client_id, idempotency_key, request_hash, incident_id, diagnosis_id,"
                " plan_id, approval_id, approver, requester, repo_full_name, base_branch, acceptance_check,"
                " status) VALUES ('c', 'k', 'h', 'i', 'd', 'p', 'a', 'x', 'y', 'o/n', 'main', 'chk', 'ACCEPTED')"
            )
        )
        await conn.execute(sa.text(_OPEN_QUESTION))
        for statement in (
            "INSERT INTO repositories (client_id, host, owner, name, default_base_branch)"
            " VALUES ('c', 'gitlab', 'o', 'n', 'main')",
            "INSERT INTO step_log (stage, round, kind, input, rationale, decision, output, at, prev_hash, hash)"
            " VALUES ('s', 0, 'gossip', '{}', 'r', 'd', '{}', now(), 'p', 'h')",
            "UPDATE work_items SET next_status = 'SLEEPING'",
            "INSERT INTO stage_runs (work_item_id, stage, round, status, dispatched_at)"
            " SELECT id, 'janitor', 0, 'dispatched', now() FROM work_items",
            "INSERT INTO stage_runs (work_item_id, stage, round, status, dispatched_at)"
            " SELECT id, 'planner', 0, 'napping', now() FROM work_items",
            _TEST_RUN.format(side="middle", status="finished"),
            _TEST_RUN.format(side="work", status="napping"),
            # a second open question for the same item
            _OPEN_QUESTION,
        ):
            with pytest.raises(IntegrityError):
                async with conn.begin_nested():
                    await conn.execute(sa.text(statement))

    _run_with_connection(scratch_url, insert_bad_rows)


def _migration_module(file_name: str) -> object:
    path = Path(MIGRATIONS_DIR) / "versions" / file_name
    spec = importlib.util.spec_from_file_location(f"sdlc_migration_{path.stem}", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _listed(module: object, name: str) -> list[str]:
    raw: str = getattr(module, name)
    return [item.strip().strip("'") for item in raw.split(",")]


def test_literal_lists_in_migration_match_domain_constants() -> None:
    initial = _migration_module("0001_initial.py")
    orchestrator = _migration_module("0002_orchestrator.py")
    workspaces = _migration_module("0003_workspaces.py")
    test_runs = _migration_module("0004_test_runs.py")
    step_events = _migration_module("0005_step_events.py")
    v5_flow = _migration_module("0007_v5_flow.py")
    v5_stages = _migration_module("0008_v5_stages_events.py")
    revert = _migration_module("0012_revert_opened.py")
    assert (step_events.revision, step_events.down_revision) == ("0005_step_events", "0004_test_runs")  # type: ignore[attr-defined]
    assert (test_runs.revision, test_runs.down_revision) == ("0004_test_runs", "0003_workspaces")  # type: ignore[attr-defined]
    assert (workspaces.revision, workspaces.down_revision) == ("0003_workspaces", "0002")  # type: ignore[attr-defined]
    assert (v5_flow.revision, v5_flow.down_revision) == ("0007_v5_flow", "0006_github_adapter")  # type: ignore[attr-defined]
    assert (v5_stages.revision, v5_stages.down_revision) == ("0008_v5_stages_events", "0007_v5_flow")  # type: ignore[attr-defined]

    # the newest revision's lists are the ones the domain must match: the check constraints accept exactly these
    assert set(_listed(v5_flow, "_STATUSES")) == {s.value for s in WorkItemStatus}
    assert _listed(v5_stages, "_STAGES") == [s.value for s in Stage]
    assert _listed(revert, "_EVENT_TYPES") == [t.value for t in EventType]
    assert (revert.revision, revert.down_revision) == ("0012_revert_opened", "0011_host_webhooks")  # type: ignore[attr-defined]
    assert _listed(revert, "_OLD_EVENT_TYPES") == _listed(v5_stages, "_EVENT_TYPES")
    assert _listed(initial, "_STEP_KINDS") == [k.value for k in StepKind]
    assert _listed(orchestrator, "_RUN_STATUSES") == [s.value for s in StageRunStatus]
    # the earlier revisions wrote shorter lists; every value they allowed is still allowed
    assert set(_listed(initial, "_STATUSES")) <= set(_listed(v5_flow, "_STATUSES"))
    assert set(_listed(orchestrator, "_STATUSES")) <= set(_listed(v5_flow, "_STATUSES"))
    assert set(_listed(orchestrator, "_STAGES")) <= set(_listed(v5_stages, "_STAGES"))
    assert set(_listed(initial, "_EVENT_TYPES")) <= set(_listed(revert, "_EVENT_TYPES"))
    assert set(_listed(step_events, "_NEW")) <= set(_listed(revert, "_EVENT_TYPES"))


def test_0017_keeps_old_duplicate_approvals_and_keys_the_sub_ledger_by_client(scratch_url: str) -> None:
    migrate.upgrade(scratch_url, "0016_outbox_parking")

    async def seed(conn: AsyncConnection) -> None:
        for client in ("c1", "c2"):
            await conn.execute(
                sa.text(
                    "INSERT INTO clients (id, name, webhook_url, jwks_url) VALUES (:c, 'C', 'u', 'u')"
                ).bindparams(c=client)
            )
        # one approval already used by three items (older databases allowed it), and another client's item
        for age, (client, key) in enumerate((("c1", "k1"), ("c1", "k2"), ("c1", "k3"), ("c2", "k1"))):
            await conn.execute(
                sa.text(
                    "INSERT INTO work_items (client_id, idempotency_key, request_hash, incident_id, diagnosis_id,"
                    " plan_id, approval_id, approver, requester, repo_full_name, base_branch, acceptance_check,"
                    " status, created_at) VALUES (:c, :k, 'h', 'i', 'd', 'p', 'a', 'x', 'y', 'o/n', 'main', 'chk', 'ACCEPTED',"
                    " now() + make_interval(secs => :age))"
                ).bindparams(c=client, k=key, age=float(age))
            )
        await conn.execute(sa.text("INSERT INTO sub_ledger (incident_key, client_id) VALUES ('i', 'c1')"))

    _run_with_connection(scratch_url, seed)
    migrate.upgrade(scratch_url)

    async def claims(conn: AsyncConnection) -> list[tuple[str, str, bool]]:
        rows = await conn.execute(
            sa.text(
                "SELECT client_id, idempotency_key, approval_claimed FROM work_items ORDER BY client_id, created_at, idempotency_key"
            )
        )
        return [(r.client_id, r.idempotency_key, r.approval_claimed) for r in rows]

    held = _run_with_connection(scratch_url, claims)
    # exactly one item per (client, approval) holds it: the oldest
    assert sorted(held) == sorted(
        [("c1", "k1", True), ("c1", "k2", False), ("c1", "k3", False), ("c2", "k1", True)]
    )

    async def second_use_and_second_client(conn: AsyncConnection) -> None:
        with pytest.raises(IntegrityError):
            async with conn.begin_nested():
                await conn.execute(
                    sa.text(
                        "INSERT INTO work_items (client_id, idempotency_key, request_hash, incident_id, diagnosis_id,"
                        " plan_id, approval_id, approver, requester, repo_full_name, base_branch, acceptance_check,"
                        " status) VALUES ('c2', 'k9', 'h', 'i', 'd', 'p', 'a', 'x', 'y', 'o/n', 'main', 'chk', 'ACCEPTED')"
                    )
                )
        # the same incident key under another client is another sub ledger
        await conn.execute(sa.text("INSERT INTO sub_ledger (incident_key, client_id) VALUES ('i', 'c2')"))
        with pytest.raises(IntegrityError):
            async with conn.begin_nested():
                await conn.execute(
                    sa.text("INSERT INTO sub_ledger (incident_key, client_id) VALUES ('i', 'c2')")
                )

    _run_with_connection(scratch_url, second_use_and_second_client)
