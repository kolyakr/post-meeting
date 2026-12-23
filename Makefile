.PHONY: setup up migrate import replay check workflow down delivery-start delivery-stop

compose = docker --context orbstack compose

setup:
	python3 scripts/setup.py

.PHONY: review-chair review-workflow check-review-workflow
export REVIEW_CHAIR_ID
review-chair:
	@test -n "$$REVIEW_CHAIR_ID" || (echo 'Set REVIEW_CHAIR_ID to the authenticated n8n user ID' >&2; exit 1)
	$(compose) exec -T -e REVIEW_CHAIR_ID postgres sh -ec 'exec psql -X -v ON_ERROR_STOP=1 -U postgres -d meetings -v "chair_id=$$REVIEW_CHAIR_ID" -f /project/db/set_review_chair.sql'

workflow: review-workflow
review-workflow:
	python3 n8n/build_review.py

check: check-review-workflow
check-review-workflow:
	python3 n8n/build_review.py --check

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
	$(compose) exec -T postgres psql -X -v ON_ERROR_STOP=1 -U postgres -d meetings -f /project/db/migrations/001_foundation.sql -f /project/db/migrations/002_intake.sql -f /project/db/migrations/003_review.sql -f /project/db/migrations/004_linear_delivery.sql -f /project/db/migrations/005_slack_delivery.sql -f /project/db/migrations/006_telemetry.sql -f /project/db/migrations/007_event_replay.sql -f /project/db/migrations/008_provider_retry.sql -f /project/db/migrations/009_slack_intake.sql -f /project/db/access.sql

import:
	$(compose) exec -T n8n sh /project/n8n/import.sh

import-sandbox:
	$(compose) exec -T n8n sh /project/n8n/import_sandbox.sh

workflow:
	python3 n8n/build_workflow.py
	python3 n8n/build_intake.py
	python3 n8n/build_integration.py

replay:
	python3 scripts/replay.py

check:
	python3 n8n/build_workflow.py --check
	python3 n8n/build_intake.py --check
	python3 n8n/build_integration.py --check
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

# Configure verified destinations first with scripts/configure_integration.py.
delivery-start:
	$(compose) --profile delivery up -d --build delivery-worker

delivery-stop:
	$(compose) --profile delivery stop delivery-worker
