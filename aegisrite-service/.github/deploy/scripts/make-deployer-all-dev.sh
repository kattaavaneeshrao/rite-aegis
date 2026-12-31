#!/usr/bin/env bash
# Gives the dev deploys of all four repositories their namespace on this k3s server, in one run:
#   aegisrite-service, aegisrite-web  -> namespace aegisrite
#   aegis-sdlc-publicapi, aegis-sdlc-service -> namespace sdlc
# The same steps as .github/deploy/scripts/make-deployer.sh in aegisrite-service, once per repository.
# Run as a cluster admin on the server, with no arguments:
#   export KUBECONFIG=/u01/k3s/k3s.yaml; ./make-deployer-all-dev.sh      (or: sudo -E ./make-deployer-all-dev.sh)
# Safe to run again. At the end it prints K8S_API_SERVER and K8S_API_CA, the same for all four repositories:
# set them as repository variables in each, as the last setup step (they switch deploying on).
set -euo pipefail

# The cluster admin's kubeconfig: KUBECONFIG if set, else where SERVER-SETUP puts it, else k3s's default.
if [ -z "${KUBECONFIG:-}" ] || [ ! -r "$KUBECONFIG" ]; then
  for candidate in /u01/k3s/k3s.yaml /etc/rancher/k3s/k3s.yaml; do
    if [ -r "$candidate" ]; then KUBECONFIG="$candidate"; break; fi
  done
fi
[ -n "${KUBECONFIG:-}" ] && [ -r "$KUBECONFIG" ] || {
  echo "no readable kubeconfig (tried \$KUBECONFIG, /u01/k3s/k3s.yaml, /etc/rancher/k3s/k3s.yaml): run with sudo, or set KUBECONFIG" >&2
  exit 1
}
export KUBECONFIG
echo "using kubeconfig $KUBECONFIG" >&2
# sudo's own PATH leaves out /usr/local/bin, where k3s puts kubectl; without kubectl, use k3s's built-in one.
export PATH="$PATH:/usr/local/bin:/usr/local/sbin"
if ! command -v kubectl >/dev/null 2>&1; then
  command -v k3s >/dev/null 2>&1 || { echo "neither kubectl nor k3s found: is k3s installed on this server?" >&2; exit 1; }
  kubectl() { k3s kubectl "$@"; }
fi
AUTH_CONFIG=/u01/k3s/auth/authentication-config.yaml

setup_one() {
  local ns="$1" env="$2" repo="$3"
  local user="github:$repo:$env"
  # One RoleBinding per repository, so binding the console's deploys never replaces the backend's.
  local binding="aegis-deployer-${repo##*/}"

  kubectl create namespace "$ns" --dry-run=client -o yaml | kubectl apply -f - >&2
  kubectl label --overwrite namespace "$ns" >&2 \
    pod-security.kubernetes.io/enforce=baseline \
    pod-security.kubernetes.io/enforce-version=latest \
    pod-security.kubernetes.io/warn=restricted \
    pod-security.kubernetes.io/audit=restricted

  kubectl -n "$ns" apply -f - >&2 <<YAML
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: aegis-deployer
rules:
  # What the chart creates, plus Helm's own release records (Secrets).
  - apiGroups: [""]
    resources: [configmaps, secrets, services, persistentvolumeclaims]
    verbs: [get, list, watch, create, update, patch, delete]
  - apiGroups: ["apps"]
    resources: [deployments]
    verbs: [get, list, watch, create, update, patch, delete]
  - apiGroups: ["networking.k8s.io"]
    resources: [ingresses, networkpolicies]
    verbs: [get, list, watch, create, update, patch, delete]
  # The check of the Vault secrets before an upgrade (a Helm hook Job).
  - apiGroups: ["batch"]
    resources: [jobs]
    verbs: [get, list, watch, create, update, patch, delete]
  # Watching a rollout, the smoke test (exec into the backend) and the logs of a failed deploy.
  - apiGroups: [""]
    resources: [pods, endpoints, events]
    verbs: [get, list, watch]
  - apiGroups: [""]
    resources: [pods/log]
    verbs: [get]
  - apiGroups: [""]
    resources: [pods/exec]
    verbs: [create]
  - apiGroups: ["apps"]
    resources: [replicasets]
    verbs: [get, list, watch]
  - apiGroups: ["events.k8s.io"]
    resources: [events]
    verbs: [get, list, watch]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: $binding
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: aegis-deployer
subjects:
  # the deploy jobs of this repository's GitHub environment, signed in with GitHub's OIDC token
  - kind: User
    apiGroup: rbac.authorization.k8s.io
    name: "$user"
YAML

  # The settings file's hook (as in make-deployer.sh, which lists the names): each repository that
  # reads the settings file gets a service account that may update its settings Secret(s), by name,
  # and nothing else; the Secrets are made here, empty, never overwritten. Harmless while
  # SETTINGS_FILE isn't set.
  local settings_sa="" settings_secrets="" name names
  case "${repo##*/}" in
    aegisrite-service) settings_sa=aegis-settings settings_secrets="aegis-config aegis-kb-env aegis-core-env" ;;
    aegis-sdlc-service) settings_sa=sdlc-service-settings settings_secrets=sdlc-service-settings ;;
    aegis-sdlc-publicapi) settings_sa=sdlc-public-api-settings settings_secrets=sdlc-public-api-settings ;;
  esac
  if [ -n "$settings_sa" ]; then
    for name in $settings_secrets; do
      if ! kubectl -n "$ns" get secret "$name" > /dev/null 2>&1; then
        kubectl -n "$ns" create secret generic "$name" >&2
        kubectl -n "$ns" label secret "$name" app.kubernetes.io/managed-by=settings-file >&2
      fi
    done
    names="$(echo $settings_secrets | sed 's/ /, /g')"
    kubectl -n "$ns" apply -f - >&2 <<YAML
apiVersion: v1
kind: ServiceAccount
metadata:
  name: $settings_sa
automountServiceAccountToken: false # only the settings hook's pod mounts it
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: $settings_sa
rules:
  - apiGroups: [""]
    resources: [secrets]
    resourceNames: [$names]
    verbs: [update]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: $settings_sa
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: $settings_sa
subjects:
  - kind: ServiceAccount
    name: $settings_sa
    namespace: $ns
YAML
    echo "OK  $repo: its settings hook may update $settings_secrets in $ns (service account $settings_sa)" >&2
  fi

  # Earlier versions of this script gave the pipeline a ServiceAccount and a token (stored in GitHub as
  # KUBE_CONFIG): remove it, which revokes every token it was given. Delete that GitHub secret too.
  kubectl -n "$ns" delete secret aegis-deployer-token --ignore-not-found >&2
  kubectl -n "$ns" delete serviceaccount aegis-deployer --ignore-not-found >&2
  echo "OK  $repo: its '$env' deploys may manage namespace $ns (RoleBinding $binding)" >&2
}

# k3s accepts a repository's deploy sign-in only if its sign-in file lists that repository.
listed() {
  { cat "$AUTH_CONFIG" 2>/dev/null || sudo -n cat "$AUTH_CONFIG" 2>/dev/null; } | grep -q "'RiteProductsPlatform/$1'"
}

setup_one aegisrite dev RiteProductsPlatform/aegisrite-service
setup_one aegisrite dev RiteProductsPlatform/aegisrite-web

for repo in aegis-sdlc-publicapi aegis-sdlc-service; do
  if listed "$repo"; then
    setup_one sdlc dev "RiteProductsPlatform/$repo"
  else
    echo "SKIPPED $repo: $AUTH_CONFIG doesn't list it (or can't be read). Copy the current file from aegisrite-service" >&2
    echo "        (.github/deploy/k3s/authentication-config.yaml) over it, restart k3s, and run this script again." >&2
  fi
done

ca=$(kubectl config view --raw --minify -o jsonpath='{.clusters[0].cluster.certificate-authority-data}')
[ -n "$ca" ] || { echo "this kubeconfig has no embedded certificate-authority-data (use the cluster's admin kubeconfig, e.g. /u01/k3s/k3s.yaml)" >&2; exit 1; }
server=$(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}')

cat >&2 <<DONE

Set these as repository variables in all four repositories (Settings > Secrets and variables > Actions > Variables;
public, not secrets), as the LAST setup step:
  K8S_API_SERVER  $server   (only if it is not https://127.0.0.1:6443)
  K8S_API_CA      (the line below)
DONE
echo "$ca"
