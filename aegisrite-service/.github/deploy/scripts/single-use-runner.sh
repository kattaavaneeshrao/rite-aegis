#!/usr/bin/env bash
# Optional hardening, not what the dev server uses (infra registered a long-lived runner; README.md).
# Runs the self-hosted runner as a single-use runner: one job per registration, and nothing a job
# leaves behind (a process, a file in the runner's folder, its home or /tmp, a tool in the tool
# cache) survives into the next job. A pull request can put a job on this runner (README.md,
# "Security model"); this is what keeps such a job from tampering with the next deploy.
#
# Runs as root, as a systemd service (README.md, step 2). Each round:
#   1. kills every process of the runner's user and removes its cron jobs;
#   2. empties its home folder and its files in /tmp and /var/tmp;
#   3. copies a fresh runner from RUNNER_DIST (root-owned, never written by a job);
#   4. registers it --ephemeral with a registration token from GitHub's API, and runs it: it takes
#      one job, then GitHub removes it and run.sh exits.
#
# Settings (environment of the service):
#   REPO          owner/name of this repository                   (required)
#   RUNNER_USER   the runner's own user (no sudo, not in docker)  default github-runner
#   RUNNER_DIST   the unpacked runner package, owned by root      default /opt/actions-runner
#   TOKEN_FILE    a fine-grained GitHub token for REPO only, with "Administration: read and write";
#                 owned by root, mode 600. Only this script reads it; the runner's user can't.
#                                                                  default /etc/aegis-runner/github-token
#   LABELS        default aegis-dev (the environment's server: aegis-dev, aegis-sit)
set -uo pipefail

REPO="${REPO:?set REPO=owner/name}"
RUNNER_USER="${RUNNER_USER:-github-runner}"
RUNNER_DIST="${RUNNER_DIST:-/opt/actions-runner}"
TOKEN_FILE="${TOKEN_FILE:-/etc/aegis-runner/github-token}"
LABELS="${LABELS:-aegis-dev}"

die() { echo "single-use-runner: $*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || die "run as root (it resets the runner's user between jobs)"
id "$RUNNER_USER" >/dev/null 2>&1 || die "no user $RUNNER_USER"
[ "$RUNNER_USER" != root ] || die "the runner must not run as root"
[ -x "$RUNNER_DIST/run.sh" ] || die "$RUNNER_DIST is not an unpacked runner package"
[ "$(stat -c %U "$RUNNER_DIST")" = root ] || die "$RUNNER_DIST must be owned by root"
[ "$(stat -c '%U %a' "$TOKEN_FILE" 2>/dev/null)" = "root 600" ] || die "$TOKEN_FILE must exist, owned by root, mode 600"
id -nG "$RUNNER_USER" | tr ' ' '\n' | grep -qxE 'docker|wheel|sudo|admin' && die "$RUNNER_USER must not be in docker, wheel, sudo or admin"

home="$(getent passwd "$RUNNER_USER" | cut -d: -f6)"
[ -n "$home" ] && [ "$home" != / ] || die "no home folder for $RUNNER_USER"
work="$home/actions-runner"

while true; do
  # 1. nothing of the last job keeps running
  pkill -KILL -u "$RUNNER_USER" 2>/dev/null; sleep 1
  pkill -KILL -u "$RUNNER_USER" 2>/dev/null
  crontab -r -u "$RUNNER_USER" 2>/dev/null
  command -v atrm >/dev/null && for j in $(atq 2>/dev/null | awk -v u="$RUNNER_USER" '$NF == u {print $1}'); do atrm "$j"; done

  # 2. and nothing of it stays on disk (the tool cache and _work are under the runner's folder)
  find "$home" -mindepth 1 -maxdepth 1 -exec rm -rf {} + 2>/dev/null
  find /tmp /var/tmp /dev/shm -xdev -user "$RUNNER_USER" -delete 2>/dev/null

  # 3. a fresh runner, from the root-owned copy
  cp -a "$RUNNER_DIST" "$work" && chown -R "$RUNNER_USER:" "$work" || { sleep 30; continue; }

  # 4. register for one job, then run it
  reg="$(curl -fsS -X POST -H "Authorization: Bearer $(cat "$TOKEN_FILE")" \
           -H "Accept: application/vnd.github+json" \
           "https://api.github.com/repos/$REPO/actions/runners/registration-token" \
         | python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])')" \
    || { echo "single-use-runner: no registration token (check $TOKEN_FILE); retrying in 60 s" >&2; sleep 60; continue; }
  if ! runuser -u "$RUNNER_USER" -- "$work/config.sh" --unattended --ephemeral --replace \
         --url "https://github.com/$REPO" --token "$reg" --name "$LABELS-$(hostname -s)" \
         --labels "$LABELS" --work _work >/dev/null; then
    echo "single-use-runner: registration failed; retrying in 60 s" >&2; sleep 60; continue
  fi
  unset reg
  runuser -u "$RUNNER_USER" -- "$work/run.sh"
done
