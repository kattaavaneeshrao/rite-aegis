#!/bin/bash
# Starts Core (Temporal auto-setup) with TLS to PostgreSQL turned on or off by POSTGRES_SSLMODE, the one setting every
# Aegis client uses (docs/external-database.md). Temporal wants its own variables, twice over: POSTGRES_TLS_* for the
# schema tool and SQL_* for the server. disable (the default) sets none of them.
#   require      encrypted, the server's certificate not checked
#   verify-full  the certificate must chain to POSTGRES_SSLROOTCERT (a path in this container) and name POSTGRES_SEEDS
set -eu

case "${POSTGRES_SSLMODE:-disable}" in
  disable) ;;
  require)
    export POSTGRES_TLS_ENABLED=true POSTGRES_TLS_DISABLE_HOST_VERIFICATION=true
    export SQL_TLS_ENABLED=true SQL_HOST_VERIFICATION=false
    ;;
  verify-full)
    : "${POSTGRES_SSLROOTCERT:?POSTGRES_SSLMODE=verify-full needs POSTGRES_SSLROOTCERT (/run/secrets/db/ca.pem)}"
    export POSTGRES_TLS_ENABLED=true POSTGRES_TLS_DISABLE_HOST_VERIFICATION=false
    export POSTGRES_TLS_CA_FILE="$POSTGRES_SSLROOTCERT" POSTGRES_TLS_SERVER_NAME="${POSTGRES_SEEDS%%,*}"
    export SQL_TLS_ENABLED=true SQL_HOST_VERIFICATION=true
    export SQL_CA="$POSTGRES_SSLROOTCERT" SQL_HOST_NAME="${POSTGRES_SEEDS%%,*}"
    ;;
  *)
    echo "POSTGRES_SSLMODE must be disable, require or verify-full (got '${POSTGRES_SSLMODE}')" >&2
    exit 1
    ;;
esac

exec /etc/temporal/entrypoint.sh "$@"
