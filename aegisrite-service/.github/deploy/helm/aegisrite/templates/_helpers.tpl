{{/* Labels on every object; call with (dict "ctx" $ "name" "<component>"). */}}
{{- define "aegis.labels" -}}
app.kubernetes.io/name: {{ .name }}
app.kubernetes.io/instance: {{ .ctx.Release.Name }}
app.kubernetes.io/part-of: aegis
app.kubernetes.io/managed-by: {{ .ctx.Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .ctx.Chart.Name .ctx.Chart.Version }}
aegis.rite.digital/environment: {{ .ctx.Values.environment | quote }}
{{- end }}

{{- define "aegis.selector" -}}
app.kubernetes.io/name: {{ .name }}
app.kubernetes.io/instance: {{ .ctx.Release.Name }}
{{- end }}

{{/* An Aegis image: one package in GitHub's registry, tagged <component>-<commit sha>.
     Call with (dict "ctx" $ "component" "backend") or "kb". */}}
{{- define "aegis.image" -}}
{{ required "image.repository (ghcr.io/<owner>/<repo>) is required" .ctx.Values.image.repository }}:{{ .component }}-{{ required "image.tag (the commit's image tag) is required" .ctx.Values.image.tag }}
{{- end }}

{{/* Pod-level settings every pod shares. Service links are off: Kubernetes would otherwise set
     REDIS_PORT, KAFKA_PORT and the like to tcp://... addresses, which the Kafka image reads as
     its own configuration. */}}
{{- define "aegis.podCommon" -}}
enableServiceLinks: false
# No pod talks to the Kubernetes API: no service-account token in any of them.
automountServiceAccountToken: false
{{- with .Values.imagePullSecrets }}
imagePullSecrets:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end }}

{{/* A pod annotation holding a hash of the settings that pod uses, so the pod restarts when
     they change, and only then. Call with the settings it reads, e.g.
     (pick .Values.settings "kbEnv" "dbCa"). */}}
{{- define "aegis.checksum" -}}
aegis.rite.digital/settings: {{ toJson . | sha256sum | quote }}
{{- end }}

{{/* Aegis's own pods read every setting, which Vault secrets to read, and the CA. A secret changed
     in Vault is read at the next restart: `kubectl rollout restart deployment -n <namespace>`.
     With the settings file (aegis.fileSettings), "encrypted" stands for every setting in it. */}}
{{- define "aegis.appChecksum" -}}
{{ include "aegis.checksum" (pick .Values.settings "config" "vault" "dbCa" "encrypted") }}
{{- end }}

{{/* Where the settings come from (.github/deploy/SETTINGS.md):
     - GitHub's variables (the default): aegis_env.py render puts them in the values, and the chart
       makes the ConfigMaps aegis-config, aegis-kb-env and aegis-core-env from them;
     - an encrypted file on the server (settings.mode "file"): only its ciphertext is in the values;
       before every install, upgrade and rollback the hook settings-apply.yaml decrypts it in the
       cluster and writes the Secrets of the same names, which the pods read instead.
     aegis.fileSettings is "true" in the second case, empty otherwise. Call with the root context. */}}
{{- define "aegis.fileSettings" -}}
{{- if eq (.Values.settings.mode | default "") "file" }}true{{ end }}
{{- end }}

{{/* envFrom's key for aegis-config, aegis-kb-env and aegis-core-env: configMapRef or secretRef. */}}
{{- define "aegis.settingsRef" -}}
{{- if include "aegis.fileSettings" . }}secretRef{{ else }}configMapRef{{ end }}
{{- end }}

{{/* valueFrom's key for one setting of those objects: configMapKeyRef or secretKeyRef. */}}
{{- define "aegis.settingsKeyRef" -}}
{{- if include "aegis.fileSettings" . }}secretKeyRef{{ else }}configMapKeyRef{{ end }}
{{- end }}

{{/* On the pod of every component that reads OCI Vault: the only pods allowed to reach the
     instance metadata service, which signs them in as the server (network-policy.yaml). */}}
{{- define "aegis.vaultLabel" -}}
aegis.rite.digital/vault: "true"
{{- end }}

{{/* Where the secrets are (ConfigMap aegis-vault) and which ones this container reads, for its
     start command aegis-vault-start (sdk/vault-start). Call with
     (dict "secrets" "<ENV=NAME ...>" "files" "<path=NAME ...>"); either may be empty. */}}
{{- define "aegis.vaultEnv" -}}
- name: VAULT_SECRETS
  value: {{ .secrets | default "" | quote }}
- name: VAULT_FILES
  value: {{ .files | default "" | quote }}
{{- end }}

{{/* For an image without aegis-vault-start (Redis, PostgreSQL, Temporal): an init container, from
     the backend image, that writes Vault secrets into the pod's in-memory volume "vault" at
     /run/vault, owned by and readable only by the given user. Call with
     (dict "ctx" $ "files" "/run/vault/<file>=<NAME> ..." "uid" 999 "gid" 1000). */}}
{{- define "aegis.vaultInit" -}}
- name: vault
  image: {{ include "aegis.image" (dict "ctx" .ctx "component" "backend") }}
  imagePullPolicy: {{ .ctx.Values.image.pullPolicy }}
  # no command after it: it writes the files and stops
  command: ["aegis-vault-start"]
  envFrom:
    - configMapRef:
        name: aegis-vault
  env:
    - name: VAULT_FILES
      value: {{ .files | quote }}
  securityContext:
    runAsNonRoot: true
    runAsUser: {{ .uid }}
    runAsGroup: {{ .gid }}
    {{- include "aegis.containerSecurity" .ctx | nindent 4 }}
  resources:
    requests: { cpu: 50m, memory: 64Mi }
    limits: { cpu: 500m, memory: 256Mi }
  volumeMounts:
    - name: vault
      mountPath: /run/vault
{{- end }}

{{/* The in-memory volume Vault secrets are written to: never on the server's disk, gone when the
     pod stops. */}}
{{- define "aegis.vaultVolume" -}}
- name: {{ . }}
  emptyDir:
    medium: Memory
    sizeLimit: 1Mi
{{- end }}

{{/* Aegis's images run as user 10001 (backend/Dockerfile, services/kb/Dockerfile). */}}
{{- define "aegis.podSecurity" -}}
runAsNonRoot: true
runAsUser: 10001
runAsGroup: 10001
fsGroup: 10001
seccompProfile:
  type: RuntimeDefault
{{- end }}

{{/* A third-party image's own user, with the same restrictions. Call with (dict "uid" 1000 "gid" 1000). */}}
{{- define "aegis.podSecurityAs" -}}
runAsNonRoot: true
runAsUser: {{ .uid }}
runAsGroup: {{ .gid }}
fsGroup: {{ .gid }}
seccompProfile:
  type: RuntimeDefault
{{- end }}

{{- define "aegis.containerSecurity" -}}
allowPrivilegeEscalation: false
capabilities:
  drop: ["ALL"]
{{- end }}

{{/* The settings (from GitHub or the settings file), as environment variables (pydantic reads them,
     as on Docker), and where the secrets are. The secrets themselves: see aegis.backendVault. */}}
{{- define "aegis.envFrom" -}}
envFrom:
  - {{ include "aegis.settingsRef" . }}:
      name: aegis-config
  - configMapRef:
      name: aegis-vault
{{- end }}

{{/* What a backend-image container reads from Vault when it starts: its passwords and tokens into
     its environment, and, with keys, action-signing.pem and integrations.key into /run/secrets/aegis
     (ACTION_SIGNING_KEY_FILE, INTEGRATION_KEYS_FILE). Call with (dict "ctx" $ "keys" true). */}}
{{- define "aegis.backendVault" -}}
env:
  {{- include "aegis.vaultEnv" (dict "secrets" .ctx.Values.settings.vault.backend "files" (ternary .ctx.Values.settings.vault.keyFiles "" .keys)) | nindent 2 }}
{{- end }}

{{/* The keys' in-memory volume at /run/secrets/aegis, written by the container's own start
     command, and the database's CA (if any) at /run/secrets/db. */}}
{{- define "aegis.keyMounts" -}}
- name: keys
  mountPath: /run/secrets/aegis
- name: db-ca
  mountPath: /run/secrets/db
  readOnly: true
{{- end }}

{{- define "aegis.keyVolumes" -}}
{{ include "aegis.vaultVolume" "keys" }}
- name: db-ca
  configMap:
    name: aegis-db-ca
    defaultMode: 0444
{{- end }}

{{- define "aegis.scriptsVolume" -}}
- name: scripts
  configMap:
    name: aegis-scripts
    defaultMode: 0555
{{- end }}

{{/* Waits until a URL answers, as depends_on does in docker-compose.yml. Call with
     (dict "ctx" $ "name" "wait-for-backend" "image" <image> "url" "http://backend:8000/health"). */}}
{{- define "aegis.waitFor" -}}
- name: {{ .name }}
  image: {{ .image }}
  imagePullPolicy: {{ .ctx.Values.image.pullPolicy }}
  command: ["python", "/scripts/wait_for.py", {{ .url | quote }}]
  securityContext:
    {{- include "aegis.containerSecurity" .ctx | nindent 4 }}
  resources:
    requests: { cpu: 10m, memory: 32Mi }
    limits: { cpu: 100m, memory: 64Mi }
  volumeMounts:
    - name: scripts
      mountPath: /scripts
{{- end }}

{{/* Waits for the backend, which applies the migrations. */}}
{{- define "aegis.waitForBackend" -}}
{{ include "aegis.waitFor" (dict "ctx" . "name" "wait-for-backend" "image" (include "aegis.image" (dict "ctx" . "component" "backend")) "url" "http://backend:8000/health") }}
{{- end }}

{{/* A volume that keeps its data across deploys and uninstalls, and can grow later.
     Call with (dict "ctx" $ "name" "kafka-data" "component" "kafka" "size" "10Gi"). */}}
{{- define "aegis.pvc" -}}
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: {{ .name }}
  labels:
    {{- include "aegis.labels" (dict "ctx" .ctx "name" .component) | nindent 4 }}
  annotations:
    helm.sh/resource-policy: keep
spec:
  accessModes: [{{ .accessMode | default "ReadWriteOnce" | quote }}]
  {{- with .ctx.Values.storageClass }}
  storageClassName: {{ . | quote }}
  {{- end }}
  resources:
    requests:
      storage: {{ .size }}
{{- end }}
