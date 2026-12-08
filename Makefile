.PHONY: setup up migrate import replay check workflow down

compose = docker --context orbstack compose

setup:
	python3 scripts/setup.py

.PHONY: resolution-workflow check-resolution-workflow
workflow: resolution-workflow
resolution-workflow:
	python3 n8n/build_resolution.py

check: check-resolution-workflow
check-resolution-workflow:
	python3 n8n/build_resolution.py --check

up: setup
	orbctl start
	$(compose) up -d --wait --build
	$(MAKE) migrate
	$(MAKE) import

migrate:
	$(compose) exec -T postgres psql -X -v ON_ERROR_STOP=1 -U postgres -d meetings -f /project/db/migrations/001_foundation.sql -f /project/db/migrations/002_intake.sql -f /project/db/migrations/004_linear_delivery.sql -f /project/db/migrations/005_slack_delivery.sql -f /project/db/access.sql

import:
	$(compose) exec -T n8n sh /project/n8n/import.sh

import-sandbox:
	$(compose) exec -T n8n sh /project/n8n/import_sandbox.sh

workflow:
	python3 n8n/build_workflow.py
	python3 n8n/build_intake.py

replay:
	python3 scripts/replay.py

check:
	python3 n8n/build_workflow.py --check
	python3 n8n/build_intake.py --check
	python3 scripts/replay.py --check

down:
	$(compose) down

.PHONY: import-extraction extraction-workflow check-extraction-workflow
import-extraction:
	$(compose) exec -T n8n sh /project/n8n/import_extraction.sh

workflow: extraction-workflow
extraction-workflow:
	python3 n8n/build_extraction.py

check: check-extraction-workflow
check-extraction-workflow:
	python3 n8n/build_extraction.py --check
