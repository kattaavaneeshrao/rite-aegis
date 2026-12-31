"""Identifier helpers."""

from __future__ import annotations

import os
import threading
import time

# Crockford's base32 leaves out I, L, O and U so ids survive being read aloud or retyped.
_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_RANDOM_BITS = 80
_TIMESTAMP_BITS = 48

_lock = threading.Lock()
_last_ms = -1
_last_random = 0


def _encode(millis: int, randomness: int) -> str:
    value = (millis << _RANDOM_BITS) | randomness
    chars: list[str] = []
    for _ in range(26):
        chars.append(_CROCKFORD[value & 0x1F])
        value >>= 5
    return "".join(reversed(chars))


def _random() -> int:
    return int.from_bytes(os.urandom(_RANDOM_BITS // 8), "big")


def new_ulid(timestamp_ms: int | None = None) -> str:
    """Return a ULID: 48 bits of Unix milliseconds then 80 random bits, as 26 Crockford characters.

    ULIDs sort by creation time, which keeps event ids in delivery order in the outbox. Ids made in
    the same millisecond by one process still increase (the ULID spec's monotonic rule), because
    the outbox orders one work item's events by id.

    Args:
        timestamp_ms: Milliseconds since the epoch; defaults to now. Tests pass a fixed value, which
            skips the monotonic bookkeeping.

    Returns:
        A 26-character upper-case string.

    Raises:
        ValueError: If the timestamp is negative or does not fit in 48 bits.
    """
    global _last_ms, _last_random
    if timestamp_ms is not None:
        if not 0 <= timestamp_ms < 1 << _TIMESTAMP_BITS:
            raise ValueError("timestamp_ms must fit in 48 bits")
        return _encode(timestamp_ms, _random())
    with _lock:
        millis = time.time_ns() // 1_000_000
        if millis > _last_ms:
            _last_ms, _last_random = millis, _random()
        else:  # same millisecond, or the clock stepped back: keep counting from the last id
            _last_random += 1
            if _last_random >> _RANDOM_BITS:
                _last_ms, _last_random = _last_ms + 1, _random()
        return _encode(_last_ms, _last_random)
