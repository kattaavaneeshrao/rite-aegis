#!/bin/sh
# kb's database and role on the shared Aegis PostgreSQL (decision G11), for the main stack's
# kb-db-init one-shot. Safe to run on every start: it creates only what is missing.
#
# KB_DB_USER (default aegis_kb)  what kb-api and kb-worker connect as: not a superuser, not the table owner, no
#           BYPASSRLS, so kb's row-level-security policies always apply (kb TRD 11.2, 16.2).
#           kb's migrations run as the owner (POSTGRES_USER), in the database KB_DB_NAME.
#
# On an external PostgreSQL the login that runs this (POSTGRES_USER) is the application's own role and may not create
# roles or databases; `make db-init` made them (docs/external-database.md), and this script then only checks they are
# there. When KB_DB_USER is the login itself (the single-login setup) there is no role to make.
#
# Connection settings come from PGHOST, PGPORT, PGUSER, PGPASSWORD and PGDATABASE.
set -eu

: "${KB_DB_NAME:?set KB_DB_NAME in .env}"
: "${KB_DB_PASSWORD:?set KB_DB_PASSWORD in .env}"
KB_DB_USER="${KB_DB_USER:-aegis_kb}"

# On a new volume PostgreSQL restarts once after its first-boot setup; wait until it answers over TCP.
waited=0
until pg_isready -q || [ "$waited" -ge 60 ]; do
  waited=$((waited + 1))
  sleep 2
done

# Can this login make roles and databases? (a superuser or a login with the rights)
can_role="$(psql -X -Atc "select rolsuper or rolcreaterole from pg_roles where rolname = current_user")"
can_db="$(psql -X -Atc "select rolsuper or rolcreatedb from pg_roles where rolname = current_user")"

if [ "$KB_DB_USER" = "$(psql -X -Atc 'select current_user')" ]; then
  echo "kb connects as the same login as the rest of Aegis: no separate role to make"
elif [ "$can_role" = t ]; then
  psql -X -v ON_ERROR_STOP=1 -v kb_password="$KB_DB_PASSWORD" -v kb_user="$KB_DB_USER" <<'SQL'
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS',
              :'kb_user', :'kb_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'kb_user') \gexec
-- Keep the password in step with .env when it changes.
SELECT format('ALTER ROLE %I PASSWORD %L', :'kb_user', :'kb_password') \gexec
SQL
else
  [ "$(psql -X -Atc "select count(*) from pg_roles where rolname = '$KB_DB_USER'")" != 0 ] ||
    { echo "ERROR: the role $KB_DB_USER does not exist and this login may not create it: run make db-init (docs/external-database.md)" >&2; exit 1; }
fi

if [ "$can_db" = t ]; then
  psql -X -v ON_ERROR_STOP=1 -v kb_db="$KB_DB_NAME" -v kb_user="$KB_DB_USER" <<'SQL'
SELECT format('CREATE DATABASE %I', :'kb_db')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'kb_db') \gexec
SELECT format('GRANT CONNECT ON DATABASE %I TO %I', :'kb_db', :'kb_user') \gexec
SQL
else
  [ "$(psql -X -Atc "select count(*) from pg_database where datname = '$KB_DB_NAME'")" != 0 ] ||
    { echo "ERROR: the database $KB_DB_NAME does not exist and this login may not create it: run make db-init (docs/external-database.md)" >&2; exit 1; }
fi

echo "kb database ${KB_DB_NAME} and role ${KB_DB_USER} are ready"
