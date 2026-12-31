#!/usr/bin/env python3
"""SDLC-Service's settings for one environment, from that GitHub environment's variables.

The deploy job passes every variable it can see (`toJSON(vars)`) as VARS_JSON. This picks out:

  SDLC_<NAME>                the service's settings (src/aegis_sdlc/core/config.py); a name the
                             service doesn't have, a secret, or one the chart sets is refused
  SDLC_DB_HOST, SDLC_DB_PORT, SDLC_DB_NAME, SDLC_DB_USER, SDLC_DB_SSLMODE
                             the database (the password comes from Vault); the login's default
                             search_path is its schema (the DBA sets it), so nothing here names it
  SDLC_GITHUB_APP_ID         optional; with it the App's key and webhook secret are read from Vault
  OCI_VAULT_OCID, OCI_SECRET_PREFIX, OCI_REGION
                             where the secrets are

and writes them as a Helm values file (JSON). No secret is read or written.

  sdlc_settings.py missing                       the required variables not set, one per line
  sdlc_settings.py render --out FILE             the values file
  sdlc_settings.py render --sample --out FILE    a made-up one, for checking the chart
  sdlc_settings.py fields-match                  (with the package installed) the lists below
                                                 cover every field of the service's Settings

Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys

PREFIX = "SDLC_"

REQUIRED = [
    "OCI_VAULT_OCID",
    "SDLC_APP_ENV",
    "SDLC_AEGIS_BASE_URL",
    # through the SDLC public API this is the gateway's id, public-api (the default, aegis, is refused there)
    "SDLC_AEGIS_AUDIENCE",
    "SDLC_DB_HOST",
    "SDLC_DB_NAME",
    "SDLC_DB_USER",
]

# Deploy-only variables: the chart builds the database URL from them.
DATABASE = {"SDLC_DB_HOST", "SDLC_DB_PORT", "SDLC_DB_NAME", "SDLC_DB_USER", "SDLC_DB_SSLMODE"}

# Set by the chart, or secret: never from a GitHub variable.
CHART_OWNED = {
    "database_url": "the chart builds it from SDLC_DB_* (the password comes from Vault)",
    "redis_url": "the chart builds it (the password comes from Vault)",
    "signing_key_file": "the chart sets it (the key comes from Vault)",
    "sandbox_url": "the chart sets it (sandboxd on the server)",
    "sandbox_token": "a secret: it comes from Vault",
    "github_app_private_key_file": "the chart sets it (the key comes from Vault when SDLC_GITHUB_APP_ID is set)",
    "github_webhook_secret": "a secret: it comes from Vault when SDLC_GITHUB_APP_ID is set",
    "console_enabled": "the console has no sign-in: never on the server",
    "console_demo_aegis_url": "the console is off on the server",
    "console_demo_github_url": "the console is off on the server",
    "console_demo_owner": "the console is off on the server",
    "console_demo_repo": "the console is off on the server",
    "sandbox_allow_fixtures": "fixture repositories are for tests",
    "gitlab_token": "a secret: not served on the server yet (GitHub only)",
    "bitbucket_token": "a secret: not served on the server yet (GitHub only)",
    "azure_devops_token": "a secret: not served on the server yet (GitHub only)",
    "gitlab_webhook_secret": "a secret: not served on the server yet (GitHub only)",
    "bitbucket_webhook_secret": "a secret: not served on the server yet (GitHub only)",
    "azure_webhook_password": "a secret: not served on the server yet (GitHub only)",
}

# Every other field of Settings may be set from a variable (fields-match keeps this list honest).
SETTINGS = {
    "app_env", "aegis_base_url", "aegis_audience", "signing_key_id", "service_id",
    "token_max_lifetime_seconds", "clock_skew_seconds", "jwks_cache_seconds",
    "daily_work_item_limit_per_client", "daily_work_item_limit", "open_prs_per_repo_limit",
    "concurrent_work_items", "max_rounds", "stage_timeout_seconds", "test_run_timeout_seconds",
    "scanner_image", "scanner_tools_mode", "reviewer_max_turns", "reviewer_max_tokens", "reviewer_min_confidence",
    "needs_info_remind_hours", "needs_info_timeout_hours", "ci_timeout_hours",
    "deploy_timeout_seconds", "deploy_poll_seconds", "max_files_changed", "max_lines_changed",
    "llm_timeout_seconds", "llm_max_retries", "llm_max_output_tokens", "supervisor_agent_key",
    "dev_lead_agent_key", "max_item_tokens", "checkpoint_retention_days", "app_networks",
    "log_level", "log_format", "orchestrator", "required_before_pr", "max_coder_runs_per_round",
    "max_decisions_per_item", "max_agent_repeats", "stalled_days", "decider_give_up_hours",
    "graph_lock_timeout_seconds", "agent_max_steps", "agent_max_seconds", "agent_max_tokens",
    "agent_tool_timeout_seconds", "agent_observation_chars", "agent_history_chars",
    "agent_context_chars", "agent_recent_steps", "agent_window_lines", "agent_max_format_errors",
    "agent_max_refusals", "planner_max_steps", "planner_max_seconds", "planner_max_tokens",
    "qa_max_steps", "qa_max_seconds", "qa_max_tokens", "repo_map_tokens",
    "github_app_id", "github_api_url", "github_draft_pr", "github_pr_labels",
    "github_require_protected_base", "github_review_triggers_rework", "github_commit_author_name",
    "github_commit_author_email", "github_http_timeout_seconds", "github_rate_limit_max_wait_seconds",
    "github_poll_seconds", "github_poll_safety_seconds", "github_poll_batch", "code_host_urls",
    "gitlab_draft_mr", "gitlab_remove_source_branch", "gitlab_require_protected_base",
    "gitlab_http_timeout_seconds", "gitlab_rate_limit_max_wait_seconds", "bitbucket_draft_pr",
    "bitbucket_close_source_branch", "bitbucket_require_protected_base",
    "bitbucket_http_timeout_seconds", "bitbucket_rate_limit_max_wait_seconds",
    "azure_devops_draft_pr", "azure_devops_delete_source_branch", "azure_devops_require_branch_policy",
    "azure_devops_http_timeout_seconds", "azure_devops_rate_limit_max_wait_seconds", "azure_webhook_user",
}
# Read by the image or the chart, not by Settings.
EXTRA = {"beat_schedule_file", "worker_concurrency"}

SSLMODES = {"disable", "prefer", "require", "verify-ca", "verify-full"}

SAMPLE = {
    "OCI_VAULT_OCID": "ocid1.vault.oc1.iad.sample",
    "OCI_SECRET_PREFIX": "CDB1-AEGISDEV-",
    "SDLC_APP_ENV": "local",
    "SDLC_AEGIS_BASE_URL": "http://public-api.sdlc.svc.cluster.local:8080",
    "SDLC_AEGIS_AUDIENCE": "public-api",
    "SDLC_DB_HOST": "db.example",
    "SDLC_DB_PORT": "5432",
    "SDLC_DB_NAME": "shared",
    "SDLC_DB_USER": "sdlc_dev",
    "SDLC_DB_SSLMODE": "require",
    "SDLC_GITHUB_APP_ID": "123456",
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


def render(variables: dict[str, str]) -> dict[str, object]:
    absent = missing(variables)
    if absent:
        raise SettingsError("missing variables: " + ", ".join(absent))
    settings: dict[str, str] = {}
    for name, value in sorted(variables.items()):
        if not name.startswith(PREFIX) or name in DATABASE:
            continue
        field = name[len(PREFIX) :].lower()
        if field in CHART_OWNED:
            raise SettingsError(f"{name}: {CHART_OWNED[field]}")
        if field not in SETTINGS | EXTRA:
            raise SettingsError(f"{name} is not an SDLC-Service setting (src/aegis_sdlc/core/config.py)")
        settings[name] = value
    port = variables.get("SDLC_DB_PORT", "").strip() or "5432"
    if not port.isdigit():
        raise SettingsError("SDLC_DB_PORT must be a number")
    sslmode = variables.get("SDLC_DB_SSLMODE", "").strip() or "require"
    if sslmode not in SSLMODES:
        raise SettingsError(f"SDLC_DB_SSLMODE must be one of {', '.join(sorted(SSLMODES))}")
    host = variables["SDLC_DB_HOST"].strip()
    if not re.fullmatch(r"[A-Za-z0-9.-]+", host):
        raise SettingsError("SDLC_DB_HOST must be a host name or address")
    app_id = variables.get("SDLC_GITHUB_APP_ID", "").strip()
    return {
        "settings": settings,
        "database": {
            "host": host,
            "port": port,
            "name": variables["SDLC_DB_NAME"].strip(),
            "user": variables["SDLC_DB_USER"].strip(),
            "sslmode": sslmode,
        },
        "githubApp": {"enabled": bool(app_id)},
        "vault": {
            "ocid": variables["OCI_VAULT_OCID"].strip(),
            "prefix": variables.get("OCI_SECRET_PREFIX", "").strip(),
            "region": variables.get("OCI_REGION", "").strip(),
        },
    }


def fields_match() -> list[str]:
    from aegis_sdlc.core.config import Settings

    known = set(Settings.model_fields)
    listed = SETTINGS | set(CHART_OWNED) | {"database_url", "redis_url", "signing_key_file"}
    problems = [f"Settings.{f} is neither in SETTINGS nor in CHART_OWNED" for f in sorted(known - listed)]
    problems += [f"{f} is listed here but Settings has no such field" for f in sorted(listed - known)]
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
        values = render(SAMPLE if args.sample else load_vars())
        fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(values, out, indent=1, sort_keys=True)
        print(f"{len(values['settings'])} settings")
        return 0
    except SettingsError as exc:
        print(f"sdlc_settings: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
