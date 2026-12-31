# Observability: Alloy, Loki, Prometheus, Tempo, Grafana

TRD references: §3 (stack), §4.2 (stores), §5 (observability zone), §8.1 (signals), §18 (observability).

## What this is, and what it is not

In production Aegis is watched by **the platform team's existing Grafana stack** (TRD §18, §4.2: "Existing
Grafana stack"). Aegis does not run its own Loki or Prometheus there.

`docker/observability/` therefore does two jobs:

| Piece | Used where |
|---|---|
| The compose stack (Loki, Prometheus, Tempo, Alloy, Grafana) | **Local and CI only**: a stand-in for the platform stack, so signal code and dashboards can be built and tested without it |
| Alloy pipelines, label scheme, redaction, dashboards, alert and SLO rules | **Carried to production**: handed to the platform team, who run Alloy next to each product and load the rules and dashboards into their stack |

## Architecture

```mermaid
flowchart LR
    subgraph P["Product host (e.g. RiteSync)"]
      L[log files / stdout]
      M[metrics endpoints]
      A[Alloy]
      L --> A
      M --> A
    end
    S["Aegis services<br/>(OTLP traces, /metrics, JSON logs)"] --> A
    A -->|"logs, redacted"| LK[(Loki<br/>30 days)]
    A -->|remote write| PR[(Prometheus)]
    A -->|OTLP| TP[(Tempo)]
    LK & PR & TP --> G[Grafana]
    PR -->|rules| AL[alerts to the platform team]
    LK -.->|"loki-tail connector (not built yet)"| CN[aegis-connectors]
```

Alloy is the only thing that touches a product host. Everything downstream is the platform team's.

## Run it locally

```bash
cd docker/observability
cp .env.example .env            # set GRAFANA_ADMIN_PASSWORD
docker compose --env-file .env --profile sample up -d --build
python smoke.py                 # 11 end-to-end checks
```

| URL | What |
|---|---|
| http://127.0.0.1:3300 | Grafana (dashboards "Aegis stack health", "Aegis logs explorer") |
| http://127.0.0.1:3110 | Loki API |
| http://127.0.0.1:9095 | Prometheus |
| http://127.0.0.1:3210 | Tempo API |
| http://127.0.0.1:12345 | Alloy UI (shows every loaded component) |
| 127.0.0.1:4317 / 4318 | OTLP gRPC / HTTP: point a service's OTel exporter here |
| http://127.0.0.1:9100 | the sample app (`POST /fault?table=ORDERS` injects an F01-style line) |

The `sample` profile adds a fake application so the stack has something to watch. Without it the stack
starts empty.

## Conventions every product must follow

**Labels** (indexed, low cardinality only): `product`, `env`, `component`, `source`, `level`.
**Structured metadata** (searchable, not indexed): `trace_id`, `incident_id`. Never make an id a label; Loki
slows down and starts rejecting lines when a label has unbounded values (smoke test enforces this).

`env` uses the product registry names: `STALLION_PROD`, `SUMMIT_PROD`, `LOCAL_STACK`.

**Redaction** happens in Alloy (`00-base.alloy`, `loki.process "redact"`) before a line is stored: JWTs,
Bearer/Basic tokens, `password=`/`secret=`/`token=`/`api_key=` values, credentials in URLs, IBANs, card-like
numbers and e-mail addresses. This is a safety net for Loki (TRD §8.2 step 4): the authoritative pattern
library, with the Luhn check, product-specific patterns and masked-column lists, runs in `aegis-ingest` once
that exists. The card pattern is deliberately broad (any 13 to 16 digits) and can mask an unrelated long number.

## Onboarding an application

1. Collect the answers in the checklist below.
2. Copy `alloy/templates/app-logs.alloy.example` to `alloy/config.d/NN-logs-<product>.alloy` and fill the
   placeholders. The template covers JSON logs and, commented out, plain text.
3. Reload Alloy (`docker compose restart alloy`, or `POST /-/reload` on its UI port).
4. Check the Alloy UI shows the new components healthy, then look for the product in the logs explorer.

The procedure is tested: the template, rendered for a product and dropped into `config.d`, loads in Alloy.

### A product that runs in Docker Compose

Use `alloy/templates/app-logs-docker.alloy.example` instead. Alloy reads the containers' stdout through the
Docker API, so the product's own compose file is not touched and no log files are needed.

1. Find the compose project (`docker compose ls`) and look at a few lines of every service
   (`docker logs --tail 3 <container>`). Services in one project often log in different formats; the template's
   level patterns are tolerant, and a line without a level just gets no `level` label.
2. Copy the template to `alloy/config.d/NN-logs-<product>.alloy`, fill the placeholders (`<PRODUCT>` letters,
   digits and underscores only), and set `AEGIS_ENV` in `.env`.
3. **Reload Alloy with `POST /-/reload`** (`curl -X POST http://127.0.0.1:12345/-/reload`) or `docker compose
   restart alloy`. `docker compose up -d alloy` does nothing here: the config is a mounted directory, so the
   container definition has not changed.
4. Check `curl <loki>/loki/api/v1/label/component/values` lists the compose services, and compare one line with
   `docker logs`.

What to know:

* **Timestamps are Docker's, not the line's.** The text usually has no timezone. Do not add `stage.timestamp`.
* **Only running containers are tailed.** One-shot jobs (`seed`, `*-init`) that already exited are not collected,
  and a service that has written nothing yet does not appear until it does.
* **Java-style stack traces** are kept together by `stage.multiline`, but only for the services you list. Never
  apply it to nginx or database containers: their lines do not start with a date and would be held back.
* **The Docker socket is mounted into Alloy** (`docker-compose.yml`). `:ro` only protects the socket file, not the
  Docker API behind it. Alloy lists containers and reads logs, but this is a local and dev arrangement: on a real
  host the platform team runs Alloy where the containers are, with their own access rules.

### Shipping to an organization's existing Loki

When the organization already runs a Loki and Grafana, Alloy pushes there and Aegis reads from there.

1. Add the `job` label the organization uses to select an application (the template has it), and match their
   `env` values (`dev`, `prod`) with `AEGIS_ENV`. Look first: `GET <loki>/loki/api/v1/label/job/values` and
   `.../label/env/values`.
2. In `.env` set `LOKI_URL=<loki>/loki/api/v1/push` (and `AEGIS_ENV`), then `docker compose up -d alloy`. This
   **replaces** the local Loki as the target, it does not add to it, so the local Grafana stops receiving new
   lines. Lines already pushed cannot be removed from the organization's Loki, and its retention applies, not ours.
   Get the platform team's agreement before pointing a developer machine at a shared Loki.
3. The organization's Grafana reads `{job="<JOB>"}` in Explore. For Aegis, write a `loki-tail` instance with
   `selector: '{job="<JOB>", env="<ENV>"}'` and the organization Loki's `url` (see
   `connectors/loki-tail/README.md`), then `aegis-connector test`.

One request to Loki returns at most 5,000 lines (`limit`), and without `start` or `since` a `query_range` looks back
one hour. For a longer window add `since=6h`, and narrow the query (`level=~"error|warn"`, a `component`) rather
than expecting every line.

| Ask the application team | Why |
|---|---|
| Which environments, in order | label values, order of work |
| Where the logs are (files, Docker stdout, journal, another system) | picks the Alloy source |
| JSON or text; two sample lines | parsing, and the first detection rule |
| Log volume per day | Loki storage and 30-day retention sizing |
| May an agent run on the host, and who approves | Alloy runs beside the app |
| Can the host reach Loki / Prometheus / Tempo over the network | Alloy pushes |
| Do logs hold secrets or personal data | extra redaction patterns |
| Existing metrics endpoints | what goes to Prometheus |

## What Aegis services must emit

This is the contract the services owning each function are expected to meet. **None of the Aegis services
exist yet**, so these names are a proposal that the SLO rules are already written against.

- **Logs:** one JSON object per line with `ts` (RFC 3339), `level`, `component`, `msg`, and, where they apply,
  `trace_id` and `incident_id` (TRD §18.1: "trace and incident ids on every line").
- **Traces:** OTLP to Alloy (4317/4318), W3C `traceparent` propagated browser to API to workflow to activity.
- **Metrics** (Prometheus histograms in seconds):

| Metric | For SLO (TRD §18.2) |
|---|---|
| `aegis_http_requests_total{code}` | console availability, 99.5% monthly |
| `aegis_detection_latency_seconds` | signal to incident within 60 s, 95% |
| `aegis_approval_to_execution_seconds` | approval to action sent within 10 s, 95% |
| `aegis_kill_switch_effect_seconds` | activation to all executors refusing within 2 s, 100% |
| `aegis_map_status_age_seconds` | live map status age under 30 s, 95% |
| `aegis_ask_first_token_seconds` | Ask Aegis first token under 3 s, 95% |

## Alerts and SLOs

`prometheus/rules/stack.yml`: alerts about the pipeline itself (a target down, Alloy dropping lines or failing
remote write, Loki rejecting lines). If logs stop arriving, detection goes blind, so these matter more than most.
`prometheus/rules/slo.yml`: one recorded SLI and one alert per SLO above. Unit-tested with
`promtool test rules` (`prometheus/tests/slo_test.yml`) on synthetic series, including a breach and the
immediate-fire kill-switch case.

Alert **routing** is not defined here. TRD §18.1 requires alerts to reach the platform team through a channel
independent of Aegis's own Teams path (NFR-17); that is the platform team's Alertmanager or Grafana alerting.

## Verified

| Check | How |
|---|---|
| Logs arrive with the agreed labels; ids are not labels | `smoke.py` |
| Every secret pattern masked (7 rules, 8 canary values); normal lines untouched | `smoke.py` (canary lines from the sample app) |
| F01-style fault line is searchable | `smoke.py` |
| Metrics arrive by remote write with `product`/`env` | `smoke.py` |
| OTLP trace stored in Tempo and retrievable | `smoke.py` |
| Grafana datasources healthy, dashboards provisioned, every panel query runs | `smoke.py`, plus a one-off query of each panel |
| Loki retention 30 days, compactor enforcing | `smoke.py` |
| A stopped component raises `AegisStackTargetDown` (fired 2.5 min after the stop, cleared after restart) | manual drill |
| SLO rules fire on breach and stay quiet when healthy | `promtool test rules` |
| Template onboarding loads in Alloy | manual |

## Not done

- **Alert routing** and the platform team's stack: needs their input (Alertmanager vs Grafana alerting, Loki
  and Prometheus endpoints, auth, multi-tenancy `X-Scope-OrgID`).
- **Authentication and TLS** on every endpoint. The local stack is open on 127.0.0.1 only.
- **Langfuse** (LLM traces). Heavy (own Postgres and ClickHouse); belongs with the AI work (delivery plan P5).
- **High availability**, object-storage backends and sizing for Loki/Tempo: platform team's stack.
- **The Docker log source** was tried by hand against a real compose project (RiteSync's local stack) but is not in
  `smoke.py`. The **systemd journal** source is described in the template, not tested.
- **Dashboards are checked by query, not by eye.** The browser pane could not render during this work.
- **The CI workflow has not run on GitHub**; its commands were run locally one by one.
- The `aegis-connectors` Loki-tail connector that lets Aegis read these logs is the next piece (work item B).
