# syntax=docker/dockerfile:1.7
FROM ghcr.io/aquasecurity/trivy:0.72.0 AS trivy
FROM python:3.12.16-slim-trixie@sha256:b18b261e1b4974b4f321451ad5251ded85abb22c2b8b262da527dda1d031ab30

RUN python -m pip install --no-cache-dir semgrep==1.190.0
COPY --from=trivy /usr/local/bin/trivy /usr/local/bin/trivy

# The sandbox has no network. Refresh the embedded databases when the CI build date changes.
ARG APT_REFRESH
RUN echo "Trivy database build date: ${APT_REFRESH:-manual}" \
 && trivy fs --cache-dir /opt/scanner/trivy --disable-telemetry --skip-version-check --no-progress --download-db-only \
 && trivy fs --cache-dir /opt/scanner/trivy --disable-telemetry --skip-version-check --no-progress --download-java-db-only \
 && chmod -R a+rX /opt/scanner
COPY scan_tools.py rules.yaml trivy.yaml /opt/scanner/

ENV SEMGREP_SEND_METRICS=off PYTHONDONTWRITEBYTECODE=1
USER 10001:10001
WORKDIR /src
