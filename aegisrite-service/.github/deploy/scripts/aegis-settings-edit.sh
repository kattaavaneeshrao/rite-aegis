#!/usr/bin/env bash
# Edits an environment's encrypted settings file on its server (SETTINGS.md, "The settings file").
# Installed by infra as /usr/local/sbin/aegis-settings-edit, owned by root, mode 700 (SERVER-SETUP.md,
# step 9). Root only: it reads the age key from OCI Vault as the server (instance principal), which
# the runner's user is blocked from (step 3); github-runner may NOT run it (not in sudoers).
#
#   sudo aegis-settings-edit dev                     open /etc/aegis/dev.env in $EDITOR (vi by default)
#   sudo aegis-settings-edit dev --import FILE       encrypt a plain settings file (aegis_env.py to-file),
#                                                    replacing the current one, then delete FILE yourself
#
# /etc/aegis/dev.env is always encrypted (age, armored), though its name is the plain file's: never
# copy a plain file there. The deploys refuse one, and so does this command.
#
# The decrypted text exists only in RAM (/dev/shm), readable by root only, and is wiped when this
# ends, however it ends. The previous ciphertext is kept beside it as <file>.prev. Nothing is applied
# here: the next deploy of that environment (a push, or Actions > CI-CD > Run workflow) decrypts,
# checks and applies it in the cluster, and fails naming any missing or misspelt setting.
#
# Settings, in /etc/aegis/settings.conf (owned by root, mode 640 group github-runner or 600; not
# secret). The deploys read the same three from it, so they needn't be GitHub variables:
#   OCI_VAULT_OCID      the environment's vault
#   OCI_SECRET_PREFIX   the RITE <CDB>-<PDB>- prefix; the key is <prefix>SETTINGS-AGE-KEY
#   OCI_REGION          optional
# Needs: age and age-keygen, and the OCI CLI (`oci`), installed by infra.
set -euo pipefail

die() { echo "aegis-settings-edit: $*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || die "run as root (sudo): it reads the key from OCI Vault as the server"

env_name="${1:-}"
case "$env_name" in
  dev | sit) ;;
  *) die "usage: aegis-settings-edit <dev|sit> [--import FILE]" ;;
esac
shift
import=""
if [ "${1:-}" = --import ]; then
  import="${2:?--import needs a file}"
  [ -f "$import" ] || die "$import doesn't exist"
fi

conf=/etc/aegis/settings.conf
[ -f "$conf" ] || die "$conf is missing (SERVER-SETUP.md, step 9)"
# Sourced below as root, so nobody but root may write it; the runner's group may read it (the
# deploys read where the vault is from it).
case "$(stat -c '%U %a' "$conf")" in
  "root 600" | "root 640") ;;
  *) die "$conf must be owned by root, mode 640 (group github-runner) or 600" ;;
esac
# shellcheck source=/dev/null
. "$conf"
: "${OCI_VAULT_OCID:?set OCI_VAULT_OCID in $conf}"
prefix="${OCI_SECRET_PREFIX:-}"
for tool in age age-keygen oci; do
  command -v "$tool" > /dev/null || die "$tool is not installed (SERVER-SETUP.md, step 9)"
done

file="/etc/aegis/$env_name.env"
age_begin="-----BEGIN AGE ENCRYPTED FILE-----"
if [ -n "$import" ]; then
  # Importing $file itself is allowed when it is plain (copied there by mistake): read before it's replaced.
  [ "$(head -1 "$import")" != "$age_begin" ] || die "$import is already encrypted: import the plain copy you filled"
elif [ -f "$file" ] && [ "$(head -1 "$file")" != "$age_begin" ]; then
  die "$file is not encrypted (a plain file copied there?): encrypt it with: aegis-settings-edit $env_name --import $file"
fi
umask 077
work="$(mktemp -d /dev/shm/aegis-settings.XXXXXX)"
cleanup() {
  find "$work" -type f -exec shred -u {} + 2> /dev/null || true
  rm -rf "$work"
}
trap cleanup EXIT INT TERM HUP

# The key, read as the server; into RAM only.
region_args=()
[ -n "${OCI_REGION:-}" ] && region_args=(--region "$OCI_REGION")
oci secrets secret-bundle get-secret-bundle-by-name "${region_args[@]}" --auth instance_principal \
  --vault-id "$OCI_VAULT_OCID" --secret-name "${prefix}SETTINGS-AGE-KEY" \
  --query 'data."secret-bundle-content".content' --raw-output 2> "$work/oci.err" | base64 -d > "$work/key" \
  || die "can't read ${prefix}SETTINGS-AGE-KEY from OCI Vault: $(head -c 300 "$work/oci.err")"
recipient="$(age-keygen -y "$work/key")" || die "${prefix}SETTINGS-AGE-KEY is not an age key"

if [ -n "$import" ]; then
  cp "$import" "$work/plain"
else
  if [ -f "$file" ]; then
    age --decrypt -i "$work/key" -o "$work/plain" "$file" || die "$file can't be opened with ${prefix}SETTINGS-AGE-KEY"
  else
    cat > "$work/plain" <<EOF
# The settings of the four repositories deployed to $env_name (not secret: passwords stay in OCI Vault).
# Each repository's deploy reads only its own [section]. KEY=value, one per line, under its section.
# Every setting each section can hold: SETTINGS-FILE-GUIDE.md in aegisrite-service.

[aegisrite-service]

[aegisrite-web]

[aegis-sdlc-publicapi]

[aegis-sdlc-service]
EOF
  fi
  cp "$work/plain" "$work/before"
  "${EDITOR:-vi}" "$work/plain"
  if cmp -s "$work/plain" "$work/before"; then
    echo "no change; $file is as it was"
    exit 0
  fi
fi

# What can be checked here; each repository's deploy checks its own section against its own list.
bad="$(grep -nvE '^[[:space:]]*(#.*)?$|^[A-Z][A-Z0-9_]*=|^\[[a-z0-9][a-z0-9-]*\][[:space:]]*$' "$work/plain" | cut -d: -f1 | tr '\n' ' ' || true)"
[ -z "$bad" ] || die "lines that aren't [section], KEY=value or a comment: $bad(nothing saved)"
# grep -m1, not `grep | head -1`: under pipefail, grep killed by SIGPIPE when head stops reading (a file
# of a few KiB) ended this command silently, exit 141, nothing saved; `|| true` for a file without any.
first_section="$(grep -m1 -nE '^\[[a-z0-9][a-z0-9-]*\]' "$work/plain" | cut -d: -f1 || true)"
first_setting="$(grep -m1 -nE '^[A-Z][A-Z0-9_]*=' "$work/plain" | cut -d: -f1 || true)"
if [ -n "$first_setting" ] && { [ -z "$first_section" ] || [ "$first_setting" -lt "$first_section" ]; }; then
  die "line $first_setting is a setting before any [section] line: put each setting under its repository's section (nothing saved)"
fi
# aegis_env.py's SECRET_KEYS, word for word (its `check` fails in CI if the two differ).
SECRET_KEYS="ADMIN_INITIAL_PASSWORD CORE_DB_PASSWORD DATABASE_URL ENTRA_CLIENT_SECRET KB_DB_PASSWORD KB_JWT_SECRET KB_MIGRATION_DB_PASSWORD POSTGRES_PASSWORD REDIS_PASSWORD SESSION_SECRET SMTP_PASSWORD"
secrets=""
# The SDLC repositories' secret settings (their sdlc_settings.py / gateway_settings.py refuse them too).
OTHER_SECRET_KEYS="SDLC_SANDBOX_TOKEN SDLC_GITHUB_WEBHOOK_SECRET SDLC_DATABASE_URL SDLC_REDIS_URL SDLC_GITLAB_TOKEN SDLC_BITBUCKET_TOKEN SDLC_AZURE_DEVOPS_TOKEN SDLC_GITLAB_WEBHOOK_SECRET SDLC_BITBUCKET_WEBHOOK_SECRET SDLC_AZURE_WEBHOOK_PASSWORD PUBLIC_API_METRICS_TOKEN PUBLIC_API_REDIS_URL"
for key in $SECRET_KEYS $OTHER_SECRET_KEYS; do
  if grep -qE "^$key=" "$work/plain"; then secrets+="$key "; fi
done
[ -z "$secrets" ] || die "these are secrets, which belong in OCI Vault, not here: $secrets(nothing saved)"

age --armor -r "$recipient" -o "$work/new.age" "$work/plain"
# An earlier version of this command kept a plain $file (below) as $file.prev: shred one left behind,
# before it is overwritten (overwriting would free its blocks without wiping them).
if [ -f "$file.prev" ] && [ "$(head -1 "$file.prev")" != "$age_begin" ]; then
  shred -u "$file.prev"
  echo "shredded $file.prev: it was a plain copy, not encrypted"
fi
# The previous version stays beside it as $file.prev, encrypted. A plain file at $file (copied there by
# mistake and imported just now) is not kept: it is shredded, so no plain copy stays on the disk.
if [ -f "$file" ]; then
  if [ "$(head -1 "$file")" = "$age_begin" ]; then
    cp -p "$file" "$file.prev"
  else
    shred -u "$file"
  fi
fi
# The runner reads the ciphertext to put it in the release; it can't decrypt it.
install -o root -g github-runner -m 0640 "$work/new.age" "$file.tmp"
mv -f "$file.tmp" "$file"
echo "saved $file ($(grep -cE '^[A-Z][A-Z0-9_]*=' "$work/plain") settings, encrypted). Apply it: run the $env_name deploy (push to $env_name, or Actions > CI-CD > Run workflow on $env_name)."
