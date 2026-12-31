#!/bin/sh
# Runs once, when the database volume is first created (the owner role is POSTGRES_USER).
#
# aegis      the OWNER: runs migrations (DDL, row-level-security policies). Never used by the service.
# aegis_kb   what aegis-api and the sync worker connect as: not a superuser, not the table owner,
#            no BYPASSRLS, so the row-level-security policies always apply to it (TRD 11.2, 16.2).
set -eu

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<SQL
DO \$\$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aegis_kb') THEN
    CREATE ROLE aegis_kb LOGIN PASSWORD '${AEGIS_KB_DB_PASSWORD}' NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
  END IF;
END
\$\$;
GRANT CONNECT ON DATABASE ${POSTGRES_DB} TO aegis_kb;

-- pgvector (AEGIS_KB_VECTOR_BACKEND=pgvector): the owner installs the extension once; the service role
-- creates and drops its per-generation vector tables in its own schema and nowhere else.
CREATE EXTENSION IF NOT EXISTS vector;
CREATE SCHEMA IF NOT EXISTS kb_vectors AUTHORIZATION aegis_kb;
SQL
