#!/bin/sh
# The SDLC service's database and role on the shared Aegis PostgreSQL (project-management/sdlc-service, D3),
# for the sdlc-db-init one-shot. Safe to run on every start: it creates only what is missing.
#
# SDLC_DB_USER (default aegis_sdlc)  the one role the service connects as, for its migrations and at run time. It owns its
#             own database and nothing else: not a superuser, cannot create databases or roles, no BYPASSRLS, and has no
#             access to Aegis's, Core's or kb's databases.
#
# On an external PostgreSQL the login that runs this (POSTGRES_USER) may not create roles or databases; `make db-init`
# made them (docs/external-database.md), and this script then only checks they are there. When SDLC_DB_USER is the login
# itself (the single-login setup) there is no role to make and it owns the database.
#
# Connection settings come from PGHOST, PGPORT, PGUSER, PGPASSWORD and PGDATABASE.
set -eu

: "${SDLC_DB_NAME:?set SDLC_DB_NAME in .env}"
: "${SDLC_DB_PASSWORD:?set SDLC_DB_PASSWORD in .env to enable the sdlc profile}"
SDLC_DB_USER="${SDLC_DB_USER:-aegis_sdlc}"

# On a new volume PostgreSQL restarts once after its first-boot setup; wait until it answers over TCP.
waited=0
until pg_isready -q || [ "$waited" -ge 60 ]; do
  waited=$((waited + 1))
  sleep 2
done

can_role="$(psql -X -Atc "select rolsuper or rolcreaterole from pg_roles where rolname = current_user")"
can_db="$(psql -X -Atc "select rolsuper or rolcreatedb from pg_roles where rolname = current_user")"
me="$(psql -X -Atc 'select current_user')"

if [ "$SDLC_DB_USER" = "$me" ]; then
  echo "sdlc connects as the same login as the rest of Aegis: no separate role to make"
elif [ "$can_role" = t ]; then
  psql -X -v ON_ERROR_STOP=1 -v sdlc_password="$SDLC_DB_PASSWORD" -v sdlc_user="$SDLC_DB_USER" <<'SQL'
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS',
              :'sdlc_user', :'sdlc_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'sdlc_user') \gexec
-- Keep the password in step with .env when it changes.
SELECT format('ALTER ROLE %I PASSWORD %L', :'sdlc_user', :'sdlc_password') \gexec
SQL
else
  [ "$(psql -X -Atc "select count(*) from pg_roles where rolname = '$SDLC_DB_USER'")" != 0 ] ||
    { echo "ERROR: the role $SDLC_DB_USER does not exist and this login may not create it: run make db-init (docs/external-database.md)" >&2; exit 1; }
fi

if [ "$can_db" = t ]; then
  psql -X -v ON_ERROR_STOP=1 -v sdlc_db="$SDLC_DB_NAME" -v sdlc_user="$SDLC_DB_USER" <<'SQL'
SELECT format('CREATE DATABASE %I OWNER %I', :'sdlc_db', :'sdlc_user')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'sdlc_db') \gexec
-- Nobody else connects to it.
SELECT format('REVOKE CONNECT ON DATABASE %I FROM PUBLIC', :'sdlc_db') \gexec
SQL
else
  [ "$(psql -X -Atc "select count(*) from pg_database where datname = '$SDLC_DB_NAME'")" != 0 ] ||
    { echo "ERROR: the database $SDLC_DB_NAME does not exist and this login may not create it: run make db-init (docs/external-database.md)" >&2; exit 1; }
fi

echo "sdlc database ${SDLC_DB_NAME} and role ${SDLC_DB_USER} are ready"
