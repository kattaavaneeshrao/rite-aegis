#!/usr/bin/env python3
"""The gateway's settings for one environment, from that GitHub environment's variables.

The deploy job passes every variable it can see (`toJSON(vars)`) as VARS_JSON. This picks out:

  PUBLIC_API_<NAME>          the gateway's settings (gateway/.env.example); a name the gateway
                             doesn't have, or one the chart sets itself, is refused
  PUBLIC_API_REPOSITORIES    optional: the operator's repository allow-list, as JSON
                             {"<client id>": ["github/<owner>/<name>", ...]}
  OCI_VAULT_OCID, OCI_SECRET_PREFIX, OCI_REGION
                             where the signing key and the Redis password are

and writes them as a Helm values file (JSON). No secret is read or written: the pods read the
secrets from OCI Vault when they start.

  gateway_settings.py missing                       the required variables not set, one per line
  gateway_settings.py render --out FILE             the values file
  gateway_settings.py render --sample --out FILE    a made-up one, for checking the chart
  gateway_settings.py fields-match                  (from gateway/, with the package installed)
                                                    the names below match the gateway's Settings

Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

PREFIX = "PUBLIC_API_"

# Without these the gateway doesn't start, or can't reach either side.
REQUIRED = [
    "OCI_VAULT_OCID",
    "PUBLIC_API_AEGIS_BASE_URL",
    "PUBLIC_API_AEGIS_JWKS_URL",
    "PUBLIC_API_AEGIS_EVENTS_URL",
    "PUBLIC_API_SDLC_BASE_URL",
    "PUBLIC_API_SDLC_JWKS_URL",
]

# The gateway's settings a GitHub variable may set (gateway/src/sdlc_public_api/settings.py, plus
# the image's PUBLIC_API_WORKERS).
SETTINGS = {
    "service_id",
    "signing_key_id",
    "aegis_base_url",
    "aegis_jwks_url",
    "aegis_client_id",
    "aegis_events_url",
    "sdlc_base_url",
    "sdlc_jwks_url",
    "sdlc_service_id",
    "clock_skew_seconds",
    "token_lifetime_seconds",
    "jwks_cache_seconds",
    "jwks_refetch_seconds",
    "jwks_stale_seconds",
    "require_request_binding",
    "daily_pr_limit",
    "rate_limit_per_minute",
    "max_body_bytes",
    "max_llm_body_bytes",
    "max_response_bytes",
    "log_level",
    "log_format",
}
EXTRA_SETTINGS = {"workers"}

# Set by the chart, or secret: never from a GitHub variable.
CHART_OWNED = {
    "signing_key_file": "the chart sets it (the key comes from Vault)",
    "redis_url": "the chart builds it (the password comes from Vault)",
    "repositories_file": "set PUBLIC_API_REPOSITORIES (the list as JSON) instead",
    "metrics_token": "a secret: not served from a GitHub variable (no metrics route on the server yet)",
    "extra_jwks_file": "not supported on the server yet",
    "openapi_file": "the docs page stays off where the gateway faces other systems",
}

SAMPLE = {
    "OCI_VAULT_OCID": "ocid1.vault.oc1.iad.sample",
    "OCI_SECRET_PREFIX": "CDB1-AEGISDEV-",
    "PUBLIC_API_AEGIS_BASE_URL": "http://backend.aegisrite.svc.cluster.local:8000",
    "PUBLIC_API_AEGIS_JWKS_URL": "http://backend.aegisrite.svc.cluster.local:8000/.well-known/jwks.json",
    "PUBLIC_API_AEGIS_EVENTS_URL": "http://backend.aegisrite.svc.cluster.local:8000/api/v1/sdlc/events",
    "PUBLIC_API_SDLC_BASE_URL": "http://sdlc-api.sdlc.svc.cluster.local:8000",
    "PUBLIC_API_SDLC_JWKS_URL": "http://sdlc-api.sdlc.svc.cluster.local:8000/.well-known/jwks.json",
    "PUBLIC_API_REPOSITORIES": '{"aegis": ["github/riteproductsplatform/shop-totals"]}',
}


class SettingsError(Exception):
    """A variable is wrong; the message names it."""


def load_vars() -> dict[str, str]:
    raw = os.environ.get("VARS_JSON", "")
    if not raw.strip():
        raise SettingsError("VARS_JSON is empty: run this in the deploy job (env VARS_JSON: ${{ toJSON(vars) }})")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise SettingsError("VARS_JSON is not an object")
    return {str(k): str(v) for k, v in data.items()}


def missing(variables: dict[str, str]) -> list[str]:
    return [name for name in REQUIRED if not variables.get(name, "").strip()]


def repositories(text: str) -> str:
    """The allow-list, checked and written compactly; empty when not set."""
    if not text.strip():
        return ""
    try:
        document = json.loads(text)
    except ValueError as exc:
        raise SettingsError(f"PUBLIC_API_REPOSITORIES is not JSON: {exc}") from None
    if not isinstance(document, dict) or not all(
        isinstance(client, str) and isinstance(entries, list) and all(isinstance(e, str) for e in entries)
        for client, entries in document.items()
    ):
        raise SettingsError('PUBLIC_API_REPOSITORIES must be {"<client id>": ["github/<owner>/<name>", ...]}')
    return json.dumps(document, separators=(",", ":"), sort_keys=True)


def render(variables: dict[str, str]) -> dict[str, object]:
    absent = missing(variables)
    if absent:
        raise SettingsError("missing variables: " + ", ".join(absent))
    settings: dict[str, str] = {}
    for name, value in sorted(variables.items()):
        if not name.startswith(PREFIX) or name == "PUBLIC_API_REPOSITORIES":
            continue
        field = name[len(PREFIX) :].lower()
        if field in CHART_OWNED:
            raise SettingsError(f"{name}: {CHART_OWNED[field]}")
        if field not in SETTINGS | EXTRA_SETTINGS:
            raise SettingsError(f"{name} is not a gateway setting (gateway/.env.example)")
        settings[name] = value
    return {
        "settings": settings,
        "vault": {
            "ocid": variables["OCI_VAULT_OCID"].strip(),
            "prefix": variables.get("OCI_SECRET_PREFIX", "").strip(),
            "region": variables.get("OCI_REGION", "").strip(),
        },
        "repositories": repositories(variables.get("PUBLIC_API_REPOSITORIES", "")),
    }


def fields_match() -> list[str]:
    """Differences between the lists above and the gateway's Settings (run where it is installed)."""
    from sdlc_public_api.settings import Settings

    known = set(Settings.model_fields)
    listed = SETTINGS | set(CHART_OWNED)
    problems = [f"Settings.{f} is neither in SETTINGS nor in CHART_OWNED" for f in sorted(known - listed)]
    problems += [f"{f} is listed here but the gateway has no such setting" for f in sorted(listed - known)]
    return problems


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("missing")
    r = sub.add_parser("render")
    r.add_argument("--out", required=True)
    r.add_argument("--sample", action="store_true")
    sub.add_parser("fields-match")
    args = parser.parse_args(argv)
    try:
        if args.command == "missing":
            print("\n".join(missing(load_vars())))
            return 0
        if args.command == "fields-match":
            problems = fields_match()
            for line in problems:
                print(line, file=sys.stderr)
            return 1 if problems else 0
        variables = SAMPLE if args.sample else load_vars()
        values = render(variables)
        fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(values, out, indent=1, sort_keys=True)
        print(f"{len(values['settings'])} settings, repositories {'set' if values['repositories'] else 'not set'}")
        return 0
    except SettingsError as exc:
        print(f"gateway_settings: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
