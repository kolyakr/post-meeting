# Uses the active Docker context (OrbStack, Docker Desktop, or Docker Engine).
compose = docker compose
builders = workflow intake extraction resolution review delivery integration
migrations = $(foreach file,$(sort $(wildcard db/migrations/*.sql)),-f /project/$(file))

.PHONY: setup up migrate import publish configure review-chair delivery-start delivery-stop \
        replay check test workflow import-sandbox down

# Start

setup:
	python3 scripts/setup.py

up: setup
	$(compose) up -d --wait --build
	$(MAKE) migrate
	$(MAKE) import

migrate:
	$(compose) exec -T postgres psql -X -v ON_ERROR_STOP=1 -U postgres -d meetings $(migrations) -f /project/db/access.sql

import:
	$(compose) exec -T n8n sh /project/n8n/import.sh

down:
	$(compose) --profile delivery down

# Full run with Groq, Linear, and Slack

configure:
	python3 scripts/configure_integration.py --config config.json

# n8n reads published workflows at start, and the intake service reads voices/ at start.
publish:
	$(compose) exec -T n8n sh /project/n8n/publish.sh
	$(compose) restart n8n intake
	$(compose) up -d --wait n8n

# The n8n owner reviews unclear commitments unless REVIEW_CHAIR_ID names another n8n user.
review-chair:
	@id="$${REVIEW_CHAIR_ID:-$$($(compose) exec -T n8n node /project/n8n/owner_id.js)}" && test -n "$$id" && \
	$(compose) exec -T postgres psql -X -v ON_ERROR_STOP=1 -U postgres -d meetings -v "chair_id=$$id" -f /project/db/set_review_chair.sql

delivery-start:
	$(compose) --profile delivery up -d --build delivery-worker

delivery-stop:
	$(compose) --profile delivery stop delivery-worker

# Development

replay:
	python3 scripts/replay.py

check:
	@for name in $(builders); do python3 n8n/build_$$name.py --check || exit 1; done
	python3 scripts/replay.py --check

test:
	python3 -m unittest discover -s tests

workflow:
	@for name in $(builders); do python3 n8n/build_$$name.py || exit 1; done

import-sandbox:
	$(compose) exec -T n8n sh /project/n8n/import_sandbox.sh
