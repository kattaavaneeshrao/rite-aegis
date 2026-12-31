"""End-to-end check of the observability stack. Needs the stack running with the sample profile:

    docker compose --env-file .env --profile sample up -d --build
    python smoke.py

Standard library only. Reads ports and the Grafana password from .env. Exit code 0 = every check passed.
"""

from __future__ import annotations

import base64
import json
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for name in (".env.example", ".env"):
        path = HERE / name
        if path.exists():
            for raw in path.read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, _, value = line.partition("=")
                    env[key.strip()] = value.strip()
    return env


ENV = load_env()
LOKI = f"http://127.0.0.1:{ENV['LOKI_PORT']}"
PROM = f"http://127.0.0.1:{ENV['PROMETHEUS_PORT']}"
TEMPO = f"http://127.0.0.1:{ENV['TEMPO_PORT']}"
ALLOY = f"http://127.0.0.1:{ENV['ALLOY_UI_PORT']}"
OTLP_HTTP = f"http://127.0.0.1:{ENV['OTLP_HTTP_PORT']}"
GRAFANA = f"http://127.0.0.1:{ENV['GRAFANA_PORT']}"
SAMPLE = f"http://127.0.0.1:{ENV['SAMPLE_PORT']}"


def http(url: str, *, method: str = "GET", body: bytes | None = None, headers: dict[str, str] | None = None) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def get_json(url: str, headers: dict[str, str] | None = None) -> dict:
    status, data = http(url, headers=headers)
    if status != 200:
        raise AssertionError(f"{url} -> HTTP {status}: {data[:200]!r}")
    return json.loads(data)


def loki_lines(query: str, minutes: int = 10) -> list[str]:
    end = time.time_ns()
    params = urllib.parse.urlencode(
        {"query": query, "limit": 200, "start": end - minutes * 60 * 10**9, "end": end, "direction": "backward"}
    )
    out = get_json(f"{LOKI}/loki/api/v1/query_range?{params}")
    return [v[1] for s in out["data"]["result"] for v in s["values"]]


def eventually(fn: Callable[[], object], what: str, timeout: float = 60.0) -> object:
    deadline = time.monotonic() + timeout
    last: Exception | None = None
    while time.monotonic() < deadline:
        try:
            result = fn()
            if result:
                return result
        except (AssertionError, OSError, KeyError, ValueError) as e:
            last = e
        time.sleep(2)
    raise AssertionError(f"timed out waiting for {what}" + (f" ({last})" if last else ""))


results: list[tuple[str, bool, str]] = []


def check(name: str) -> Callable[[Callable[[], str | None]], Callable[[], str | None]]:
    def deco(fn: Callable[[], str | None]) -> Callable[[], str | None]:
        try:
            detail = fn() or ""
            results.append((name, True, detail))
        except Exception as e:  # noqa: BLE001
            results.append((name, False, f"{type(e).__name__}: {e}"))
        return fn

    return deco


@check("every component answers its readiness probe")
def _ready() -> str:
    for label, url in [
        ("loki", f"{LOKI}/ready"),
        ("prometheus", f"{PROM}/-/ready"),
        ("tempo", f"{TEMPO}/ready"),
        ("alloy", f"{ALLOY}/-/ready"),
        ("grafana", f"{GRAFANA}/api/health"),
    ]:
        eventually(lambda url=url: http(url)[0] == 200, f"{label} ready", 90)
    return "loki, prometheus, tempo, alloy, grafana"


@check("logs reach Loki with the agreed labels")
def _labels() -> str:
    eventually(lambda: loki_lines('{product="sample"}'), "sample logs in Loki")
    names = set(get_json(f"{LOKI}/loki/api/v1/labels")["data"])
    expected = {"product", "env", "component", "level", "source"}
    if not expected <= names:
        raise AssertionError(f"missing labels: {expected - names}")
    if "trace_id" in names or "incident_id" in names:
        raise AssertionError("ids must be structured metadata, not labels")
    return "product, env, component, level, source indexed; trace_id/incident_id are not"


@check("secrets in log lines are masked before storage")
def _redaction() -> str:
    canaries = {
        "config dump": ("hunter2-canary", "abcdef0123456789canary", "p4ssw0rd-canary", "jane.doe@example.com"),
        "payment dump": (
            "canaryBearerToken0123456789",
            "eyJhbGciOiJIUzI1NiJ9",
            "DE89 3704 0044 0532 0130 00",
            "4111 1111 1111 1111",
        ),
    }
    for needle, secrets_ in canaries.items():
        lines = eventually(lambda n=needle: loki_lines(f'{{product="sample"}} |= "{n}"', 60), f"the {needle!r} canary")
        if not isinstance(lines, list):
            raise AssertionError("Loki returned no list of lines")
        text = "\n".join(lines)
        for secret in secrets_:
            if secret in text:
                raise AssertionError(f"{secret!r} was stored unmasked")
        if "[REDACTED:" not in text:
            raise AssertionError(f"no redaction marker in the {needle!r} line")
    # ...and ordinary lines must pass through untouched
    normal = eventually(lambda: loki_lines('{product="sample", level="info"} |= "heartbeat ok"', 10), "a normal line")
    if not isinstance(normal, list) or any("[REDACTED:" in line for line in normal):
        raise AssertionError("a normal line was masked")
    return "password, token, JWT, bearer, URL credential, IBAN, card and e-mail masked; normal lines untouched"


@check("an injected F01-style fault is searchable in Loki")
def _fault() -> str:
    table = "SMOKE" + secrets.token_hex(3).upper()
    status, _ = http(f"{SAMPLE}/fault?table={table}", method="POST")
    if status != 202:
        raise AssertionError(f"fault endpoint returned {status}")
    eventually(
        lambda: loki_lines(f'{{component="fusion-loader",level="error"}} |= "Bad Gateway for table {table}"', 5),
        "the fault line",
        45,
    )
    return f"502 Bad Gateway for table {table}"


@check("structured metadata (trace_id) is queryable without being a label")
def _metadata() -> str:
    lines = eventually(lambda: loki_lines('{product="sample", level="error"} | trace_id != ""', 10), "trace_id filter")
    if not isinstance(lines, list) or not lines:
        raise AssertionError("no line matched the trace_id filter")
    return "| trace_id != \"\" matched"


@check("metrics arrive in Prometheus by remote write, with product and env labels")
def _metrics() -> str:
    def has() -> bool:
        q = urllib.parse.quote('sample_app_log_lines_total{product="sample",env!=""}')
        return bool(get_json(f"{PROM}/api/v1/query?query={q}")["data"]["result"])

    eventually(has, "sample_app_log_lines_total in Prometheus")
    return "sample_app_log_lines_total{product,env}"


@check("every scrape target is up")
def _targets() -> str:
    def all_up() -> bool:
        targets = get_json(f"{PROM}/api/v1/targets")["data"]["activeTargets"]
        return bool(targets) and all(t["health"] == "up" for t in targets)

    eventually(all_up, "all Prometheus targets up")
    return "prometheus, loki, tempo, alloy, grafana"


@check("alert and recording rules are loaded and healthy")
def _rules() -> str:
    def load() -> list[dict]:
        groups = get_json(f"{PROM}/api/v1/rules")["data"]["groups"]
        return [r for g in groups for r in g["rules"]]

    rules = load()
    if not any(r["name"] == "AegisStackTargetDown" for r in rules):
        raise AssertionError("stack alert rules missing")
    bad = [r["name"] for r in rules if r.get("health") not in ("ok", "unknown")]
    if bad:
        raise AssertionError(f"rules failing to evaluate: {bad}")

    def none_firing() -> bool:  # an alert from an earlier outage clears one evaluation cycle after recovery
        return not [r for r in load() if r["type"] == "alerting" and r.get("state") == "firing"]

    eventually(none_firing, "no alert firing on a healthy stack", 60)
    return f"{len(rules)} rules, none firing"


@check("a trace sent over OTLP is retrievable from Tempo")
def _trace() -> str:
    trace_id = secrets.token_hex(16)
    now = time.time_ns()
    payload = {
        "resourceSpans": [
            {
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "aegis-smoke"}}]},
                "scopeSpans": [
                    {
                        "spans": [
                            {
                                "traceId": trace_id,
                                "spanId": secrets.token_hex(8),
                                "name": "smoke-span",
                                "kind": 1,
                                "startTimeUnixNano": str(now),
                                "endTimeUnixNano": str(now + 5_000_000),
                            }
                        ]
                    }
                ],
            }
        ]
    }
    status, body = http(
        f"{OTLP_HTTP}/v1/traces", method="POST", body=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}
    )
    if status != 200:
        raise AssertionError(f"OTLP receiver returned {status}: {body[:200]!r}")
    eventually(lambda: http(f"{TEMPO}/api/traces/{trace_id}")[0] == 200, "the trace in Tempo", 60)
    return f"trace {trace_id[:8]}... stored"


@check("Grafana has the three datasources healthy and the dashboards provisioned")
def _grafana() -> str:
    auth = base64.b64encode(f"{ENV['GRAFANA_ADMIN_USER']}:{ENV['GRAFANA_ADMIN_PASSWORD']}".encode()).decode()
    headers = {"Authorization": f"Basic {auth}"}
    for uid in ("aegis-prometheus", "aegis-loki"):
        status, body = http(f"{GRAFANA}/api/datasources/uid/{uid}/health", headers=headers)
        if status != 200:
            raise AssertionError(f"datasource {uid} unhealthy: {body[:200]!r}")
    # Grafana has no health call for Tempo; ask Tempo through Grafana's datasource proxy instead
    status, body = http(f"{GRAFANA}/api/datasources/proxy/uid/aegis-tempo/api/echo", headers=headers)
    if status != 200 or body.strip() != b"echo":
        raise AssertionError(f"datasource aegis-tempo unhealthy: {status} {body[:200]!r}")
    found = get_json(f"{GRAFANA}/api/search?type=dash-db", headers=headers)
    titles = sorted(d["title"] for d in found)
    if len(titles) < 2:
        raise AssertionError(f"expected the provisioned dashboards, found {titles}")
    return ", ".join(titles)


@check("Loki keeps raw logs for 30 days")
def _retention() -> str:
    status, body = http(f"{LOKI}/config")
    if status != 200:
        raise AssertionError(f"Loki /config returned {status}")
    text = body.decode()
    if "retention_period: 30d" not in text:
        raise AssertionError("retention_period is not 30d")
    if "retention_enabled: true" not in text:
        raise AssertionError("the compactor is not enforcing retention")
    return "retention_period 30d, compactor enforcing"


def main() -> int:
    width = max(len(n) for n, _, _ in results)
    for name, ok, detail in results:
        print(f"{'PASS' if ok else 'FAIL'}  {name.ljust(width)}  {detail}")
    failed = sum(1 for _, ok, _ in results if not ok)
    print(f"\n{len(results) - failed}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
