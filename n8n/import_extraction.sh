#!/bin/sh
set -eu
umask 077
if [ -n "${GROQ_API_KEY:-}" ]; then
  cred=$(mktemp)
  trap 'rm -f "$cred"' EXIT
  node -e '
const data = {name: "Authorization", value: "Bearer " + process.env.GROQ_API_KEY};
process.stdout.write(JSON.stringify([{id: "PostMeetingGroq", name: "Post-meeting Groq", type: "httpHeaderAuth", data}]));
' > "$cred"
  n8n import:credentials --input="$cred"
fi
n8n import:workflow --input=/project/n8n/workflows/extraction.json
