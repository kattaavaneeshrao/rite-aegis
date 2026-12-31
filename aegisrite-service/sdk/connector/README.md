# Aegis connector SDK

The base every Aegis connector is built on (TRD 9.6). A **connector** reads one kind of source (Loki, a SQL
database, an SFTP host, ...) and turns what it finds into signal events. The same connector code serves every
product: onboarding a product means writing a small **instance file**, not new code.

```
 product's source ──► connector instance ──► runner ──► sink ──► signals.raw.<product>
 (Loki, DB, SFTP)     (type + config +        (schedule,   (Kafka later;
                       secret references)      cursor,      stdout / file
                                               retries)     for now)
```

This package provides the pieces every connector needs, so a new connector is only the part that is specific to
its source:

| Piece | What it does |
|---|---|
| `Connector` | The interface: `describe`, `configure`, `test`, `health`, `poll`, plus optional `stream`, `run_check`, `read_state` |
| `Manifest` | What a connector is: capabilities, config schema, secret slots, checks, allowed hosts (egress), resource limits |
| `SignalEvent`, `EventFactory` | The TRD event envelope, with **deterministic ULID ids** so a re-read gives the same ids |
| `ConnectorInstance` | The per-product YAML file; its `config` is validated against the manifest's JSON Schema |
| `ConnectorRunner` | Runs an instance: schedule, cursor, backoff, delivery guarantees |
| `run_steps` | Builds the step-by-step `test()` report with readable failures |
| Secret resolvers | `env://NAME`, `file://PATH`; a vault resolver plugs in later |
| `aegis-connector` CLI | `list`, `validate`, `test`, `run` |
| `aegis_connector.testing` | A reference connector and the **conformance suite** every connector must pass |

## Onboarding a product (what an engineer does)

1. Get the connector package installed (it registers itself, see below).
2. Write the instance file:

```yaml
apiVersion: aegis/v1
kind: ConnectorInstance
metadata:
  id: ritesync-stallion-loki
  product: ritesync
  environment: STALLION_PROD
spec:
  type: loki-tail                       # which connector
  schedule: {interval: 5s, maxBackoff: 60s}
  config:                               # checked against the connector's manifest
    url: https://loki.example
    selector: '{app="extractor"}'
  secrets:                              # references only; a raw secret in this file is rejected
    token: env://RITESYNC_LOKI_TOKEN
```

3. Check it, test the connection, then run it:

```bash
aegis-connector validate instance.yaml    # file + config + secret references, no network
aegis-connector test instance.yaml        # step-by-step connection test with hints
aegis-connector run instance.yaml --state-dir ./state            # runs until Ctrl-C
aegis-connector run instance.yaml --once --sink jsonl:out.jsonl  # one poll to a file
```

`validate` and `test` never print a secret. `--state-dir` keeps the cursor so a restart resumes where it stopped.

## Writing a connector

Copy `src/aegis_connector/testing/fakes.py` (`StaticLogConnector`), which is small enough to read in one sitting.

```python
class MyConnector(Connector):
    @classmethod
    def describe(cls) -> Manifest: ...            # id, version, capabilities, configSchema, secrets, egress

    async def configure(self, config, secrets, identity):
        self._events = EventFactory(identity)     # config already passed the schema, defaults filled in

    async def test(self) -> ConnectionTestReport:
        return await run_steps([Step("reach the server", self._reach, hint="check the URL and firewall"), ...])

    async def health(self) -> HealthReport: ...

    async def poll(self, cursor: str | None) -> PollResult:
        # read what is new since `cursor`; build events with self._events.log(..., key=<stable record key>)
        return PollResult(events=events, next_cursor=new_cursor, has_more=more_pending)
```

Rules the runner and the conformance suite enforce:

* **`configSchema` must set `additionalProperties: false`**, so a typo in an instance file is an error, not a silent no-op.
* **Event ids come from the record**: `EventFactory.log(key=...)` where `key` is the same for the same source record
  and different for different records. Never random. This is what makes re-reads harmless.
* **Events carry the instance's product and environment** (use `EventFactory`); the runner refuses anything else.
* **`test()` never raises**; it reports each step. Raise `ConnectorError` subclasses with a `hint` inside steps.
* **Pick the right error**: `TransientError` (source down, rate limited, sink failed) is retried with backoff;
  `PermanentError` (`ConfigError`, `AuthError`, a bug) stops the instance and says why.
* **Never put a secret in an event, a log line or an error message.**
* **Declare egress** in the manifest (`url: "{{config.url}}"`); network policy is generated from it.

Register the connector so `spec.type` finds it:

```toml
[project.entry-points."aegis.connectors"]
my-source = "my_package:MyConnector"
```

### Prove it conforms

```python
from aegis_connector.testing import ConformanceSuite

class TestMyConnectorConforms(ConformanceSuite):
    connector_class = MyConnector
    valid_config = {...}          # must point at a source that has some data
    secrets = {"token": "a-test-value"}
```

pytest then runs every rule: valid manifest, schema rejects typos, required secrets enforced, `test()` reports
steps, events are valid and belong to the instance, ids are deterministic, the cursor makes progress without
repeats, secrets never leak, `aclose()` is repeatable. Switches (`requires_egress`, `static_source`,
`allows_overlap`) are for connectors that legitimately differ; `allows_overlap` is for one that re-reads a window
on purpose to catch late-arriving records.

## Delivery guarantees

Per poll the runner: loads the cursor, polls, checks every event belongs to this instance, redacts if a
`Redactor` was given, publishes, and **only then** saves the cursor.

* A crash between publish and save causes a **repeat read, never a gap** (at-least-once). Deterministic ids let a
  consumer drop the repeats.
* A failed publish leaves the cursor where it was.
* `next_cursor=None` means "keep the cursor I have". `has_more=True` means "poll again now" (draining a backlog).
* Transient errors back off exponentially (capped by `maxBackoff`, with jitter, honouring `Retry-After`); permanent
  errors stop the instance. `runner.status` is what a Sources screen would show.

## Development

```bash
make install     # venv + editable install with dev tools   (Python 3.12+)
make check       # ruff, strict mypy, tests with the 85% coverage gate
```

Without `make`, run the commands in the `Makefile` directly. Tested on Python 3.14; the package supports 3.12+.

## Not built yet (on purpose)

* **Kafka sink.** The `Sink` interface is ready; the production sink to `signals.raw.<product>` (with the TRD's
  1 GB disk buffer) comes with the Kafka work. `stdout` and `jsonl:` sinks cover development.
* **Redaction.** The `Redactor` hook is in place and the runner stamps `redaction_version`, but the SDK ships no
  patterns: there must be one authoritative library, not a third copy. See the open decision in the design notes.
* **Knowledge connectors** (`list_documents` / `fetch`). The KB service has its own source connectors today; their
  interface will be unified here when the KB work is merged.
* **Vault secrets** (`vault://`). Add a resolver for the scheme; nothing else changes.
* **Prometheus metrics** for the runner, and the connector manifest registry and certification gate (TRD 9.9).
* **A real connector.** `loki-tail` is the first one, in `connectors/loki-tail/`.

## Where this comes from

TRD 8.1 (signal pipeline, event envelope, topics), 9.6 (SDK interface and manifest), 9.7 (pod sandbox: egress,
secrets, read-only access), 9.8 (Sources screen), 9.9 (certification), 20.1 (repository layout). Deviations: methods
are `async`; `configure` also receives the instance identity; event attribute names follow the TRD's snake_case
rather than strict CloudEvents extension naming.
