# syntax=docker/dockerfile:1.7
# aegis-kb: one image, three commands (serve | worker | migrate). Build context: services/kb

# ---- build: resolve and install the locked dependencies into a venv --------------------------
FROM python:3.12-slim-bookworm AS build
COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /usr/local/bin/uv
# The venv lives at /app/.venv (where the runtime stage expects it) while the project is built two levels below
# the root, because uv.lock refers to the redaction library as ../../sdk/redaction.
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /build/services/kb
# Optional providers that need extra packages, for example --build-arg UV_EXTRAS="--extra local" for the in-process
# sentence-transformers embedder and reranker (it brings PyTorch: a multi-gigabyte image). Empty by default.
ARG UV_EXTRAS=""
# dependencies first: this layer is cached until pyproject.toml or uv.lock change
COPY pyproject.toml uv.lock README.md ./
# The shared redaction library (decision G3), passed in as the named build context "redaction"
# (compose: additional_contexts; CI: build-contexts). uv.lock finds it at ../../sdk/redaction,
# which from /build/services/kb is /build/sdk/redaction.
COPY --from=redaction . /build/sdk/redaction
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project $UV_EXTRAS
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable $UV_EXTRAS

# ---- runtime ---------------------------------------------------------------------------------
FROM python:3.12-slim-bookworm AS runtime
# git: the git connector shells out to read-only plumbing commands (ls-tree, cat-file).
# upgrade: Debian's security fixes published since the base image was built, so a stale base
# image doesn't fail the scan. libexpat1 was the first it caught (CVE-2025-59375, 23 Oct 2026).
# CI passes the day as APT_REFRESH, so this layer is rebuilt daily, not taken from the build cache.
ARG APT_REFRESH=""
RUN echo "Debian fixes as of ${APT_REFRESH:-this build}" \
 && apt-get update \
 && apt-get upgrade -y --no-install-recommends \
 && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd --system --gid 10001 aegis \
 && useradd --system --uid 10001 --gid aegis --home-dir /app --shell /usr/sbin/nologin aegis \
 && mkdir -p /data/objects /data/knowledge \
 && chown -R aegis:aegis /data
# The start command, which reads the container's secrets from OCI Vault when VAULT_* is set
# (sdk/vault-start/README.md) and otherwise runs aegis-kb unchanged. Passed in as the named build
# context "vaultstart" (compose: additional_contexts; CI: build-contexts). Installed into the
# image's own Python, apart from kb's locked venv; it finds aegis-kb on PATH.
COPY --from=vaultstart . /opt/vault-start
RUN pip install --no-cache-dir --disable-pip-version-check /opt/vault-start \
 && rm -rf /opt/vault-start
COPY --from=build --chown=aegis:aegis /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    AEGIS_KB_OBJECT_LOCAL_ROOT=/data/objects
WORKDIR /app
USER 10001:10001
EXPOSE 8000
# liveness only: readiness (/readyz) depends on the stores and is for the orchestrator's probe
HEALTHCHECK --interval=15s --timeout=3s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).status == 200 else 1)"
ENTRYPOINT ["aegis-vault-start", "aegis-kb"]
CMD ["serve"]
