# The Aegis console.
#   make install     install the exact dependencies (package-lock.json)
#   make check       typecheck, tests and a production build: what CI runs
#   make dev         the console on http://localhost:5173, calling the backend through Vite's proxy
#   make up / down   the whole stack, this console included: aegisrite-service's `make up`, which builds
#                    the console from this folder (its AEGIS_WEB_DIR)
SERVICE := ../aegisrite-service

.PHONY: install check typecheck test build dev up down logs

install:
	npm ci --no-audit --no-fund

typecheck:
	npm run typecheck

test:
	npm test

build:
	npm run build

check: typecheck test build

dev:
	npm run dev

up down logs:
	$(MAKE) -C $(SERVICE) $@
