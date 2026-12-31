{{- define "web.labels" -}}
app.kubernetes.io/name: aegis-web
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: aegis
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
aegis.rite.digital/environment: {{ .Values.environment | quote }}
{{- end }}

{{- define "web.selector" -}}
app.kubernetes.io/name: aegis-web
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}
