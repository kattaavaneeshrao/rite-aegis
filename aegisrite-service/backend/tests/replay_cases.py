"""Recorded log cases for the signals tests (tests/fixtures/replay/<product>/<case>.jsonl): real
shapes of a product's streams, redacted, fed through the real path (ingest, the pre-filter, the
rule-free checks) as if they happened now. Tests only: Aegis reads nothing but the logs of the
environments an Admin sets up.
"""

from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from aegis_connector.events import SignalEvent, deterministic_ulid

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "replay"


def fixture_path(product: str, case: str) -> Path:
    return FIXTURES / product.lower() / f"{case}.jsonl"


def read_fixture(path: Path) -> list[SignalEvent]:
    return [
        SignalEvent.model_validate_json(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def as_replay(
    events: Sequence[SignalEvent], *, environment: str, start: datetime, run: str, case: str
) -> list[SignalEvent]:
    """The case as if it happened now in `environment`: fresh ids (so ingest's dedupe and the
    pre-filter's counts treat it as new), the same spacing between lines."""
    if not events:
        return []
    first = min(event.time for event in events)
    out: list[SignalEvent] = []
    for event in sorted(events, key=lambda e: e.time):
        at = start + (event.time - first)
        data = dict(event.data)
        data["ts_ns"] = str(int(at.timestamp() * 1_000_000_000))
        out.append(
            event.model_copy(
                update={
                    "id": deterministic_ulid(at, f"replay|{run}|{event.id}"),
                    "time": at,
                    "environment": environment,
                    "source": f"connector/replay-{case}",
                    "data": data,
                }
            )
        )
    return out
