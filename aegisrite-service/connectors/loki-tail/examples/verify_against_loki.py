"""Check that loki-tail really delivers the logs that are in Loki.

It asks Loki for a time window **directly** (plain HTTP, no connector code involved: that is the ground truth), then
runs the connector over the same window and compares the two, line by line: same lines, none missing, none invented,
none repeated.

    python examples/verify_against_loki.py --url http://loki.example:3100 --job common-service
    python examples/verify_against_loki.py --url http://loki.example:3100 --selector '{job="x", env="prod"}' --lookback 6h

Run it with the connector's virtual environment (``.venv\\Scripts\\python.exe`` on Windows). It only sends GET
requests. It prints a few of the lines it found so you can see them with your own eyes; use ``--show 0`` to hide them.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime

NS = 1_000_000_000
Key = tuple[str, int, str]  # (stream labels as sorted JSON, timestamp in ns, the line)


def duration_seconds(text: str) -> float:
    units = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}
    for unit, factor in sorted(units.items(), key=lambda item: -len(item[0])):
        if text.endswith(unit):
            return float(text[: -len(unit)]) * factor
    raise argparse.ArgumentTypeError(f"{text!r} is not a duration such as 30s, 15m or 2h")


def stream_key(labels: Mapping[str, str]) -> str:
    return json.dumps(dict(labels), sort_keys=True, separators=(",", ":"))


def http_url(text: str) -> str:
    """An http(s) address: urllib would also open file:// and others."""
    parts = urllib.parse.urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise argparse.ArgumentTypeError(f"{text!r} is not an http:// or https:// address")
    return text.rstrip("/")


def _query(url: str, selector: str, start_ns: int, end_ns: int, tenant: str | None, limit: int) -> list[Key]:
    query = urllib.parse.urlencode(
        {"query": selector, "start": start_ns, "end": end_ns, "limit": limit, "direction": "forward"}
    )
    request = urllib.request.Request(f"{url}/loki/api/v1/query_range?{query}")  # noqa: S310
    if tenant:
        request.add_header("X-Scope-OrgID", tenant)
    with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
        payload = json.load(response)
    return [
        (stream_key(stream["stream"]), int(ts), line)
        for stream in payload["data"]["result"]
        for ts, line in stream["values"]
    ]


def fetch_directly(
    url: str,
    selector: str,
    start_ns: int,
    end_ns: int,
    tenant: str | None,
    limit: int = 5000,
    slice_s: float = 900,
) -> list[Key]:
    """Every line in ``[start_ns, end_ns)``, read straight from Loki with the standard library.

    The window is cut into fixed time slices. A slice is only trusted if Loki returned *fewer* lines than the limit
    (then it returned all of them); a slice that hit the limit is split in half and read again. Paging by "the
    newest line so far" is deliberately not used: on a real Loki a response cut short by the limit was seen to skip
    older lines of the busiest stream.
    """
    found: set[Key] = set()
    pending = []
    step = int(slice_s * NS)
    cursor = start_ns
    while cursor < end_ns:
        pending.append((cursor, min(cursor + step, end_ns)))
        cursor += step
    pending.reverse()
    while pending:
        left, right = pending.pop()
        lines = _query(url, selector, left, right, tenant, limit)
        if len(lines) >= limit:
            if right - left <= 1:
                print(
                    "warning: a one-nanosecond slice hit the limit; the ground truth may be incomplete",
                    file=sys.stderr,
                )
                found.update(lines)
                continue
            middle = left + (right - left) // 2
            pending.append((middle, right))
            pending.append((left, middle))
            continue
        found.update(lines)
    return sorted(found, key=lambda key: (key[1], key[0], key[2]))


async def fetch_with_connector(
    url: str, selector: str, tenant: str | None, lookback_s: float, lag_s: float
) -> list[tuple[str, Key]]:
    """What loki-tail delivers: ``(event id, key)`` for every event, in delivery order."""
    from aegis_connector import InstanceIdentity, with_defaults  # imported here so --help works anywhere

    from aegis_connector_loki import LokiTailConnector

    connector = LokiTailConnector()
    config: dict[str, object] = {
        "url": url,
        "selector": selector,
        "firstRunLookback": f"{lookback_s}s",
        "lag": f"{lag_s}s",
        "batchLimit": 200,  # small on purpose, so several polls are needed and paging is exercised
    }
    if tenant:
        config["tenant"] = tenant
    await connector.configure(
        with_defaults(connector.describe(), config),
        {},
        InstanceIdentity(id="verify", product="verify", environment="CHECK"),
    )
    delivered: list[tuple[str, Key]] = []
    cursor: str | None = None
    try:
        for _ in range(10_000):
            result = await connector.poll(cursor)
            for event in result.events:
                labels = event.data["labels"]
                if not isinstance(labels, dict):
                    raise AssertionError("event labels must be an object")
                delivered.append(
                    (
                        event.id,
                        (
                            stream_key({k: str(v) for k, v in labels.items()}),
                            int(str(event.data["ts_ns"])),
                            str(event.data["message"]),
                        ),
                    )
                )
            cursor = result.next_cursor or cursor
            if not result.has_more:
                return delivered
    finally:
        await connector.aclose()
    raise RuntimeError("the connector never finished")


def compare(
    truth: Iterable[Key], delivered: Iterable[tuple[str, Key]], *, lower: int, upper: int
) -> dict[str, object]:
    """Compare the two views over ``[lower, upper)``. Pure, so it is unit tested."""
    truth_keys = [key for key in truth if lower <= key[1] < upper]
    delivered_all = [(event_id, key) for event_id, key in delivered if lower <= key[1] < upper]
    truth_set = set(truth_keys)
    delivered_set = {key for _, key in delivered_all}
    ids = Counter(event_id for event_id, _ in delivered_all)
    return {
        "truth": len(truth_set),
        "delivered": len(delivered_all),
        "missing": sorted(truth_set - delivered_set, key=lambda key: key[1]),
        "invented": sorted(delivered_set - truth_set, key=lambda key: key[1]),
        "repeated_ids": sorted(event_id for event_id, count in ids.items() if count > 1),
    }


def when(ts_ns: int) -> str:
    return datetime.fromtimestamp(ts_ns / NS, UTC).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] + "Z"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--url", type=http_url, required=True, help="Loki base address, e.g. http://loki.example:3100"
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--job", help="shortcut for --selector '{job=\"NAME\"}'")
    group.add_argument("--selector", help='a LogQL log query, e.g. {job="x", env="prod"}')
    parser.add_argument("--tenant", help="X-Scope-OrgID, for a multi-tenant Loki")
    parser.add_argument(
        "--lookback", type=duration_seconds, default=duration_seconds("1h"), help="window size, default 1h"
    )
    parser.add_argument(
        "--lag", type=duration_seconds, default=duration_seconds("3s"), help="read lag, default 3s"
    )
    parser.add_argument(
        "--show", type=int, default=5, help="how many of the newest lines to print, default 5 (0 = none)"
    )
    args = parser.parse_args(argv)

    selector = args.selector if args.selector else f'{{job="{args.job}"}}'
    url = args.url
    upper = time.time_ns() - int(args.lag * NS)
    lower = (
        upper - int(args.lookback * NS) + 1 * NS
    )  # skip the first second: the two reads start a few ms apart

    print(f"Loki:     {url}\nselector: {selector}\nwindow:   {when(lower)}  ->  {when(upper)}\n")
    try:
        truth = fetch_directly(url, selector, lower - 5 * NS, upper, args.tenant)
    except urllib.error.URLError as error:
        print(f"could not read Loki directly: {error}", file=sys.stderr)
        return 2
    # Reading the ground truth took a while, so look back from *now* far enough to reach the start of the window;
    # otherwise the connector's first lookback would begin later than the window being compared.
    reach_back_s = (time.time_ns() - lower) / NS + args.lag + 1
    delivered = asyncio.run(fetch_with_connector(url, selector, args.tenant, reach_back_s, args.lag))

    result = compare(truth, delivered, lower=lower, upper=upper)
    missing, invented, repeated = result["missing"], result["invented"], result["repeated_ids"]
    if not isinstance(missing, list) or not isinstance(invented, list) or not isinstance(repeated, list):
        raise AssertionError("compare() must return lists")
    print(f"lines in Loki (read directly):      {result['truth']}")
    print(f"events delivered by loki-tail:      {result['delivered']}")
    print(f"missing from loki-tail:             {len(missing)}")
    print(f"delivered but not in Loki:          {len(invented)}")
    print(f"delivered more than once:           {len(repeated)}")

    if args.show > 0 and delivered:
        print(
            f"\nthe newest {min(args.show, len(delivered))} lines loki-tail delivered (so you can compare with your own eyes):"
        )
        for _, (labels, ts_ns, line) in sorted(delivered, key=lambda item: item[1][1])[-args.show :]:
            print(f"  {when(ts_ns)}  {line[:150]}")

    if result["truth"] == 0:
        print("\nNo lines in this window, so nothing was proved. Try a longer --lookback or another --job.")
        return 2
    ok = not missing and not invented and not repeated
    print(
        "\nRESULT: "
        + (
            "PASS - loki-tail delivered exactly the lines that are in Loki"
            if ok
            else "FAIL - see the counts above"
        )
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
