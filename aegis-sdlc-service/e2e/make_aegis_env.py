"""Writes e2e/.env.aegis: the real Aegis backend's settings for the e2e stack, from that repo's .env.example plus overrides.

usage: python make_aegis_env.py <path to aegisrite-service/.env.example> <out file>
Nothing in it is a real secret; every host is a service of the sdlc-e2e compose project (docker-compose.aegis.yml).
"""
import json
import os
import sys
from pathlib import Path

source, out = Path(sys.argv[1]), Path(sys.argv[2])
env: dict[str, str] = {}
for line in source.read_text(encoding="utf8").splitlines():
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        key, value = line.split("=", 1)
        env[key] = value

env.update({
    "APP_ENV": "development",
    "POSTGRES_HOST": "aegis-database", "POSTGRES_PASSWORD": os.environ["AEGIS_PG_PASSWORD"],
    "REDIS_HOST": "aegis-redis", "REDIS_PASSWORD": os.environ["AEGIS_REDIS_PASSWORD"],
    "CORE_HOST": "aegis-core:7233", "OPA_URL": "http://aegis-opa:8181",
    # no Kafka in this stack: the worker does not start the event consumer
    "EVENT_CONSUMER_ENABLED": "false",
    "SESSION_COOKIE_SECURE": "false", "SIGN_IN_METHODS": '["password"]',
    "ADMIN_EMAIL": "admin@aegis.local", "ADMIN_INITIAL_PASSWORD": "E2e-admin-password-1!",
    "SESSION_SECRET": "e2e_session_secret_0123456789_0123456789_abcdef",
    "KB_JWT_SECRET": "e2e-kb-jwt-secret-0123456789-0123456789",
    # the plain-http hosts Aegis may call: the local model gateway
    "INTEGRATION_HTTP_ALLOWED_HOSTS": "llm-gateway,ritesync-local-llm-gateway-1,aegis-kb-api",
    # SDLC through the Public API gateway only (docker/README.md, "Through the Public API gateway")
    "SDLC_SERVICE_URL": "http://public-api:8080", "SDLC_SERVICE_ID": "public-api", "SDLC_CLIENT_ID": "aegis",
    "SDLC_INBOUND_JWKS_URL": "http://public-api:8080/.well-known/jwks.json", "SDLC_INBOUND_ISSUER": "public-api",
    "SDLC_REPOSITORIES": json.dumps({"SHOPTOTALS": {"owner": "acme", "name": "shop-totals", "base_branch": "main"}}),
    "SDLC_WATCH_SECONDS": os.environ.get("SDLC_WATCH_SECONDS", "120"),
    "SDLC_WATCH_CHECK_SECONDS": os.environ.get("SDLC_WATCH_CHECK_SECONDS", "30"),
    # the KB stack is not part of this run: a short timeout, so the 503 is quick
    "KB_BASE_URL": "http://aegis-kb-api:8000", "KB_TIMEOUT_SECONDS": os.environ.get("KB_TIMEOUT_SECONDS", "5"),
    "OTEL_EXPORTER_OTLP_ENDPOINT": "",
})
out.write_text("".join(f"{k}={v}\n" for k, v in env.items()), encoding="utf8")
print(f"wrote {out} ({len(env)} settings)")
