{{/* Labels on every object; call with (dict "ctx" $ "name" "<component>"). */}}
{{- define "sdlc.labels" -}}
app.kubernetes.io/name: {{ .name }}
app.kubernetes.io/instance: {{ .ctx.Release.Name }}
app.kubernetes.io/part-of: sdlc
app.kubernetes.io/managed-by: {{ .ctx.Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .ctx.Chart.Name .ctx.Chart.Version }}
sdlc.rite.digital/environment: {{ .ctx.Values.environment | quote }}
{{- end }}

{{- define "sdlc.selector" -}}
app.kubernetes.io/name: {{ .name }}
app.kubernetes.io/instance: {{ .ctx.Release.Name }}
{{- end }}

{{/* The service image (API, worker, beat, migrations, sandboxd): one package, tag service-<sha>. */}}
{{- define "sdlc.image" -}}
{{ required "image.repository (ghcr.io/<owner>/<repo>) is required" .Values.image.repository }}:service-{{ required "image.tag (the commit's image tag) is required" .Values.image.tag }}
{{- end }}

{{- define "sdlc.podCommon" -}}
enableServiceLinks: false
automountServiceAccountToken: false
{{- with .Values.imagePullSecrets }}
imagePullSecrets:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end }}

{{- define "sdlc.podSecurity" -}}
runAsNonRoot: true
runAsUser: 10001
runAsGroup: 10001
fsGroup: 10001
seccompProfile:
  type: RuntimeDefault
{{- end }}

{{- define "sdlc.containerSecurity" -}}
allowPrivilegeEscalation: false
capabilities:
  drop: ["ALL"]
{{- end }}

{{- define "sdlc.vaultVolume" -}}
- name: {{ . }}
  emptyDir:
    medium: Memory
    sizeLimit: 1Mi
{{- end }}

{{/* A hash of what the pods read, so they restart when it changes. A secret changed in Vault is read
     at the next restart: `kubectl -n <ns> rollout restart deployment`. */}}
{{- define "sdlc.checksum" -}}
sdlc.rite.digital/settings: {{ toJson (pick .Values "settings" "database" "githubApp" "vault" "sandbox") | sha256sum | quote }}
{{- end }}

{{/* Where the secrets are. Inline (not a ConfigMap): the migrations run as a Helm hook, before this
     release's objects exist. */}}
{{- define "sdlc.vaultWhere" -}}
- { name: OCI_VAULT_OCID, value: {{ required "vault.ocid (the GitHub environment's OCI_VAULT_OCID) is required" .Values.vault.ocid | quote }} }
- { name: OCI_SECRET_PREFIX, value: {{ .Values.vault.prefix | default "" | quote }} }
- { name: OCI_REGION, value: {{ .Values.vault.region | default "" | quote }} }
{{- end }}

{{/* Everything an aegis-sdlc command needs: its settings, where the database and sandboxd are, and
     which secrets vault-start reads before it starts (into the environment: the passwords and the
     sandbox token; into the pod's memory: the signing key and the GitHub App's key). */}}
{{- define "sdlc.appEnv" -}}
{{- $v := .Values.vault }}
{{- if not .Values.settings }}
{{- fail "settings are missing: pass the values file from .github/deploy/scripts/sdlc_settings.py (render, or render --sample for a local try)" }}
{{- end }}
{{- range $key, $value := .Values.settings }}
{{- if not (hasPrefix "SDLC_" $key) }}
{{- fail (printf "settings: %s is not an SDLC-Service setting (SDLC_*)" $key) }}
{{- end }}
- { name: {{ $key }}, value: {{ $value | toString | quote }} }
{{- end }}
{{ include "sdlc.vaultWhere" . }}
- { name: DB_HOST, value: {{ required "database.host (SDLC_DB_HOST) is required" .Values.database.host | quote }} }
- { name: DB_PORT, value: {{ .Values.database.port | toString | quote }} }
- { name: DB_NAME, value: {{ required "database.name (SDLC_DB_NAME) is required" .Values.database.name | quote }} }
- { name: DB_USER, value: {{ required "database.user (SDLC_DB_USER) is required" .Values.database.user | quote }} }
- { name: DB_SSLMODE, value: {{ .Values.database.sslmode | quote }} }
- { name: SDLC_SIGNING_KEY_FILE, value: /run/secrets/sdlc/signing-key.pem }
- { name: SDLC_SANDBOX_URL, value: {{ .Values.sandbox.url | quote }} }
- { name: SDLC_CONSOLE_ENABLED, value: "false" }
{{- if .Values.githubApp.enabled }}
- { name: SDLC_GITHUB_APP_PRIVATE_KEY_FILE, value: /run/secrets/sdlc/github-app.pem }
{{- end }}
- name: VAULT_SECRETS
  value: {{ printf "DB_PASSWORD=%s REDIS_PASSWORD=%s SDLC_SANDBOX_TOKEN=%s%s" $v.dbPassword $v.redisPassword $v.sandboxToken (ternary (printf " SDLC_GITHUB_WEBHOOK_SECRET=%s" $v.githubWebhookSecret) "" .Values.githubApp.enabled) | quote }}
- name: VAULT_FILES
  value: {{ printf "/run/secrets/sdlc/signing-key.pem=%s%s" $v.signingKey (ternary (printf " /run/secrets/sdlc/github-app.pem=%s" $v.githubAppKey) "" .Values.githubApp.enabled) | quote }}
{{- end }}

{{/* The container's command: vault-start reads the secrets, then sdlc-start (in the image,
     deploy-bin/sdlc-start) builds the database and Redis URLs from the passwords, drops the passwords
     and runs `aegis-sdlc <args>`. */}}
{{- define "sdlc.command" -}}
command: ["aegis-vault-start", "sdlc-start"]
args:
{{- range . }}
  - {{ . | quote }}
{{- end }}
{{- end }}

{{- define "sdlc.keyMounts" -}}
- name: keys
  mountPath: /run/secrets/sdlc
{{- end }}
