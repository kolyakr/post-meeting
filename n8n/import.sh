#!/bin/sh
set -eu
umask 077
cred=$(mktemp)
trap 'rm -f "$cred"' EXIT
node -e '
const data = {host: "postgres", port: 5432, database: "meetings",
              user: "meeting_writer", password: process.env.WORKFLOW_DB_PASSWORD, ssl: "disable"};
process.stdout.write(JSON.stringify([{id: "PostMeetingDb", name: "Post-meeting database", type: "postgres", data}]));
' > "$cred"
n8n import:workflow --input=/project/n8n/workflows/resolution.json
n8n import:credentials --input="$cred"
sh /project/n8n/import_extraction.sh
n8n import:workflow --input=/project/n8n/workflows/reference-replay.json
n8n import:workflow --input=/project/n8n/workflows/chair-review.json
n8n import:workflow --input=/project/n8n/workflows/recording-intake.json
n8n import:workflow --input=/project/n8n/workflows/delivery-handoff.json
n8n import:workflow --input=/project/n8n/workflows/meeting-pipeline.json
n8n import:workflow --input=/project/n8n/workflows/recording-pipeline.json
n8n import:workflow --input=/project/n8n/workflows/integrated-recording-form.json
