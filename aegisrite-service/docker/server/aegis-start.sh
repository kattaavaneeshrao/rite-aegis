#!/bin/bash
# ExecStart of aegis.service, applmgr's systemd user unit (docker/SERVER-DEPLOY.md). Not run by hand:
#   systemctl --user start|restart|stop aegis
#
# At every start, nothing secret on disk:
#   1. reads the secrets named in VAULT_SECRETS and VAULT_FILES (config/aegis.env: names only) with rite-secret;
#   2. writes Compose's settings (compose.env) and the key files into the service's runtime folder
#      ($RUNTIME_DIRECTORY = /run/user/<uid>/aegis: memory only, applmgr only, removed when the service stops);
#   3. runs the release's stack with Docker Compose on applmgr's rootless Podman, in the foreground: its output,
#      every container's log, goes to /u01/logs/aegis/aegis.stdout.log.
# A missing secret or a wrong setting stops it with exit 78, which systemd doesn't retry.
set -euo pipefail
umask 077

fail() { echo "aegis-start: $*" >&2; exit 78; }

R="${RUNTIME_DIRECTORY:?run it with systemctl --user start aegis}"
APP_DIR="${APP_DIR:-/u01/apps/aegis}"
REL="$(readlink -f "$APP_DIR/current")" || fail "$APP_DIR/current is missing: deploy first"
[ -f "$REL/docker/docker-compose.server.yml" ] || fail "$APP_DIR/current is not a release of aegisrite-service"
TAG="${REL##*/}"
[[ "$TAG" =~ ^[0-9a-f]{40}$ ]] || fail "the release's folder is not named by its commit: $REL"
: "${SETTINGS_FILE:?set SETTINGS_FILE in config/aegis.env}"
: "${VAULT_SECRETS:?set VAULT_SECRETS in config/aegis.env}"
: "${VAULT_FILES:?set VAULT_FILES in config/aegis.env}"
: "${COMPOSE_BIN:?set COMPOSE_BIN in config/aegis.env}"
RS="env SSH_CLIENT= /usr/local/bin/rite-secret"

# 1. Secrets into this process's environment (the standard's vault-start.sh).
for pair in $VAULT_SECRETS; do
  var=${pair%%=*}; name=${pair#*=}
  [[ "$var" =~ ^[A-Z_][A-Z0-9_]*$ ]] || fail "VAULT_SECRETS: bad variable name '$var'"
  val="$($RS "$name")" || fail "cannot read $name from Vault (rite-secret: exit 3 = not on the allow-list, 4 = not in Vault)"
  [ -n "$val" ] || fail "Vault secret $name is empty"
  export "$var=$val"
done

# 2. Key files into the runtime folder. rite-secret returns a value on one line; aegis_env.py puts a PEM key's line
# breaks back. keygen (docker-compose.yml) then gives them to the backend's user.
mkdir -p "$R/secrets/db"
for pair in $VAULT_FILES; do
  file=${pair%%=*}; name=${pair#*=}
  [[ "$file" =~ ^[a-z0-9][a-z0-9.-]*$ ]] || fail "VAULT_FILES: bad file name '$file'"
  val="$($RS "$name")" || fail "cannot read $name from Vault (rite-secret: exit 3 = not on the allow-list, 4 = not in Vault)"
  [ -n "$val" ] || fail "Vault secret $name is empty"
  printf '%s\n' "$val" > "$R/secrets/$file"
done
unset val

export AEGIS_SERVER_TAG="$TAG"
python3 "$REL/.github/deploy/scripts/aegis_env.py" --example "$REL/.env.example" docker-env \
  --settings-file "$SETTINGS_FILE" --out "$R/compose.env" --keys-dir "$R/secrets" || exit 78
for pair in $VAULT_SECRETS; do unset "${pair%%=*}"; done # Compose reads them from compose.env
unset pair var name file

# docker-compose.yml gives the backend's containers ../.env: that is the runtime folder's file, not one on disk.
ln -sfn "$R/compose.env" "$REL/.env"

# 3. The stack, in the foreground. Stopping the service stops it (and ExecStopPost removes the containers).
exec "$COMPOSE_BIN" -p aegis --env-file "$R/compose.env" \
  -f "$REL/docker/docker-compose.yml" -f "$REL/docker/docker-compose.server.yml" \
  up --no-build --remove-orphans --no-color
