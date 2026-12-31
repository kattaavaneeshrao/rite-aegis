#!/bin/sh
# Prepares an EXTERNAL PostgreSQL server for Aegis (docs/external-database.md): `make db-init`.
#
# It connects as the ADMIN login (DB_ADMIN_USER, or POSTGRES_USER when that is empty) and, only where missing, makes:
#   - the login roles: POSTGRES_USER (aegis), CORE_DB_USER (temporal), KB_DB_USER (aegis_kb), SDLC_DB_USER (aegis_sdlc,
#     when SDLC_DB_PASSWORD is set)
#   - the five databases (aegis, aegis_kb, aegis_sdlc, temporal, temporal_visibility), ALL OWNED BY THE ADMIN LOGIN
#   - each app login's rights on its database: CONNECT, CREATE, TEMPORARY, and USAGE + CREATE on schema public; PUBLIC may
#     not connect. Tables are then created (restore, migrations) and owned by the app login: aegis owns the main and
#     knowledge-base tables, temporal both Temporal databases, aegis_sdlc its own.
#   - aegis_kb, the knowledge base's runtime login, owns nothing (row-level security binds it): CONNECT and TEMPORARY on
#     aegis_kb, and USAGE + CREATE on its schema public for the pgvector tables
#   - btree_gin in Core's visibility database (Temporal's schema asks for it)
#   - with KB_VECTOR_BACKEND=pgvector: the `vector` extension (pgvector 0.8 or newer) in the knowledge base's database
# Two ways to run:
#   separate roles   DB_ADMIN_USER/DB_ADMIN_PASSWORD set to the DBA's login, used only here, by restore-external.sh
#                    and by nothing else. Every service signs in as its own role, with its own password from .env.
#   single login     DB_ADMIN_USER empty and every *_USER in .env set to that same login: no role is created, no grant
#                    is needed, the databases belong to it, and every service uses it.
# Safe to re-run (it also brings the roles' passwords in step with .env), and safe on a server whose databases came from
# a restore: a database that exists is left alone. Connection: PGHOST, PGPORT, PGUSER, PGPASSWORD, PGSSLMODE, PGSSLROOTCERT.
set -eu

: "${POSTGRES_USER:?set POSTGRES_USER in .env}"
: "${POSTGRES_PASSWORD:?set POSTGRES_PASSWORD in .env}"
: "${POSTGRES_DB:?set POSTGRES_DB in .env}"
: "${CORE_DB:?set CORE_DB in .env}"
: "${CORE_VISIBILITY_DB:?set CORE_VISIBILITY_DB in .env}"
: "${KB_DB_NAME:?set KB_DB_NAME in .env}"
: "${KB_DB_PASSWORD:?set KB_DB_PASSWORD in .env}"
CORE_DB_USER="${CORE_DB_USER:-$POSTGRES_USER}"
CORE_DB_PASSWORD="${CORE_DB_PASSWORD:-$POSTGRES_PASSWORD}"
KB_DB_USER="${KB_DB_USER:-aegis_kb}"
SDLC_DB_USER="${SDLC_DB_USER:-aegis_sdlc}"
# Whose the knowledge base's database is, and who runs its migrations: the application's role unless KB_MIGRATION_DB_USER
# says otherwise (it may be KB_DB_USER itself; then the RLS policies, which ENABLE without FORCE, do not bind it).
KB_OWNER="${KB_MIGRATION_DB_USER:-$POSTGRES_USER}"
ADMIN="$PGUSER"

# The server's own maintenance database: the Aegis one may not exist yet.
export PGDATABASE=postgres

fail() { echo "ERROR: $*" >&2; exit 1; }
sql() { psql -X -v ON_ERROR_STOP=1 "$@"; }

echo "Connecting to ${PGHOST}:${PGPORT} as ${ADMIN} (sslmode ${PGSSLMODE:-prefer})"
waited=0
until pg_isready -q || [ "$waited" -ge 30 ]; do
  waited=$((waited + 1))
  sleep 2
done
sql -Atc "select 1" > /dev/null || fail "cannot sign in to ${PGHOST}:${PGPORT} as ${ADMIN}: check the address, port, password and POSTGRES_SSLMODE"

caps="$(sql -At -F ' ' -c "select rolsuper, rolcreaterole, rolcreatedb from pg_roles where rolname = current_user")"
set -- $caps
is_super="$1"; can_role="$2"; can_db="$3"
sql -Atc "select 'PostgreSQL ' || current_setting('server_version') || '; login ${ADMIN}: superuser=${is_super}, createrole=${can_role}, createdb=${can_db}'"
if [ "$is_super" != t ]; then
  [ "$can_db" = t ] || fail "the login ${ADMIN} may not CREATE DATABASE: ask the DBA for CREATEDB, or for the databases to be created for you (docs/external-database.md)"
  [ "$can_role" = t ] || echo "WARNING: ${ADMIN} may not CREATE ROLE: roles that do not exist yet cannot be made. Use single-login mode, or ask the DBA to create them."
  echo "WARNING: ${ADMIN} is not a superuser: CREATE EXTENSION may be refused (btree_gin is allowed to a database owner; vector needs a superuser)."
fi

# ensure_role <name> <password>: a login role, made if missing and its password set; nothing when it is the admin login.
ensure_role() {
  [ "$1" != "$ADMIN" ] || return 0
  [ -n "$2" ] || fail "no password set for the role $1"
  sql -v n="$1" -v p="$2" -q <<'SQL' || fail "could not create or update the role $1: the login ${ADMIN} may not CREATE ROLE (docs/external-database.md)"
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS', :'n', :'p')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'n') \gexec
SELECT format('ALTER ROLE %I PASSWORD %L', :'n', :'p') \gexec
SQL
  echo "role $1 is ready"
}

# ensure_database <name>: created if missing, OWNED BY THE ADMIN LOGIN (like the server's other databases); a database
# that exists under another owner is handed to the admin. The app logins get rights on it instead (grant_app).
ensure_database() {
  sql -v db="$1" -q <<'SQL' || fail "could not create the database $1 (is the login ${ADMIN} allowed to?)"
SELECT format('CREATE DATABASE %I', :'db')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'db') \gexec
SQL
  if [ "$(sql -Atc "select pg_get_userbyid(datdba) from pg_database where datname = '$1'")" != "$ADMIN" ]; then
    sql -v db="$1" -v a="$ADMIN" -q <<'SQL' || fail "could not make $ADMIN the owner of the database $1"
SELECT format('ALTER DATABASE %I OWNER TO %I', :'db', :'a') \gexec
SQL
  fi
  echo "database $1 is ready"
}

# grant_app <database> <login>: the login may CONNECT, CREATE (schemas) and use TEMPORARY tables in the database, and
# USAGE + CREATE on its schema public, where the restore and the migrations make it the owner of its tables.
# Nobody else (PUBLIC) may connect. Nothing when the login is the admin itself.
grant_app() {
  [ "$2" != "$ADMIN" ] || return 0
  sql -v d="$1" -v u="$2" -q <<'SQL'
SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', :'d') \gexec
SELECT format('GRANT CONNECT, CREATE, TEMPORARY ON DATABASE %I TO %I', :'d', :'u') \gexec
SQL
  PGDATABASE="$1" sql -v u="$2" -q <<'SQL'
SELECT format('GRANT USAGE, CREATE ON SCHEMA public TO %I', :'u') \gexec
SQL
  echo "login $2 has CONNECT, CREATE, TEMPORARY on $1 and USAGE, CREATE on its schema public"
}

ensure_role "$POSTGRES_USER" "$POSTGRES_PASSWORD"
ensure_role "$CORE_DB_USER" "$CORE_DB_PASSWORD"
ensure_database "$POSTGRES_DB"
ensure_database "$CORE_DB"
ensure_database "$CORE_VISIBILITY_DB"
grant_app "$POSTGRES_DB" "$POSTGRES_USER"
grant_app "$CORE_DB" "$CORE_DB_USER"
grant_app "$CORE_VISIBILITY_DB" "$CORE_DB_USER"

# The knowledge base's tables are made (restore, migrations) by KB_OWNER. Its runtime login KB_DB_USER owns nothing, so
# its row-level-security policies bind it: CONNECT and TEMPORARY on the database, USAGE + CREATE on schema public (the
# pgvector tables are created by this login). Its role is made here, not by the kb-db-init job, which runs as the
# application's role, so a missing right shows up now.
ensure_role "$KB_DB_USER" "$KB_DB_PASSWORD"
[ "$KB_OWNER" = "$POSTGRES_USER" ] || [ "$KB_OWNER" = "$KB_DB_USER" ] || ensure_role "$KB_OWNER" "${KB_MIGRATION_DB_PASSWORD:?set KB_MIGRATION_DB_PASSWORD in .env}"
ensure_database "$KB_DB_NAME"
grant_app "$KB_DB_NAME" "$KB_OWNER"
if [ "$KB_DB_USER" != "$ADMIN" ]; then
  sql -v d="$KB_DB_NAME" -v u="$KB_DB_USER" -q <<'SQL'
SELECT format('GRANT CONNECT, TEMPORARY ON DATABASE %I TO %I', :'d', :'u') \gexec
SQL
  PGDATABASE="$KB_DB_NAME" sql -v u="$KB_DB_USER" -q <<'SQL'
SELECT format('GRANT USAGE, CREATE ON SCHEMA public TO %I', :'u') \gexec
SQL
  echo "login $KB_DB_USER has CONNECT, TEMPORARY on $KB_DB_NAME and USAGE, CREATE on its schema public"
fi

if [ -n "${SDLC_DB_PASSWORD:-}" ]; then
  ensure_role "$SDLC_DB_USER" "$SDLC_DB_PASSWORD"
  ensure_database "${SDLC_DB_NAME:-aegis_sdlc}"
  grant_app "${SDLC_DB_NAME:-aegis_sdlc}" "$SDLC_DB_USER"
else
  echo "SDLC_DB_PASSWORD is not set: the SDLC database and role are left for when you enable the sdlc profile"
fi

PGDATABASE="$CORE_VISIBILITY_DB" sql -c "CREATE EXTENSION IF NOT EXISTS btree_gin" -q \
  || fail "could not create btree_gin in ${CORE_VISIBILITY_DB}: have the DBA run, as a superuser, in that database: CREATE EXTENSION btree_gin;"
echo "extension btree_gin is ready in ${CORE_VISIBILITY_DB}"

if [ "${KB_VECTOR_BACKEND:-}" = "pgvector" ]; then
  PGDATABASE="$KB_DB_NAME" sql -c "CREATE EXTENSION IF NOT EXISTS vector" -q \
    || fail "could not create the vector extension in ${KB_DB_NAME}: pgvector 0.8 or newer must be installed on the server, and a superuser must run, in that database: CREATE EXTENSION vector;"
  PGDATABASE="$KB_DB_NAME" sql -Atc "select 'pgvector ' || extversion || ' is ready in ' || current_database() || ', and ${KB_DB_USER} may create the vector tables' from pg_extension where extname = 'vector'"
fi

echo "== owners (every database belongs to the admin login ${ADMIN}; the app logins own their tables once restored or migrated)"
sql -c "select datname as database, pg_get_userbyid(datdba) as owner from pg_database where datname in ('$POSTGRES_DB','$CORE_DB','$CORE_VISIBILITY_DB','$KB_DB_NAME','${SDLC_DB_NAME:-aegis_sdlc}') order by 1"
echo "The external server is ready for Aegis."
