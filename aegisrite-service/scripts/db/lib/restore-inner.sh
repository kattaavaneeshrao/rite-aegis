#!/usr/bin/env bash
# Runs INSIDE a throwaway postgres client container, started by restore-external.sh and verify.sh; not for direct use.
# The dump directory is mounted read-only at /dump, scripts/db/lib at /aegis-lib. Connection: PGHOST PGPORT PGUSER PGPASSWORD
# PGSSLMODE (PGSSLROOTCERT). Passwords for new roles: KB_DB_PASSWORD, SDLC_DB_PASSWORD.
set -euo pipefail

MODE="${1:?restore or counts}"
psql_t() { psql -X -v ON_ERROR_STOP=1 "$@"; }

compare() { # <db>: prints the result, returns 1 on a difference
  local db="$1" want="/dump/counts-$1.tsv" got="/tmp/got-$1.tsv"
  psql_t -d "$db" -AtF $'\t' -f /aegis-lib/counts.sql > "$got"
  if diff -q "$want" "$got" > /dev/null; then
    echo "   $db: OK ($(wc -l < "$got") tables, the same row counts as the source)"
  else
    echo "   $db: DIFFERENT (< source, > target):"
    diff "$want" "$got" | sed 's/^/      /' || true
    return 1
  fi
}

compare_all() {
  local rc=0 f db
  for f in /dump/counts-*.tsv; do
    db="$(basename "$f" .tsv)"
    compare "${db#counts-}" || rc=1
  done
  return "$rc"
}

if [ "$MODE" = counts ]; then
  compare_all
  exit $?
fi

# --- restore ---
psql_t -d postgres -Atc "select 'target: PostgreSQL ' || current_setting('server_version') || ' as ' || current_user"
SRC_VERSION="$(sed -n 's/^server_version: *//p' /dump/info.txt 2>/dev/null | head -n1 || true)"
if [ -n "$SRC_VERSION" ]; then echo "source: PostgreSQL $SRC_VERSION"; fi
SERVER_MAJOR="$(psql_t -d postgres -Atc "select current_setting('server_version_num')::int / 10000")"
if [ "$SERVER_MAJOR" -lt 16 ]; then echo "ERROR: the target is older than PostgreSQL 16 (the source is 16)" >&2; exit 1; fi

# The roles the databases refer to. Created only when missing, never a superuser; one that can sign in needs a password.
echo "== Roles"
while IFS=$'\t' read -r name can_login is_monitor _is_super; do
  [ -n "$name" ] || continue
  case "$name" in postgres|"$PGUSER") continue;; esac
  exists="$(psql_t -d postgres -v n="$name" -At <<< "select count(*) from pg_roles where rolname = :'n'")"
  if [ "$exists" != 0 ]; then echo "   $name: exists"; continue; fi
  pw=""
  case "$name" in
    aegis_kb) pw="${KB_DB_PASSWORD:-}";;
    aegis_sdlc) pw="${SDLC_DB_PASSWORD:-}";;
    *) ;;
  esac
  if [ "$can_login" = t ] && [ -n "$pw" ]; then
    psql_t -d postgres -v n="$name" -v p="$pw" -q <<< "select format('CREATE ROLE %I LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS', :'n', :'p') \gexec"
    echo "   $name: created, with a login"
  else
    psql_t -d postgres -v n="$name" -q <<< "select format('CREATE ROLE %I NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS', :'n') \gexec"
    if [ "$can_login" = t ]; then
      echo "   $name: created WITHOUT a login (no password was given); later: ALTER ROLE $name LOGIN PASSWORD '...'"
    else
      echo "   $name: created (no login)"
    fi
  fi
  if [ "$is_monitor" = t ]; then
    psql_t -d postgres -v n="$name" -q <<< "select format('GRANT pg_monitor TO %I', :'n') \gexec" \
      || echo "   (could not grant pg_monitor to $name: grant it as a superuser)"
  fi
done < /dump/roles.tsv

fail=0
for dump in /dump/*.dump; do
  db="$(basename "$dump" .dump)"
  echo "== $db"
  owner=""
  case ",${OWNER_MAP:-}," in *",$db="*) owner="${OWNER_MAP#*"$db="}"; owner="${owner%%,*}";; esac
  [ "$owner" != "$PGUSER" ] || owner=""
  # The database belongs to the admin login (db-init made it so); $owner is the app login that creates and owns the tables.
  psql_t -d postgres -v db="$db" -q <<< "select format('CREATE DATABASE %I', :'db') where not exists (select 1 from pg_database where datname = :'db') \gexec"
  ROLE_ARG=()
  if [ -n "$owner" ]; then
    has="$(psql_t -d postgres -v o="$owner" -At <<< "select count(*) from pg_roles where rolname = :'o'")"
    if [ "$has" = 0 ]; then echo "ERROR: the role $owner (owner of the tables of $db) does not exist on the target: run make db-init first" >&2; exit 1; fi
    ok="$(psql_t -d "$db" -v o="$owner" -At <<< "select has_database_privilege(:'o', current_database(), 'CONNECT') and has_schema_privilege(:'o', 'public', 'CREATE')")"
    if [ "$ok" != t ]; then echo "ERROR: $owner may not CONNECT to $db or CREATE in its schema public: run make db-init first" >&2; exit 1; fi
    echo "   tables owned by: $owner"
    ROLE_ARG=(--role="$owner")
  fi
  # Objects are made over to the owner (or the login that restores them); grants to other roles are kept.
  # Extensions need the admin: made here by the login, and left out (EXTENSION entries skipped) of what the owner restores.
  LIST_ARG=()
  if [ "${#ROLE_ARG[@]}" -gt 0 ]; then
    pg_restore -l "$dump" > /tmp/toc.txt
    while read -r ext; do
      [ -n "$ext" ] || continue
      psql_t -d "$db" -c "CREATE EXTENSION IF NOT EXISTS \"$ext\"" -q         || { echo "ERROR: cannot create extension $ext in $db (for pgvector: it must be installed on the server first)" >&2; exit 1; }
    done < <(sed -n 's/^[0-9]*; [0-9]* [0-9]* EXTENSION - //p' /tmp/toc.txt | tr -d ' ')
    grep -v -E '^[0-9]+; [0-9]+ [0-9]+ (COMMENT - )?EXTENSION ' /tmp/toc.txt > /tmp/toc-noext.txt || true
    LIST_ARG=(-L /tmp/toc-noext.txt)
  fi
  if pg_restore --clean --if-exists --no-owner "${ROLE_ARG[@]}" "${LIST_ARG[@]}" -d "$db" "$dump"; then
    echo "   restored"
  else
    echo "   pg_restore reported errors for $db (read them above)" >&2
    fail=1
  fi
done

echo "== Row counts at the target"
compare_rc=0
compare_all || compare_rc=1
if [ "$fail" != 0 ]; then exit 1; fi
if [ "$compare_rc" != 0 ]; then
  echo "Row counts differ from the source (expected only if the app wrote to the source after the dump)." >&2
  exit 3
fi
