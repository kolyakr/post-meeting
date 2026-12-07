.PHONY: setup up migrate import replay check workflow down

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

up: setup
	orbctl start
	$(compose) up -d --wait
	$(MAKE) migrate
	$(MAKE) import

migrate:
	$(compose) exec -T postgres psql -X -v ON_ERROR_STOP=1 -U postgres -d meetings -f /project/db/migrations/001_foundation.sql -f /project/db/migrations/003_review.sql -f /project/db/migrations/004_linear_delivery.sql -f /project/db/migrations/005_slack_delivery.sql -f /project/db/access.sql

import:
	$(compose) exec -T n8n sh /project/n8n/import.sh

import-sandbox:
	$(compose) exec -T n8n sh /project/n8n/import_sandbox.sh

workflow:
	python3 n8n/build_workflow.py

replay:
	python3 scripts/replay.py

check:
	python3 n8n/build_workflow.py --check
	python3 scripts/replay.py --check

down:
	$(compose) down
