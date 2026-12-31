# syntax=docker/dockerfile:1.7
# The browser run image: Node and npm for the app under preview, Python with Playwright and headless Chromium for
# `sdlc-screenshot`. The tester runs it like any run image (no network; HOME=/tmp; read-only root). Map it in
# SDLC_SANDBOX_IMAGES, for example "browser": "sdlc-browser:local", and name that key in `repo set-preview --image`.
# Build context: images/browser. Pin the base image by digest where the other run images are pinned.
FROM node:22-bookworm-slim
ARG PLAYWRIGHT_VERSION=1.49.1
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-pip \
 && pip3 install --no-cache-dir --break-system-packages "playwright==${PLAYWRIGHT_VERSION}" \
 && python3 -m playwright install --with-deps chromium \
 && rm -rf /var/lib/apt/lists/* /root/.cache \
 && chmod -R a+rX /ms-playwright
# the same writable directories, owned by the sandbox user, as the workspace image: Docker copies them into each
# new empty volume mounted over them
RUN install -d -o 10001 -g 10001 /src /deps /deps/home
COPY sdlc_screenshot.py /usr/local/bin/sdlc-screenshot
RUN chmod 755 /usr/local/bin/sdlc-screenshot
USER 10001:10001
WORKDIR /src
