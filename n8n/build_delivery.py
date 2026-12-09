"""Generate the importable sandbox delivery workflow from the v1 fixture."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from fixture import reference_payload

output = ROOT / "n8n/workflows/delivery-sandbox.json"
fixture = reference_payload()

# Sandbox delivery configuration. Roster IDs are local fixture identifiers and
# must be mapped to real Linear users here. Reserved issue IDs are stable uuid4
# values so a repeated run reconciles instead of duplicating.
LINEAR_TEAM_ID = "0e2f8461-bb51-4188-ba2f-a01c11597e41"  # sandbox (FLY)
LINEAR_USERS = {"olena": "b61ce1ef-049a-46cb-90e2-99a2f686b600"}  # Yukz
RESERVED_ISSUE_IDS = {"missing-documents": "e1204e8d-a96b-4f91-bcbf-ec6ce5ad2508"}
SLACK_CHANNEL_ID = "C0CNRTHMGLB"  # #post-meeting-test (private)

LINEAR_MUTATION = (
    "mutation($input: IssueCreateInput!) {"
    " issueCreate(input: $input) { success issue { id identifier url } } }"
)
LINEAR_FIND = (
    "query($id: String!) { issue(id: $id) { id identifier url } }"
)

prepare_js = (
    "const preview = $json.preview;\n"
    "const task = preview.tasks[0];\n"
    "const cfg = " + json.dumps({
        "team": LINEAR_TEAM_ID,
        "users": LINEAR_USERS,
        "reserved": RESERVED_ISSUE_IDS,
        "channel": SLACK_CHANNEL_ID,
    }) + ";\n"
    "const issueId = cfg.reserved[task.id];\n"
    "if (!issueId) { throw new Error('No reserved Linear issue id for ' + task.id); }\n"
    "const seconds = Math.floor(task.start_ms / 1000);\n"
    "const hours = Math.floor(seconds / 3600);\n"
    "const minutesAndSeconds = [Math.floor(seconds / 60) % 60, seconds % 60]\n"
    "  .map(value => String(value).padStart(2, '0')).join(':');\n"
    "const timestamp = hours ? hours + ':' + minutesAndSeconds : minutesAndSeconds;\n"
    "const quote = task.quote.split(/\\r?\\n/).map(line => '> ' + line).join('\\n');\n"
    "const issue = {\n"
    "  id: issueId,\n"
    "  teamId: cfg.team,\n"
    "  title: task.description,\n"
    "  assigneeId: cfg.users[task.owner_id],\n"
    "  dueDate: task.due_on,\n"
    "  description: '**Source · ' + timestamp + '**\\n' + quote +\n"
    "    '\\n\\nTranscript `' + preview.meeting_id + '/' + preview.part_id + '`'\n"
    "};\n"
    "const decisions = preview.decisions.map(d => '• Decision: ' + d).join('\\n');\n"
    "return [{ json: {\n"
    "  find_request: { query: " + json.dumps(LINEAR_FIND) + ", variables: { id: issueId } },\n"
    "  create_request: { query: " + json.dumps(LINEAR_MUTATION) + ", variables: { input: issue } },\n"
    "  issue_id: issueId,\n"
    "  channel: cfg.channel,\n"
    "  recap_prefix: '*Post-meeting recap* — `' + preview.meeting_id + '`\\n' + decisions + '\\n',\n"
    "  pending_reviews: preview.pending_reviews\n"
    "} }];\n"
)

reuse_js = """
const prep = $('Prepare delivery').first().json;
const found = $input.first().json.data.issue;
return [{ json: {
  issue: { identifier: found.identifier, url: found.url },
  channel: prep.channel,
  recap_prefix: prep.recap_prefix,
  pending_reviews: prep.pending_reviews
} }];
"""

normalize_js = """
const prep = $('Prepare delivery').first().json;
const created = $input.first().json.data.issueCreate.issue;
return [{ json: {
  issue: { identifier: created.identifier, url: created.url },
  channel: prep.channel,
  recap_prefix: prep.recap_prefix,
  pending_reviews: prep.pending_reviews
} }];
"""

build_recap_js = r"""
const item = $input.first().json;
const link = "<" + item.issue.url + "|" + item.issue.identifier + ">";
const text = item.recap_prefix +
  "• Assigned: " + link + " (due 2026-11-27)\n" +
  "• Pending review: " + item.pending_reviews;
return [{ json: { slack_request: { channel: item.channel, text: text } } }];
"""

LINEAR_CREDS = {"httpHeaderAuth": {"id": "LinearSandboxKey", "name": "Linear sandbox key"}}
SLACK_CREDS = {"httpHeaderAuth": {"id": "SlackSandboxBot", "name": "Slack sandbox bot"}}

def http_node(node_id, name, position, url, creds, body_expr):
    return {"id": node_id, "name": name, "type": "n8n-nodes-base.httpRequest",
            "typeVersion": 4.2, "position": position, "credentials": creds,
            "parameters": {"method": "POST", "url": url,
                           "authentication": "genericCredentialType",
                           "genericAuthType": "httpHeaderAuth",
                           "sendBody": True, "contentType": "json",
                           "specifyBody": "json",
                           "jsonBody": body_expr,
                           "options": {}}}

workflow = {
    "id": "PostMeetingSandboxDelivery", "name": "Post-meeting · Sandbox delivery",
    "active": False, "settings": {"executionOrder": "v1"},
    "nodes": [
        {"id": "manual", "name": "Start delivery", "type": "n8n-nodes-base.manualTrigger",
         "typeVersion": 1, "position": [0, 0], "parameters": {}},
        {"id": "fixture", "name": "Reference meeting", "type": "n8n-nodes-base.code",
         "typeVersion": 2, "position": [240, 0],
         "parameters": {"jsCode": "return [{json: " + json.dumps(fixture, ensure_ascii=False) + "}];"}},
        {"id": "persist", "name": "Store and preview", "type": "n8n-nodes-base.postgres",
         "typeVersion": 2.6, "position": [480, 0],
         "credentials": {"postgres": {"id": "PostMeetingDb", "name": "Post-meeting database"}},
         "parameters": {"operation": "executeQuery",
                        "query": "SELECT meeting_app.replay_fixture($1::jsonb) AS preview",
                        "options": {"queryReplacement": "={{ [JSON.stringify($json)] }}"}}},
        {"id": "prepare", "name": "Prepare delivery", "type": "n8n-nodes-base.code",
         "typeVersion": 2, "position": [720, 0],
         "parameters": {"jsCode": prepare_js}},
        http_node("find", "Find Linear issue", [960, 0], "https://api.linear.app/graphql",
                  LINEAR_CREDS, "={{ $json.find_request }}"),
        {"id": "exists", "name": "Issue exists?", "type": "n8n-nodes-base.if",
         "typeVersion": 2.2, "position": [1200, 0],
         "parameters": {"conditions": {
             "options": {"caseSensitive": True, "leftValue": "", "typeValidation": "loose"},
             "conditions": [{"id": "cond-found", "leftValue": "={{ $json.data.issue ? 'found' : 'missing' }}",
                             "rightValue": "found",
                             "operator": {"type": "string", "operation": "equals"}}],
             "combinator": "and"},
             "options": {}}},
        {"id": "reuse", "name": "Reuse issue", "type": "n8n-nodes-base.code",
         "typeVersion": 2, "position": [1440, -120],
         "parameters": {"jsCode": reuse_js}},
        http_node("create", "Create Linear issue", [1440, 120], "https://api.linear.app/graphql",
                  LINEAR_CREDS, "={{ $('Prepare delivery').first().json.create_request }}"),
        {"id": "normalize", "name": "Normalize issue", "type": "n8n-nodes-base.code",
         "typeVersion": 2, "position": [1680, 120],
         "parameters": {"jsCode": normalize_js}},
        {"id": "recap", "name": "Build recap", "type": "n8n-nodes-base.code",
         "typeVersion": 2, "position": [1920, 0],
         "parameters": {"jsCode": build_recap_js}},
        http_node("slack", "Post Slack recap", [2160, 0], "https://slack.com/api/chat.postMessage",
                  SLACK_CREDS, "={{ $json.slack_request }}"),
    ],
    "connections": {},
}
def link(source, target, output=0):
    workflow["connections"].setdefault(source, {"main": []})
    while len(workflow["connections"][source]["main"]) <= output:
        workflow["connections"][source]["main"].append([])
    workflow["connections"][source]["main"][output].append(
        {"node": target, "type": "main", "index": 0})

chain = ["Start delivery", "Reference meeting", "Store and preview", "Prepare delivery",
         "Find Linear issue", "Issue exists?"]
for a, b in zip(chain, chain[1:]):
    link(a, b)
link("Issue exists?", "Reuse issue", 0)
link("Issue exists?", "Create Linear issue", 1)
link("Reuse issue", "Build recap")
link("Create Linear issue", "Normalize issue")
link("Normalize issue", "Build recap")
link("Build recap", "Post Slack recap")

serialized = json.dumps(workflow, indent=2, ensure_ascii=False) + "\n"
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--check", action="store_true")
if parser.parse_args().check:
    if output.read_text(encoding="utf-8") != serialized:
        sys.exit("Workflow export is stale. Run the builder.")
else:
    output.write_text(serialized, encoding="utf-8")
