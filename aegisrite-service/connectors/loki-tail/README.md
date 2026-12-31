# loki-tail

Reads log lines from a product's **existing Loki** through Loki's HTTP API and emits them as Aegis
`aegis.signal.log` events. Built on the [connector SDK](../../sdk/connector/README.md).

One connector serves every product. What differs between products is only the **instance file**: where their
Loki is, how to log in, and which logs are theirs.

```
 product's Loki  ◄── GET /loki/api/v1/query_range ──  loki-tail  ──►  runner  ──►  sink (Kafka later)
 (their servers,       read-only, one query at a        cursor,        retries,
  their auth)           time, every few seconds         dedupe         backoff
```

## Onboarding a product that already has Loki

Ask the product team for:

| Ask for | Why |
|---|---|
| The Loki address Aegis can reach, and confirmation the network allows it | `url` |
| A **read-only** credential (token, or user and password), or confirmation there is none | `auth` and secrets |
| The tenant id, if Loki is multi-tenant | `tenant` (sent as `X-Scope-OrgID`) |
| The labels that identify this product and environment's logs | `selector` |
| Two sample log lines, and roughly how many lines per second | sizing, `batchLimit` |
| How long after a line is written it normally shows up in Loki | `lag` and `overlap` |

Then write the instance file:

```yaml
apiVersion: aegis/v1
kind: ConnectorInstance
metadata:
  id: ritesync-stallion-loki
  product: ritesync
  environment: STALLION_PROD
spec:
  type: loki-tail
  schedule: {interval: 5s, maxBackoff: 60s}
  config:
    url: https://loki.ritesync.example
    selector: '{app="extractor"}'
    tenant: ritesync
    auth: bearer
  secrets:
    token: env://RITESYNC_LOKI_TOKEN
```

```bash
aegis-connector validate ritesync-loki.yaml     # file, config and secret references; no network
aegis-connector test ritesync-loki.yaml         # step-by-step connection test
aegis-connector run ritesync-loki.yaml --state-dir ./state
```

`aegis-connector test` tells you exactly which step failed and what to do:

```
OK   reach Loki and log in: loki.example accepted (bearer token, tenant ritesync); Loki knows 6 label(s)
WARN selector matches logs: no lines matched in the last 5 min; labels Loki knows: app, component, env, level
       hint: check the selector '{app="extractor"}' against the labels Loki knows
```

## Many apps on one Loki

Products often share one Loki and are told apart by labels. The Loki's address stays the same; only the
**selector** changes. Each app is its own small instance file (its own id, cursor, health and error handling),
so one noisy or broken app never affects another:

```yaml
# common-service.yaml                         # equiprite-service.yaml
metadata: {id: common-service-loki, ...}      metadata: {id: equiprite-loki, ...}
spec:                                         spec:
  type: loki-tail                               type: loki-tail
  config:                                       config:
    url: http://loki.example:3100                 url: http://loki.example:3100
    selector: '{job="common-service"}'            selector: '{job="equiprite-service", env="dev"}'
```

* **Find the labels first.** `GET <url>/loki/api/v1/labels` lists them, and
  `GET <url>/loki/api/v1/label/job/values` lists the values of one label. `aegis-connector test` also lists
  the labels Loki knows when a selector matches nothing.
* **Pasting the full API address works.** `http://host:3100/loki/api/v1/query_range` is reduced to
  `http://host:3100`. A pasted `?query=...` is refused with a hint: that part belongs in `selector`.
* **Narrow by environment with a label** (`{job="x", env="prod"}`) if the same job writes to several
  environments. Check that the Loki's `env` label is trustworthy before relying on it; it is whatever the
  product's log shipper was configured to attach.
* A starting point is in [`examples/instance.example.yaml`](examples/instance.example.yaml).

## Configuration (`spec.config`)

Unknown fields are rejected, so a typo is an error, not a silent no-op.

| Field | Default | Meaning |
|---|---|---|
| `url` | required | Base address, e.g. `https://loki.example`. A path prefix is kept. No credentials in the URL. |
| `selector` | required | A LogQL **log** query, e.g. `{app="x"}` or `{app="x"} \|= "ERROR"`. Must start with `{`. |
| `tenant` | none | Sent as `X-Scope-OrgID`. |
| `auth` | `none` | `none`, `bearer` (needs secret `token`) or `basic` (needs `username` and `password`). |
| `tls.verify` | `true` | Set `false` only as a last resort; the connection test flags it. |
| `tls.caBundle` | none | Path to a CA certificate file for a private CA. |
| `batchLimit` | `1000` | Lines per request, 1 to 5000. A window holding more is split into smaller ones. |
| `maxQueriesPerPoll` | `50` | Upper bound on requests per poll. A big backlog is worked off over several polls. |
| `firstRunLookback` | `5m` | How far back to read on the very first run. |
| `lag` | `3s` | Never read right up to now; lines reach Loki a moment after they are written. |
| `overlap` | `10s` | Re-read this much already-read time to catch lines that arrived late. |
| `requestTimeout` | `15s` | Per request. |
| `staleAfter` | `15m` | The connection test warns when the newest line is older than this. |

Durations are `500ms`, `5s`, `2m`, `1h`. Secrets are references only (`env://NAME`, `file://PATH`).

## What it guarantees, and what it does not

* **At-least-once, then deduplicated.** The runner saves the cursor only after publishing. Every event has a
  deterministic id (from the instance, the stream labels, the nanosecond timestamp and the line), so a repeat is
  recognisable. The connector itself drops lines it already sent.
* **Nothing is skipped, however busy the logs are.** A response is only trusted if Loki returned *fewer* lines than
  the limit. If it returned exactly the limit, the window is split in half and read again, so the cursor only ever
  moves to the end of a window that was read completely. See "Why windows, not paging" below.
* **Late lines are caught up to a limit.** A line that reaches Loki later than `lag` + `overlap` after its own
  timestamp is missed. The defaults (3 s and 10 s) suit a shipper that batches for a second or two. Raise
  `overlap` if the product's shipper is slower. Re-reading the overlap costs queries when the source is dense;
  if `maxQueriesPerPoll` is too small to cover it, the connector says so once in its log.
* **Many lines on one timestamp are fine.** Apps that stamp lines with one-second resolution can put thousands on
  one timestamp. A window of about a millisecond that is still cut short is re-asked with a larger limit, up to
  5000. More than 5000 lines on a single millisecond is not supported: the connector logs a warning that some may
  have been lost. A real log source does not produce that.
* **A long outage is caught up gradually,** within the product's Loki limits: its maximum query range and its
  retention. Each poll reads as much as `maxQueriesPerPoll` allows and the next one continues. If the saved cursor
  is older than Loki's retention or maximum query range, Loki refuses the query and the instance stops with its
  message. Delete the cursor file to restart from `firstRunLookback`.
* **Read-only and low impact.** Only GET requests, one at a time, redirects are not followed, and Loki's `429` and
  `Retry-After` are honoured. Nothing is ever written to the product's Loki.

## What the errors mean

| You see | It means | Retried? |
|---|---|---|
| `Loki rejected the request (HTTP 401/403)` | Wrong or missing token, or (multi-tenant Loki) wrong `tenant` | No: instance stops |
| `Loki's API was not found ... (HTTP 404)` | Wrong `url` or missing gateway path prefix | No |
| `Loki refused the query (HTTP 400): ...` | Loki's own message follows: usually a selector it cannot parse, or a query that is too long | No |
| `the TLS certificate ... could not be verified` | Private CA: give `tls.caBundle` | No |
| `the selector returned 'matrix', not log lines` | The selector is a metric query; use a log query | No |
| `could not connect` / `did not answer within` | Network, firewall or Loki down | Yes, with backoff |
| `Loki answered HTTP 5xx` | Loki restarting or overloaded | Yes, with backoff |
| `Loki is rate limiting ... (HTTP 429)` | The product's Loki asked us to slow down | Yes, waits `Retry-After` |
| `the saved cursor is not readable` | Corrupt or newer-version cursor file | No: delete the cursor file |

## Design notes

* **Why windows, not paging.** The obvious way to read a backlog is to ask for the first N lines, remember the
  newest timestamp, and ask again from there. That is **wrong** on a real product Loki that was tested: when a
  query matched more lines than the limit, Loki returned the first lines of the busiest stream *plus every line of
  the quiet streams*, skipping older lines of the busy stream. Moving the cursor to the newest timestamp seen
  silently lost those lines. What *is* reliable is a response with fewer lines than the limit: 48 half-hour slices
  of a day equalled one big query exactly. So the connector only trusts un-truncated responses and shrinks the
  time window until it gets one. The tests run every scenario against both a tidy fake Loki and one that behaves
  like that server.
* **Polling, not `/tail`.** `query_range` with a cursor is stateless, survives proxies and restarts, and is easy
  to retry. The streaming endpoint can be added later if latency requires it.
* **Mapping fields is not this connector's job.** Each event carries the line as `data.message`, the stream's
  labels as `data.labels` and the exact timestamp as `data.ts_ns`. Level, entity, request id and so on are mapped
  by `aegis-ingest` using the product's signal mapping.
* **The cursor holds the ids it has seen** for the overlap window, so the connector can re-read that window
  safely. At 1,000 lines/s and a 10 s overlap that is about 10,000 ids, roughly 300 KB per save.
* **Redaction is not done here yet.** Lines from a product's own Loki never passed through Aegis's Alloy
  redaction. Whether this connector redacts before publishing is an open decision; the SDK has a hook for it.

## Check it yourself against a real Loki

`examples/verify_against_loki.py` asks Loki for a time window **directly** (plain HTTP, no connector code), runs
the connector over the same window, and compares the two line by line: same lines, none missing, none made up,
none repeated. It prints PASS or FAIL.

```bash
# run it with the connector's virtual environment
.venv/Scripts/python examples/verify_against_loki.py --url http://loki.example:3100 --job common-service --lookback 6h
.venv/Scripts/python examples/verify_against_loki.py --url http://loki.example:3100     --selector '{job="x", env="prod"}' --tenant my-tenant
```

It shows the newest lines it found so you can compare them with your own eyes (`--show 0` hides them). On
Windows PowerShell use `--job` rather than `--selector`, which has quote-handling problems there. It only sends
GET requests, about one per 15 minutes of the window.

## Development

```bash
make install        # venv, editable SDK, editable connector, dev tools
make check          # ruff, strict mypy, unit tests (85% coverage gate)
```

The **integration tests** need a real Loki, so they are skipped unless these are set. Any Loki works; the
config in `docker/observability/loki/loki.yml` is a good one (`auth_enabled: true` in a copy for the second):

```bash
docker run -d --name loki-it -p 127.0.0.1:3131:3100 \
  -v "$PWD/../../docker/observability/loki/loki.yml:/etc/loki/loki.yml:ro" \
  grafana/loki:3.4.2 -config.file=/etc/loki/loki.yml
export AEGIS_TEST_LOKI_URL=http://127.0.0.1:3131
export AEGIS_TEST_LOKI_AUTH_URL=http://127.0.0.1:3132    # optional: a second Loki with auth_enabled: true
make integration
```

The unit tests use a fake Loki (`tests/fake_loki.py`) that follows Loki's real query semantics (inclusive start,
exclusive end, ordering, limit, tenant and token checks), plus seeded simulations that replay 60 random histories (coarse timestamps, several streams, late arrivals,
tiny batches and tiny query budgets, against both fake behaviours) and check every line is delivered exactly once.
