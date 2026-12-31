"""PostgreSQL behaviour that the repo contract cannot express: row-level security, role
privileges, concurrent claiming, and that migrations and table definitions agree."""

from __future__ import annotations

import asyncio
import math
import os
import subprocess
import sys
import uuid

import asyncpg
import pytest
import sqlalchemy as sa
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy.ext.asyncio import create_async_engine

from aegis_kb.config import ENV_PREFIX, Settings
from aegis_kb.db import tables
from aegis_kb.db.migrate import downgrade, upgrade
from aegis_kb.db.pg import PgEmbeddingCache, PgMetadataRepo, make_engine
from aegis_kb.domain import Source, SourceKind, SyncRun
from aegis_kb.errors import DependencyUnavailable
from aegis_kb.ids import sha256_hex
from tests.conftest import PgUrls

pytestmark = pytest.mark.integration


async def _src(repo: PgMetadataRepo, product: uuid.UUID, name: str = "s") -> Source:
    return await repo.create_source(Source(product_id=product, name=name, kind=SourceKind.UPLOAD))


async def test_app_role_is_not_privileged(pg_urls: PgUrls) -> None:
    conn = await asyncpg.connect(pg_urls.admin_dsn)
    try:
        row = await conn.fetchrow(
            "SELECT rolsuper, rolbypassrls, rolcreatedb FROM pg_roles WHERE rolname = 'aegis_kb'"
        )
        assert not any(row)
        owner = await conn.fetchval(
            "SELECT tableowner FROM pg_tables WHERE schemaname = 'ai' AND tablename = 'kb_source'"
        )
        assert owner != "aegis_kb"
        rls = await conn.fetch(
            "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'ai' AND relname IN ('kb_source', 'kb_document', 'kb_sync_run')"
        )
        assert len(rls) == 3 and all(r["relrowsecurity"] and r["relforcerowsecurity"] for r in rls)
    finally:
        await conn.close()


async def test_row_level_security_is_enforced_by_the_database(pg_urls: PgUrls) -> None:
    """Bypass the repository entirely: even raw SQL as the app role sees only the scoped product."""
    a, b = uuid.uuid4(), uuid.uuid4()
    repo = PgMetadataRepo(make_engine(Settings(), url=pg_urls.app))
    try:
        sa_, sb = await _src(repo, a, "a-src"), await _src(repo, b, "b-src")
    finally:
        await repo.aclose()

    engine = create_async_engine(pg_urls.app)
    try:
        async with engine.begin() as c:
            assert (
                await c.execute(sa.text("SELECT count(*) FROM ai.kb_source"))
            ).scalar() == 0  # no scope set: nothing
        async with engine.begin() as c:
            await c.execute(
                sa.text("SELECT set_config('aegis.product_ids', :p, true)"), {"p": "{" + str(a) + "}"}
            )
            ids = {r[0] for r in (await c.execute(sa.text("SELECT source_id FROM ai.kb_source"))).all()}
            assert ids == {sa_.source_id}
        async with engine.begin() as c:
            await c.execute(
                sa.text("SELECT set_config('aegis.product_ids', :p, true)"), {"p": f"{{{a},{b}}}"}
            )
            ids = {r[0] for r in (await c.execute(sa.text("SELECT source_id FROM ai.kb_source"))).all()}
            assert ids == {sa_.source_id, sb.source_id}
        # a transaction scoped to A cannot write rows for B, nor update B's rows
        with pytest.raises(sa.exc.DBAPIError, match="row-level security"):
            async with engine.begin() as c:
                await c.execute(
                    sa.text("SELECT set_config('aegis.product_ids', :p, true)"), {"p": "{" + str(a) + "}"}
                )
                await c.execute(
                    sa.text(
                        "INSERT INTO ai.kb_source (source_id, product_id, name, kind) VALUES (:i, :p, 'evil', 'upload')"
                    ),
                    {"i": uuid.uuid4(), "p": b},
                )
        async with engine.begin() as c:
            await c.execute(
                sa.text("SELECT set_config('aegis.product_ids', :p, true)"), {"p": "{" + str(a) + "}"}
            )
            res = await c.execute(
                sa.text("UPDATE ai.kb_source SET name = 'pwned' WHERE source_id = :i"), {"i": sb.source_id}
            )
            assert res.rowcount == 0
        # the setting is transaction-local: it does not leak to the next transaction on the pooled connection
        async with engine.begin() as c:
            assert (await c.execute(sa.text("SELECT count(*) FROM ai.kb_source"))).scalar() == 0
    finally:
        await engine.dispose()


async def test_app_role_cannot_alter_schema(pg_urls: PgUrls) -> None:
    engine = create_async_engine(pg_urls.app)
    try:
        with pytest.raises(sa.exc.DBAPIError, match="permission denied"):
            async with engine.begin() as c:
                await c.execute(sa.text("CREATE TABLE ai.sneaky (x int)"))
        with pytest.raises(sa.exc.DBAPIError, match="must be owner"):
            async with engine.begin() as c:
                await c.execute(sa.text("ALTER TABLE ai.kb_source DISABLE ROW LEVEL SECURITY"))
    finally:
        await engine.dispose()


async def test_one_owner_login_in_its_own_schema_is_bound_by_row_level_security(pg_urls: PgUrls) -> None:
    """A database shared by environments, one login each (AEGIS_KB_DB_SCHEMA): that login owns its tables and runs the
    service. FORCE makes the product scope bind it; the queue function still sees every product's runs; and the
    setting that function uses opens nothing else."""
    schema, solo = "kb_solo_test", "kb_solo"
    admin = await asyncpg.connect(pg_urls.admin_dsn)
    try:
        await admin.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await admin.execute(
            "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'kb_solo') THEN "
            "CREATE ROLE kb_solo LOGIN PASSWORD 'kb_solo' NOSUPERUSER NOBYPASSRLS; END IF; END $$"
        )
        db = await admin.fetchval("SELECT current_database()")
        await admin.execute(f'GRANT CREATE ON DATABASE "{db}" TO {solo}')
    finally:
        await admin.close()
    solo_dsn = f"postgresql://{solo}:{solo}@" + pg_urls.admin_dsn.split("@", 1)[1]
    migrate = "import sys; from aegis_kb.db.migrate import upgrade; upgrade(sys.argv[1])"
    done = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-c", migrate, solo_dsn.replace("postgresql://", "postgresql+asyncpg://")],
        env={**os.environ, f"{ENV_PREFIX}DB_SCHEMA": schema},
        capture_output=True,
        text=True,
        timeout=120,
    )
    try:
        assert done.returncode == 0, done.stderr
        conn = await asyncpg.connect(solo_dsn)
        try:
            forced = await conn.fetch(
                "SELECT relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = $1 AND relrowsecurity AND relforcerowsecurity",
                schema,
            )
            assert {r["relname"] for r in forced} == {"kb_source", "kb_document", "kb_sync_run"}
            product, source = uuid.uuid4(), uuid.uuid4()
            async with conn.transaction():
                await conn.execute(
                    "SELECT set_config('aegis.product_ids', $1, true)", "{" + str(product) + "}"
                )
                await conn.execute(
                    f"INSERT INTO {schema}.kb_source (source_id, product_id, name, kind) "
                    "VALUES ($1, $2, 's', 'upload')",
                    source,
                    product,
                )
                await conn.execute(
                    f"INSERT INTO {schema}.kb_sync_run (run_id, product_id, source_id, status, trigger) "
                    "VALUES ($1, $2, $3, 'queued', 'manual')",
                    uuid.uuid4(),
                    product,
                    source,
                )
            # the owner without a product scope sees nothing
            assert await conn.fetchval(f"SELECT count(*) FROM {schema}.kb_source") == 0
            assert await conn.fetchval(f"SELECT count(*) FROM {schema}.kb_sync_run") == 0
            # the queue function still finds the run, and puts its setting back for the rest of the transaction
            async with conn.transaction():
                claimed = await conn.fetchrow(f"SELECT * FROM {schema}.claim_sync_run('w1')")
                assert claimed is not None and claimed["status"] == "running"
                assert (
                    await conn.fetchval("SELECT coalesce(current_setting('aegis.all_products', true), '')")
                    == ""
                )
                assert await conn.fetchval(f"SELECT count(*) FROM {schema}.kb_sync_run") == 0
            assert (
                await conn.fetchval(f"SELECT {schema}.requeue_stale_sync_runs(interval '0 seconds', 3)") == 1
            )
            # the function's setting opens the run queue only, never sources or documents
            async with conn.transaction():
                await conn.execute("SET LOCAL aegis.all_products = 'on'")
                assert await conn.fetchval(f"SELECT count(*) FROM {schema}.kb_source") == 0
        finally:
            await conn.close()
    finally:
        admin = await asyncpg.connect(pg_urls.admin_dsn)
        try:
            await admin.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            await admin.execute(f'REVOKE CREATE ON DATABASE "{db}" FROM {solo}')
        finally:
            await admin.close()


async def test_concurrent_workers_claim_each_run_exactly_once(pg_urls: PgUrls) -> None:
    admin = await asyncpg.connect(pg_urls.admin_dsn)
    await admin.execute("DELETE FROM ai.kb_sync_run")
    await admin.close()
    repo = PgMetadataRepo(make_engine(Settings(db_pool_size=12), url=pg_urls.app))
    try:
        runs = []
        for i in range(12):
            p = uuid.uuid4()
            s = await _src(repo, p, f"s{i}")
            r, _ = await repo.enqueue_run(SyncRun(product_id=p, source_id=s.source_id))
            runs.append(r.run_id)

        async def worker(n: int) -> list[uuid.UUID]:
            got = []
            while (c := await repo.claim_run(f"w{n}")) is not None:
                got.append(c.run_id)
            return got

        results = await asyncio.gather(*(worker(n) for n in range(6)))
        claimed = [rid for r in results for rid in r]
        assert sorted(claimed) == sorted(runs)  # all claimed, none twice
    finally:
        await repo.aclose()


async def test_concurrent_edits_of_one_version_save_exactly_once(pg_urls: PgUrls) -> None:
    """S4-04: the PATCH save is a compare-and-swap on updated_at; edits racing on the same version must not
    both be written, whichever transaction takes the row lock first."""
    repo = PgMetadataRepo(make_engine(Settings(db_pool_size=8), url=pg_urls.app))
    try:
        p = uuid.uuid4()
        s = await _src(repo, p)
        read = await repo.get_source(p, s.source_id)
        assert read is not None
        edits = [read.model_copy(update={"default_acl_groups": [f"g{i}"]}) for i in range(8)]
        saved = await asyncio.gather(
            *(repo.save_source(e, expected_updated_at=read.updated_at) for e in edits)
        )
        assert sum(saved) == 1
        after = await repo.get_source(p, s.source_id)
        assert after is not None and after.updated_at > read.updated_at
        assert after.default_acl_groups == edits[saved.index(True)].default_acl_groups
    finally:
        await repo.aclose()


async def test_table_definitions_match_the_migrations(pg_urls: PgUrls) -> None:
    engine = create_async_engine(pg_urls.owner)
    try:
        async with engine.connect() as conn:

            def diff(sync_conn: sa.Connection) -> list[object]:
                ctx = MigrationContext.configure(
                    sync_conn,
                    opts={
                        "target_metadata": tables.metadata,
                        "compare_type": True,
                        "include_schemas": True,
                        "version_table": "kb_alembic_version",
                        "version_table_schema": "ai",
                        "include_object": lambda obj, name, type_, reflected, compare_to: (
                            not (type_ == "table" and getattr(obj, "schema", None) not in (None, "ai"))
                            and name != "kb_alembic_version"
                        ),
                    },
                )
                return compare_metadata(ctx, tables.metadata)

            drift = await conn.run_sync(diff)
    finally:
        await engine.dispose()
    # expression indexes (updated_at DESC) are reflected differently by Alembic; ignore those only
    real = [
        d
        for d in drift
        if "listing_ix" not in str(d) and "created_at DESC" not in str(d) and "source_ix" not in str(d)
    ]
    assert real == [], real


async def test_migrations_round_trip_on_a_scratch_database(pg_urls: PgUrls) -> None:
    name = f"mig_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(pg_urls.admin_dsn)
    await admin.execute(f"CREATE DATABASE {name}")
    await admin.close()
    base = pg_urls.owner.rsplit("/", 1)[0]
    url = f"{base}/{name}"
    try:
        await asyncio.to_thread(upgrade, url)
        await asyncio.to_thread(downgrade, url, "base")
        c = await asyncpg.connect(url.replace("postgresql+asyncpg://", "postgresql://"))
        try:
            left = await c.fetchval(
                "SELECT count(*) FROM information_schema.tables "
                "WHERE table_schema = 'ai' AND table_name LIKE 'kb\\_%' AND table_name <> 'kb_alembic_version'"
            )
            funcs = await c.fetchval(
                "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'ai'"
            )
            assert left == 0 and funcs == 0
        finally:
            await c.close()
        await asyncio.to_thread(upgrade, url)  # and back up again
        await asyncio.to_thread(upgrade, url)  # re-running head is a no-op
    finally:
        admin = await asyncpg.connect(pg_urls.admin_dsn)
        await admin.execute(f"DROP DATABASE {name} WITH (FORCE)")
        await admin.close()


async def test_embedding_cache_roundtrip(pg_urls: PgUrls) -> None:
    engine = make_engine(Settings(), url=pg_urls.app)
    try:
        cache = PgEmbeddingCache(engine)
        text = f"cache {uuid.uuid4()}"
        sha = sha256_hex(text)
        vec = [0.6, 0.8] + [0.0] * 62
        await cache.put_many("m", 1, {sha: vec})
        await cache.put_many("m", 1, {sha: [1.0] + [0.0] * 63})  # first write wins (same text, same model)
        got = await cache.get_many("m", 1, [sha, sha256_hex("never stored")])
        assert set(got) == {sha}
        assert all(math.isclose(a, b, abs_tol=1e-3) for a, b in zip(got[sha], vec, strict=True))
        assert math.isclose(sum(x * x for x in got[sha]), 1.0, rel_tol=1e-9)  # re-normalised after float16
        assert await cache.get_many("m", 2, [sha]) == {}  # keyed by version
        assert await cache.get_many("m", 1, []) == {}
        # an entry of another size (EMBED_DIM changed without a new EMBED_VERSION) is replaced, so it heals
        other = f"cache {uuid.uuid4()}"
        await cache.put_many("m", 1, {sha256_hex(other): [1.0, 0.0]})
        await cache.put_many("m", 1, {sha256_hex(other): [0.6, 0.8] + [0.0] * 62})
        assert len((await cache.get_many("m", 1, [sha256_hex(other)]))[sha256_hex(other)]) == 64
    finally:
        await engine.dispose()


async def test_unreachable_database_maps_to_dependency_unavailable() -> None:
    repo = PgMetadataRepo(make_engine(Settings(), url="postgresql+asyncpg://x:y@127.0.0.1:1/none"))
    try:
        with pytest.raises(DependencyUnavailable):
            await repo.list_sources(uuid.uuid4())
        assert await repo.health() is False
    finally:
        await repo.aclose()
