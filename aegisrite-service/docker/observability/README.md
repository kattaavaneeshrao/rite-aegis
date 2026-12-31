# Observability stack (local and CI)

Loki, Prometheus, Tempo, Alloy and Grafana for development. In production Aegis uses the platform team's
own stack; what carries over is the configuration in `alloy/`, `prometheus/` and `grafana/`.

```bash
cp .env.example .env     # set GRAFANA_ADMIN_PASSWORD
docker compose --env-file .env --profile sample up -d --build
python smoke.py          # end-to-end checks
docker compose --env-file .env --profile sample down -v
```

Full documentation: [docs/observability.md](../../docs/observability.md).

| Path | Contents |
|---|---|
| `docker-compose.yml` | the stack; `--profile sample` adds a fake application |
| `alloy/config.d/` | Alloy pipelines: base and redaction, logs, metrics, traces |
| `alloy/templates/` | templates for onboarding an application's logs: from files, or from Docker Compose containers |
| `loki/`, `tempo/`, `prometheus/` | server configs (Loki keeps logs 30 days) |
| `prometheus/rules/`, `prometheus/tests/` | pipeline alerts, SLO rules, and their unit tests |
| `grafana/` | provisioned datasources and dashboards |
| `sample-app/` | fake application for tests |
| `smoke.py` | end-to-end check of the whole stack |
