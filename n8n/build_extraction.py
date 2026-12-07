"""Generate the evidence-checked Groq extraction subworkflow."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from extraction import PROMPT

OUTPUT = ROOT / "n8n/workflows/extraction.json"
prepare = """
const meeting = $input.first().json.meeting;
if (!meeting || !Array.isArray(meeting.cues) || !meeting.started_at || !meeting.timezone || !meeting.roster) {
  throw new Error('Missing extraction input');
}
const source = {started_at: meeting.started_at, timezone: meeting.timezone, roster: meeting.roster, cues: meeting.cues};
return [{json: {meeting, request: {model: 'llama-3.3-70b-versatile', temperature: 0,
  response_format: {type: 'json_object'}, messages: [{role: 'system', content: PROMPT},
  {role: 'user', content: JSON.stringify(source)}]}}}];
""".replace("PROMPT", json.dumps(PROMPT, ensure_ascii=False))
validator = (ROOT / "n8n/extraction_validator.js").read_text(encoding="utf-8")
load_evidence = """
SELECT jsonb_build_object(
  'version', 1, 'meeting_id', m.meeting_id, 'part_id', t.part_id,
  'started_at', t.fixture_snapshot->>'started_at', 'timezone', m.timezone,
  'roster', t.fixture_snapshot->'roster',
  'cues', COALESCE(jsonb_agg(jsonb_build_object(
    'id', c.cue_id, 'start_ms', c.start_ms, 'end_ms', c.end_ms,
    'speaker', c.speaker, 'text', c.original_text)
    ORDER BY c.start_ms, c.cue_id) FILTER (WHERE c.cue_id IS NOT NULL), '[]'::jsonb)
) AS meeting
FROM meeting_app.meetings m JOIN meeting_app.transcript_parts t USING (meeting_id)
LEFT JOIN meeting_app.cues c ON c.meeting_id = t.meeting_id AND c.part_id = t.part_id
WHERE m.meeting_id = $1 AND t.part_id = $2
GROUP BY m.meeting_id, m.timezone, t.part_id, t.fixture_snapshot
""".strip()
nodes = [
    {"id": "start", "name": "Receive transcript", "type": "n8n-nodes-base.executeWorkflowTrigger",
     "typeVersion": 1.1, "position": [0, 0], "parameters": {"inputSource": "passthrough"}},
    {"id": "evidence", "name": "Load stored evidence", "type": "n8n-nodes-base.postgres", "typeVersion": 2.6,
     "position": [220, 0], "credentials": {"postgres": {"id": "PostMeetingDb", "name": "Post-meeting database"}},
     "parameters": {"operation": "executeQuery", "query": load_evidence,
                    "options": {"queryReplacement": "={{ [$json.meeting_id, $json.part_id] }}"}}},
    {"id": "prepare", "name": "Prepare extraction", "type": "n8n-nodes-base.code", "typeVersion": 2,
     "position": [440, 0], "parameters": {"jsCode": prepare}},
    {"id": "groq", "name": "Groq extraction", "type": "n8n-nodes-base.httpRequest", "typeVersion": 4.2,
     "position": [660, 0], "credentials": {"httpHeaderAuth": {"id": "PostMeetingGroq", "name": "Post-meeting Groq"}},
     "parameters": {"method": "POST", "url": "https://api.groq.com/openai/v1/chat/completions",
                    "authentication": "genericCredentialType", "genericAuthType": "httpHeaderAuth",
                    "sendBody": True, "contentType": "json", "specifyBody": "json",
                    "jsonBody": "={{ JSON.stringify($json.request) }}", "options": {"timeout": 45000}}},
    {"id": "validate", "name": "Validate evidence", "type": "n8n-nodes-base.code", "typeVersion": 2,
     "position": [880, 0], "parameters": {"jsCode": validator}},
]
workflow = {"id": "PostMeetingExtraction", "name": "Post-meeting · Extract commitments", "active": False,
            "settings": {"executionOrder": "v1", "saveDataSuccessExecution": "none", "saveDataErrorExecution": "none",
                         "saveManualExecutions": False}, "nodes": nodes, "connections": {}}
for source, target in zip(nodes, nodes[1:]):
    workflow["connections"][source["name"]] = {"main": [[{"node": target["name"], "type": "main", "index": 0}]]}
serialized = json.dumps(workflow, ensure_ascii=False, indent=2) + "\n"
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--check", action="store_true")
if parser.parse_args().check:
    if not OUTPUT.exists() or OUTPUT.read_text(encoding="utf-8") != serialized:
        sys.exit("Extraction workflow export is stale. Run make workflow.")
else:
    OUTPUT.write_text(serialized, encoding="utf-8")
