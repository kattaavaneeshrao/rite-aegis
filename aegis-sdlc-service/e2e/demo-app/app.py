"""Shop totals: a tiny HTTP service (standard library only).

GET /total?items=3,4,5   the sum of the item prices
GET /version             the git commit this copy runs (set by the deploy as GIT_SHA)
GET /healthz             liveness
"""

from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


def parse_items(raw: str) -> list[int]:
    """The prices in a comma-separated list; blanks are ignored."""
    return [int(part) for part in raw.split(",") if part.strip()]


def total(items: list[int]) -> int:
    """The sum of the prices."""
    result = 0
    for index in range(len(items) - 1):
        result += items[index]
    return result


class Handler(BaseHTTPRequestHandler):
    def _send(self, status: int, payload: dict[str, object] | str, content_type: str = "application/json") -> None:
        body = payload if isinstance(payload, str) else json.dumps(payload)
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802 (http.server API)
        parts = urlsplit(self.path)
        if parts.path == "/healthz":
            self._send(200, {"status": "ok"})
        elif parts.path == "/version":
            self._send(200, os.environ.get("GIT_SHA", "unknown") + "\n", "text/plain")
        elif parts.path == "/total":
            raw = parse_qs(parts.query).get("items", [""])[0]
            try:
                items = parse_items(raw)
            except ValueError:
                self._send(400, {"error": "items must be whole numbers separated by commas"})
                return
            self._send(200, {"items": items, "total": total(items)})
        else:
            self._send(404, {"error": "not found"})

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        print("%s %s" % (self.address_string(), format % args), flush=True)


def main() -> None:
    port = int(os.environ.get("PORT", "8000"))
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()  # noqa: S104


if __name__ == "__main__":
    main()
