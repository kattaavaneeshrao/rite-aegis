#!/usr/bin/env bash
# Compare the row count of every table in the external server with the source's (counts-*.tsv in the dump directory):
#
#   export PGHOST=db.example.internal PGPORT=5432 PGUSER=admin PGSSLMODE=require
#   scripts/db/verify.sh <dump dir>
#
# Exit 0 when every table matches, 1 when any differs. A test copy taken while Aegis was running will differ in the
# busy tables (signal lines, audit); the cutover copy, taken with the application stopped, must match exactly.
# Same connection settings, password handling and container as restore-external.sh.
set -euo pipefail

DUMP="${1:-}"
[ -n "$DUMP" ] && [ -d "$DUMP" ] || { echo "usage: $0 <dump dir made by dump-builtin.sh>" >&2; exit 2; }
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
: "${PGHOST:?set PGHOST (the external server)}"
: "${PGUSER:?set PGUSER}"
export PGPORT="${PGPORT:-5432}" PGSSLMODE="${PGSSLMODE:-prefer}"
PG_IMAGE="${PG_IMAGE:-postgres:18}"
ls "$DUMP"/counts-*.tsv > /dev/null 2>&1 || { echo "ERROR: no counts-*.tsv in $DUMP" >&2; exit 2; }

if [ -z "${PGPASSWORD:-}" ]; then
  [ -t 0 ] || { echo "ERROR: PGPASSWORD is not set and there is no terminal to ask on" >&2; exit 2; }
  read -r -s -p "Password of $PGUSER on $PGHOST: " PGPASSWORD; echo
fi
export PGPASSWORD

hostpath() { if (cd "$1" && pwd -W) 2> /dev/null; then :; else (cd "$1" && pwd); fi; }
export MSYS_NO_PATHCONV=1
ARGS=(--rm -i --add-host host.docker.internal:host-gateway
  -v "$(hostpath "$DUMP"):/dump:ro" -v "$(hostpath "$HERE/lib"):/aegis-lib:ro"
  -e PGHOST -e PGPORT -e PGUSER -e PGPASSWORD -e PGSSLMODE)
if [ -n "${PGSSLROOTCERT:-}" ]; then
  ARGS+=(-v "$(hostpath "$(dirname "$PGSSLROOTCERT")"):/certs:ro" -e "PGSSLROOTCERT=/certs/$(basename "$PGSSLROOTCERT")")
fi

echo "Row counts at $PGHOST:$PGPORT against $DUMP"
docker run "${ARGS[@]}" "$PG_IMAGE" bash /aegis-lib/restore-inner.sh counts
