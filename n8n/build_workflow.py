"""Generate the importable manual replay workflow from the reference contract."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from fixture import reference_payload

output = ROOT / "n8n/workflows/reference-replay.json"
fixture = reference_payload()
workflow = {
    "id": "PostMeetingReplay", "name": "Post-meeting · Reference replay", "active": False,
    "settings": {"executionOrder": "v1"},
    "nodes": [
        {"id": "manual", "name": "Start replay", "type": "n8n-nodes-base.manualTrigger",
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
    ],
    "connections": {},
}
for source, target in zip(workflow["nodes"], workflow["nodes"][1:]):
    workflow["connections"][source["name"]] = {"main": [[{"node": target["name"], "type": "main", "index": 0}]]}
serialized = json.dumps(workflow, indent=2, ensure_ascii=False) + "\n"
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--check", action="store_true")
if parser.parse_args().check:
    if output.read_text(encoding="utf-8") != serialized:
        sys.exit("Workflow export is stale. Run make workflow.")
else:
    output.write_text(serialized, encoding="utf-8")
