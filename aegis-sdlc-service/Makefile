.DEFAULT_GOAL := help
# Run from services/sdlc. The *-docker targets need only Docker; the others need Python 3.12 and uv.
COMPOSE := docker compose -f docker-compose.test.yml
SANDBOX := docker compose -f docker-compose.sandbox-test.yml

help: ## list the targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-14s %s\n", $$1, $$2}'

install: ## install dependencies (Python 3.12, uv)
	uv sync --python 3.12

lint: ## ruff check and format check
	uv run ruff check src tests images/workspace && uv run ruff format --check src tests images/workspace

typecheck: ## strict mypy
	uv run mypy --strict src tests

test: ## unit and integration tests (needs the SDLC_* settings and a PostgreSQL)
	uv run pytest --cov

test-docker: ## lint, type-check and the whole suite in Docker (PostgreSQL and Redis from compose)
	$(COMPOSE) run --rm test

lint-docker: ## ruff and strict mypy in Docker, no databases
	$(COMPOSE) run --rm --no-deps test sh -c "ruff check src tests images/workspace && ruff format --check src tests images/workspace && mypy --strict src tests"

lock-docker: ## refresh uv.lock in Docker
	$(COMPOSE) run --rm --no-deps -u root test uv lock

test-sandbox-docker: ## the docker-marked sandbox tests (mounts the Docker socket; needs the internet)
	$(SANDBOX) run --rm sandbox-test

clean-docker: ## stop and remove the compose containers and volumes
	$(COMPOSE) down -v
	$(SANDBOX) down -v

.PHONY: help install lint typecheck test test-docker lint-docker lock-docker test-sandbox-docker clean-docker
