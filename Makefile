ifeq ($(OS),Windows_NT)
	GIT_BASH := $(firstword $(wildcard \
		C:/Program\ Files/Git/bin/bash.exe \
		C:/Program\ Files\ (x86)/Git/bin/bash.exe \
		$(subst \,/,$(LOCALAPPDATA))/Programs/Git/bin/bash.exe))
	ifeq ($(GIT_BASH),)
		$(error Git Bash not found. Install Git for Windows, or run make from a POSIX shell.)
	endif
	SHELL := $(GIT_BASH)
else
	SHELL := /bin/bash
endif
.SHELLFLAGS := -c

.DEFAULT_GOAL := help

UV     := uv run
MANAGE := $(UV) python manage.py
PYTEST := $(UV) pytest

.PHONY: help
help: ## Show this list
	@echo "Nasuru backend - available commands"
	@echo ""
	@grep -hE '^[a-zA-Z0-9_.-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| sort \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-20s\033[0m %s\n", $$1, $$2}'
	@echo ""

.PHONY: setup
setup: infra install migrate ## Full first-run setup: infra, dependencies, migrations
	@echo "Ready. 'make dev' starts Django; see 'make help' for the worker, beat and relay."

.PHONY: install
install: hooks ## Sync the Python environment from uv.lock and turn on the commit hooks
	uv sync

.PHONY: hooks
hooks: ## Run lint, format and mypy on every commit (.githooks/pre-commit)
	git config core.hooksPath .githooks
	@echo "Commit hooks on: every commit runs ruff and mypy (.pre-commit-config.yaml)."

.PHONY: lock
lock: ## Re-resolve uv.lock after editing pyproject.toml
	uv lock

.PHONY: add
add: ## Add a dependency: make add PKG=name  (PKG="name --dev" for dev group)
	@test -n "$(PKG)" || (echo "Usage: make add PKG=package-name" && exit 1)
	uv add $(PKG)

.PHONY: env
env: ## Write .env with freshly generated keys (never overwrites)
	@if [ -f .env ]; then \
		echo ".env already exists - leaving it alone."; \
	else \
		cp .env.example .env && \
		echo "Created .env. Fill in DJANGO_SECRET_KEY and FIELD_ENCRYPTION_KEY:"; \
		echo "  make keys"; \
	fi

.PHONY: keys
keys: ## Print a fresh DJANGO_SECRET_KEY, FIELD_ENCRYPTION_KEY and VAULT_MASTER_KEY
	@$(UV) python -c "import secrets; print('DJANGO_SECRET_KEY=' + secrets.token_urlsafe(50))"
	@$(UV) python -c "from cryptography.fernet import Fernet; print('FIELD_ENCRYPTION_KEY=' + Fernet.generate_key().decode())"
	@$(UV) python -c "import base64, os; print('VAULT_MASTER_KEY=' + base64.b64encode(os.urandom(32)).decode())"

.PHONY: infra
infra: ## Start Postgres and Redis
	docker compose up -d db redis

.PHONY: infra-down
infra-down: ## Stop the containers, keeping the data
	docker compose stop db redis

.PHONY: infra-reset
infra-reset: ## Destroy the containers AND their data, then start fresh
	docker compose down -v
	docker compose up -d db redis

.PHONY: dev
dev: ## Django development server on :8010
	$(MANAGE) runserver 8010

# Every queue a local worker should consume: the agency's default queue plus
# the Nasuru AI queues (docs/nasuru-ai/job-queue.md §10.1). Production runs one
# pool per queue instead.
WORKER_QUEUES := celery,interactive,llm,browser,ingest,notify,maintenance

.PHONY: worker
worker: ## Celery worker - all queues (agency + Nasuru AI)
	$(UV) celery -A config worker --loglevel=info -Q $(WORKER_QUEUES)

.PHONY: relay
relay: ## Task outbox relay - publishes due Nasuru AI tasks, recovers lost ones
	$(MANAGE) taskq_relay

.PHONY: taskq-ping
taskq-ping: ## Health check: enqueue a ping and wait for a real worker to answer
	$(MANAGE) taskq_ping

.PHONY: taskq-drain
taskq-drain: ## Run every ready Nasuru AI task in-process (dev, no worker needed)
	$(MANAGE) taskq_drain

.PHONY: beat
beat: ## Celery beat - nightly reconciliation and nudges
	$(UV) celery -A config beat --loglevel=info

.PHONY: migrate
migrate: ## Apply database migrations
	$(MANAGE) migrate

.PHONY: migrations
migrations: ## Generate migrations for model changes
	$(MANAGE) makemigrations

.PHONY: seed
seed: ## Load the demo dataset, including a clickable student
	$(MANAGE) seed_demo --with-student

.PHONY: pricing
pricing: ## Show the live access fee and flag stale cost estimates (ARGS=--strict)
	$(MANAGE) pricing_report $(ARGS)

.PHONY: pricing-seed
pricing-seed: ## Create the pricing row and the student-cost estimates
	$(MANAGE) seed_pricing

.PHONY: blog-seed
blog-seed: ## Create the blog's categories, tags and three launch articles (ARGS=--draft)
	$(MANAGE) seed_blog $(ARGS)

.PHONY: seed-sources
seed-sources: ## Create or update the official sources Nasuru AI watches
	$(MANAGE) seed_sources

.PHONY: seed-rules
seed-rules: ## Seed the starter ruleset (UNVERIFIED: stale until a researcher checks it)
	$(MANAGE) seed_rules

.PHONY: seed-points
seed-points: ## Seed the CRS, Opportunity Card and UK points tables (UNVERIFIED)
	$(MANAGE) seed_points

.PHONY: seed-plans
seed-plans: ## Create the Nasuru AI plans and allowances (prices are set by staff)
	$(MANAGE) seed_plans

.PHONY: release-check
release-check: ## Nasuru AI release checks: schema completeness, throttles, the full journey, latency smoke
	uv run pytest tests/ai/test_ai_release.py -s

.PHONY: load-smoke
load-smoke: ## Print p95 latency of the hot Nasuru AI reads against the PRD targets
	uv run pytest tests/ai/test_ai_release.py -k hot_reads -s

.PHONY: seed-scholarships
seed-scholarships: ## Seed the major scholarships (UNVERIFIED until a researcher checks each)
	$(MANAGE) seed_scholarships

.PHONY: storage-check
storage-check: ## Verify R2 credentials with a real write/read/sign/delete round trip
	$(MANAGE) check_storage $(ARGS)

.PHONY: storage-report
storage-report: ## Objects and bytes stored per student (ARGS=--orphans to verify files exist)
	$(MANAGE) storage_report $(ARGS)

.PHONY: mock-payments
mock-payments: ## Approve payments without a gateway (dev only; --off to undo)
	$(MANAGE) enable_mock_payments $(ARGS)

.PHONY: superuser
superuser: ## Create an admin account
	$(MANAGE) createsuperuser

.PHONY: shell
shell: ## Django shell
	$(MANAGE) shell

.PHONY: test
test: ## pytest - needs Postgres, so run `make infra` first
	$(PYTEST)

.PHONY: test-ai
test-ai: ## Nasuru AI backend tests only (ARGS=--create-db after new migrations)
	$(PYTEST) tests/ai $(ARGS)

.PHONY: test-concurrency
test-concurrency: ## Real-Postgres race tests (threads, real commits)
	$(PYTEST) -m concurrency $(ARGS)

.PHONY: lint
lint: ## ruff lint and format check, and mypy
	$(UV) ruff check .
	$(UV) ruff format --check .
	$(UV) mypy

.PHONY: typecheck
typecheck: ## mypy over apps/ and config/
	$(UV) mypy

.PHONY: precommit
precommit: ## Every commit hook, on every file (what CI runs)
	$(UV) pre-commit run --all-files

# What Backend CI (.github/workflows/backend-ci.yml) gates on, runnable locally.
# The deploy check uses production settings with throwaway keys; values set
# here win over .env, which django-environ never overwrites.
PROD_CHECK_ENV := ENVIRONMENT=production DJANGO_DEBUG=False PAYMENTS_MOCK_MODE=False \
	DJANGO_ALLOWED_HOSTS=api.nasuru.example CORS_ALLOWED_ORIGINS=https://nasuru.example \
	DJANGO_SECRET_KEY=$$(uv run python -c 'import secrets; print(secrets.token_urlsafe(64))') \
	FIELD_ENCRYPTION_KEY=$$(uv run python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())') \
	VAULT_MASTER_KEY=$$(uv run python -c 'import base64, os; print(base64.b64encode(os.urandom(32)).decode())')

.PHONY: ci
ci: ## Every CI gate: lock, lint, format, types, deploy check, schema, migrations, tests + coverage
	uv lock --check
	$(MAKE) lint
	$(PROD_CHECK_ENV) uv run python manage.py check --deploy --fail-level WARNING
	PYTHONIOENCODING=utf-8 uv run python manage.py spectacular --validate --fail-on-warn > /dev/null
	$(MANAGE) makemigrations --check --dry-run
	$(PYTEST) --create-db -W error::RuntimeWarning --cov

.PHONY: test-shuffled
test-shuffled: ## Tests in a random order (SEED=n to replay one); prints the seed
	TEST_ORDER=shuffle TEST_SEED=$${SEED:-$$RANDOM} PYTHONPATH=tests uv run pytest -p scenario_plugin $(ARGS)

.PHONY: format
format: ## Apply ruff fixes and formatting
	$(UV) ruff check --fix .
	$(UV) ruff format .


.PHONY: audit
audit: ## Security scans CI runs: known-vulnerable dependencies (pip-audit) and secrets in git history (gitleaks)
	uv export --no-hashes --no-emit-project --format requirements-txt > .audit-requirements.txt
	uvx pip-audit==2.10.1 --requirement .audit-requirements.txt --disable-pip --no-deps --strict; \
		status=$$?; rm -f .audit-requirements.txt; exit $$status
	MSYS_NO_PATHCONV=1 docker run --rm -v "$$(pwd -W 2>/dev/null || pwd):/repo" \
		zricethezav/gitleaks:v8.30.1@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f \
		git /repo --redact --no-banner --exit-code 1
