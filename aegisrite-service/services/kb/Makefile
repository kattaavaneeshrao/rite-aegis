.DEFAULT_GOAL := help
# Run from services/kb (or from the repository root as `make kb-<target>`).
KB := .
COMPOSE := docker compose -f ../../docker/kb/docker-compose.yml --env-file ../../docker/kb/.env

help: ## list the targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-14s %s\n", $$1, $$2}'

install: ## install dependencies (Python 3.12, uv)
	cd $(KB) && uv sync --python 3.12

lint: ## ruff + strict mypy
	cd $(KB) && uv run ruff check src tests && uv run ruff format --check src tests && uv run mypy

test: ## fast loop: unit and contract tests, no Docker needed
	cd $(KB) && uv run pytest -m "not integration" --cov

test-all: ## everything, including integration tests (Testcontainers: PostgreSQL, pgvector, Qdrant, Elasticsearch, OpenSearch, MinIO)
	cd $(KB) && uv run pytest --cov

contracts: ## regenerate schemas/ (OpenAPI + record JSON Schemas) from the code
	cd $(KB) && uv run aegis-kb export-contracts --out ../../schemas

contracts-check: ## fail if schemas/ is out of date (CI)
	cd $(KB) && uv run aegis-kb export-contracts --out ../../schemas --check

audit: ## known-vulnerability scan of the locked dependencies
	cd $(KB) && uv export --no-dev --no-hashes -o /tmp/aegis-kb-reqs.txt >/dev/null && uv run pip-audit -r /tmp/aegis-kb-reqs.txt

up: ## start the whole stack in Docker (needs docker/kb/.env)
	$(COMPOSE) up -d --build

down: ## stop the stack (keeps volumes)
	$(COMPOSE) down

load-pack: ## load the RiteSync pack and evaluate it:  make load-pack PRODUCT=<uuid>
	$(COMPOSE) exec api aegis-kb load-pack /packs/ritesync --product-id $(PRODUCT) --eval

calibrate: ## measure the relevance bar:  make calibrate PRODUCT=<uuid>
	$(COMPOSE) exec api aegis-kb calibrate /packs/ritesync/golden/questions.jsonl --product-id $(PRODUCT)

smoke: ## live smoke test:  make smoke PRODUCT=<uuid> SECRET=<AEGIS_KB_JWT_SECRET>
	cd $(KB) && uv run python ../../scripts/smoke.py --product-id $(PRODUCT) --secret $(SECRET)

.PHONY: help install lint test test-all contracts contracts-check audit up down calibrate load-pack smoke
