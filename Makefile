.PHONY: setup up migrate import replay check workflow down

compose = docker --context orbstack compose

setup:
	python3 scripts/setup.py

up: setup
	orbctl start
	$(compose) up -d --wait
	$(MAKE) migrate
	$(MAKE) import

migrate:
	$(compose) exec -T postgres psql -X -v ON_ERROR_STOP=1 -U postgres -d meetings -f /project/db/migrations/001_foundation.sql -f /project/db/migrations/004_linear_delivery.sql -f /project/db/migrations/005_slack_delivery.sql -f /project/db/migrations/006_telemetry.sql -f /project/db/access.sql

import:
	$(compose) exec -T n8n sh /project/n8n/import.sh

import-sandbox:
	$(compose) exec -T n8n sh /project/n8n/import_sandbox.sh

# Configure verified destinations first with scripts/configure_integration.py.
delivery-start:
	$(compose) --profile delivery up -d --build delivery-worker

delivery-stop:
	$(compose) --profile delivery stop delivery-worker

workflow:
	python3 n8n/build_workflow.py
	python3 n8n/build_integration.py

replay:
	python3 scripts/replay.py

check:
	python3 n8n/build_workflow.py --check
	python3 n8n/build_integration.py --check
	python3 scripts/replay.py --check

down:
	$(compose) down
