# syntax=docker/dockerfile:1.7
# The workspace image: holds the clone and runs the stdlib-only tool CLI. Build context: services/sdlc/images/workspace
FROM python:3.12.16-slim-trixie@sha256:b18b261e1b4974b4f321451ad5251ded85abb22c2b8b262da527dda1d031ab30
RUN apt-get update \
 && apt-get install -y --no-install-recommends git ripgrep \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd --system --gid 10001 aegis \
 && useradd --system --uid 10001 --gid aegis --no-create-home --home-dir /ws/.home --shell /usr/sbin/nologin aegis
# Docker copies these directories, with their owner, into each new empty named volume mounted over
# them, which is how the volumes come out writable by uid 10001 without any bind mount or chown.
RUN install -d -o 10001 -g 10001 /ws /ws/.home /src /deps /deps/home
COPY aegis_ws.py /usr/local/bin/aegis-ws
COPY aegis-git-askpass /usr/local/bin/aegis-git-askpass
RUN chmod 755 /usr/local/bin/aegis-ws /usr/local/bin/aegis-git-askpass
# Fixture repositories for the sandbox tests (the service refuses to use them unless told to).
COPY fixtures /tmp/fixtures
RUN mkdir /opt/fixtures \
 && for d in /tmp/fixtures/*/; do tar -C "$d" -cf "/opt/fixtures/$(basename "$d").tar" .; done \
 && rm -rf /tmp/fixtures
USER 10001:10001
WORKDIR /ws
# `init: true` on the container supplies the reaper; the container only has to stay alive.
CMD ["sleep", "infinity"]
