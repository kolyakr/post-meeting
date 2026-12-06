#!/bin/sh
set -eu
umask 077

# Sandbox credentials stay in local n8n configuration; values come from the
# container environment and are never written to the repository.
node -e '
const creds = [
  {id: "LinearSandboxKey", name: "Linear sandbox key", type: "httpHeaderAuth",
   data: {name: "Authorization", value: process.env.LINEAR_API_KEY}},
  {id: "SlackSandboxBot", name: "Slack sandbox bot", type: "httpHeaderAuth",
   data: {name: "Authorization", value: "Bearer " + process.env.SLACK_BOT_TOKEN}},
];
process.stdout.write(JSON.stringify(creds));
' > /tmp/sandbox-creds.json
n8n import:credentials --input=/tmp/sandbox-creds.json
rm -f /tmp/sandbox-creds.json
n8n import:workflow --input=/project/n8n/workflows/delivery-sandbox.json
