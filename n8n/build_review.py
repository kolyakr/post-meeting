"""Generate the authenticated, audited chair review workflow."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "n8n/workflows/chair-review.json"
db = {"postgres": {"id": "PostMeetingDb", "name": "Post-meeting database"}}
fields = [{"fieldName": name, "fieldLabel": label, "fieldType": "text", "requiredField": True}
          for name, label in (("meeting_id", "Meeting ID"), ("part_id", "Transcript part ID"), ("action_id", "Action ID"))]
nodes = [
    {"id": "select", "name": "Select review", "type": "n8n-nodes-base.formTrigger", "typeVersion": 2.6,
     "position": [0, 0], "webhookId": "post-meeting-chair-review",
     "parameters": {"authentication": "n8nUserAuth", "formTitle": "Chair review", "formFields": {"values": fields},
                    "responseMode": "lastNode", "options": {"includeUserInOutput": True}}},
    {"id": "get", "name": "Get review", "type": "n8n-nodes-base.postgres", "typeVersion": 2.6,
     "position": [220, 0], "credentials": db,
     "parameters": {"operation": "executeQuery", "query": "SELECT meeting_app.get_review($1, $2, $3, $4) AS item, gen_random_uuid() AS submission_id",
                    "options": {"queryReplacement": "={{ [$json.meeting_id, $json.part_id, $json.action_id, $json.user.id] }}"}}},
    {"id": "prepare", "name": "Prepare form", "type": "n8n-nodes-base.code", "typeVersion": 2,
     "position": [440, 0], "parameters": {"jsCode": (ROOT / "n8n/prepare_review.js").read_text(encoding="utf-8")}},
    {"id": "form", "name": "Review item", "type": "n8n-nodes-base.form", "typeVersion": 2.5,
     "position": [660, 0], "webhookId": "post-meeting-review-item",
     "parameters": {"operation": "page", "defineForm": "json", "jsonOutput": "={{ JSON.stringify($json.fields) }}",
                    "options": {"formTitle": "Review action"}}},
    {"id": "save", "name": "Save review", "type": "n8n-nodes-base.postgres", "typeVersion": 2.6,
     "position": [880, 0], "credentials": db,
     "parameters": {"operation": "executeQuery",
         "query": "SELECT meeting_app.submit_review($1, $2, $3, $4, $5::uuid, $6::int, $7, $8, NULLIF($9, ''), NULLIF($10, '')::date) AS review",
         "options": {"queryReplacement": "={{ [ $('Get review').first().json.item.meeting_id, $('Get review').first().json.item.part_id, $('Get review').first().json.item.action_id, $('Select review').first().json.user.id, $('Get review').first().json.submission_id, $('Get review').first().json.item.version, ($json.decision || '').toLowerCase(), $json.description, $('Prepare form').first().json.owner_by_label[$json.owner] || '', $json.due || '' ] }}"}}},
    {"id": "done", "name": "Review saved", "type": "n8n-nodes-base.form", "typeVersion": 2.5,
     "position": [1100, 0], "parameters": {"operation": "completion", "respondWith": "text",
                                             "completionTitle": "Review saved", "completionMessage": "Your decision was recorded."}},
]
workflow = {"id": "PostMeetingReview", "name": "Post-meeting · Chair review", "active": False,
            "settings": {"executionOrder": "v1", "saveDataSuccessExecution": "none", "saveDataErrorExecution": "none",
                         "saveManualExecutions": False}, "nodes": nodes, "connections": {}}
for source, target in zip(nodes, nodes[1:]):
    workflow["connections"][source["name"]] = {"main": [[{"node": target["name"], "type": "main", "index": 0}]]}
serialized = json.dumps(workflow, ensure_ascii=False, indent=2) + "\n"
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--check", action="store_true")
if parser.parse_args().check:
    if not OUTPUT.exists() or OUTPUT.read_text(encoding="utf-8") != serialized:
        sys.exit("Review workflow export is stale. Run make workflow.")
else:
    OUTPUT.write_text(serialized, encoding="utf-8")
