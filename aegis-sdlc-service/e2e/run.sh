#!/usr/bin/env bash
# End-to-end run of the SDLC v5 flow on a small demo app. From anywhere: e2e/run.sh [--fresh] [--scenario NAME] [--down]
#   --fresh      remove the stack and its volumes first (a clean database, repository and deployment)
#   --scenario   code-fix (default) | environment | not-reproducible | closure | review-rework | app-down | app-down-env
#                (changing scenario needs --fresh: the repository is seeded once)
#   --down       tear the stack down (with its volumes) after the run
#   --console    bring the stack up and register the demo repository, then stop: drive it from the live console
#                (http://127.0.0.1:8095 API; screen: streamlit run console/streamlit_app.py) instead of driver.py
# Needs Docker, Python 3 with `cryptography` (key generation), openssl. Uses the compose project `sdlc-e2e` only.
set -euo pipefail
cd "$(dirname "$0")"
E2E_DIR="$(pwd)"
ROOT="$(cd .. && (pwd -W 2>/dev/null || pwd))"
export MSYS_NO_PATHCONV=1
set -a; source .env.e2e; set +a
COMPOSE=(docker compose -p sdlc-e2e -f docker-compose.yml --env-file .env.e2e)
LOG="${E2E_STATUS_LOG:-}"
note() { echo "$(date '+%H:%M:%S') E2E $*"; [ -n "$LOG" ] && echo "$(date '+%H:%M:%S') E2E $*" >> "$LOG" || true; }

FRESH=0; DOWN=0; CONSOLE=0; SCENARIO=code-fix
while [ $# -gt 0 ]; do
  case "$1" in
    --fresh) FRESH=1 ;;
    --down) DOWN=1 ;;
    --console) CONSOLE=1 ;;
    --scenario) SCENARIO="${2:?--scenario needs a name}"; shift ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
  shift
done
case "$SCENARIO" in code-fix|environment|not-reproducible|closure|review-rework|app-down|app-down-env) ;; *) echo "unknown scenario $SCENARIO" >&2; exit 2 ;; esac
export E2E_SCENARIO="$SCENARIO"

if [ "$FRESH" = 1 ]; then
  note "run: removing the stack and its volumes"
  "${COMPOSE[@]}" --profile tools down -v --remove-orphans || true
  # workspaces the sandbox made (only this stack's networks are touched, volumes/containers by the sdlc label of THIS sandboxd)
  docker ps -aq --filter "network=sdlc-e2e-sb-ws" | xargs -r docker rm -f >/dev/null 2>&1 || true
fi

mkdir -p .keys .out

# the code the repository is seeded with: the buggy demo app (code-fix, closure, review-rework) or a variant (make_seed.py)
export E2E_SEED_DIR=./demo-app
if [ "$SCENARIO" = environment ] || [ "$SCENARIO" = not-reproducible ] || [ "$SCENARIO" = app-down ] || [ "$SCENARIO" = app-down-env ]; then
  E2E_SEED_DIR=".out/seed-$SCENARIO"
  python make_seed.py "$SCENARIO" "$E2E_SEED_DIR"
fi
if [ ! -f .keys/sdlc-signing.pem ]; then
  note "setup: generating throwaway keys, certificate (e2e/.keys)"
  python - <<'PY'
from pathlib import Path
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa
from cryptography.hazmat.primitives import serialization as s
import json
d = Path(".keys")
for name in ("sdlc-signing", "public-api", "aegis"):
    (d / f"{name}.pem").write_bytes(ed25519.Ed25519PrivateKey.generate().private_bytes(s.Encoding.PEM, s.PrivateFormat.PKCS8, s.NoEncryption()))
(d / "github-app.pem").write_bytes(rsa.generate_private_key(65537, 2048).private_bytes(s.Encoding.PEM, s.PrivateFormat.PKCS8, s.NoEncryption()))
(d / "repositories.json").write_text(json.dumps({"aegis": ["github.com/acme/shop-totals"]}))
PY
  openssl req -x509 -newkey rsa:2048 -nodes -days 30 -subj "/CN=github.com" \
    -addext "subjectAltName=DNS:github.com" -addext "basicConstraints=critical,CA:TRUE" \
    -keyout .keys/github.key -out .keys/github.crt 2>/dev/null
  chmod a+r .keys/* 2>/dev/null || true
fi

note "run: scenario $SCENARIO (repository seeded from $E2E_SEED_DIR)"
note "build: images (service runtime, workspace with the mock CA, gateway, test doubles)"
docker build -q --target runtime -t sdlc-e2e-service:e2e "$ROOT" >/dev/null
docker build -q -t sdlc-e2e-workspace-base:e2e "$ROOT/images/workspace" >/dev/null
cp .keys/github.crt ws-image/github.crt
docker build -q -t sdlc-e2e-workspace:e2e ws-image >/dev/null
rm -f ws-image/github.crt
for image in python:3.12.16-slim-trixie@sha256:b18b261e1b4974b4f321451ad5251ded85abb22c2b8b262da527dda1d031ab30; do
  docker image inspect "$image" >/dev/null 2>&1 || docker pull -q "$image" >/dev/null
done
"${COMPOSE[@]}" build -q

note "up: starting the stack"
"${COMPOSE[@]}" up -d
until [ "$(docker inspect -f '{{.State.Health.Status}}' e2e-sandboxd 2>/dev/null)" = "healthy" ]; do sleep 2; done

register() { "${COMPOSE[@]}" run --rm --no-deps -T cli "$@"; }
note "register: client, repository, source, build, app profile (through the CLI)"
"${COMPOSE[@]}" up -d --wait sdlc-api >/dev/null 2>&1 || true
register client add public-api "Public API" http://public-api:8080/v1/client-events http://public-api:8080/.well-known/jwks.json || true
register repo add public-api acme shop-totals main || true
register repo set-source public-api acme shop-totals https://github.com/acme/shop-totals
register repo set-build public-api acme shop-totals --image python-3.12 \
  --install "pip install -r requirements.txt" \
  --test "python -m pytest -q --junitxml=/src/.sdlc-results/junit.xml" --format junit
register repo set-app public-api acme shop-totals --url http://demo-app:8000 --version-url http://demo-app:8000/version

case "$SCENARIO" in app-down|app-down-env)
  # how to start the app in the sandbox: the app-down diagnosis starts the deployed commit with this profile
  register repo set-preview public-api acme shop-totals --image python-3.12 --start "python app.py" \
    --url http://127.0.0.1:8000 --path /healthz ;;
esac
if [ "$SCENARIO" = app-down-env ]; then
  note "setup: the platform keeps the deployed app stopped"
  "${COMPOSE[@]}" exec -T demo-app sh -c 'touch /deploy/down'
fi
case "$SCENARIO" in app-down|app-down-env)
  # three failed health checks in a row: the platform needs a moment to stop the app, and one failure can be a dropped request
  fails=0
  until [ "$fails" -ge 3 ]; do
    if curl -s -o /dev/null -m 2 "http://127.0.0.1:${PORT_APP}/healthz"; then fails=0; else fails=$((fails + 1)); fi
    sleep 1
  done
  note "setup: the deployed app does not answer" ;;
esac

if [ "$CONSOLE" = 1 ]; then
  "${COMPOSE[@]}" up -d console >/dev/null
  note "console: stack is up. API http://127.0.0.1:${PORT_CONSOLE:-8095}/api/health ; screen: pip install -r console/requirements.txt && streamlit run console/streamlit_app.py"
  note "console: press 'Start demo incident' in the screen; 'Merge PR (as reviewer)' when the PR is open. Tear down: docker compose -p sdlc-e2e down -v"
  exit 0
fi
note "run: submitting the incident through the gateway"
set +e
python driver.py --scenario "$SCENARIO" 2>&1 | tee ".out/last-run-$SCENARIO.txt"
STATUS=${PIPESTATUS[0]}
set -e
"${COMPOSE[@]}" logs --no-color --since 3h sdlc-worker sdlc-api sdlc-beat sandboxd public-api fake-aegis mock-github demo-app > ".out/stack-$SCENARIO.log" 2>&1 || true
note "run: finished with exit $STATUS (output in e2e/.out/last-run-$SCENARIO.txt, logs in e2e/.out/stack-$SCENARIO.log)"
if [ "$DOWN" = 1 ]; then
  "${COMPOSE[@]}" --profile tools down -v --remove-orphans || true
  docker ps -aq --filter "network=sdlc-e2e-sb-ws" | xargs -r docker rm -f >/dev/null 2>&1 || true
fi
exit $STATUS
