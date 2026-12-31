"""Shared test fixtures. PostgreSQL only.

Settings come from the repository's .env, like the app's, with .env.example filling any
gaps (for example in CI, where no .env exists). Real environment variables still win.

Database tests need a disposable PostgreSQL database named by TEST_DATABASE_URL, for example
postgresql+asyncpg://aegis:aegis_dev_secret@localhost:5433/aegis_test. The suite migrates it
to head with Alembic and empties the incident and audit tables before each test. Without
TEST_DATABASE_URL those tests are skipped; tests that need no database still run.
"""

import asyncio
import os
from collections.abc import AsyncGenerator, Iterator
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = BACKEND_DIR.parent


def read_env_file(path: Path) -> dict[str, str]:
    """Read KEY=VALUE lines from a .env-style file, skipping blank lines and comments."""
    values: dict[str, str] = {}
    if path.exists():
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                values[key.strip()] = value.strip()
    return values


for _key, _value in (
    read_env_file(REPO_ROOT / ".env.example") | read_env_file(REPO_ROOT / ".env")
).items():
    os.environ.setdefault(_key, _value)

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
# Optional: a Redis the session tests may empty. Without it they use an in-memory stand-in.
TEST_REDIS_URL = os.environ.get("TEST_REDIS_URL")
if TEST_DATABASE_URL:
    # Point settings, the app engine and Alembic at the test database before they load.
    os.environ["DATABASE_URL"] = TEST_DATABASE_URL
# Tests sign people in with sessions made for them (tests/helpers.py); the Microsoft sign-in
# tests turn it on themselves, against a stand-in for Entra.
os.environ["SIGN_IN_METHODS"] = '["password"]'
os.environ["EVENT_CONSUMER_ENABLED"] = "false"

import pytest  # noqa: E402
from alembic.config import Config  # noqa: E402
from fakeredis import FakeAsyncRedis  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from redis.asyncio import Redis  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import (  # noqa: E402
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool  # noqa: E402

from alembic import command  # noqa: E402
from app.ai import models as ai_models  # noqa: E402
from app.api.deps import (  # noqa: E402
    get_auth_auditor,
    get_credential_throttle,
    get_db,
    get_session_store,
)
from app.api.v1.knowledge_docs import get_knowledge_admin  # noqa: E402
from app.main import app  # noqa: E402
from app.schemas.audit import AuditActor  # noqa: E402
from app.services import http_hosts  # noqa: E402
from app.services.auth_audit import AuthAuditor  # noqa: E402
from app.services.packs import PACKS_DIR, import_pack, read_pack  # noqa: E402
from app.services.sessions import SessionStore  # noqa: E402
from app.services.throttle import CredentialThrottle  # noqa: E402
from tests.fake_knowledge import FakeKnowledgeAdmin  # noqa: E402
from tests.seed import SEED_STATEMENTS  # noqa: E402

# The suite's seeded model (tests/seed.py) gives canned answers: a kind only the tests know,
# never one an Admin can choose.
ai_models.KINDS[ai_models.STAND_IN] = "stub"


@pytest.fixture(scope="session")
def migrated_database_url() -> str:
    """Migrate the test database to head once per run."""
    if not TEST_DATABASE_URL:
        pytest.skip("Set TEST_DATABASE_URL to a disposable PostgreSQL database to run this test")
    config = Config(str(BACKEND_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    command.upgrade(config, "head")
    asyncio.run(_seed(TEST_DATABASE_URL))
    return TEST_DATABASE_URL


async def _seed(url: str) -> None:
    """Register RiteSync as the tests expect it (tests/seed.py): migrations set nothing up."""
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            for statement in SEED_STATEMENTS:
                await conn.execute(text(statement))
    finally:
        await engine.dispose()


# Emptied before each database test; CASCADE also empties the tables that refer to them
# (timelines, decisions, agent runs, resolution records, approvals, action runs). What the
# suite seeds (tests/seed.py) and the agents' registry stay, reset to their seeded values below:
# the product registry, agents and their controls, feature flags and the kill switch.
TABLES_EMPTIED_PER_TEST = (
    "incidents",
    "llm_calls",
    "kb_backfill_markers",
    "audit_blocks",
    "rules",
    "actions",
    "detection_candidates",
    "detection_decisions",
    "dismissal_reviews",
    "signal_lines",
    "db_samples",
    "db_activity",
    "log_template_counts",
    # a pattern a test mutes would otherwise stay muted for the next one
    "log_templates",
    "table_freshness",
    "signal_sources",
    "map_versions",
    "map_drafts",
    "map_secrets",
    "map_draft_secrets",
    "component_probes",
    "health_commentary",
    "shift_reports",
    "ask_conversations",
    "security_findings",
    "security_checks",
    "people",
    "password_links",
    "log_mappings",
    "freshness_schedules",
    "audit_checkpoints",
    "http_allowed_hosts",
    "notification_deliveries",
    "notification_email_settings",
    "act_links",
    "app_settings",
    "product_repositories",
    "environment_repositories",
    "oversight_reviews",
    "oversight_queue",
    "oversight_cursors",
    "audit_reports",
)
RESET_SEEDED_STATE = (
    "UPDATE retention_settings SET days = 180, last_run_at = NULL, last_removed = '{}'::jsonb",
    # Every environment starts in Shadow; tests that need Supervised set it themselves.
    "UPDATE environments SET mode = 'shadow', detection_mode = 'shadow'",
    # Nothing seeded starts deleted (migration 0072).
    "UPDATE products SET deleted_at = NULL, deleted_by = NULL, delete_reason = NULL",
    "UPDATE environments SET deleted_at = NULL, deleted_by = NULL, delete_reason = NULL",
    # Keep only the seeded control (planning agent, RiteSync), unpaused.
    "DELETE FROM agent_controls c USING agents a WHERE c.agent_id = a.id AND NOT ("
    "a.key = 'planning' AND c.environment_id IS NULL AND c.product_id IS NOT DISTINCT FROM "
    "(SELECT id FROM products WHERE key = 'RITESYNC'))",
    "UPDATE agent_controls SET paused = false, forced_shadow = false, "
    "allow_list = ARRAY['A01','A02','A03','A04','A05','A06','A08']::varchar(16)[]",
    "UPDATE feature_flags f SET enabled = (e.key = 'LOCAL_STACK') FROM environments e "
    "WHERE f.environment_id = e.id AND f.flag IN ('planning.propose', 'planning.execute')",
    # Only the stand-in model the suite seeds (tests/seed.py), linked to Detect, Diagnose and
    # Assistant.
    "UPDATE agents SET ai_model_id = CASE WHEN key IN ('detect', 'diagnose', 'assistant') "
    "THEN CAST('0f6a3c1e-5b7d-4e2a-9c41-8d2f7a6b0e01' AS uuid) END",
    "DELETE FROM ai_models WHERE id <> CAST('0f6a3c1e-5b7d-4e2a-9c41-8d2f7a6b0e01' AS uuid)",
)


@pytest.fixture
async def db_engine(migrated_database_url: str) -> AsyncGenerator[AsyncEngine, None]:
    """Engine on the test database, with per-test tables emptied and the kill switch off."""
    engine = create_async_engine(migrated_database_url, poolclass=NullPool)
    async with engine.begin() as conn:
        # The ledger refuses TRUNCATE (migration 0009). Only on the disposable test database
        # are triggers set aside, for this transaction, so each test starts with an empty
        # ledger. Needs a superuser, as the test database's owner is in LOCAL_STACK.
        await conn.execute(text("SET LOCAL session_replication_role = replica"))
        await conn.execute(text(f"TRUNCATE TABLE {', '.join(TABLES_EMPTIED_PER_TEST)} CASCADE"))
        for statement in RESET_SEEDED_STATE:
            await conn.execute(text(statement))
        await conn.execute(
            text(
                'INSERT INTO killswitch_state (id, "on", reason, changed_by) '
                "VALUES (1, false, 'Test reset', 'system:tests') "
                'ON CONFLICT (id) DO UPDATE SET "on" = false'
            )
        )
    # The hosts allowed over plain http are held in memory too.
    http_hosts.forget()
    yield engine
    await engine.dispose()


@pytest.fixture
def session_factory(db_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)


@pytest.fixture
async def seeded_catalog(session_factory: async_sessionmaker[AsyncSession]) -> None:
    """RiteSync's rules and actions, as an Admin's import of its pack leaves them."""
    async with session_factory() as session:
        await import_pack(
            session,
            "RITESYNC",
            read_pack(PACKS_DIR / "ritesync"),
            actor=AuditActor.user("admin@aegis.test"),
            reason="Set up RiteSync",
        )
        await session.commit()


@pytest.fixture(autouse=True)
def approval_key(monkeypatch: pytest.MonkeyPatch) -> bytes:
    """A fixed key for sealing approvals, so no test reads the integrations key file."""
    from app.services import approval_integrity

    key = bytes(range(32))
    monkeypatch.setattr(approval_integrity, "approval_key", lambda: key)
    return key


@pytest.fixture(autouse=True)
def fake_kb() -> Iterator[FakeKnowledgeAdmin]:
    """No test reaches a real knowledge base through the console's API (story A-05)."""
    fake = FakeKnowledgeAdmin()
    app.dependency_overrides[get_knowledge_admin] = lambda: fake
    yield fake
    app.dependency_overrides.pop(get_knowledge_admin, None)


class RecordingAuthAuditor(AuthAuditor):
    """Keeps sign-in events in memory, for tests without a database."""

    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []

    async def _write(
        self, event_type: str, actor: AuditActor, payload: dict[str, str], *, reason: str
    ) -> None:
        self.events.append((event_type, actor.name))


@pytest.fixture
async def redis_client() -> AsyncGenerator[Redis, None]:
    """The Redis named by TEST_REDIS_URL, emptied first; otherwise an in-memory stand-in."""
    client: Redis = (
        Redis.from_url(TEST_REDIS_URL, decode_responses=True)
        if TEST_REDIS_URL
        else FakeAsyncRedis(decode_responses=True)
    )
    await client.flushdb()
    try:
        yield client
    finally:
        await client.aclose()


@pytest.fixture
def session_store(redis_client: Redis) -> SessionStore:
    return SessionStore(redis_client)


@pytest.fixture
def throttle(redis_client: Redis) -> CredentialThrottle:
    return CredentialThrottle(redis_client, per_ip=1000, overall=100000)


@pytest.fixture
def recording_auditor() -> RecordingAuthAuditor:
    return RecordingAuthAuditor()


@pytest.fixture
async def client(
    recording_auditor: RecordingAuthAuditor,
    session_store: SessionStore,
    throttle: CredentialThrottle,
) -> AsyncGenerator[AsyncClient, None]:
    """API client for tests that never reach the database. Sign-in events are kept in
    `recording_auditor`; sessions live in `redis_client`."""
    app.dependency_overrides[get_auth_auditor] = lambda: recording_auditor
    app.dependency_overrides[get_session_store] = lambda: session_store
    app.dependency_overrides[get_credential_throttle] = lambda: throttle
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac
    finally:
        app.dependency_overrides.pop(get_auth_auditor, None)
        app.dependency_overrides.pop(get_session_store, None)
        app.dependency_overrides.pop(get_credential_throttle, None)


@pytest.fixture
async def db_client(
    session_factory: async_sessionmaker[AsyncSession],
    session_store: SessionStore,
    throttle: CredentialThrottle,
) -> AsyncGenerator[AsyncClient, None]:
    """API client whose requests each get their own session on the test database."""

    async def override_get_db() -> AsyncGenerator[AsyncSession, None]:
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_auth_auditor] = lambda: AuthAuditor(session_factory)
    app.dependency_overrides[get_session_store] = lambda: session_store
    app.dependency_overrides[get_credential_throttle] = lambda: throttle
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_auth_auditor, None)
        app.dependency_overrides.pop(get_session_store, None)
        app.dependency_overrides.pop(get_credential_throttle, None)


def _https_client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="https://console.test")


@pytest.fixture
async def browser(client: AsyncClient) -> AsyncGenerator[AsyncClient, None]:
    """Like a browser on the console: https, so it keeps and sends the Secure session cookie.
    Shares `client`'s overrides, so it needs no database."""
    async with _https_client() as ac:
        yield ac


@pytest.fixture
async def db_browser(db_client: AsyncClient) -> AsyncGenerator[AsyncClient, None]:
    """A browser whose requests reach the test database (db_client's overrides)."""
    async with _https_client() as ac:
        yield ac
