"""Shared fixtures. Integration infrastructure comes from AEGIS_TEST_* URLs when set (CI service
containers, `make up`), otherwise from Testcontainers; if Docker is unavailable those tests skip."""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import pytest

from aegis_kb.vectorstore import MemoryVectorStore, VectorStore

QDRANT_IMAGE = "qdrant/qdrant:v1.19.1"
POSTGRES_IMAGE = "postgres:16-alpine"
PGVECTOR_IMAGE = "pgvector/pgvector:0.8.0-pg16"
MINIO_IMAGE = "minio/minio:RELEASE.2025-04-22T22-12-26Z"
ELASTICSEARCH_IMAGE = "docker.elastic.co/elasticsearch/elasticsearch:8.15.0"
OPENSEARCH_IMAGE = "opensearchproject/opensearch:2.19.6"
# A CI runner's disk is often over 90% full. Above the disk watermarks Elasticsearch won't place a new index's
# shards (creating one hangs until the client times out) and OpenSearch blocks index creation outright
# (FORBIDDEN/10/cluster create-index blocked). Throwaway test clusters have no data to protect: watermarks off.
NO_DISK_WATERMARK = ("cluster.routing.allocation.disk.threshold_enabled", "false")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    # integration tests are opt-out: `pytest -m "not integration"` is the fast loop
    for item in items:
        if "integration" in item.keywords and not _docker_ok() and not _any_test_url():
            item.add_marker(pytest.mark.skip(reason="no Docker and no AEGIS_TEST_* URLs"))


def _any_test_url() -> bool:
    return any(
        os.environ.get(k)
        for k in (
            "AEGIS_TEST_QDRANT_URL",
            "AEGIS_TEST_PG_URL",
            "AEGIS_TEST_PGVECTOR_URL",
            "AEGIS_TEST_ELASTICSEARCH_URL",
            "AEGIS_TEST_OPENSEARCH_URL",
        )
    )


_docker_state: bool | None = None


def _docker_ok() -> bool:
    global _docker_state
    if _docker_state is None:
        try:
            import docker

            docker.from_env().ping()
            _docker_state = True
        except Exception:
            _docker_state = False
    return _docker_state


@pytest.fixture(scope="session")
def qdrant_url() -> Iterator[str]:
    url = os.environ.get("AEGIS_TEST_QDRANT_URL")
    if url:
        yield url
        return
    from testcontainers.core.container import DockerContainer
    from testcontainers.core.waiting_utils import wait_for_logs

    with DockerContainer(QDRANT_IMAGE).with_exposed_ports(6333) as c:
        wait_for_logs(c, "Qdrant HTTP listening", timeout=60)
        yield f"http://{c.get_container_host_ip()}:{c.get_exposed_port(6333)}"


@asynccontextmanager
async def qdrant_store_ctx(url: str, dim: int = 64) -> AsyncIterator[VectorStore]:
    """A throw-away Qdrant alias + collection, removed on exit."""
    from aegis_kb.vectorstore.qdrant import QdrantStore

    alias = f"t_{uuid.uuid4().hex[:10]}"
    store = QdrantStore.from_url(
        url,
        api_key=None,
        timeout_s=30,
        alias=alias,
        model="fake-bow",
        version=1,
        dim=dim,
        hnsw_m=16,
        hnsw_ef_construct=64,
    )
    await store.ensure_ready()
    try:
        yield store
    finally:
        client = store._c
        for col in (await client.get_collections()).collections:
            if col.name.startswith(alias):
                await client.delete_collection(col.name)
        await store.aclose()


@pytest.fixture(scope="session")
def pgvector_url() -> Iterator[str]:
    """A PostgreSQL with the pgvector extension available; the role may create the extension and tables."""
    url = os.environ.get("AEGIS_TEST_PGVECTOR_URL")
    if url:
        yield url
        return
    from testcontainers.postgres import PostgresContainer

    with PostgresContainer(
        PGVECTOR_IMAGE, username="aegis", password="aegis", dbname="aegis", driver="asyncpg"
    ) as pgc:
        yield pgc.get_connection_url()


@asynccontextmanager
async def pgvector_store_ctx(url: str, dim: int = 64, **options: Any) -> AsyncIterator[VectorStore]:
    """A throw-away pgvector store (unique table name), with its generation tables removed on exit."""
    from sqlalchemy import text

    from aegis_kb.vectorstore.pgvector import PgVectorStore

    table = f"t_{uuid.uuid4().hex[:10]}"
    store = PgVectorStore.from_url(
        url, table=table, model="fake-bow", version=1, dim=dim, hnsw_m=16, hnsw_ef_construct=64, **options
    )
    await store.ensure_ready()
    try:
        yield store
    finally:
        async with store._engine.begin() as conn:
            rows = await conn.execute(
                text(
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND starts_with(tablename, :p)"
                ),
                {"p": f"{table}__"},
            )
            for (name,) in rows.all():
                await conn.execute(text(f'DROP TABLE IF EXISTS public."{name}"'))
        await store.aclose()


def wait_for_search_engine(url: str, timeout_s: float = 300, auth: tuple[str, str] | None = None) -> None:
    """Poll until the cluster answers and its primary shards can be allocated (a busy machine takes minutes)."""
    import time

    import httpx

    deadline = time.monotonic() + timeout_s
    while True:
        try:
            health = f"{url}/_cluster/health?wait_for_status=yellow&timeout=5s"
            if httpx.get(health, timeout=10, auth=auth).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        if time.monotonic() > deadline:
            raise TimeoutError(f"{url} did not become ready within {timeout_s:.0f} s")
        time.sleep(2)


@pytest.fixture(scope="session")
def elasticsearch_url() -> Iterator[str]:
    """A single-node Elasticsearch with security off (the secured variant is started by its own test)."""
    url = os.environ.get("AEGIS_TEST_ELASTICSEARCH_URL")
    if url:
        yield url
        return
    from testcontainers.core.container import DockerContainer

    with (
        DockerContainer(ELASTICSEARCH_IMAGE)
        .with_exposed_ports(9200)
        .with_env("discovery.type", "single-node")
        .with_env("xpack.security.enabled", "false")
        .with_env("xpack.ml.enabled", "false")
        .with_env("ingest.geoip.downloader.enabled", "false")
        .with_env(*NO_DISK_WATERMARK)
        .with_env("ES_JAVA_OPTS", "-Xms512m -Xmx512m") as c
    ):
        ready = f"http://{c.get_container_host_ip()}:{c.get_exposed_port(9200)}"
        wait_for_search_engine(ready)
        yield ready


@pytest.fixture(scope="session")
def opensearch_url() -> Iterator[str]:
    """A single-node OpenSearch with the security plugin off."""
    url = os.environ.get("AEGIS_TEST_OPENSEARCH_URL")
    if url:
        yield url
        return
    from testcontainers.core.container import DockerContainer

    with (
        DockerContainer(OPENSEARCH_IMAGE)
        .with_exposed_ports(9200)
        .with_env("discovery.type", "single-node")
        .with_env("DISABLE_SECURITY_PLUGIN", "true")
        .with_env("DISABLE_INSTALL_DEMO_CONFIG", "true")
        .with_env(*NO_DISK_WATERMARK)
        .with_env("OPENSEARCH_JAVA_OPTS", "-Xms512m -Xmx512m") as c
    ):
        ready = f"http://{c.get_container_host_ip()}:{c.get_exposed_port(9200)}"
        wait_for_search_engine(ready)
        yield ready


async def drop_search_engine_indexes(client: Any, prefix: str) -> None:
    """Delete every generation index of a prefix (wildcard deletes are refused by default: delete by name)."""
    listed = await client.get(f"{prefix}__*")
    for name in listed.json() if listed.status_code == 200 else []:
        await client.delete(name)


@asynccontextmanager
async def _search_engine_store_ctx(
    store_cls: Any, url: str, dim: int, options: dict[str, Any], **store_kw: Any
) -> AsyncIterator[VectorStore]:
    """A throw-away index prefix (alias plus generation indexes), removed on exit."""
    prefix = f"t_{uuid.uuid4().hex[:10]}"
    args: dict[str, Any] = {"model": "fake-bow", "version": 1, "hnsw_m": 16, "hnsw_ef_construct": 64}
    store = store_cls.from_url(url, index=prefix, dim=dim, options=options, **{**args, **store_kw})
    await store.ensure_ready()
    try:
        yield store
    finally:
        await drop_search_engine_indexes(store._client, prefix)
        await store.aclose()


@asynccontextmanager
async def elasticsearch_store_ctx(url: str, dim: int = 64, **options: Any) -> AsyncIterator[VectorStore]:
    from aegis_kb.vectorstore.search_engine import ElasticsearchStore

    async with _search_engine_store_ctx(ElasticsearchStore, url, dim, options) as s:
        yield s


@asynccontextmanager
async def opensearch_store_ctx(url: str, dim: int = 64, **options: Any) -> AsyncIterator[VectorStore]:
    from aegis_kb.vectorstore.search_engine import OpenSearchStore

    async with _search_engine_store_ctx(OpenSearchStore, url, dim, options) as s:
        yield s


@dataclass(frozen=True)
class PgUrls:
    owner: str  # migrations and DDL (superuser / table owner)
    app: str  # what the service connects as: aegis_kb, no BYPASSRLS, not the owner
    admin_dsn: str  # plain asyncpg DSN for the owner


def _prepare_pg(owner_url: str) -> PgUrls:
    """Create the app role, a clean `ai` schema and run the migrations. Runs in a worker thread."""
    import asyncpg

    from aegis_kb.db.migrate import upgrade

    dsn = owner_url.replace("postgresql+asyncpg://", "postgresql://")

    async def setup() -> None:
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute(
                "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aegis_kb') THEN "
                "CREATE ROLE aegis_kb LOGIN PASSWORD 'aegis_kb' NOSUPERUSER NOBYPASSRLS; END IF; END $$"
            )
            await conn.execute("DROP SCHEMA IF EXISTS ai CASCADE")
        finally:
            await conn.close()

    asyncio.run(setup())
    upgrade(owner_url)
    parts = dsn.split("@", 1)[1]
    return PgUrls(owner=owner_url, app=f"postgresql+asyncpg://aegis_kb:aegis_kb@{parts}", admin_dsn=dsn)


@pytest.fixture(scope="session")
def pg_urls() -> Iterator[PgUrls]:
    url = os.environ.get("AEGIS_TEST_PG_URL")
    if url:
        with ThreadPoolExecutor(max_workers=1) as pool:
            yield pool.submit(_prepare_pg, url).result()
        return
    from testcontainers.postgres import PostgresContainer

    with PostgresContainer(
        POSTGRES_IMAGE, username="aegis", password="aegis", dbname="aegis", driver="asyncpg"
    ) as pgc:
        owner = pgc.get_connection_url()
        with ThreadPoolExecutor(max_workers=1) as pool:
            yield pool.submit(_prepare_pg, owner).result()


def _new_qdrant_store(url: str, alias: str, dim: int = 64) -> Any:
    from aegis_kb.vectorstore.qdrant import QdrantStore

    return QdrantStore.from_url(
        url,
        api_key=None,
        timeout_s=30,
        alias=alias,
        model="fake-bow",
        version=1,
        dim=dim,
        hnsw_m=16,
        hnsw_ef_construct=64,
    )


def _run_in_thread(coro: Any) -> None:
    """Run a coroutine to completion on its own loop, even when called from inside a running loop
    (async fixtures resolve this session fixture lazily)."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(asyncio.run, coro).result()


@pytest.fixture(scope="session")
def qdrant_shared(qdrant_url: str) -> Iterator[tuple[str, str]]:
    """One collection for the whole session. Creating a collection with its ~15 payload indexes
    takes seconds on the server, so tests share it and wipe the points between tests."""
    alias = f"t_{uuid.uuid4().hex[:10]}"

    async def create() -> None:
        s = _new_qdrant_store(qdrant_url, alias)
        await s.ensure_ready()
        await s.aclose()

    async def drop() -> None:
        s = _new_qdrant_store(qdrant_url, alias)
        for col in (await s._c.get_collections()).collections:
            if col.name.startswith(alias):
                await s._c.delete_collection(col.name)
        await s.aclose()

    _run_in_thread(create())
    yield qdrant_url, alias
    _run_in_thread(drop())


async def _wipe(s: Any) -> None:
    ids: list[Any] = []
    async for batch in s.scan(500):
        ids.extend(p.chunk_id for p in batch)
    if ids:
        from qdrant_client import models

        await s._c.delete(
            s._collection, points_selector=models.PointIdsList(points=[str(i) for i in ids]), wait=True
        )


@pytest.fixture(
    params=[
        "memory",
        pytest.param("qdrant", marks=pytest.mark.integration),
        pytest.param("pgvector", marks=pytest.mark.integration),
        pytest.param("elasticsearch", marks=pytest.mark.integration),
        pytest.param("opensearch", marks=pytest.mark.integration),
    ]
)
async def store(request: pytest.FixtureRequest) -> AsyncIterator[VectorStore]:
    """Every VectorStore backend; the contract tests run against all of them."""
    if request.param == "memory":
        yield MemoryVectorStore()
        return
    if request.param == "pgvector":
        async with pgvector_store_ctx(request.getfixturevalue("pgvector_url")) as s:
            yield s
        return
    if request.param == "elasticsearch":
        async with elasticsearch_store_ctx(request.getfixturevalue("elasticsearch_url")) as s:
            yield s
        return
    if request.param == "opensearch":
        async with opensearch_store_ctx(request.getfixturevalue("opensearch_url")) as s:
            yield s
        return
    url, alias = request.getfixturevalue("qdrant_shared")  # a sync fixture: safe to resolve here
    s = _new_qdrant_store(url, alias)
    await s.ensure_ready()
    try:
        yield s
    finally:
        await _wipe(s)
        await s.aclose()


@pytest.fixture(params=["memory", pytest.param("pg", marks=pytest.mark.integration)])
async def repo(request: pytest.FixtureRequest) -> AsyncIterator[Any]:
    """Every MetadataRepo backend. The PostgreSQL one connects as the non-owner app role."""
    from aegis_kb.config import Settings
    from aegis_kb.db.memory import MemoryMetadataRepo

    if request.param == "memory":
        yield MemoryMetadataRepo()
        return
    import asyncpg

    from aegis_kb.db.pg import PgMetadataRepo, make_engine

    urls: PgUrls = request.getfixturevalue("pg_urls")
    admin = await asyncpg.connect(urls.admin_dsn)
    try:  # the run queue is global (workers claim across products): every test starts with it empty
        await admin.execute("DELETE FROM ai.kb_sync_run")
    finally:
        await admin.close()
    r = PgMetadataRepo(make_engine(Settings(db_pool_size=5), url=urls.app))
    try:
        yield r
    finally:
        await r.aclose()


@pytest.fixture(
    params=[
        "memory",
        pytest.param("qdrant", marks=pytest.mark.integration),
        pytest.param("pgvector", marks=pytest.mark.integration),
        pytest.param("elasticsearch", marks=pytest.mark.integration),
        pytest.param("opensearch", marks=pytest.mark.integration),
    ]
)
async def isolated_store(request: pytest.FixtureRequest) -> AsyncIterator[VectorStore]:
    """A private store, for tests that switch the alias or recreate the collection."""
    if request.param == "memory":
        yield MemoryVectorStore()
        return
    if request.param == "pgvector":
        async with pgvector_store_ctx(request.getfixturevalue("pgvector_url")) as s:
            yield s
        return
    if request.param == "elasticsearch":
        async with elasticsearch_store_ctx(request.getfixturevalue("elasticsearch_url")) as s:
            yield s
        return
    if request.param == "opensearch":
        async with opensearch_store_ctx(request.getfixturevalue("opensearch_url")) as s:
            yield s
        return
    async with qdrant_store_ctx(request.getfixturevalue("qdrant_url")) as s:
        yield s
