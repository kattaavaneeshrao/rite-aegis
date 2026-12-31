# syntax=docker/dockerfile:1.7
# aegis-sdlc: one image, several commands (serve | worker | beat | migrate). Build context: services/sdlc

# ---- base: Python, uv and the non-root user shared by every stage -----------------------------
FROM python:3.12-slim AS base
COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /usr/local/bin/uv
# The venv lives outside /app so the dev stage can mount the source over /app without hiding it.
ENV UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN groupadd --system --gid 10001 aegis \
 && useradd --system --uid 10001 --gid aegis --home-dir /app --shell /usr/sbin/nologin aegis
WORKDIR /app

# ---- dev: base plus the dev group (ruff, mypy, pytest); compose mounts the source over /app ----
FROM base AS dev
# the push-path tests (tests/unit/test_github_push.py) run the real git against a local bare repository
RUN apt-get update \
 && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen
USER 10001:10001

# ---- build: the locked runtime dependencies and the package, no dev tools ---------------------
FROM base AS build
COPY pyproject.toml uv.lock README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable
# The start command, which reads the container's secrets from OCI Vault when VAULT_* is set (vault-start/README.md,
# a copy of aegisrite-service's sdk/vault-start) and otherwise runs aegis-sdlc unchanged. Apart from the lock: it
# brings only the OCI SDK.
COPY vault-start /opt/vault-start
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --python /opt/venv/bin/python --no-config /opt/vault-start

# ---- runtime ----------------------------------------------------------------------------------
FROM python:3.12-slim AS runtime
# Debian's security fixes since the base image was published (the image scan fails on a HIGH or CRITICAL one with a
# fix). CI passes the day as APT_REFRESH, so this layer is rebuilt daily rather than coming from the build cache.
ARG APT_REFRESH=""
RUN echo "Debian fixes as of ${APT_REFRESH:-this build}" \
 && apt-get update \
 && apt-get upgrade -y --no-install-recommends \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd --system --gid 10001 aegis \
 && useradd --system --uid 10001 --gid aegis --home-dir /app --shell /usr/sbin/nologin aegis
COPY --from=build --chown=aegis:aegis /opt/venv /opt/venv
# On the server: builds the database and Redis URLs from the passwords vault-start read (deploy-bin/sdlc-start)
COPY --chmod=0755 deploy-bin/sdlc-start /usr/local/bin/sdlc-start
ENV PATH="/opt/venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
USER 10001:10001
EXPOSE 8000
# liveness only: /readyz depends on the database and is for the orchestrator's probe
HEALTHCHECK --interval=15s --timeout=3s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).status == 200 else 1)"
# On the server each command starts with its Vault secrets; with no VAULT_* setting (compose, CI) it is aegis-sdlc as before.
ENTRYPOINT ["aegis-vault-start", "aegis-sdlc"]
CMD ["serve"]
