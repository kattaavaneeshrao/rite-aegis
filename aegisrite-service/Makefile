# Run Aegis on Docker locally. Every setting comes from .env at the repository root
# (copy .env.example to .env first). Backend development commands live in backend/Makefile.
#
#   make up                     build and start every container, the console (from ../aegisrite-web)
#                               included; creates any missing key in .secrets/ first, and the
#                               backend applies database migrations as it starts. Waits until
#                               all are healthy, then shows the database schema version
#   make up PROFILE=tools       also start Core's UI and kafka-ui
#   make db-init                prepare an EXTERNAL PostgreSQL for Aegis (databases and roles); see docs/external-database.md
#   make ps                     container status and the database schema version
#   make keys                   create any missing key in .secrets/ (make up does it too)
#   make set-mode PRODUCT=RITESYNC ENV=DEV MODE=supervised REASON="..." [BY=you@rite.digital]
#                               set an environment's mode (the console's environment setup does too)
#   make register-product PRODUCT=OTHERAPP NAME="Other App" [BY=you@rite.digital]
#                               register an application to monitor (decision G37) with an empty
#                               action allow-list; safe to repeat. The console does it too.
#                               Then follow docs/runbooks/adding-an-application.md
#   make policy-test            decision-gate tests, including the generated matrix, at 100%
#                               policy coverage (runs inside the opa container)
#   make killswitch ON=true REASON="..." [BY=you@rite.digital]
#                               break-glass kill switch, audited; the console has the button
#   make import-pack PRODUCT=RITESYNC REASON="..." [BY=you@rite.digital]
#                               import the application's pack file (backend/packs/<product>/<PRODUCT>.aegis-pack.json)
#                               into its rules and actions, audited; the console's Catalog does the same
#   make export-pack PRODUCT=RITESYNC
#                               write that file from the pack's sources (runs from backend/ with its venv)
#   make kb-load PRODUCT=RITESYNC [EVAL=1]
#                               index a product's fault catalog and runbooks in the knowledge base
#                               (after make up; EVAL=1 runs the pack's golden questions too)
#   make eval-detection PRODUCT=RITESYNC [OUT=file]
#                               score the Detect agent on the pack's labelled set (AC3); fails
#                               below 90% precision or on a missed known fault (in the worker)
#   make eval-planning PRODUCT=RITESYNC [OFFLINE=1] [OUT=file]
#                               score Planning's call on the pack's 12 labelled cases (Aegis v2 B4);
#                               an OpenAI-compatible model from EVAL_LLM_BASE_URL, EVAL_LLM_MODEL and
#                               EVAL_LLM_API_KEY, else the model linked to the Planning agent
#   make eval-oversight PRODUCT=RITESYNC [OFFLINE=1] [OUT=file]
#                               score Oversight's review on the pack's 10 decisions, 3 of them bad (Aegis
#                               v2 B7); fails unless all 3 bad ones are flagged concern or serious with at
#                               most 1 false alarm; EVAL_LLM_BASE_URL, EVAL_LLM_MODEL, EVAL_LLM_API_KEY as
#                               for eval-planning, else the model linked to the Oversight agent
#   make eval-diagnose PRODUCT=RITESYNC [OFFLINE=1] [OUT=file]   (eval-solution is an alias)
#                               score the solution step on the pack's labelled set (story 25); fails
#                               below 90% plan match, on an invented citation or too few citations
#                               (in the worker; OFFLINE=1: knowledge from the pack's files only;
#                               EVAL_LLM_BASE_URL=... EVAL_LLM_MODEL=... [EVAL_LLM_API_KEY=...]
#                               runs it live on an OpenAI-compatible endpoint, e.g. Qwen)
#   make export-solution-feedback PRODUCT=RITESYNC
#                               people's Accept/Edit/Reject on solutions as evaluation cases, to
#                               packs/<product>/eval/solution-feedback.jsonl (story 26)
#   make export-missed PRODUCT=RITESYNC [ALL=1]
#                               reviewed dismissals that should have been incidents, as evaluation
#                               cases, to packs/<product>/eval/detection-missed.jsonl (ALL=1 adds the correct ones)
#   make shadow-report [DAYS=7] [PRODUCT=RITESYNC]
#                               the Detect agent's decisions against the fallback's (story 17),
#                               to project-docs/p3-incident-to-solution/eval/shadow-latest.md
#   make llm-check              one small call through the LLM gateway to the configured model
#                               (in the worker, which calls it); exits 1 when it is unavailable
#   make logs | down | reset
#
# The local log stack, optional (docs/observability.md); Aegis usually reads an application's logs from the server's Loki:
#   make obs-up | obs-down      Loki, Alloy, Prometheus, Tempo and Grafana
#
# The SDLC service:
#   make sdlc-up | sdlc-gateway-up | sdlc-down | sdlc-logs
#                               start (direct wiring, development only | behind the Public API gateway) / stop / follow the logs
#                               of the SDLC service (compose profile `sdlc`, docker/README.md);
#                               set SDLC_DB_PASSWORD, SDLC_SANDBOX_TOKEN and SDLC_REDIS_PASSWORD in .env first; Docker is reached through sdlc-docker-proxy

# Only the Docker targets need the .env file (the service targets below do not).
DOCKER_GOALS := db-init up seed-people down ps logs reset config policy-test killswitch keys signing-key set-mode import-pack llm-check kb-load eval-detection eval-diagnose eval-solution eval-planning eval-oversight export-missed export-solution-feedback shadow-report sdlc-up sdlc-gateway-up sdlc-down sdlc-logs
ifneq ($(filter $(DOCKER_GOALS),$(MAKECMDGOALS)),)
ifeq ($(wildcard .env),)
$(error No .env file at the repository root. Copy .env.example to .env and adjust it)
endif
endif

# STACK prefixes the Docker project names (aegis, aegis-observability) and so their volumes: empty by default;
# `make up STACK=trial-` runs a separate, empty copy (stop the other one first: container names are fixed).
STACK ?=
# Which PostgreSQL: the built-in `database` container (profile internal-db) when POSTGRES_HOST in .env is "database", as it
# is by default (also for an .env from before the profile existed); an external server otherwise (docs/external-database.md).
# Needs Docker Compose 2.20 or newer (depends_on `required: false`).
ENV_POSTGRES_HOST := $(shell sed -n 's/^POSTGRES_HOST=//p' .env 2>/dev/null | tail -n1 | tr -d '\r ')
ENV_KB_VECTOR_BACKEND := $(shell sed -n 's/^KB_VECTOR_BACKEND=//p' .env 2>/dev/null | tail -n1 | tr -d '\r ')
# The Qdrant container is the knowledge base's store unless KB_VECTOR_BACKEND names another (pgvector: no extra container).
DB_PROFILE = $(if $(filter database,$(ENV_POSTGRES_HOST)),--profile internal-db) $(if $(filter-out pgvector elasticsearch opensearch memory,$(ENV_KB_VECTOR_BACKEND)),--profile qdrant)
COMPOSE = docker compose -p $(STACK)aegis --env-file .env -f docker/docker-compose.yml $(DB_PROFILE) $(if $(PROFILE),--profile $(PROFILE))

# An external PostgreSQL and the built-in container together would leave two databases and one of them unused: refuse.
ifneq ($(filter up,$(MAKECMDGOALS)),)
ifneq ($(filter-out database,$(ENV_POSTGRES_HOST)),)
ifneq ($(findstring internal-db,$(shell sed -n 's/^COMPOSE_PROFILES=//p' .env 2>/dev/null | tail -n1)$(COMPOSE_PROFILES)),)
$(error POSTGRES_HOST is $(ENV_POSTGRES_HOST) (an external PostgreSQL) but COMPOSE_PROFILES still lists internal-db: remove it from .env and your shell, see docs/external-database.md)
endif
endif
endif

# Aegis monitors many applications (decision G37): a command about one names it, PRODUCT=RITESYNC.
# Its pack directory is the key in lower case.
need-product = $(if $(PRODUCT),,$(error Name the application, e.g. make $@ PRODUCT=RITESYNC))
PACK = $(shell echo $(PRODUCT) | tr '[:upper:]' '[:lower:]')

.PHONY: db-init up down ps logs reset config policy-test killswitch keys signing-key set-mode register-product import-pack export-pack llm-check kb-load eval-detection eval-diagnose eval-solution eval-planning eval-oversight export-missed export-solution-feedback shadow-report

# If a container fails to become healthy (a failed migration stops the backend), show the
# backend's recent log and fail. Containers of services the compose file no longer has (the old
# aegis-frontend) are removed. The first run downloads the embedding model, so it may wait up
# to WAIT seconds (default 30 minutes); later runs are healthy within a minute or two.
up:
	@mkdir -p .secrets/db
	$(COMPOSE) up --build -d --wait --wait-timeout $(or $(WAIT),1800) --remove-orphans || ($(COMPOSE) logs --tail 50 backend && exit 1)
	@echo Database schema version:
	$(COMPOSE) exec -T backend alembic current

down:
	$(COMPOSE) down

# The schema version needs the backend running; if it isn't, that line's error is ignored.
ps:
	$(COMPOSE) ps
	@echo Database schema version:
	-$(COMPOSE) exec -T backend alembic current

logs:
	$(COMPOSE) logs -f

# Stop and delete all data, including the database.
reset:
	$(COMPOSE) down -v

# Prepare an EXTERNAL PostgreSQL (docs/external-database.md): the databases, aegis_kb and aegis_sdlc, with the POSTGRES_USER
# login. Safe to re-run. With the built-in database it does nothing useful: `make up` already prepares that one.
db-init:
	@mkdir -p .secrets/db
	$(COMPOSE) --profile db-init run --rm --no-deps db-init

# Print the compose configuration with every value from .env filled in.
config:
	$(COMPOSE) config

# The generated matrix (policies/tools/generate_matrix.py) takes a few seconds, hence the timeout.
policy-test:
	$(COMPOSE) exec -T opa opa test /policies -v --timeout 120s
	$(COMPOSE) exec -T opa sh -c "opa test /policies --timeout 120s --coverage --threshold 100 > /dev/null && echo Policy coverage: 100%"

killswitch:
	$(COMPOSE) exec -T backend python -m app.cli killswitch $(if $(filter true,$(ON)),--on,--off) --reason "$(REASON)" $(if $(BY),--by $(BY))

# Any missing key, never replacing one; make up runs it first too. signing-key is its old name.
keys signing-key:
	$(COMPOSE) run --rm keygen

set-mode:
	@: $(need-product)
	$(COMPOSE) exec -T backend python -m app.cli set-mode --product $(PRODUCT) --environment $(ENV) --mode $(MODE) --reason "$(REASON)" $(if $(BY),--by $(BY))

register-product:
	@: $(need-product)
	$(COMPOSE) exec -T backend python -m app.cli register-product --product $(PRODUCT) --name "$(NAME)" $(if $(BY),--by $(BY))

# Story A-03: the file is in the image, under packs/<product>/.
import-pack:
	@: $(need-product)
	$(COMPOSE) exec -T backend python -m app.cli import-pack --product $(PRODUCT) --file packs/$(PACK)/$(PRODUCT).aegis-pack.json --reason "$(REASON)" $(if $(BY),--by $(BY))

export-pack:
	@: $(need-product)
	cd backend && $(if $(filter Windows_NT,$(OS)),.venv\Scripts\python.exe,.venv/bin/python) -m app.cli export-pack --product $(PRODUCT)

# Story 09: prints model, attempts, latency and tokens, never the prompt.
llm-check:
	$(COMPOSE) exec -T worker python -m app.ai check

# Story 16: the report goes to OUT (committed under project-docs), and to the screen.
EVAL_OUT = $(or $(OUT),project-docs/p3-incident-to-solution/eval/latest.md)
eval-detection:
	@: $(need-product)
	$(COMPOSE) exec -T worker python -m app.detection.evaluate --product $(PRODUCT) --set /packs/$(PACK)/eval/detection.jsonl > $(EVAL_OUT); status=$$?; cat $(EVAL_OUT); exit $$status

# Story 25 (Aegis v2: Diagnose): the diagnose step on the pack's labelled set; its report beside the
# detection one. `eval-solution` stays as an alias.
# A live run on any OpenAI-compatible endpoint, from the environment (never committed): set
# EVAL_LLM_BASE_URL and EVAL_LLM_MODEL (and EVAL_LLM_API_KEY if it needs one) in your shell or on
# the command line. They are passed to the worker by name only, so the key is never echoed.
EVAL_LLM_VARS = EVAL_LLM_BASE_URL EVAL_LLM_MODEL EVAL_LLM_API_KEY EVAL_LLM_STRUCTURED_OUTPUT EVAL_LLM_TIMEOUT_SECONDS EVAL_LLM_ANSWER_TIMEOUT_SECONDS
EVAL_LLM_ENV = $(foreach v,$(EVAL_LLM_VARS),$(if $($(v)),-e $(v)))
SOLUTION_EVAL_OUT = $(or $(OUT),project-docs/p3-incident-to-solution/eval/solution-latest.md)
eval-solution: eval-diagnose

eval-diagnose:
	@: $(need-product)
	$(COMPOSE) exec -T $(EVAL_LLM_ENV) worker python -m app.solution.evaluate --product $(PRODUCT) --set /packs/$(PACK)/eval/solution.jsonl $(if $(OFFLINE),--offline) > $(SOLUTION_EVAL_OUT); status=$$?; cat $(SOLUTION_EVAL_OUT); exit $$status

# Aegis v2 B4: Planning's one call on the pack's 12 labelled cases. Against an OpenAI-compatible
# endpoint from the environment (no key in the repository):
#   EVAL_LLM_BASE_URL=http://host:4000/v1 EVAL_LLM_MODEL=qwen3.6 EVAL_LLM_API_KEY=... make eval-planning PRODUCT=RITESYNC
# Without them the model linked to the Planning agent is used; OFFLINE=1 checks the harness only.
PLANNING_EVAL_OUT = $(or $(OUT),project-docs/p3-incident-to-solution/eval/planning-latest.md)
eval-planning:
	@: $(need-product)
	$(COMPOSE) exec -T $(if $(EVAL_LLM_BASE_URL),-e EVAL_LLM_BASE_URL -e EVAL_LLM_MODEL -e EVAL_LLM_API_KEY -e EVAL_LLM_STRUCTURED) worker python -m app.remediation.evaluate --product $(PRODUCT) --set /packs/$(PACK)/eval/planning.jsonl $(if $(OFFLINE),--offline) > $(PLANNING_EVAL_OUT); status=$$?; cat $(PLANNING_EVAL_OUT); exit $$status

# Aegis v2 B7: Oversight's one call on the pack's 10 labelled decisions (3 bad): all 3 must be flagged
# and at most 1 sound decision may be. The same environment variables as eval-planning:
#   EVAL_LLM_BASE_URL=http://host:4000/v1 EVAL_LLM_MODEL=qwen3.6 EVAL_LLM_API_KEY=... make eval-oversight PRODUCT=RITESYNC
# Without them the model linked to the Oversight agent is used; OFFLINE=1 checks the harness only.
OVERSIGHT_EVAL_OUT = $(or $(OUT),project-docs/p3-incident-to-solution/eval/oversight-latest.md)
eval-oversight:
	@: $(need-product)
	$(COMPOSE) exec -T $(if $(EVAL_LLM_BASE_URL),-e EVAL_LLM_BASE_URL -e EVAL_LLM_MODEL -e EVAL_LLM_API_KEY -e EVAL_LLM_STRUCTURED) worker python -m app.oversight.evaluate --product $(PRODUCT) --set /packs/$(PACK)/eval/oversight.jsonl $(if $(OFFLINE),--offline) > $(OVERSIGHT_EVAL_OUT); status=$$?; cat $(OVERSIGHT_EVAL_OUT); exit $$status

# Story 26: score them with make eval-diagnose's command, --set on this file.
export-solution-feedback:
	@: $(need-product)
	$(COMPOSE) exec -T worker python -m app.solution.feedback export --product $(PRODUCT) > packs/$(PACK)/eval/solution-feedback.jsonl

# Story 15: score them with make eval-detection's command, --set on this file.
export-missed:
	@: $(need-product)
	$(COMPOSE) exec -T worker python -m app.detection.reviews export --product $(PRODUCT) $(if $(ALL),--all) > packs/$(PACK)/eval/detection-missed.jsonl

# Story 17: set the environment's Detection mode to live (the agent's card) for the shadow week; the
# fallback is recorded beside it.
shadow-report:
	$(COMPOSE) exec -T worker python -m app.detection.shadow_report --days $(or $(DAYS),7) $(if $(PRODUCT),--product $(PRODUCT)) > project-docs/p3-incident-to-solution/eval/shadow-latest.md; status=$$?; cat project-docs/p3-incident-to-solution/eval/shadow-latest.md; exit $$status

# Story 18: kb knows a product by its registry id, which the backend prints.
kb-load:
	@: $(need-product)
	$(COMPOSE) exec -T kb-api aegis-kb load-pack /packs/$(PACK) --product-id $$($(COMPOSE) exec -T backend python -m app.cli product-id --product $(PRODUCT)) $(if $(EVAL),--eval)

# ---------------------------------------------------------------------------------------------------------------------
# The other services in this repository, each with its own tests and Makefile or lockfile. Nothing here needs .env.
#   make kb-<target>     the knowledge service (services/kb/Makefile): kb-help, kb-lint, kb-test, kb-test-all, kb-up ...
#   make auth-test       the Microsoft sign-in service (services/auth)
#   make sdk-test        the connector SDK (sdk/connector)
#   make loki-test       the Loki connector (connectors/loki-tail; needs the SDK installed, see its Makefile)
#   make obs-smoke       the observability stack's end-to-end check (stack must be running)
# ---------------------------------------------------------------------------------------------------------------------
.PHONY: auth-test sdk-test loki-test obs-smoke

kb-%:
	$(MAKE) -C services/kb $*

auth-test:
	cd services/auth && uv sync && uv run ruff check . && uv run mypy src && uv run pytest -q

sdk-test:
	$(MAKE) -C sdk/connector test

loki-test:
	$(MAKE) -C connectors/loki-tail test

obs-smoke:
	python docker/observability/smoke.py

OBS_COMPOSE = docker compose -p $(STACK)aegis-observability --env-file docker/observability/.env -f docker/observability/docker-compose.yml

.PHONY: obs-up obs-down

# Loki, Alloy (the log shipper), Prometheus, Tempo and Grafana. The first run creates docker/observability/.env from the
# example (gitignored); change GRAFANA_ADMIN_PASSWORD there if the machine is shared.
# Builds download packages and base images; a flaky network fails one step and the rest is cached, so try again
# (twice) before giving up.
define retry
n=0; until $(1); do n=$$((n+1)); if [ $$n -ge 3 ]; then exit 1; fi; echo "That failed (usually a download); trying again, $$n of 2..."; sleep 5; done
endef

obs-up:
	@test -f docker/observability/.env || { cp docker/observability/.env.example docker/observability/.env; echo "Created docker/observability/.env from the example"; }
	$(call retry,$(OBS_COMPOSE) up -d --build)

obs-down:
	$(OBS_COMPOSE) down

# Git Bash on Windows rewrites a path like /packs/x into a Windows path before it reaches the container.
export MSYS_NO_PATHCONV := 1

ADMIN_BY ?= admin@aegis.local

.PHONY: seed-people

# People to have from the start: seed/people.json ([{"email": ..., "name": ..., "roles": [...]}], see
# seed/people.example.json); someone already here is left alone. No file: nothing to do.
SEED_PEOPLE ?= seed/people.json
seed-people:
	@if [ -f $(SEED_PEOPLE) ]; then cat $(SEED_PEOPLE) | $(COMPOSE) exec -T backend python -m app.cli seed-people --file - --by $(ADMIN_BY); else echo "No $(SEED_PEOPLE): nobody to seed (see seed/people.example.json)"; fi

# The SDLC service (docker/README.md, "SDLC Service"). Only sdlc-docker-proxy mounts the Docker socket; sandboxd (user 10001, no
# extra group) reaches Docker through it, so the same setup works on Docker Desktop, where the socket is root:root.
# sdlc-up is the DEVELOPMENT wiring: docker/docker-compose.sdlc-direct.yml lets the Aegis backend and the service call each other
# directly (no gateway). sdlc-gateway-up is the safe wiring: the service is on its own network, Aegis reaches it only through
# the Public API gateway, and Aegis is not registered as the service's client. Both need SDLC_REDIS_PASSWORD in .env.
SDLC_DIRECT_FILE = -f docker/docker-compose.sdlc-direct.yml
sdlc-up:
	$(COMPOSE) $(SDLC_DIRECT_FILE) --profile sdlc up -d --build --wait --wait-timeout $(or $(WAIT),600)
	@echo "SDLC service: http://localhost:$${SDLC_HOST_PORT:-8020} (inside Aegis: http://sdlc-api:8000). Direct wiring, development only: make sdlc-gateway-up is the safe one"

sdlc-gateway-up:
	$(COMPOSE) --profile sdlc --profile sdlc-gateway up -d --build --wait --wait-timeout $(or $(WAIT),600)
	@echo "SDLC service behind the gateway: http://localhost:$${SDLC_PUBLIC_API_HOST_PORT:-8080} (inside Aegis: http://sdlc-public-api:8080)"

# Containers and volumes sandboxd started (label sdlc.managed=true) are not compose's: docker/README.md says how to clean them up.
sdlc-down:
	$(COMPOSE) $(SDLC_DIRECT_FILE) --profile sdlc --profile sdlc-gateway stop sdlc-public-api sdlc-beat sdlc-worker sdlc-api sdlc-sandboxd sdlc-docker-proxy sdlc-egress-ws sdlc-egress-deps sdlc-redis

sdlc-logs:
	$(COMPOSE) $(SDLC_DIRECT_FILE) --profile sdlc --profile sdlc-gateway logs -f sdlc-public-api sdlc-api sdlc-worker sdlc-beat sdlc-sandboxd sdlc-docker-proxy sdlc-egress-ws sdlc-egress-deps sdlc-redis
