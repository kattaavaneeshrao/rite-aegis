"""S3-compatible object storage, against moto's in-process S3 server (no Docker needed, so this runs
anywhere). Point AEGIS_TEST_S3_URL / _KEY / _SECRET at a real S3-compatible service (MinIO,
SeaweedFS, OCI Object Storage) to run the same tests against it."""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator

import pytest

from aegis_kb.errors import DependencyUnavailable, NotFound
from aegis_kb.ids import sha256_hex
from aegis_kb.storage import S3ObjectStore, raw_key

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def s3() -> Iterator[tuple[str, str, str]]:
    url = os.environ.get("AEGIS_TEST_S3_URL")
    if url:
        yield url, os.environ.get("AEGIS_TEST_S3_KEY", ""), os.environ.get("AEGIS_TEST_S3_SECRET", "")
        return
    from moto.server import ThreadedMotoServer

    server = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
    server.start()
    _, port = server.get_host_and_port()
    try:
        yield f"http://127.0.0.1:{port}", "testing", "testing"
    finally:
        server.stop()


def make(s3: tuple[str, str, str], bucket: str | None = None) -> S3ObjectStore:
    url, key, secret = s3
    return S3ObjectStore(
        bucket=bucket or f"t-{uuid.uuid4().hex[:8]}", endpoint_url=url, access_key=key, secret_key=secret
    )


async def test_put_get_exists_delete_roundtrip(s3: tuple[str, str, str]) -> None:
    store = make(s3)
    await store.ensure_bucket()
    await store.ensure_bucket()  # idempotent
    assert await store.health()
    k = raw_key(uuid.uuid4(), sha256_hex(b"hello"))
    assert not await store.exists(k)
    await store.put(k, b"hello")
    await store.put(k, b"hello")
    assert await store.exists(k) and await store.get(k) == b"hello"
    await store.delete(k)
    assert not await store.exists(k)
    with pytest.raises(NotFound):
        await store.get(k)


async def test_large_objects_roundtrip(s3: tuple[str, str, str]) -> None:
    store = make(s3)
    await store.ensure_bucket()
    blob = os.urandom(3 * 1024 * 1024)
    k = raw_key(uuid.uuid4(), sha256_hex(blob))
    await store.put(k, blob)
    assert await store.get(k) == blob


async def test_missing_bucket_is_unhealthy_not_a_crash(s3: tuple[str, str, str]) -> None:
    store = make(s3, "bucket-that-was-never-created")
    assert await store.health() is False
    with pytest.raises(DependencyUnavailable):
        await store.put("raw/x/ab/" + "a" * 64, b"data")


async def test_unreachable_endpoint_maps_to_dependency_unavailable() -> None:
    store = S3ObjectStore(bucket="x", endpoint_url="http://127.0.0.1:1", access_key="a", secret_key="b")
    key = "raw/x/ab/" + "a" * 64
    for op in (
        store.put(key, b"data"),
        store.get(key),
    ):  # (a refused connection takes ~2 s per attempt on Windows)
        with pytest.raises(DependencyUnavailable):
            await op
    assert await store.health() is False
