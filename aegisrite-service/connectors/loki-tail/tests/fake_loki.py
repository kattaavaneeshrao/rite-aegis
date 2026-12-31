"""A fake Loki for tests, behind ``httpx.MockTransport``.

It follows the parts of Loki's behaviour the connector depends on: ``start`` is inclusive, ``end`` exclusive,
``direction`` and ``limit`` apply across all matching streams, and a multi-tenant or token-protected server
answers 401 without the right credentials. Selectors support ``=``, ``!=`` and ``=~`` matchers and one ``|=``
line filter, which is all the tests use. A query that does not start with ``{`` answers like a metric query.

Two behaviours when more lines match than ``limit`` (a *truncated* response):

* ``strict``: the earliest ``limit`` lines overall (forward) or the latest (backward), as a tidy Loki would.
* ``stream-priority``: what a real product Loki was seen doing. Quiet streams are returned in full and the
  busiest stream is cut to fill the rest of the budget, so older lines of the busy stream are missing while
  newer lines of quiet streams are present.

A response that is not truncated is always complete and in time order.
"""

from __future__ import annotations

import base64
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

import httpx

NS = 1_000_000_000
NOW = 1_760_000_000 * NS  # a fixed "current time" for tests, in nanoseconds

_MATCHER = re.compile(r'(\w+)\s*(=~|!=|=)\s*"([^"]*)"')
_LINE_FILTER = re.compile(r'\|=\s*"([^"]*)"')

Scripted = httpx.Response | Exception | Callable[[httpx.Request], httpx.Response]


@dataclass
class FakeLoki:
    tenant: str | None = None
    token: str | None = None
    basic: tuple[str, str] | None = None
    quirk: Literal["strict", "stream-priority"] = "strict"
    max_limit: int | None = None
    entries: list[tuple[int, str, dict[str, str]]] = field(default_factory=list)
    requests: list[httpx.Request] = field(default_factory=list)
    script: list[Scripted] = field(default_factory=list)

    def add(self, ts_ns: int, line: str, **labels: str) -> None:
        self.entries.append((ts_ns, line, labels or {"app": "demo"}))

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    # --- request handling --------------------------------------------------------------------------

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.script:
            step = self.script.pop(0)
            if isinstance(step, Exception):
                raise step
            if isinstance(step, httpx.Response):
                return step
            return step(request)
        return self.respond(request)

    def respond(self, request: httpx.Request) -> httpx.Response:
        """The normal answer, ignoring the script. Useful as a pass-through step inside a script."""
        denied = self._authorise(request)
        if denied is not None:
            return denied
        path = request.url.path
        if path == "/loki/api/v1/labels":
            names = sorted({name for _, _, labels in self.entries for name in labels})
            return httpx.Response(200, json={"status": "success", "data": names})
        if path == "/loki/api/v1/query_range":
            return self._query_range(request)
        return httpx.Response(404, text="404 page not found")

    def _authorise(self, request: httpx.Request) -> httpx.Response | None:
        if self.tenant is not None and request.headers.get("X-Scope-OrgID") != self.tenant:
            return httpx.Response(401, text="no org id")
        authorization = request.headers.get("Authorization", "")
        if self.token is not None and authorization != f"Bearer {self.token}":
            return httpx.Response(401, text="Unauthorized")
        if self.basic is not None:
            expected = "Basic " + base64.b64encode(f"{self.basic[0]}:{self.basic[1]}".encode()).decode()
            if authorization != expected:
                return httpx.Response(401, text="Unauthorized")
        return None

    def _matches(self, query: str, labels: dict[str, str], line: str) -> bool:
        selector = query[query.index("{") : query.index("}") + 1]
        for name, operator, value in _MATCHER.findall(selector):
            actual = labels.get(name, "")
            if operator == "=" and actual != value:
                return False
            if operator == "!=" and actual == value:
                return False
            if operator == "=~" and not re.fullmatch(value, actual):
                return False
        text_filter = _LINE_FILTER.search(query[query.index("}") :])
        return not (text_filter and text_filter.group(1) not in line)

    def _query_range(self, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        query = params["query"]
        if not query.lstrip().startswith("{"):
            return httpx.Response(
                200, json={"status": "success", "data": {"resultType": "matrix", "result": []}}
            )
        if self.max_limit is not None and int(params.get("limit", "100")) > self.max_limit:
            return httpx.Response(400, text="max entries limit per query exceeded")
        start = int(params.get("start", "0"))
        end = int(params.get("end", str(2**62)))
        limit = int(params.get("limit", "100"))
        backward = params.get("direction", "backward") == "backward"
        chosen = [
            entry
            for entry in self.entries
            if start <= entry[0] < end and self._matches(query, entry[2], entry[1])
        ]
        chosen.sort(key=lambda entry: entry[0], reverse=backward)
        chosen = self._truncate(chosen, limit, backward)
        streams: dict[tuple[tuple[str, str], ...], list[list[str]]] = {}
        for ts_ns, line, labels in chosen:
            streams.setdefault(tuple(sorted(labels.items())), []).append([str(ts_ns), line])
        result = [{"stream": dict(key), "values": values} for key, values in streams.items()]
        return httpx.Response(
            200, json={"status": "success", "data": {"resultType": "streams", "result": result}}
        )

    def _truncate(
        self, chosen: list[tuple[int, str, dict[str, str]]], limit: int, backward: bool
    ) -> list[tuple[int, str, dict[str, str]]]:
        if len(chosen) <= limit:
            return chosen
        if self.quirk == "strict":
            return chosen[:limit]
        by_stream: dict[tuple[tuple[str, str], ...], list[tuple[int, str, dict[str, str]]]] = {}
        for entry in chosen:
            by_stream.setdefault(tuple(sorted(entry[2].items())), []).append(entry)
        kept: list[tuple[int, str, dict[str, str]]] = []
        budget = limit
        for _, entries in sorted(by_stream.items(), key=lambda item: (len(item[1]), item[0])):
            take = entries[:budget]  # entries are already ordered earliest first (forward) or latest first
            kept.extend(take)
            budget -= len(take)
            if budget <= 0:
                break
        kept.sort(key=lambda entry: entry[0], reverse=backward)
        return kept

    # --- convenience for assertions ----------------------------------------------------------------

    def query_requests(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path == "/loki/api/v1/query_range"]
