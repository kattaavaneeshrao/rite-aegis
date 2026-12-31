#!/usr/bin/env bash
# Creates one environment's namespace and lets that GitHub environment's deploy jobs, of one
# repository, manage it, and nothing else. Run it as a cluster admin, on the Kubernetes server, once
# per repository that deploys into the namespace. On dev, Aegis is the namespace aegisrite, shared by
# the backend (aegisrite-service) and the console (aegisrite-web); the SDLC repositories have the
# namespace sdlc:
#
#   bash .github/deploy/scripts/make-deployer.sh aegisrite dev
#   REPO=RiteProductsPlatform/aegisrite-web bash .github/deploy/scripts/make-deployer.sh aegisrite dev
#   REPO=RiteProductsPlatform/aegis-sdlc-publicapi bash .github/deploy/scripts/make-deployer.sh sdlc dev
#   REPO=RiteProductsPlatform/aegis-sdlc-service bash .github/deploy/scripts/make-deployer.sh sdlc dev
#
# The repository must also be listed in .github/deploy/k3s/authentication-config.yaml.
#
# There is no stored login and nothing to renew: a deploy job signs in with GitHub's own short-lived
# identity token (OIDC), which k3s trusts for this repository's dev and sit environments only
# (.github/deploy/k3s/authentication-config.yaml, installed with k3s). Its user is
# github:<repository>:<environment>, and this script binds that user to a Role in the namespace.
# It prints the two repository variables the deploy needs (the API server's address and CA, both
# public); set them once.
#
# What the Role allows: what the Helm chart creates inside its own namespace, and nothing else: no
# other namespace, no cluster-wide objects, no nodes. So dev's deploys can't touch sit, and neither
# can take over the cluster:
# - The namespace enforces the "baseline" Pod Security Standard (and warns about "restricted"):
#   a Deployment it creates can't ask for privileged containers, host paths, the host network or
#   PIDs, so it can't reach the node. The Role has no rights on namespaces, so it can't remove the
#   label.
# - To stop one repository's deploys at once: `kubectl -n <ns> delete rolebinding aegis-deployer-<repo name>`.
set -euo pipefail

ns="${1:?usage: [REPO=owner/name] make-deployer.sh <namespace> <github environment>   e.g. aegisrite dev}"
env="${2:?usage: [REPO=owner/name] make-deployer.sh <namespace> <github environment>   e.g. aegisrite dev}"
repo="${REPO:-RiteProductsPlatform/aegisrite-service}"
user="github:$repo:$env"
# One RoleBinding per repository, so binding the console's deploys never replaces the backend's.
binding="aegis-deployer-${repo##*/}"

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

# The settings file's hook (SETTINGS.md, "The settings file"): each repository that reads the
# environment's settings file decrypts its own [section] in a Helm hook and writes its settings
# Secret(s). That hook's service account may update those Secrets, by name, and do nothing else: no
# reading, no other Secret, no other object. Kubernetes can't limit `create` to names, so the Secrets
# are made here, empty, and never overwritten. Harmless while SETTINGS_FILE isn't set.
#   aegisrite-service     aegis-settings            aegis-config aegis-kb-env aegis-core-env
#   aegis-sdlc-service    sdlc-service-settings     sdlc-service-settings
#   aegis-sdlc-publicapi  sdlc-public-api-settings  sdlc-public-api-settings
#   aegisrite-web         (none: it has no application settings)
settings_sa="" settings_secrets=""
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
fi

# Earlier versions of this script gave the pipeline a ServiceAccount and a token (stored in GitHub as
# KUBE_CONFIG): remove it, which revokes every token it was given. Delete that GitHub secret too.
kubectl -n "$ns" delete secret aegis-deployer-token --ignore-not-found >&2
kubectl -n "$ns" delete serviceaccount aegis-deployer --ignore-not-found >&2

ca=$(kubectl config view --raw --minify -o jsonpath='{.clusters[0].cluster.certificate-authority-data}')
[ -n "$ca" ] || { echo "this kubeconfig has no embedded certificate-authority-data (use the cluster's admin kubeconfig, e.g. /etc/rancher/k3s/k3s.yaml)" >&2; exit 1; }
server=$(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}')

cat >&2 <<DONE
Namespace $ns: the deploy jobs of $repo in GitHub environment '$env' ($user) may manage it (RoleBinding $binding).
Set these variables once in that repository (Settings > Secrets and variables > Actions > Variables; public, not secrets):
  K8S_API_SERVER  $server
  K8S_API_CA      (the line below)
DONE
echo "$ca"
