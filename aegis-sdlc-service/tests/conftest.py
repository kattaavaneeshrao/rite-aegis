"""Shared fixtures.

Integration tests use the PostgreSQL named by SDLC_DATABASE_URL (the compose `db` service) and
skip when it is not set. The schema is created once per session by running the real Alembic
migration, and every table but `control` is emptied after each test.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from aegis_sdlc.core.config import Settings
from aegis_sdlc.db import migrate
from aegis_sdlc.repositories import clients as clients_repo
from aegis_sdlc.security.keys import LocalKeySigner, generate_private_key_pem, public_jwks
from aegis_sdlc.services.step_log import verify_chain
from tests.fakes.harness import Harness
from tests.fakes.stages import ScriptedStages
from tests.support import CLIENT_ID, WEBHOOK_URL

if sys.platform == "win32":
    # psycopg's async connections (LangGraph's checkpointer) cannot run on the Proactor loop Windows uses by default
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

DATA_TABLES = (
    "item_inbox",
    "supervisor_memory",
    "test_runs",
    "revisions",
    "workspaces",
    "step_log",
    "work_item_events",
    "stage_runs",
    "questions",
    "request_nonces",
    "work_items",
    "repository_apps",
    "repositories",
    "clients",
)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if os.environ.get("SDLC_DATABASE_URL"):
        return
    skip = pytest.mark.skip(reason="SDLC_DATABASE_URL is not set")
    for item in items:
        if "integration" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(scope="session")
def database_url() -> str:
    return os.environ["SDLC_DATABASE_URL"]


@pytest.fixture(scope="session")
def migrated_database(database_url: str) -> str:
    """The database at `head`, migrated once per session."""
    migrate.upgrade(database_url)
    return database_url


@pytest.fixture
def signing_key_file(tmp_path: Path) -> Path:
    path = tmp_path / "signing.pem"
    path.write_bytes(generate_private_key_pem())
    return path


@pytest.fixture
def signer(signing_key_file: Path) -> LocalKeySigner:
    return LocalKeySigner.from_file(signing_key_file, "sdlc-test", "test")


@pytest.fixture
def settings(migrated_database: str, signing_key_file: Path) -> Settings:
    return Settings(
        database_url=migrated_database,
        redis_url="redis://localhost:6379/0",
        signing_key_file=signing_key_file,
        signing_key_id="sdlc-test",
        app_env="test",
        aegis_base_url="http://aegis.test",
    )


@pytest.fixture
async def db_engine(migrated_database: str) -> AsyncIterator[AsyncEngine]:
    """An engine without pooling (each test runs in its own event loop); tables are emptied afterwards."""
    engine = create_async_engine(migrated_database, poolclass=NullPool)
    try:
        yield engine
    finally:
        async with engine.begin() as conn:
            await conn.execute(sa.text(f"TRUNCATE {', '.join(DATA_TABLES)} RESTART IDENTITY CASCADE"))
            await conn.execute(
                sa.text("UPDATE control SET stopped = false, reason = NULL, changed_by = NULL")
            )
        await engine.dispose()


@pytest.fixture
def aegis_signer(tmp_path: Path) -> LocalKeySigner:
    """The client side of the conversation: Aegis signing its requests."""
    path = tmp_path / "aegis.pem"
    path.write_bytes(generate_private_key_pem())
    return LocalKeySigner.from_file(path, "aegis-1", "test")


@pytest.fixture
def aegis_jwks_url(tmp_path: Path, aegis_signer: LocalKeySigner) -> str:
    path = tmp_path / "aegis-jwks.json"
    path.write_text(json.dumps(public_jwks(aegis_signer)))
    return path.as_uri()


@pytest.fixture
async def db_session(db_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    async with async_sessionmaker(db_engine, expire_on_commit=False)() as session:
        yield session


@pytest.fixture
def session_factory(db_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(db_engine, expire_on_commit=False)


@pytest.fixture
async def seeded(db_session: AsyncSession, aegis_jwks_url: str) -> str:
    """Client `aegis` with repository acme/shop allowed. Returns the client id."""
    await clients_repo.add(
        db_session, client_id=CLIENT_ID, name="Aegis", webhook_url=WEBHOOK_URL, jwks_url=aegis_jwks_url
    )
    await clients_repo.add_repository(
        db_session, client_id=CLIENT_ID, owner="acme", name="shop", default_base_branch="main"
    )
    await db_session.commit()
    return CLIENT_ID


@pytest.fixture
async def verified_step_log(db_engine: AsyncEngine) -> AsyncIterator[None]:
    """Use in tests that change work items: the step log must still verify when they finish."""
    yield
    async with async_sessionmaker(db_engine)() as session:
        assert await verify_chain(session) == (True, None)


@pytest.fixture
def stages() -> ScriptedStages:
    return ScriptedStages()


@pytest.fixture
def harness(
    seeded: str,
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    stages: ScriptedStages,
) -> Harness:
    """The orchestrator on fake stages, with room for several open items in the one seeded repository."""
    return Harness(session_factory, settings.model_copy(update={"open_prs_per_repo_limit": 20}), stages)
