#!/usr/bin/env bash
# Update a running Aegis server to images built by CI (release workflow), without building anything and without
# touching data. Run on the server, from anywhere:
#
#   scripts/update-from-images.sh <image-tag> [web-image-tag]
#
# <image-tag> is a commit SHA, a branch name (aegis-v2) or a release tag (v1.2.3) of aegisrite-service; the console
# image uses [web-image-tag], which defaults to <image-tag> (give it when the two repositories' tags differ, as commit
# SHAs do). Needs: `docker login ghcr.io` done once with a read-only token, and AEGIS_IMAGE_REGISTRY (and
# AEGIS_WEB_IMAGE_REGISTRY) in .env, e.g. ghcr.io/riteproductsplatform/aegisrite-service/ (trailing slash).
# Never runs `down`, never removes a volume, never builds.
# With an external PostgreSQL (POSTGRES_HOST in .env is not "database", docs/external-database.md) there is no database
# container here to back up: take (or confirm) a backup of that server first, then run with ACK_EXTERNAL_DB_BACKUP=1.
set -euo pipefail

TAG="${1:-}"
WEB_TAG="${2:-$TAG}"
[ -n "$TAG" ] || { echo "usage: $0 <image-tag> [web-image-tag]" >&2; exit 2; }

cd "$(dirname "$0")/.."
ROOT="$(pwd)"
ENV_FILE="${ENV_FILE:-.env}"
WAIT_TIMEOUT="${WAIT_TIMEOUT:-900}"
DB_VOLUME="aegis_database_data"
DB_CONTAINER="aegis-database"

die() { echo "REFUSING: $*" >&2; exit 1; }
say() { echo "== $*"; }

env_get() { sed -n "s/^$1=//p" "$ENV_FILE" | tail -n1 | tr -d '\r'; }

# Built-in or external PostgreSQL, and Qdrant or pgvector for the knowledge base (profiles internal-db and qdrant).
PROFILES=()
if [ "$(env_get POSTGRES_HOST)" = "database" ]; then INTERNAL_DB=1; PROFILES+=(--profile internal-db); else INTERNAL_DB=0; fi
case "$(env_get KB_VECTOR_BACKEND)" in pgvector|elasticsearch|opensearch|memory) ;; *) PROFILES+=(--profile qdrant);; esac
COMPOSE=(docker compose --env-file "$ENV_FILE" -f docker/docker-compose.yml "${PROFILES[@]}")

# 1. The data and keys must already be here: this script updates a server, it does not create one.
[ -f "$ENV_FILE" ] || die "$ENV_FILE not found in $ROOT"
if [ "$INTERNAL_DB" = 1 ]; then
  docker volume inspect "$DB_VOLUME" >/dev/null 2>&1 || die "Docker volume $DB_VOLUME does not exist (wrong directory or a fresh machine)"
fi
[ -d .secrets ] || die ".secrets/ not found in $ROOT"
[ -n "$(find .secrets -type f -size +0 2>/dev/null | head -n1)" ] || die ".secrets/ has no key files"
if [ "$INTERNAL_DB" = 1 ]; then
  docker inspect -f '{{.State.Running}}' "$DB_CONTAINER" 2>/dev/null | grep -q true || die "$DB_CONTAINER is not running; start the stack first"
else
  docker inspect -f '{{.State.Running}}' aegis-backend 2>/dev/null | grep -q true || die "aegis-backend is not running; start the stack first"
  [ "${ACK_EXTERNAL_DB_BACKUP:-}" = 1 ] || die "the database is external ($(env_get POSTGRES_HOST)): this script cannot back it up. Take a backup there (docs/external-database.md), then run again with ACK_EXTERNAL_DB_BACKUP=1"
fi
REGISTRY="${AEGIS_IMAGE_REGISTRY:-$(env_get AEGIS_IMAGE_REGISTRY)}"
WEB_REGISTRY="${AEGIS_WEB_IMAGE_REGISTRY:-$(env_get AEGIS_WEB_IMAGE_REGISTRY)}"
[ -n "$REGISTRY" ] || die "AEGIS_IMAGE_REGISTRY is not set in $ENV_FILE"
[ -n "$WEB_REGISTRY" ] || die "AEGIS_WEB_IMAGE_REGISTRY is not set in $ENV_FILE"
case "$REGISTRY$WEB_REGISTRY" in *" "*) die "registry values must not contain spaces";; esac

PG_USER="$(env_get POSTGRES_USER)"
[ -n "$PG_USER" ] || die "POSTGRES_USER is not set in $ENV_FILE"

fingerprint() {
  echo "--- fingerprint ($1)"
  echo "images:     $(docker inspect -f '{{.Config.Image}}' aegis-backend aegis-web aegis-kb-api 2>/dev/null | tr '\n' ' ')"
  echo "schema:     $("${COMPOSE[@]}" exec -T backend alembic current 2>/dev/null | tail -n1 || echo unavailable)"
  if [ "$INTERNAL_DB" = 1 ]; then
    echo "tables/rows: $(docker exec "$DB_CONTAINER" psql -U "$PG_USER" -d "$(env_get POSTGRES_DB)" -Atc \
        "select count(*)||' tables, ~'||coalesce(sum(n_live_tup),0)||' rows' from pg_stat_user_tables" 2>/dev/null || echo unavailable)"
    echo "db size:    $(docker exec "$DB_CONTAINER" psql -U "$PG_USER" -d "$(env_get POSTGRES_DB)" -Atc \
        "select pg_size_pretty(pg_database_size(current_database()))" 2>/dev/null || echo unavailable)"
  else
    echo "database:   external, $(env_get POSTGRES_HOST):$(env_get POSTGRES_PORT) (not queried here)"
  fi
  echo "keys:       $(find .secrets -type f | sort | xargs sha256sum | sha256sum | cut -c1-16) ($(find .secrets -type f | wc -l) files)"
  echo "env:        $(sha256sum "$ENV_FILE" | cut -c1-16)"
}

PREV_TAG="$(docker inspect -f '{{.Config.Image}}' aegis-backend 2>/dev/null | sed 's/.*://' || true)"
PREV_WEB_TAG="$(docker inspect -f '{{.Config.Image}}' aegis-web 2>/dev/null | sed 's/.*://' || true)"
fingerprint BEFORE

# 2. Back up the database and the settings and keys before anything changes.
TS="$(date +%Y%m%d-%H%M%S)"
BACKUP_DIR="${BACKUP_DIR:-$ROOT/backups/$TS}"
mkdir -p "$BACKUP_DIR"
say "Backing up to $BACKUP_DIR"
if [ "$INTERNAL_DB" = 1 ]; then
  docker exec "$DB_CONTAINER" pg_dumpall -U "$PG_USER" > "$BACKUP_DIR/aegis-db.sql"
  [ -s "$BACKUP_DIR/aegis-db.sql" ] || die "the database dump is empty; nothing was changed"
else
  echo "   (external database: not backed up here)"
fi
cp -p "$ENV_FILE" "$BACKUP_DIR/env.backup"
tar -C "$ROOT" -czf "$BACKUP_DIR/secrets.tar.gz" .secrets
chmod 600 "$BACKUP_DIR"/* 2>/dev/null || true

# 3. Pull the released images (fails here, before anything runs differently, if a tag or login is wrong).
export AEGIS_IMAGE_REGISTRY="$REGISTRY" AEGIS_WEB_IMAGE_REGISTRY="$WEB_REGISTRY"
export AEGIS_IMAGE_TAG="$TAG" AEGIS_WEB_IMAGE_TAG="$WEB_TAG"
say "Pulling $TAG (console $WEB_TAG)"
"${COMPOSE[@]}" pull

# Remember the tags in .env, so a later plain `docker compose up` or reboot keeps running these images.
set_env() {
  if grep -q "^$1=" "$ENV_FILE"; then sed -i "s|^$1=.*|$1=$2|" "$ENV_FILE"; else printf '\n%s=%s\n' "$1" "$2" >> "$ENV_FILE"; fi
}
set_env AEGIS_IMAGE_TAG "$TAG"
set_env AEGIS_WEB_IMAGE_TAG "$WEB_TAG"

# 4. Start the new images in place. The backend applies database migrations as it starts (alembic upgrade head) and
# kb-migrate migrates the knowledge base; --wait returns when everything is healthy. No --build, no down, no -v.
say "Starting"
if ! "${COMPOSE[@]}" up -d --no-build --remove-orphans --wait --wait-timeout "$WAIT_TIMEOUT"; then
  "${COMPOSE[@]}" ps || true
  echo "The update did not become healthy. Data is intact; backups are in $BACKUP_DIR." >&2
  [ -n "$PREV_TAG" ] && echo "Roll back: $0 $PREV_TAG $PREV_WEB_TAG" >&2
  exit 1
fi

fingerprint AFTER
echo
echo "Updated to $TAG (console $WEB_TAG). Backups: $BACKUP_DIR"
echo "Roll back: $0 ${PREV_TAG:-<previous-tag>} ${PREV_WEB_TAG:-<previous-web-tag>}   (a schema migration is not undone by this; see docs/aegis-v2/UPGRADE.md)"
