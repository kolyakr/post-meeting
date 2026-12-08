"""Generate the owner and deadline resolution subworkflow."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "n8n/workflows/resolution.json"
prepare = """
const {actions, assignable_users, ...meeting} = $input.first().json;
if (!Array.isArray(actions) || !assignable_users || typeof assignable_users !== 'object' || Array.isArray(assignable_users)) {
  throw new Error('Actions and destination-user mapping are required');
}
return [{json: {meeting, actions, assignable_users}}];
"""
nodes = [
    {"id": "start", "name": "Receive candidates", "type": "n8n-nodes-base.executeWorkflowTrigger",
     "typeVersion": 1.1, "position": [0, 0], "parameters": {"inputSource": "passthrough"}},
    {"id": "prepare", "name": "Prepare candidates", "type": "n8n-nodes-base.code", "typeVersion": 2,
     "position": [240, 0], "parameters": {"jsCode": prepare}},
    {"id": "resolve", "name": "Resolve owners and dates", "type": "n8n-nodes-base.httpRequest", "typeVersion": 4.2,
     "position": [480, 0], "parameters": {"method": "POST", "url": "http://resolution:8080/resolve",
        "sendBody": True, "contentType": "json", "specifyBody": "json", "jsonBody": "={{ JSON.stringify($json) }}",
        "options": {"timeout": 30000}}},
]
workflow = {"id": "PostMeetingResolution", "name": "Post-meeting · Resolve owners and dates", "active": False,
            "settings": {"executionOrder": "v1", "saveDataSuccessExecution": "none", "saveDataErrorExecution": "none",
                         "saveManualExecutions": False}, "nodes": nodes,
            "connections": {}}
for source, target in zip(nodes, nodes[1:]):
    workflow["connections"][source["name"]] = {"main": [[{"node": target["name"], "type": "main", "index": 0}]]}
serialized = json.dumps(workflow, ensure_ascii=False, indent=2) + "\n"
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--check", action="store_true")
if parser.parse_args().check:
    if not OUTPUT.exists() or OUTPUT.read_text(encoding="utf-8") != serialized:
        sys.exit("Resolution workflow export is stale. Run make workflow.")
else:
    OUTPUT.write_text(serialized, encoding="utf-8")
