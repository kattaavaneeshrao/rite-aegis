from __future__ import annotations

import asyncio
import uuid
from pathlib import Path

import pytest

from aegis_kb.errors import NotFound
from aegis_kb.ids import sha256_hex
from aegis_kb.storage import LocalObjectStore, MemoryObjectStore, raw_key

PRODUCT = uuid.UUID("00000000-0000-7000-8000-0000000000a1")


def test_raw_keys_are_content_addressed_per_product() -> None:
    sha = sha256_hex(b"hello")
    assert raw_key(PRODUCT, sha) == f"raw/{PRODUCT}/{sha[:2]}/{sha}"
    for bad in ("../../etc/passwd", sha[:-1], sha.upper(), "", sha + "0"):
        with pytest.raises(ValueError):
            raw_key(PRODUCT, bad)


@pytest.fixture(params=["local", "memory"])
def store(request: pytest.FixtureRequest, tmp_path: Path):  # type: ignore[no-untyped-def]
    return LocalObjectStore(tmp_path / "objects") if request.param == "local" else MemoryObjectStore()


async def test_put_get_exists_delete(store) -> None:  # type: ignore[no-untyped-def]
    key = raw_key(PRODUCT, sha256_hex(b"data"))
    assert not await store.exists(key)
    await store.put(key, b"data")
    await store.put(key, b"data")  # idempotent: same key, same bytes
    assert await store.exists(key) and await store.get(key) == b"data"
    await store.delete(key)
    await store.delete(key)  # deleting twice is fine
    assert not await store.exists(key)
    with pytest.raises(NotFound):
        await store.get(key)
    assert await store.health()


async def test_local_store_refuses_keys_that_escape_the_root(tmp_path: Path) -> None:
    s = LocalObjectStore(tmp_path / "objects")
    for key in ("../escape", "raw/../../escape", "/etc/passwd"):
        with pytest.raises(ValueError):
            await s.put(key, b"x")
    assert not (tmp_path / "escape").exists()


async def test_local_writes_are_atomic_and_leave_no_temp_files(tmp_path: Path) -> None:
    s = LocalObjectStore(tmp_path / "objects")
    keys = [raw_key(PRODUCT, sha256_hex(str(i).encode())) for i in range(20)]
    await asyncio.gather(*(s.put(k, str(i).encode() * 1000) for i, k in enumerate(keys)))
    await asyncio.gather(*(s.put(keys[0], b"0" * 1000) for _ in range(5)))  # concurrent identical writes
    assert not list((tmp_path / "objects").rglob(".tmp-*"))
    assert all([await s.exists(k) for k in keys])
    assert await s.get(keys[3]) == b"3" * 1000
