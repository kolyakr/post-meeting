"""Generate the recording intake form and internal-service workflow."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "n8n/workflows/recording-intake.json"

fields = [
    {"fieldName": "started_at", "fieldLabel": "started_at", "fieldType": "text", "requiredField": True,
     "placeholder": "2026-11-23T10:00:00+02:00"},
    {"fieldName": "timezone", "fieldLabel": "timezone", "fieldType": "text", "requiredField": True,
     "placeholder": "Europe/Kyiv"},
    {"fieldName": "roster", "fieldLabel": "roster", "fieldType": "textarea", "requiredField": True,
     "placeholder": '{"olena":"Олена","ihor":"Ігор"}'},
    {"fieldName": "mapping", "fieldLabel": "mapping", "fieldType": "textarea", "requiredField": True,
     "placeholder": '{"track1.flac":"olena","track2.flac":"unknown"}'},
    {"fieldName": "tracks", "fieldLabel": "tracks", "fieldType": "file", "multipleFiles": True, "requiredField": True},
]
prepare = r"""
const item = $input.first();
const roster = JSON.parse(item.json.roster);
const mapping = JSON.parse(item.json.mapping);
const tracks = [];
const seen = new Set();
for (const [key, file] of Object.entries(item.binary || {})) {
  const name = file.fileName;
  if (!name || seen.has(name) || !Object.prototype.hasOwnProperty.call(mapping, name)) {
    throw new Error('Each uploaded file must have a unique name and an explicit speaker mapping');
  }
  seen.add(name);
  const data = await this.helpers.getBinaryDataBuffer(0, key);
  tracks.push({speaker: mapping[name], data: data.toString('base64')});
}
if (!tracks.length || Object.keys(mapping).length !== tracks.length) {
  throw new Error('The mapping must match the uploaded files');
}
return [{json: {metadata: {started_at: item.json.started_at, timezone: item.json.timezone, roster}, tracks}}];
"""
nodes = [
    {"id": "form", "name": "Upload recording", "type": "n8n-nodes-base.formTrigger", "typeVersion": 2.6,
     "position": [0, 0], "webhookId": "post-meeting-recording-intake",
     "parameters": {"authentication": "n8nUserAuth", "formTitle": "Post-meeting recording intake",
                    "formDescription": "Upload one track per speaker and supply a roster and explicit file mapping.",
                    "formFields": {"values": fields}, "responseMode": "lastNode", "options": {}}},
    {"id": "prepare", "name": "Prepare tracks", "type": "n8n-nodes-base.code", "typeVersion": 2,
     "position": [240, 0], "parameters": {"jsCode": prepare}},
    {"id": "process", "name": "Process recording", "type": "n8n-nodes-base.httpRequest", "typeVersion": 4.2,
     "position": [480, 0], "parameters": {"method": "POST", "url": "http://intake:8080/recording",
        "sendBody": True, "contentType": "json", "specifyBody": "json", "jsonBody": "={{ JSON.stringify($json) }}",
        "options": {"timeout": 600000}}},
]
workflow = {"id": "PostMeetingIntake", "name": "Post-meeting · Recording intake", "active": False,
            "settings": {"executionOrder": "v1", "saveDataSuccessExecution": "none", "saveDataErrorExecution": "none",
                         "saveManualExecutions": False}, "nodes": nodes, "connections": {}}
for source, target in zip(nodes, nodes[1:]):
    workflow["connections"][source["name"]] = {"main": [[{"node": target["name"], "type": "main", "index": 0}]]}
serialized = json.dumps(workflow, ensure_ascii=False, indent=2) + "\n"
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--check", action="store_true")
if parser.parse_args().check:
    if not OUTPUT.exists() or OUTPUT.read_text(encoding="utf-8") != serialized:
        sys.exit("Intake workflow export is stale. Run make workflow.")
else:
    OUTPUT.write_text(serialized, encoding="utf-8")
