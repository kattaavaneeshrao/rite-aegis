{{/* Labels on every object; call with (dict "ctx" $ "name" "<component>"). */}}
{{- define "gw.labels" -}}
app.kubernetes.io/name: {{ .name }}
app.kubernetes.io/instance: {{ .ctx.Release.Name }}
app.kubernetes.io/part-of: sdlc
app.kubernetes.io/managed-by: {{ .ctx.Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .ctx.Chart.Name .ctx.Chart.Version }}
sdlc.rite.digital/environment: {{ .ctx.Values.environment | quote }}
{{- end }}

{{- define "gw.selector" -}}
app.kubernetes.io/name: {{ .name }}
app.kubernetes.io/instance: {{ .ctx.Release.Name }}
{{- end }}

{{- define "gw.image" -}}
{{ required "image.repository (ghcr.io/<owner>/aegis-sdlc-publicapi) is required" .Values.image.repository }}:{{ required "image.tag (the commit's image tag) is required" .Values.image.tag }}
{{- end }}

{{/* Pod-level settings every pod shares: no service links (Kubernetes would set REDIS_PORT and the
     like), no service-account token (no pod talks to the Kubernetes API), the registry login. */}}
{{- define "gw.podCommon" -}}
enableServiceLinks: false
automountServiceAccountToken: false
{{- with .Values.imagePullSecrets }}
imagePullSecrets:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end }}

{{- define "gw.containerSecurity" -}}
allowPrivilegeEscalation: false
capabilities:
  drop: ["ALL"]
{{- end }}

{{/* Where the secrets are, inline: the Vault check runs as a Helm hook, before this release's
     ConfigMaps exist. */}}
{{- define "gw.vaultEnv" -}}
- { name: OCI_VAULT_OCID, value: {{ required "vault.ocid (the GitHub environment's OCI_VAULT_OCID) is required" .Values.vault.ocid | quote }} }
- { name: OCI_SECRET_PREFIX, value: {{ .Values.vault.prefix | default "" | quote }} }
- { name: OCI_REGION, value: {{ .Values.vault.region | default "" | quote }} }
{{- end }}

{{/* The in-memory volume Vault secrets are written to: never on the server's disk, gone when the
     pod stops. */}}
{{- define "gw.vaultVolume" -}}
- name: {{ . }}
  emptyDir:
    medium: Memory
    sizeLimit: 1Mi
{{- end }}

{{/* A pod annotation holding a hash of what the pod reads, so it restarts when that changes. A
     secret changed in Vault is read at the next restart: `kubectl -n <ns> rollout restart deployment`. */}}
{{- define "gw.checksum" -}}
sdlc.rite.digital/settings: {{ toJson . | sha256sum | quote }}
{{- end }}
