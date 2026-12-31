from __future__ import annotations

import threading
import uuid

from aegis_kb import ids


def test_uuid7_is_a_valid_version_7_uuid() -> None:
    u = ids.uuid7()
    assert u.version == 7 and u.variant == uuid.RFC_4122


def test_uuid7_is_strictly_increasing_even_within_one_millisecond() -> None:
    made = [ids.uuid7() for _ in range(5_000)]  # far more than fit in one millisecond
    assert made == sorted(made) and len(set(made)) == len(made)


def test_uuid7_is_unique_and_ordered_per_thread_under_concurrency() -> None:
    results: list[list[uuid.UUID]] = []

    def work() -> None:
        results.append([ids.uuid7() for _ in range(1_000)])

    threads = [threading.Thread(target=work) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    flat = [u for r in results for u in r]
    assert len(set(flat)) == len(flat) == 8_000
    assert all(r == sorted(r) for r in results)


def test_document_and_chunk_ids_are_deterministic_and_scoped() -> None:
    s1, s2 = ids.uuid7(), ids.uuid7()
    d = ids.document_id(s1, "a.md")
    assert d == ids.document_id(s1, "a.md") != ids.document_id(s2, "a.md") != ids.document_id(s1, "b.md")
    assert ids.chunk_id(d, 0) == ids.chunk_id(d, 0) != ids.chunk_id(d, 1)
    assert ids.sha256_hex("x") == ids.sha256_hex(b"x") and len(ids.sha256_hex("x")) == 64
