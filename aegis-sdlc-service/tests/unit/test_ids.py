from __future__ import annotations

import pytest

from aegis_sdlc.core.ids import new_ulid

CROCKFORD = set("0123456789ABCDEFGHJKMNPQRSTVWXYZ")


def test_ulid_is_26_crockford_characters() -> None:
    value = new_ulid()
    assert len(value) == 26
    assert set(value) <= CROCKFORD


def test_ulids_are_unique() -> None:
    assert len({new_ulid() for _ in range(1000)}) == 1000


def test_ulids_sort_by_time() -> None:
    assert new_ulid(1_000) < new_ulid(2_000) < new_ulid(1 << 40)


def test_timestamp_is_in_the_first_ten_characters() -> None:
    assert new_ulid(0)[:10] == "0" * 10
    # the maximum 48-bit timestamp is the ULID spec's 7ZZZZZZZZZ
    assert new_ulid((1 << 48) - 1)[:10] == "7ZZZZZZZZZ"


@pytest.mark.parametrize("bad", [-1, 1 << 48])
def test_timestamp_out_of_range_is_refused(bad: int) -> None:
    with pytest.raises(ValueError, match="48 bits"):
        new_ulid(bad)


def test_ids_made_in_a_burst_never_go_backwards() -> None:
    # the outbox orders one work item's events by id, so the same millisecond must still increase
    ids = [new_ulid() for _ in range(5000)]
    assert ids == sorted(ids)
    assert len(set(ids)) == len(ids)
