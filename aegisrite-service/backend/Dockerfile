# Aegis backend: FastAPI on Python 3.12, using PostgreSQL. The same image runs the API, the
# worker and the signals service (decision G1).
#
# Built from the repository root (docker-compose.yml sets the context), because it also
# installs the connector SDK and the Loki connector, and carries the knowledge-base packs whose
# fault catalog defines the rules (decision G5). Dockerfile.dockerignore keeps the context small.
FROM python:3.12.7-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Debian's security fixes published since the base image was built (as services/kb/Dockerfile does),
# so a stale base image doesn't fail the image scan: it found 67 fixed HIGH/CRITICAL ones in Dec 2026
# (OpenSSL, GnuTLS, glibc, perl, ...), after libexpat1 (CVE-2025-59375) in Oct. CI passes the day as
# APT_REFRESH, so this layer is rebuilt daily rather than coming from the build cache for ever.
ARG APT_REFRESH=""
RUN echo "Debian fixes as of ${APT_REFRESH:-this build}" \
 && apt-get update \
 && apt-get upgrade -y --no-install-recommends \
 && rm -rf /var/lib/apt/lists/*

COPY backend/requirements.txt .
RUN pip install -r requirements.txt

# The connector SDK and the Loki connector, which the signals service runs, and the shared
# redaction library (decision G3) that cleans lines before Kafka and prompts before the model.
COPY sdk/connector /opt/aegis/sdk-connector
COPY sdk/redaction /opt/aegis/redaction
COPY connectors/loki-tail /opt/aegis/connector-loki
# The start command, which reads the container's secrets from OCI Vault when VAULT_* is set
# (sdk/vault-start/README.md) and otherwise runs the command unchanged.
COPY sdk/vault-start /opt/aegis/vault-start
RUN pip install /opt/aegis/sdk-connector /opt/aegis/redaction /opt/aegis/connector-loki /opt/aegis/vault-start

# Product packs with the knowledge-base fault catalog; the pack sync reads rules from here.
COPY packs /packs

COPY backend/ .

# COPY keeps each file's mode from the build machine. Unpacked as root under a strict umask (077 or 027),
# the code is root-only and the aegis user below cannot read it ("Permission denied: 'pyproject.toml'"),
# so make the code and packs readable by everyone whatever the build machine's umask was.
# /var/lib/aegis-signals holds the signals service's Loki cursors; its volume takes this
# directory's owner, so the service can write there without running as root.
RUN chmod -R a+rX /app /packs \
 && useradd --create-home --uid 10001 aegis \
 && mkdir -p /var/lib/aegis-signals \
 && chown aegis:aegis /var/lib/aegis-signals
USER aegis

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=5s --start-period=20s --retries=5 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health', timeout=3)"

# Bring the database schema up to date, add the first Admin from .env if there is no active
# Admin (story A-02), then serve the API. Packs load only when an Admin imports one (story A-03).
# The worker and signals use the same image with their own command (docker-compose.yml); every
# command runs through aegis-vault-start, so on the server each one starts with its Vault secrets.
ENTRYPOINT ["aegis-vault-start"]
CMD ["sh", "-c", "alembic upgrade head && python -m app.cli first-admin && exec uvicorn app.main:app --host 0.0.0.0 --port 8000"]
