"""Identifier helpers.

* Sources, runs and other mutable aggregates get UUIDv7 keys (time-ordered, TRD section 14).
* Documents and chunks get *deterministic* UUIDv5 keys derived from where they come from, so
  re-ingesting the same document overwrites its own points (idempotent upserts) and the whole
  index can be rebuilt from the sources without a lookup table.
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
import uuid

_lock = threading.Lock()
_last_ms = -1
_seq = 0


def uuid7() -> uuid.UUID:
    """RFC 9562 UUIDv7: 48-bit unix-ms timestamp, a 12-bit counter, then random bits.

    Ids from one process are strictly increasing (RFC 9562 method 1: the counter orders ids created
    in the same millisecond), so they can break `created_at` ties."""
    global _last_ms, _seq
    with _lock:
        ts_ms = time.time_ns() // 1_000_000
        if ts_ms > _last_ms:
            _seq = int.from_bytes(os.urandom(2), "big") & 0x01FF  # start low: leaves room to count up
        else:  # same millisecond (or the clock stepped back): keep counting
            ts_ms = _last_ms
            _seq += 1
            if _seq > 0x0FFF:
                ts_ms += 1
                _seq = 0
        _last_ms = ts_ms
        rand_a = _seq
    rand_b = int.from_bytes(os.urandom(8), "big") & 0x3FFFFFFFFFFFFFFF
    value = (ts_ms & 0xFFFFFFFFFFFF) << 80
    value |= 0x7 << 76
    value |= rand_a << 64
    value |= 0b10 << 62
    value |= rand_b
    return uuid.UUID(int=value)


def document_id(source_id: uuid.UUID, external_ref: str) -> uuid.UUID:
    return uuid.uuid5(source_id, f"doc:{external_ref}")


def chunk_id(doc_id: uuid.UUID, ordinal: int) -> uuid.UUID:
    return uuid.uuid5(doc_id, f"chunk:{ordinal}")


def sha256_hex(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()
