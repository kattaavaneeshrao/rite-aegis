"""A circuit breaker that has let one caller through as a half-open probe must never wait for that caller for ever.

Found by review: a probe that ended in a client error, a non-transient error or a cancellation told the breaker nothing,
so it stayed half-open with `probing=True` and refused every later call until the process restarted. The cancelled-probe
case is reachable in normal operation: `/readyz` wraps `embedder.health()` (a real embed call for hosted providers) in a
3-second timeout."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import httpx
import pytest

from aegis_kb.embedding.base import CircuitBreaker, EmbeddingError
from aegis_kb.embedding.http import ModelHttp, retry_after
from aegis_kb.embedding.openai import OpenAIEmbedder
from tests.contract.cases.base import nosleep
from tests.fake_secrets import fake_api_key


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def opened_breaker(clock: Clock) -> CircuitBreaker:
    br = CircuitBreaker(failures=2, open_s=30, clock=clock)
    br.failure()
    br.failure()
    assert br.state == "open"
    clock.now += 31  # half-open: one probe may go through
    assert br.state == "half_open"
    return br


def test_release_lets_the_next_caller_probe() -> None:
    clock = Clock()
    br = opened_breaker(clock)
    assert br.allow() is True and br.allow() is False  # one probe at a time
    br.release()
    assert br.allow() is True


def test_a_probe_that_never_reports_back_expires() -> None:
    clock = Clock()
    br = opened_breaker(clock)
    assert br.allow() is True
    clock.now += 29
    assert br.allow() is False  # still within the probe's own window
    clock.now += 2
    assert br.allow() is True  # it has been out as long as the breaker stays open: another caller may try


def http(
    handler: Callable[[httpx.Request], httpx.Response], clock: Clock, breaker: CircuitBreaker
) -> ModelHttp:
    client = httpx.AsyncClient(base_url="http://m.test", transport=httpx.MockTransport(handler))
    return ModelHttp(
        "http://m.test", timeout_s=5, breaker=breaker, error_cls=EmbeddingError, client=client, sleep=nosleep
    )


async def test_a_probe_answered_with_a_client_error_closes_the_breaker() -> None:
    """The server answered, so it is alive: a 400 must not leave the breaker half-open."""
    clock = Clock()
    br = opened_breaker(clock)
    h = http(lambda r: httpx.Response(400, text="bad request"), clock, br)
    with pytest.raises(EmbeddingError, match="rejected"):
        await h.post("/x", {})
    assert br.state == "closed"


async def test_a_cancelled_probe_releases_the_slot() -> None:
    clock = Clock()
    br = opened_breaker(clock)

    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        return httpx.Response(200, json={})

    client = httpx.AsyncClient(base_url="http://m.test", transport=httpx.MockTransport(slow))
    h = ModelHttp("http://m.test", timeout_s=60, breaker=br, error_cls=EmbeddingError, client=client)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(h.post("/x", {}), 0.1)  # what /readyz does to a slow health probe
    assert br.allow() is True  # the next caller is not locked out


async def test_embedder_health_cancelled_by_readyz_does_not_lock_the_service_out() -> None:
    clock = Clock()
    br = opened_breaker(clock)
    gate = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        await gate.wait()
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0, 0.0]}]})

    client = httpx.AsyncClient(base_url="http://m.test", transport=httpx.MockTransport(handler))
    emb = OpenAIEmbedder(
        "http://m.test", model="m", version=1, dim=2, client=client, breaker=br, sleep=nosleep
    )
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(emb.health(), 0.1)
    gate.set()
    assert await emb.embed_query("recovered") == [1.0, 0.0]


# ------------------------------------------------------------------------------ rate limiting


async def test_a_rate_limited_call_waits_as_asked_and_does_not_count_against_the_circuit() -> None:
    clock = Clock()
    br = CircuitBreaker(failures=2, clock=clock)
    calls: list[int] = []
    slept: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) <= 3:
            return httpx.Response(429, headers={"Retry-After": "2"}, text="slow down")
        return httpx.Response(200, json={"ok": True})

    async def record(seconds: float) -> None:
        slept.append(seconds)

    client = httpx.AsyncClient(base_url="http://m.test", transport=httpx.MockTransport(handler))
    h = ModelHttp(
        "http://m.test", timeout_s=5, breaker=br, error_cls=EmbeddingError, client=client, sleep=record
    )
    resp = await h.post("/x", {})
    assert resp.status_code == 200 and len(calls) == 4
    assert slept == [2.0, 2.0, 2.0]  # the delay the server asked for
    assert br.state == "closed"  # three throttled answers did not open a circuit of two failures


@pytest.mark.parametrize(
    ("header", "expected"),
    [("3", 3.0), ("0", 0.0), ("999", 10.0), ("-5", 0.0), ("soon", None), ("nan", None), (None, None)],
)
def test_retry_after_is_bounded_and_tolerant(header: str | None, expected: float | None) -> None:
    resp = httpx.Response(429, headers={"Retry-After": header} if header is not None else {})
    assert retry_after(resp) == expected


async def test_a_persistent_server_error_still_opens_the_circuit() -> None:
    clock = Clock()
    br = CircuitBreaker(failures=2, clock=clock)
    h = http(lambda r: httpx.Response(503), clock, br)
    with pytest.raises(EmbeddingError):
        await h.post("/x", {})
    assert br.state == "open"


# ------------------------------------------------------------------------------ secrets


async def test_a_key_that_straddles_the_truncation_point_is_still_scrubbed() -> None:
    """Scrubbing the first 200 characters would leave a prefix of a key cut in half by the truncation."""
    secret = fake_api_key("sk-LIVE-")  # 24 characters
    body = (
        "x" * 180 + f" credential {secret} rejected"
    )  # the key starts at 192 and ends at 216: the cut at 200 falls inside it
    clock = Clock()
    client = httpx.AsyncClient(
        base_url="http://m.test", transport=httpx.MockTransport(lambda r: httpx.Response(401, text=body))
    )
    h = ModelHttp(
        "http://m.test",
        timeout_s=5,
        breaker=CircuitBreaker(clock=clock),
        error_cls=EmbeddingError,
        client=client,
        secrets=(secret,),
    )
    with pytest.raises(EmbeddingError) as e:
        await h.post("/x", {})
    assert "sk-" not in str(
        e.value
    )  # not the key, and not a prefix of it left behind by cutting the text at 200
