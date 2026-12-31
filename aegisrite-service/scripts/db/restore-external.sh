#!/usr/bin/env bash
# Restore a dump made by dump-builtin.sh into an EXTERNAL PostgreSQL server, from the Aegis server:
#
#   export PGHOST=db.example.internal PGPORT=5432 PGUSER=admin PGSSLMODE=require
#   scripts/db/restore-external.sh <dump dir>
#
# PGPASSWORD is read from the environment or, if unset, asked for (never an argument, never written to a file).
# For a new aegis_kb / aegis_sdlc role, give the password in KB_DB_PASSWORD / SDLC_DB_PASSWORD (the same values as in
# .env), otherwise you are asked for them.
# Ownership: run `make db-init` first. Every database belongs to the admin login; db-init gives each app login CONNECT,
# CREATE, TEMPORARY on its database and USAGE + CREATE on schema public. Each database is then restored with
# `pg_restore --no-owner --role=<app login>`, so that login creates and owns the tables, and the admin owns none. The logins
# come from .env (ENV_FILE, default .env in the repository root): POSTGRES_DB and KB_DB_NAME (to KB_MIGRATION_DB_USER,
# default POSTGRES_USER) belong to POSTGRES_USER, CORE_DB and CORE_VISIBILITY_DB to CORE_DB_USER (default POSTGRES_USER),
# SDLC_DB_NAME to SDLC_DB_USER; or give OWNER_MAP="db=login,db=login". Without either, everything is created by the login
# that restores (the single-login setup). Only names are read from the file, never a password.
# What it does: creates the roles the dump refers to if missing (never superusers), creates each database if missing,
# creates the extensions the dump lists (as the admin) and skips the EXTENSION entries in the restore, runs
# `pg_restore --clean --if-exists --no-owner --role=<login>` per database (grants to other roles are kept), then compares
# row counts with the source (counts-*.tsv). Re-running it replaces the data again: --clean drops and recreates what is in
# the dump. It uses postgres:18 in a throwaway container, so this machine needs no PostgreSQL client; the dump directory
# is mounted read-only.
#
#   PGSSLMODE       disable | allow | prefer (default) | require | verify-full
#   PGSSLROOTCERT   CA file on this machine, for verify-full
#   PG_IMAGE        the client image, default postgres:18: its pg_restore must be at least the server's version
set -euo pipefail

DUMP="${1:-}"
[ -n "$DUMP" ] && [ -d "$DUMP" ] || { echo "usage: $0 <dump dir made by dump-builtin.sh>" >&2; exit 2; }
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
: "${PGHOST:?set PGHOST (the external server)}"
: "${PGUSER:?set PGUSER (the admin login)}"
export PGPORT="${PGPORT:-5432}" PGSSLMODE="${PGSSLMODE:-prefer}"
PG_IMAGE="${PG_IMAGE:-postgres:18}"
ls "$DUMP"/*.dump > /dev/null 2>&1 || { echo "ERROR: no *.dump files in $DUMP" >&2; exit 2; }
[ -f "$DUMP/roles.tsv" ] || { echo "ERROR: $DUMP/roles.tsv is missing (was the dump made by dump-builtin.sh?)" >&2; exit 2; }

ENV_FILE="${ENV_FILE:-$HERE/../../.env}"
envget() { [ -f "$ENV_FILE" ] && sed -n "s/^$1=//p" "$ENV_FILE" | tail -n1 | tr -d '\r' || true; }
if [ -z "${OWNER_MAP:-}" ] && [ -f "$ENV_FILE" ]; then
  app="$(envget POSTGRES_USER)"; core="$(envget CORE_DB_USER)"; sdlc="$(envget SDLC_DB_USER)"
  core="${core:-$app}"; sdlc="${sdlc:-aegis_sdlc}"
  kbo="$(envget KB_MIGRATION_DB_USER)"; kbo="${kbo:-$app}"
  OWNER_MAP="$(envget POSTGRES_DB)=$app,$(envget KB_DB_NAME)=$kbo,$(envget CORE_DB)=$core,$(envget CORE_VISIBILITY_DB)=$core,$(envget SDLC_DB_NAME)=$sdlc"
fi
export OWNER_MAP="${OWNER_MAP:-}"

ask() { # <variable> <prompt>: keep what the environment has, else ask without echo
  if [ -z "${!1:-}" ]; then
    [ -t 0 ] || { echo "ERROR: $1 is not set and there is no terminal to ask on" >&2; exit 2; }
    read -r -s -p "$2: " "$1"; echo
    [ -n "${!1}" ] || { echo "ERROR: empty" >&2; exit 2; }
  fi
  export "${1?}"
}
ask PGPASSWORD "Password of $PGUSER on $PGHOST"
if grep -q '^aegis_kb	' "$DUMP/roles.tsv"; then ask KB_DB_PASSWORD "Password for the role aegis_kb (as KB_DB_PASSWORD in .env)"; fi
if grep -q '^aegis_sdlc	' "$DUMP/roles.tsv"; then ask SDLC_DB_PASSWORD "Password for the role aegis_sdlc (as SDLC_DB_PASSWORD in .env)"; fi
export KB_DB_PASSWORD="${KB_DB_PASSWORD:-}" SDLC_DB_PASSWORD="${SDLC_DB_PASSWORD:-}"

# Git Bash on Windows needs Windows paths for -v and no path rewriting; elsewhere these are no-ops.
hostpath() { if (cd "$1" && pwd -W) 2> /dev/null; then :; else (cd "$1" && pwd); fi; }
export MSYS_NO_PATHCONV=1
ARGS=(--rm -i --add-host host.docker.internal:host-gateway
  -v "$(hostpath "$DUMP"):/dump:ro" -v "$(hostpath "$HERE/lib"):/aegis-lib:ro"
  -e PGHOST -e PGPORT -e PGUSER -e PGPASSWORD -e PGSSLMODE
  -e KB_DB_PASSWORD -e SDLC_DB_PASSWORD -e OWNER_MAP)
if [ -n "${PGSSLROOTCERT:-}" ]; then
  [ -f "$PGSSLROOTCERT" ] || { echo "ERROR: PGSSLROOTCERT $PGSSLROOTCERT is not a file" >&2; exit 2; }
  ARGS+=(-v "$(hostpath "$(dirname "$PGSSLROOTCERT")"):/certs:ro" -e "PGSSLROOTCERT=/certs/$(basename "$PGSSLROOTCERT")")
fi

echo "Restoring $DUMP into $PGHOST:$PGPORT as $PGUSER (sslmode $PGSSLMODE)"
docker run "${ARGS[@]}" "$PG_IMAGE" bash /aegis-lib/restore-inner.sh restore
