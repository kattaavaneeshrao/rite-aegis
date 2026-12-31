#!/bin/bash
# Deploy aegisrite-service and its console on a RITE application server (docker/SERVER-DEPLOY.md). As applmgr:
#
#   sudo -iu applmgr
#   /u01/apps/aegis/bin/aegis-deploy.sh <commit sha>
#
# The images: CI built and published them for the commit (backend-<sha>, kb-<sha>); nothing is built here. The files
# Compose reads and the containers mount (the compose files, OPA's policies, Core's and Kafka's config, the packs) come
# from the same commit, out of the git bundle in /u01/stage: no GitHub login on the server.
#
#   1. releases/<commit>/ from the bundle;  2. pulls the commit's images (and the console's), before anything stops;
#   3. installs the release's scripts and unit;  4. points current at the release and restarts the service `aegis`;
#   5. waits until every container is healthy, then runs the smoke test.
# On a failure it names the problem and prints the command that goes back to the previous release. It never removes a
# volume. Going back doesn't undo a database migration.
set -euo pipefail

SHA_IN="${1:-}"
APP_DIR="${APP_DIR:-/u01/apps/aegis}"
BUNDLE="${BUNDLE:-/u01/stage/aegisrite-service.bundle}"
LOG_DIR="${LOG_DIR:-/u01/logs/aegis}"
WAIT_TIMEOUT="${WAIT_TIMEOUT:-1800}" # the first start downloads TEI's embedding model

die() { echo "aegis-deploy: $*" >&2; exit 1; }
say() { echo "== $*"; }

[ -n "$SHA_IN" ] || die "usage: $0 <commit sha>"
[[ "$SHA_IN" =~ ^[0-9a-f]{7,40}$ ]] || die "not a commit sha: $SHA_IN"
[ "$(id -u)" != 0 ] || die "run it as applmgr (sudo -iu applmgr), not as root"
: "${XDG_RUNTIME_DIR:=/run/user/$(id -u)}"
export XDG_RUNTIME_DIR
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=$XDG_RUNTIME_DIR/bus}"
export DOCKER_HOST="unix://$XDG_RUNTIME_DIR/podman/podman.sock"
[ -d "$XDG_RUNTIME_DIR" ] || die "$XDG_RUNTIME_DIR is missing: lingering is off for $(id -un) (loginctl enable-linger)"

CONF="$APP_DIR/config/aegis.env"
[ -f "$CONF" ] || die "$CONF is missing (docker/SERVER-DEPLOY.md, step 4)"
set -a
# shellcheck source=/dev/null
. "$CONF"
set +a
for v in SETTINGS_FILE AEGIS_SERVER_IMAGE AEGIS_SERVER_WEB_IMAGE AEGIS_SERVER_WEB_TAG COMPOSE_BIN FRONTEND_PORT; do
  [ -n "${!v:-}" ] || die "set $v in $CONF"
done
for v in "$AEGIS_SERVER_IMAGE" "$AEGIS_SERVER_WEB_IMAGE" "$AEGIS_SERVER_WEB_TAG" "${REGISTRY_USER:-}"; do
  [[ "$v" != *"<"* ]] || die "$CONF still holds a <placeholder>"
done
for tool in git podman python3 systemctl; do
  command -v "$tool" > /dev/null || die "$tool is not installed"
done
[ -x "$COMPOSE_BIN" ] || die "COMPOSE_BIN ($COMPOSE_BIN) is not there (docker/SERVER-DEPLOY.md, step 1)"
[ -x /usr/local/bin/rite-secret ] || die "rite-secret is not installed"
[ -S "$XDG_RUNTIME_DIR/podman/podman.sock" ] || die "Podman's socket is off: systemctl --user enable --now podman.socket"
[ -f "$SETTINGS_FILE" ] || die "$SETTINGS_FILE is missing (docker/SERVER-DEPLOY.md, step 4)"
read -r mode <<< "$(stat -c '%a' "$SETTINGS_FILE")"
[ $(( 8#$mode & 8#022 )) -eq 0 ] || die "$SETTINGS_FILE may be writable by applmgr only: chmod 600 $SETTINGS_FILE"
mkdir -p "$APP_DIR/releases" "$APP_DIR/bin" "$LOG_DIR" "$HOME/.config/systemd/user"

# 1. The release: the commit's files, out of the bundle.
[ -f "$BUNDLE" ] || die "$BUNDLE is missing: bundle the branch on a laptop and copy it there (docker/SERVER-DEPLOY.md)"
work="$(mktemp -d "$APP_DIR/releases/.new.XXXXXX")"
authdir=
cleanup() { rm -rf "$work" ${authdir:+"$authdir"}; }
trap cleanup EXIT
# Every ref the bundle holds (a clone would take only its refs/heads/: a bundle of origin/dev has none).
git init -q "$work/src"
git -C "$work/src" fetch -q "$BUNDLE" '+refs/*:refs/bundle/*' 2> /dev/null || die "$BUNDLE is not a git bundle"
SHA="$(git -C "$work/src" rev-parse -q --verify "$SHA_IN^{commit}")" \
  || die "the bundle doesn't hold $SHA_IN: bundle a branch that has it"
REL="$APP_DIR/releases/$SHA"
if [ ! -d "$REL" ]; then
  say "Release $SHA"
  git -C "$work/src" checkout -q --detach "$SHA"
  mv "$work/src" "$REL"
fi

# A newer deploy script in the release deploys it.
if [ -z "${AEGIS_DEPLOY_REEXEC:-}" ] && ! cmp -s "$0" "$REL/docker/server/aegis-deploy.sh"; then
  cleanup
  trap - EXIT
  AEGIS_DEPLOY_REEXEC=1 exec bash "$REL/docker/server/aegis-deploy.sh" "$SHA"
fi

# Under SELinux, containers may read only files labelled for them (docker/SERVER-DEPLOY.md, step 1).
if command -v selinuxenabled > /dev/null 2>&1 && selinuxenabled; then
  chcon -R -t container_file_t "$REL" || die "can't label $REL for the containers (chcon)"
fi

# 2. The images, before anything stops. GitHub's registry: signed in only for these pulls, the login in memory.
backend="$AEGIS_SERVER_IMAGE:backend-$SHA"
kb="$AEGIS_SERVER_IMAGE:kb-$SHA"
web="$AEGIS_SERVER_WEB_IMAGE:$AEGIS_SERVER_WEB_TAG"
auth=()
if [ -n "${REGISTRY_TOKEN_SECRET:-}" ]; then
  [ -n "${REGISTRY_USER:-}" ] || die "set REGISTRY_USER in $CONF (the GitHub user the token belongs to)"
  authdir="$(mktemp -d "$XDG_RUNTIME_DIR/aegis-deploy.XXXXXX")"
  env SSH_CLIENT= /usr/local/bin/rite-secret "$REGISTRY_TOKEN_SECRET" \
    | podman login -q --authfile "$authdir/auth.json" -u "$REGISTRY_USER" --password-stdin "${AEGIS_SERVER_IMAGE%%/*}" > /dev/null \
    || die "can't sign in to ${AEGIS_SERVER_IMAGE%%/*} with $REGISTRY_TOKEN_SECRET from Vault (rite-secret, or the token)"
  auth=(--authfile "$authdir/auth.json")
fi
for image in "$backend" "$kb" "$web"; do
  say "Pulling $image"
  podman pull -q ${auth[@]+"${auth[@]}"} "$image" > /dev/null || die "can't pull $image: did CI publish it?"
done
if [ -n "$authdir" ]; then
  rm -rf "$authdir"
  authdir=
fi

# 3. The release's scripts and unit.
install -m 755 "$REL/docker/server/aegis-start.sh" "$APP_DIR/bin/aegis-start.sh"
install -m 755 "$REL/docker/server/aegis-deploy.sh" "$APP_DIR/bin/aegis-deploy.sh"
install -m 644 "$REL/docker/server/aegis.service" "$HOME/.config/systemd/user/aegis.service"
systemctl --user daemon-reload

# 4. Switch and restart. The backend applies its migrations as it starts, kb-migrate the knowledge base's.
prev=
[ -L "$APP_DIR/current" ] && prev="$(basename "$(readlink -f "$APP_DIR/current")")"
ln -sfn "releases/$SHA" "$APP_DIR/current.new"
mv -T "$APP_DIR/current.new" "$APP_DIR/current"
echo "$(date -u +%FT%TZ) ${SUDO_USER:-$(id -un)} ${prev:-none} -> $SHA console $AEGIS_SERVER_WEB_TAG" >> "$LOG_DIR/deploys.log"
systemctl --user enable -q aegis
say "Restarting aegis (aegisrite-service $SHA, console $AEGIS_SERVER_WEB_TAG)"
systemctl --user restart aegis

RUN="$XDG_RUNTIME_DIR/aegis"
C=("$COMPOSE_BIN" -p aegis --env-file "$RUN/compose.env"
  -f "$REL/docker/docker-compose.yml" -f "$REL/docker/docker-compose.server.yml")
failed() {
  echo "aegis-deploy: $*" >&2
  [ -f "$RUN/compose.env" ] && "${C[@]}" ps -a >&2 || true
  echo "--- the last lines of $LOG_DIR/aegis.stdout.log" >&2
  tail -n 60 "$LOG_DIR/aegis.stdout.log" >&2 || true
  echo "The data is untouched (the database is external, the volumes kept)." >&2
  if [ -n "$prev" ] && [ "$prev" != "$SHA" ]; then
    echo "Go back: $APP_DIR/bin/aegis-deploy.sh $prev" >&2
  fi
  exit 1
}

# 5. Every service the release starts: running and healthy, or (one-shots) finished with 0.
say "Waiting until every container is healthy (at most ${WAIT_TIMEOUT}s)"
deadline=$(( SECONDS + WAIT_TIMEOUT ))
while :; do
  sleep 10
  systemctl --user is-active -q aegis || failed "the service aegis stopped (exit 78: a secret or setting is missing)"
  if [ -f "$RUN/compose.env" ]; then
    want="$("${C[@]}" config --services 2> /dev/null | sort)"
    have="$("${C[@]}" ps -a --format '{{.Service}}|{{.State}}|{{.Health}}|{{.ExitCode}}' 2> /dev/null || true)"
    bad="$(awk -F'|' '($2 == "exited" && $4 != "0") || $3 == "unhealthy" {print $1}' <<< "$have")"
    [ -z "$bad" ] || failed "not healthy: $(echo $bad)"
    ready="$(awk -F'|' '($2 == "running" && ($3 == "" || $3 == "healthy")) || ($2 == "exited" && $4 == "0") {print $1}' <<< "$have" | sort)"
    [ -n "$want" ] && [ "$want" = "$ready" ] && break
  fi
  [ "$SECONDS" -lt "$deadline" ] || failed "not healthy after ${WAIT_TIMEOUT}s"
done

say "Smoke test"
for url in http://localhost:8000/health http://opa:8181/health http://kb-api:8000/healthz; do
  podman exec aegis-backend python -c "import urllib.request; urllib.request.urlopen('$url', timeout=5)" > /dev/null \
    || failed "smoke test failed: $url"
  echo "ok  $url"
done
if [ -n "${AEGIS_PUBLIC_HOST:-}" ]; then
  code="$(curl -s -o /dev/null -w '%{http_code}' -H "Host: $AEGIS_PUBLIC_HOST" http://127.0.0.1/ || true)"
  if [ "$code" = 200 ]; then
    echo "ok  http://$AEGIS_PUBLIC_HOST/ through host nginx"
  else
    echo "note: host nginx answered $code for $AEGIS_PUBLIC_HOST (is /etc/nginx/conf.d/aegis.conf in place?)"
  fi
fi

echo
echo "Deployed aegisrite-service $SHA (console $AEGIS_SERVER_WEB_TAG) on 127.0.0.1:$FRONTEND_PORT."
