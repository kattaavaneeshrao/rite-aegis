#!/usr/bin/env bash
# Round 3: the code-fix scenario against the REAL Aegis backend (repo aegisrite-service, branch feature/sdlc-v5) instead of fake-aegis.
#   e2e/run-real.sh [--fresh] [--down] [--phases "seed incident fix watch report"]
# Compose project `sdlc-e2e` only (docker-compose.yml + docker-compose.aegis.yml, profiles real-aegis and real-aegis-kb).
# Needs Docker, Python 3 with `cryptography`, openssl, and a Python with httpx (E2E_PY, default: the Aegis venv), and the Aegis repo as a sibling
# (AEGIS_REPO, default ../../aegisrite-service-v5a). SDLC_WATCH_SECONDS / SDLC_WATCH_CHECK_SECONDS (default 120 / 30) shorten Oversight's watch.
set -euo pipefail
cd "$(dirname "$0")"
export MSYS_NO_PATHCONV=1
set -a; source .env.e2e; set +a
AEGIS_REPO="${AEGIS_REPO:-../../aegisrite-service-v5a}"
PY="${E2E_PY:-C:/Users/Karthikeya Reddy/AppData/Local/Temp/a2venv/Scripts/python.exe}"
export SDLC_WATCH_SECONDS="${SDLC_WATCH_SECONDS:-120}" SDLC_WATCH_CHECK_SECONDS="${SDLC_WATCH_CHECK_SECONDS:-30}"
export E2E_SEED_DIR=./demo-app
C=(docker compose -p sdlc-e2e -f docker-compose.yml -f docker-compose.aegis.yml --env-file .env.e2e --profile real-aegis --profile real-aegis-kb --profile tools)
LOG="${E2E_STATUS_LOG:-}"
note() { echo "$(date '+%H:%M:%S') E3 $*"; [ -n "$LOG" ] && echo "$(date '+%H:%M:%S') E3 $*" >> "$LOG" || true; }
FRESH=0; DOWN=0; PHASES="seed incident fix watch report"
while [ $# -gt 0 ]; do
  case "$1" in --fresh) FRESH=1 ;; --down) DOWN=1 ;; --phases) PHASES="${2:?}"; shift ;; *) echo "unknown option $1" >&2; exit 2 ;; esac
  shift
done
if [ "$FRESH" = 1 ]; then
  note "run: removing the stack and its volumes"
  "${C[@]}" down -v --remove-orphans || true
  docker ps -aq --filter "network=sdlc-e2e-sb-ws" | xargs -r docker rm -f >/dev/null 2>&1 || true
fi
mkdir -p .out
python make_keys.py
python make_aegis_env.py "$AEGIS_REPO/.env.example" .env.aegis
ROOT="$(cd .. && (pwd -W 2>/dev/null || pwd))"
note "build: service, workspace, gateway, test doubles, real Aegis backend and kb"
docker build -q --target runtime -t sdlc-e2e-service:e2e "$ROOT" >/dev/null
docker build -q -t sdlc-e2e-workspace-base:e2e "$ROOT/images/workspace" >/dev/null
cp .keys/github.crt ws-image/github.crt; docker build -q -t sdlc-e2e-workspace:e2e ws-image >/dev/null; rm -f ws-image/github.crt
"${C[@]}" build -q db redis sandbox-egress-ws mock-github demo-app public-api aegis-keygen aegis-kb-migrate
note "up: SDLC service, gateway, GitHub and demo app doubles, Aegis (db, redis, Temporal, OPA, backend, worker, celery), kb"
"${C[@]}" up -d db redis migrate sandbox-egress-ws sandbox-egress-deps sandboxd sdlc-api sdlc-worker sdlc-beat mock-github demo-app
"${C[@]}" up -d --wait aegis-backend
"${C[@]}" up -d aegis-worker aegis-celery-worker aegis-celery-beat public-api aegis-qdrant aegis-kb-db-init aegis-kb-migrate aegis-kb-api aegis-kb-worker
until [ "$(docker inspect -f '{{.State.Health.Status}}' e2e-sandboxd 2>/dev/null)" = "healthy" ]; do sleep 2; done
register() { "${C[@]}" run --rm --no-deps -T cli "$@"; }
register client add public-api "Public API" http://public-api:8080/v1/client-events http://public-api:8080/.well-known/jwks.json || true
register repo add public-api acme shop-totals main || true
register repo set-source public-api acme shop-totals https://github.com/acme/shop-totals
register repo set-build public-api acme shop-totals --image python-3.12 --install "pip install -r requirements.txt" \
  --test "python -m pytest -q --junitxml=/src/.sdlc-results/junit.xml" --format junit
register repo set-app public-api acme shop-totals --url http://demo-app:8000 --version-url http://demo-app:8000/version
STATUS=0
for phase in $PHASES; do
  note "phase: $phase"
  "$PY" -u real_aegis.py "$phase" 2>&1 | tee -a ".out/real-run.txt" || STATUS=1
  [ "${PIPESTATUS[0]}" = 0 ] || STATUS=1
done
"${C[@]}" logs --no-color --since 3h sdlc-worker sdlc-api sdlc-beat sandboxd public-api aegis-backend aegis-worker aegis-celery-worker aegis-kb-api mock-github demo-app > .out/stack-real-aegis.log 2>&1 || true
note "run: finished with exit $STATUS (output e2e/.out/real-run.txt, logs e2e/.out/stack-real-aegis.log)"
if [ "$DOWN" = 1 ]; then
  "${C[@]}" down -v --remove-orphans || true
  docker ps -aq --filter "network=sdlc-e2e-sb-ws" | xargs -r docker rm -f >/dev/null 2>&1 || true
fi
exit $STATUS
