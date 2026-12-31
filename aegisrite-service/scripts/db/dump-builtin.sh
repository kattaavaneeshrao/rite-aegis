#!/usr/bin/env bash
# Copy the built-in Aegis PostgreSQL (container aegis-database) into a directory, WITHOUT stopping the application:
#
#   scripts/db/dump-builtin.sh [output-dir]        (default ./db-dump-<timestamp>)
#
# Writes, in the output directory (mode 700):
#   globals.sql        roles and their settings, no passwords (pg_dumpall --globals-only --no-role-passwords)
#   <database>.dump    one pg_dump -Fc per database: aegis, temporal, temporal_visibility, aegis_kb, ...
#   roles.tsv          the roles, for restore-external.sh
#   counts-<db>.tsv    exact row count of every table, for verify.sh
#   info.txt           PostgreSQL version, sizes, extensions, the larger tables' row counts
# Each database is dumped in one consistent snapshot, but the databases are dumped one after the other, so on a live
# system a busy table may differ by a few rows from one dump to the next. The final cutover dump is taken with the
# application stopped. No password is needed: the commands run inside the container, as POSTGRES_USER, over its local socket.
# The dump holds Aegis's data. Keep it private and delete it when done (docs/external-database.md).
#
#   CONTAINER=aegis-database  the container to dump from
set -euo pipefail

CONTAINER="${CONTAINER:-aegis-database}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT="${1:-./db-dump-$(date +%Y%m%d-%H%M%S)}"

die() { echo "ERROR: $*" >&2; exit 1; }

docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null | grep -q true || die "container $CONTAINER is not running"
PGUSER_IN="$(docker exec "$CONTAINER" printenv POSTGRES_USER | tr -d '\r')"
[ -n "$PGUSER_IN" ] || die "cannot read POSTGRES_USER from $CONTAINER"

psql_in() { docker exec -i "$CONTAINER" psql -U "$PGUSER_IN" -X -v ON_ERROR_STOP=1 "$@"; }

if [ -e "$OUT" ] && [ -n "$(ls -A "$OUT" 2>/dev/null)" ]; then die "$OUT exists and is not empty"; fi
mkdir -p "$OUT"
chmod 700 "$OUT"
OUT="$(cd "$OUT" && pwd)"

echo "== Dumping $CONTAINER to $OUT"
mapfile -t DBS < <(psql_in -d postgres -Atc "select datname from pg_database where not datistemplate and datname <> 'postgres' order by 1" | tr -d '\r')
[ "${#DBS[@]}" -gt 0 ] || die "no databases found"

docker exec "$CONTAINER" pg_dumpall -U "$PGUSER_IN" --globals-only --no-role-passwords > "$OUT/globals.sql"
psql_in -d postgres -AtF $'\t' < "$HERE/lib/roles.sql" | tr -d '\r' > "$OUT/roles.tsv"

for db in "${DBS[@]}"; do
  echo "   $db"
  docker exec "$CONTAINER" pg_dump -U "$PGUSER_IN" -Fc --no-owner -d "$db" > "$OUT/$db.dump"
  [ -s "$OUT/$db.dump" ] || die "the dump of $db is empty"
  psql_in -d "$db" -AtF $'\t' < "$HERE/lib/counts.sql" | tr -d '\r' > "$OUT/counts-$db.tsv"
done

{
  echo "created:        $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "container:      $CONTAINER"
  echo "owner (login):  $PGUSER_IN"
  echo "server_version: $(psql_in -d postgres -Atc 'show server_version' | tr -d '\r')"
  echo "databases:      ${DBS[*]}"
  for db in "${DBS[@]}"; do
    echo
    echo "=== $db"
    echo "size: $(psql_in -d postgres -Atc "select pg_size_pretty(pg_database_size('$db'))" | tr -d '\r')"
    echo "extensions: $(psql_in -d "$db" -Atc "select string_agg(extname || ' ' || extversion, ', ' order by extname) from pg_extension" | tr -d '\r')"
    echo "tables: $(wc -l < "$OUT/counts-$db.tsv" | tr -d ' ')"
    echo "largest tables by rows (all counts: counts-$db.tsv):"
    sort -t$'\t' -k2,2nr "$OUT/counts-$db.tsv" | head -n 12 | sed 's/^/  /'
  done
} > "$OUT/info.txt"

chmod 600 "$OUT"/*
echo "== Done: ${#DBS[@]} databases (${DBS[*]})."
echo "   $OUT/info.txt has versions, sizes and row counts."
echo "   The dump holds Aegis's data: keep it private, delete it when you are done."
