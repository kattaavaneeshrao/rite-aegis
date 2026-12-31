# Supervisor Lab in a container: the service's runtime image plus Streamlit (a local test tool, not part of the service).
# Build after the service image, from the repository root:
#   docker build -f tools/supervisor_lab/Dockerfile --build-arg BASE_IMAGE=sdlc-e2e-service:e2e -t sdlc-e2e-supervisor-lab:e2e .
ARG BASE_IMAGE=sdlc-e2e-service:e2e
FROM ${BASE_IMAGE}
USER root
COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /usr/local/bin/uv
COPY tools/supervisor_lab/requirements.txt /tmp/lab-requirements.txt
# Streamlit and what it pulls in: releases at least two weeks old when the lab was added
RUN uv pip install --python /opt/venv/bin/python --exclude-newer 2026-11-09 -r /tmp/lab-requirements.txt
COPY --chown=10001:10001 tools/supervisor_lab /app/tools/supervisor_lab
USER 10001:10001
WORKDIR /app
EXPOSE 8501
ENTRYPOINT ["streamlit", "run", "/app/tools/supervisor_lab/app.py", "--server.address=0.0.0.0", "--server.port=8501", "--server.headless=true", "--browser.gatherUsageStats=false"]
