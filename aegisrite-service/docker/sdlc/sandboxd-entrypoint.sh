#!/bin/sh
# sandboxd's entrypoint: the image map is a JSON file (docker/sdlc/sandbox-images.json, mounted read-only) rather than
# an .env value, because compose cannot carry JSON in a default. Then it hands over to sandboxd.
set -eu
SDLC_SANDBOX_IMAGES="$(cat /etc/sdlc/sandbox-images.json)"
export SDLC_SANDBOX_IMAGES
exec aegis-sdlc sandboxd
