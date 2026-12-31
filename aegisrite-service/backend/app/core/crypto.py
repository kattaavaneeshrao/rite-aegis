import hashlib
import json
from datetime import UTC, datetime
from typing import Any

GENESIS_PREV_HASH = "0" * 64
GENESIS_EVENT_TYPE = "AEGIS_GENESIS"

# Version 1 hashed only the event and payload. Version 2 also covers who acted, on what,
# and why (BR-AUD-02). Blocks keep the version they were written with, so old blocks still
# verify and are never rewritten.
LEGACY_HASH_VERSION = 1
CURRENT_HASH_VERSION = 2


def canonical_json(payload: dict[str, Any]) -> str:
    """Serialize payload to deterministic, sorted, compact JSON string."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def normalize_timestamp(dt: datetime) -> str:
    """Normalize datetime to a consistent UTC ISO-8601 string across all databases."""
    normalized_dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return normalized_dt.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def compute_block_hash(
    prev_hash: str,
    sequence_number: int,
    timestamp: datetime,
    event_type: str,
    payload: dict[str, Any],
    *,
    hash_version: int = CURRENT_HASH_VERSION,
    actor: str | None = None,
    actor_type: str | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    reason: str | None = None,
) -> str:
    """Compute the deterministic SHA-256 hash of an audit block for its hash version."""
    norm_timestamp = normalize_timestamp(timestamp)
    if hash_version == LEGACY_HASH_VERSION:
        serialized_payload = canonical_json(payload)
        hash_input = (
            f"{prev_hash}:{sequence_number}:{norm_timestamp}:{event_type}:{serialized_payload}"
        )
    else:
        content: dict[str, Any] = {
            "sequence_number": sequence_number,
            "timestamp": norm_timestamp,
            "event_type": event_type,
            "actor": actor,
            "actor_type": actor_type,
            "target_type": target_type,
            "target_id": target_id,
            "reason": reason,
            "payload": payload,
        }
        hash_input = f"v{hash_version}:{prev_hash}:{canonical_json(content)}"
    return hashlib.sha256(hash_input.encode()).hexdigest()
