"""Sample application for the observability stack: JSON log lines on disk plus Prometheus metrics.

It stands in for a real product so the stack can be exercised end to end:

* steady normal traffic, `LINES_PER_SECOND` lines a second;
* an F01-style fault line ("Fusion returned 502 ...") every `FAULT_EVERY_SECONDS` (0 = never), or on
  demand with `POST /fault?table=ORDERS` on the metrics port;
* a redaction canary at start-up: a line holding obviously fake secrets, which must reach Loki masked
  (checked by scripts/smoke.py);
* `GET /metrics` in the Prometheus text format.

Standard library only; this is test scaffolding, not part of Aegis.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from random import SystemRandom
from urllib.parse import parse_qs, urlparse

PICK = SystemRandom()
LOG_FILE = os.environ.get("LOG_FILE", "/logs/app.log")
METRICS_PORT = int(os.environ.get("METRICS_PORT", "9100"))
LINES_PER_SECOND = max(float(os.environ.get("LINES_PER_SECOND", "5")), 0.1)
FAULT_EVERY_SECONDS = float(os.environ.get("FAULT_EVERY_SECONDS", "0"))

COMPONENTS = ["extractor", "fusion-loader", "scheduler", "api"]
NORMAL = [
    ("info", "extraction batch {n} finished in {ms} ms"),
    ("info", "loaded {n} rows into table {table}"),
    ("info", "heartbeat ok"),
    ("debug", "polling queue, {n} items waiting"),
    ("warn", "slow query on {table}: {ms} ms"),
]
TABLES = ["ORDERS", "CUSTOMERS", "INVOICES", "SHIPMENTS"]

_lock = threading.Lock()
_counts: dict[tuple[str, str], int] = {}
_faults = 0


def emit(level: str, component: str, msg: str, **extra: str) -> None:
    line = {
        "ts": datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z"),
        "level": level,
        "component": component,
        "msg": msg,
        "trace_id": uuid.uuid4().hex,
        **extra,
    }
    with _lock:
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line) + "\n")
        _counts[(component, level)] = _counts.get((component, level), 0) + 1


def fault(table: str) -> None:
    global _faults
    _faults += 1
    emit("error", "fusion-loader", f"Fusion returned 502 Bad Gateway for table {table}", table=table)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        if urlparse(self.path).path != "/metrics":
            self.send_error(404)
            return
        with _lock:
            rows = [
                f'sample_app_log_lines_total{{component="{c}",level="{lv}"}} {n}'
                for (c, lv), n in sorted(_counts.items())
            ]
        body = "\n".join(
            [
                "# HELP sample_app_log_lines_total Log lines written.",
                "# TYPE sample_app_log_lines_total counter",
                *rows,
                "# HELP sample_app_faults_total F01-style faults injected.",
                "# TYPE sample_app_faults_total counter",
                f"sample_app_faults_total {_faults}",
                "",
            ]
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802
        url = urlparse(self.path)
        if url.path != "/fault":
            self.send_error(404)
            return
        table = parse_qs(url.query).get("table", ["ORDERS"])[0][:40]
        fault(table)
        self.send_response(202)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_: object) -> None:  # keep the container output quiet
        pass


def main() -> None:
    os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
    emit("info", "api", "sample app started")
    # Fake secrets on purpose: every one of these must come out masked in Loki. Joined here, so no line of this file
    # looks like a real credential to a secret scanner.
    canary = "abcdef0123456789" + "canary"
    jwt = ".".join(["eyJhbGciOiJIUzI1NiJ9", "eyJzdWIiOiJjYW5hcnkifQ", "c2lnbmF0dXJlY2FuYXJ5"])
    emit(
        "warn",
        "api",
        f"config dump password=hunter2-canary token={canary} "
        "url=postgres://svc:p4ssw0rd-canary@db.internal/app contact=jane.doe@example.com",
    )
    emit(
        "warn",
        "fusion-loader",
        "payment dump header=Authorization: Bearer canaryBearerToken0123456789 "
        f"jwt={jwt} "
        "iban=DE89 3704 0044 0532 0130 00 card=4111 1111 1111 1111",
    )
    server = ThreadingHTTPServer(("0.0.0.0", METRICS_PORT), Handler)  # noqa: S104
    threading.Thread(target=server.serve_forever, daemon=True).start()

    next_fault = time.monotonic() + FAULT_EVERY_SECONDS
    while True:
        level, template = PICK.choice(NORMAL)
        emit(
            level,
            PICK.choice(COMPONENTS),
            template.format(n=PICK.randint(1, 900), ms=PICK.randint(5, 900), table=PICK.choice(TABLES)),
        )
        if FAULT_EVERY_SECONDS and time.monotonic() >= next_fault:
            fault(PICK.choice(TABLES))
            next_fault += FAULT_EVERY_SECONDS
        time.sleep(1.0 / LINES_PER_SECOND)


if __name__ == "__main__":
    main()
