#!/usr/bin/env bash
# Copies the repository files the Helm chart ships as ConfigMaps into .github/deploy/helm/aegisrite/files/,
# because Helm reads files only from inside the chart. The copies are not committed (.gitignore):
# the pipeline runs this before every `helm lint`, `helm template` and `helm upgrade`, so the chart
# always carries the commit's own policies and scripts. Run it yourself before using helm locally.
#
#   policies/aegis/              the decision gate's policies (OPA loads /policies/aegis)
#   docker/core/pg-tls.sh        Core's TLS-to-PostgreSQL wrapper
#   docker/core/dynamicconfig/   Core's dynamic config
#   docker/kafka/create-topics.sh  creates the detections topic
#   .github/deploy/scripts/aegis_env.py, .env.example
#                                the settings file's hook decrypts and checks the settings with them
#                                (settings-apply.yaml; used only with SETTINGS_FILE)
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
dest="$root/.github/deploy/helm/aegisrite/files"

rm -rf "$dest"
mkdir -p "$dest/policies" "$dest/core" "$dest/kafka" "$dest/settings"
cp "$root/.github/deploy/scripts/aegis_env.py" "$dest/settings/aegis_env.py"
cp "$root/.env.example" "$dest/settings/env.example"
cp -R "$root/policies/aegis" "$dest/policies/aegis"
cp "$root/docker/core/pg-tls.sh" "$dest/core/pg-tls.sh"
cp "$root/docker/core/dynamicconfig/development-sql.yaml" "$dest/core/development-sql.yaml"
cp "$root/docker/kafka/create-topics.sh" "$dest/kafka/create-topics.sh"
echo "chart files synced into ${dest#"$root"/}"
