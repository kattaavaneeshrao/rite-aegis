FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PUBLIC_API_WORKERS=2

# Debian's security fixes since the base image was published (the image scan fails on a HIGH or CRITICAL one with
# a fix). CI passes the day as APT_REFRESH, so this layer is rebuilt daily rather than coming from the build cache.
ARG APT_REFRESH=""
RUN echo "Debian fixes as of ${APT_REFRESH:-this build}" \
    && apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Only what the package build needs. .dockerignore keeps tests, caches and key material out of the context.
# vault-start (a copy of aegisrite-service's sdk/vault-start) is the start command: on the server it reads the
# signing key and the Redis password from OCI Vault before the gateway starts (.github/deploy/README.md); with no
# VAULT_* setting, as under docker compose, it runs the command unchanged.
COPY pyproject.toml ./
COPY src ./src
COPY vault-start /opt/vault-start
RUN pip install --no-cache-dir --disable-pip-version-check . /opt/vault-start \
    && rm -rf /opt/vault-start \
    && useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin gateway

USER gateway

EXPOSE 8080

# ready when Redis answers (the replay store, the counters and the allow-list live there)
HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import sys, urllib.request; sys.exit(urllib.request.urlopen('http://127.0.0.1:8080/readyz', timeout=4).status != 200)"]

ENTRYPOINT ["aegis-vault-start"]
# several worker processes; the gateway logs each request itself (with its request id), so uvicorn's access log is off
CMD ["sh", "-c", "exec uvicorn sdlc_public_api.main:app --host 0.0.0.0 --port 8080 --workers \"$PUBLIC_API_WORKERS\" --no-access-log"]
