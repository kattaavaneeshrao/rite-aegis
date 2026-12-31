from __future__ import annotations

import hashlib

from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.services.step_log import GENESIS_HASH, canonical_json, entry_hash


def test_canonical_json_sorts_keys_and_drops_spaces() -> None:
    assert canonical_json({"b": 1, "a": [1, {"d": None, "c": "é"}]}) == '{"a":[1,{"c":"é","d":null}],"b":1}'


def test_canonical_json_ignores_key_order() -> None:
    assert canonical_json({"a": 1, "b": 2}) == canonical_json({"b": 2, "a": 1})


def test_entry_hash_is_sha256_of_prev_hash_and_canonical_entry() -> None:
    entry: dict[str, JsonValue] = {"stage": "intake", "round": 0}
    expected = hashlib.sha256((GENESIS_HASH + '{"round":0,"stage":"intake"}').encode()).hexdigest()
    assert entry_hash(GENESIS_HASH, entry) == expected


def test_entry_hash_depends_on_previous_hash_and_content() -> None:
    entry: dict[str, JsonValue] = {"decision": "accept"}
    first = entry_hash(GENESIS_HASH, entry)
    assert entry_hash(first, entry) != first
    assert entry_hash(GENESIS_HASH, {"decision": "reject"}) != first
