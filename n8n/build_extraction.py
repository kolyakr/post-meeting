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
const stored = $input.first().json.meeting;
if (!stored || !Array.isArray(stored.cues) || !stored.started_at || !stored.timezone || !stored.roster) {
  throw new Error('Missing extraction input');
}
const {saved_extraction: cached_result, ...meeting} = stored;
const max_attempts = $('Receive transcript').first().json.max_attempts ?? 3;
if (!Number.isInteger(max_attempts) || max_attempts < 1 || max_attempts > 5) {
  throw new Error('Extraction max_attempts must be an integer between 1 and 5');
}
const source = {started_at: meeting.started_at, timezone: meeting.timezone, roster: meeting.roster, cues: meeting.cues};
// The provider limits tokens per minute, so a long transcript is sent in consecutive parts.
const part_limit = 6500;
let parts = [meeting.cues];
if (JSON.stringify(meeting.cues).length > part_limit) {
  parts = [[]];
  let size = 0;
  for (const {id, speaker, text} of meeting.cues) {
    const cue = {id, speaker, text};
    const length = JSON.stringify(cue).length + 1;
    if (size && size + length > part_limit) { parts.push([]); size = 0; }
    parts.at(-1).push(cue);
    size += length;
  }
}
// Reasoning shares the answer's token allowance, so keep it short when parts must fit the limit.
const allowance = parts.length > 1 ? {reasoning_effort: 'low', max_completion_tokens: 3000} : {};
return [{json: {meeting, cached_result, max_attempts, parts, request: {model: 'openai/gpt-oss-120b', temperature: 0, ...allowance,
  response_format: {type: 'json_object'}, messages: [{role: 'system', content: PROMPT},
  {role: 'user', content: JSON.stringify({...source, cues: parts[0]})}]}}}];
""".replace("PROMPT", json.dumps(PROMPT, ensure_ascii=False))
validator = (ROOT / "n8n/extraction_validator.js").read_text(encoding="utf-8")
classify = (ROOT / "n8n/extraction_retry.js").read_text(encoding="utf-8")
evaluate = "function validateEvidence($input, $, earlierActions) {\n" + validator + "}\n\n" + classify
return_extraction = """
const prepared = $('Prepare extraction').first().json;
const result = prepared.cached_result ?? $input.first().json.outcome?.result;
if (!result) throw new Error('Missing validated extraction');
return [{json: {...prepared.meeting, actions: result.actions, decisions: result.decisions}}];
""".strip()
load_evidence = """
SELECT jsonb_build_object(
  'version', 1, 'meeting_id', m.meeting_id, 'part_id', t.part_id,
  'started_at', t.fixture_snapshot->>'started_at', 'timezone', m.timezone,
  'roster', t.fixture_snapshot->'roster',
  'saved_extraction', meeting_app.saved_extraction($1, $2),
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


def condition(node_id, name, position, expression, expected):
    return {"id": node_id, "name": name, "type": "n8n-nodes-base.if", "typeVersion": 2.2,
            "position": position, "parameters": {"conditions": {
                "options": {"caseSensitive": True, "leftValue": "", "typeValidation": "strict"},
                "conditions": [{"id": node_id, "leftValue": expression, "rightValue": expected,
                                "operator": {"type": "string", "operation": "equals"}}],
                "combinator": "and",
            }, "options": {}}}


nodes = [
    {"id": "start", "name": "Receive transcript", "type": "n8n-nodes-base.executeWorkflowTrigger",
     "typeVersion": 1.1, "position": [0, 0], "parameters": {"inputSource": "passthrough"}},
    {"id": "evidence", "name": "Load stored evidence", "type": "n8n-nodes-base.postgres", "typeVersion": 2.6,
     "position": [220, 0], "credentials": {"postgres": {"id": "PostMeetingDb", "name": "Post-meeting database"}},
     "parameters": {"operation": "executeQuery", "query": load_evidence,
                    "options": {"queryReplacement": "={{ [$json.meeting_id, $json.part_id] }}"}}},
    {"id": "prepare", "name": "Prepare extraction", "type": "n8n-nodes-base.code", "typeVersion": 2,
     "position": [440, 0], "parameters": {"jsCode": prepare}},
    condition("cached", "Result cached?", [660, 0], "={{ String($json.cached_result != null) }}", "true"),
    {"id": "groq", "name": "Groq extraction", "type": "n8n-nodes-base.httpRequest", "typeVersion": 4.2,
     "position": [880, 100], "credentials": {"httpHeaderAuth": {"id": "PostMeetingGroq", "name": "Post-meeting Groq"}},
     "onError": "continueRegularOutput",
     "parameters": {"method": "POST", "url": "https://api.groq.com/openai/v1/chat/completions",
                    "authentication": "genericCredentialType", "genericAuthType": "httpHeaderAuth",
                    "sendBody": True, "contentType": "json", "specifyBody": "json",
                    "jsonBody": "={{ JSON.stringify($json.request) }}",
                    "options": {"timeout": 45000, "response": {"response": {
                        "fullResponse": True, "neverError": True,
                        "responseFormat": "text", "outputPropertyName": "body",
                    }}}}},
    {"id": "validate", "name": "Validate evidence", "type": "n8n-nodes-base.code", "typeVersion": 2,
     "position": [1100, 100], "parameters": {"jsCode": evaluate}},
    condition("retry", "Retry rate limit?", [1320, 100], "={{ $json.status }}", "retry"),
    {"id": "wait", "name": "Wait before retry", "type": "n8n-nodes-base.wait", "typeVersion": 1.1,
     "position": [1320, 320], "parameters": {
         "resume": "timeInterval", "amount": "={{ $json.wait_seconds }}", "unit": "seconds"}},
    {"id": "store_outcome", "name": "Store extraction outcome", "type": "n8n-nodes-base.postgres",
     "typeVersion": 2.6, "position": [1540, 100],
     "credentials": {"postgres": {"id": "PostMeetingDb", "name": "Post-meeting database"}},
     "parameters": {"operation": "executeQuery",
                    "query": "SELECT meeting_app.record_extraction_outcome($1, $2, $3::jsonb) AS outcome",
                    "options": {"queryReplacement":
                        "={{ [$('Prepare extraction').first().json.meeting.meeting_id, $('Prepare extraction').first().json.meeting.part_id, JSON.stringify($json)] }}"}}},
    condition("succeeded", "Extraction succeeded?", [1760, 100], "={{ $json.outcome.status }}", "succeeded"),
    {"id": "return", "name": "Return validated extraction", "type": "n8n-nodes-base.code", "typeVersion": 2,
     "position": [1980, -40], "parameters": {"jsCode": return_extraction}},
    {"id": "stop", "name": "Stop extraction", "type": "n8n-nodes-base.stopAndError", "typeVersion": 1,
     "position": [1980, 240], "parameters": {
         "errorMessage": '={{ "Groq extraction " + $json.outcome.error_code + " after " + $json.outcome.attempts + " attempt(s)" }}'}},
]
workflow = {"id": "PostMeetingExtraction", "name": "Post-meeting · Extract commitments", "active": False,
            "settings": {"executionOrder": "v1", "saveDataSuccessExecution": "none", "saveDataErrorExecution": "none",
                         "saveManualExecutions": False}, "nodes": nodes, "connections": {}}
routes = {
    "Receive transcript": ["Load stored evidence"],
    "Load stored evidence": ["Prepare extraction"],
    "Prepare extraction": ["Result cached?"],
    "Result cached?": ["Return validated extraction", "Groq extraction"],
    "Groq extraction": ["Validate evidence"],
    "Validate evidence": ["Retry rate limit?"],
    "Retry rate limit?": ["Wait before retry", "Store extraction outcome"],
    "Wait before retry": ["Groq extraction"],
    "Store extraction outcome": ["Extraction succeeded?"],
    "Extraction succeeded?": ["Return validated extraction", "Stop extraction"],
}
for source, targets in routes.items():
    workflow["connections"][source] = {"main": [[{"node": target, "type": "main", "index": 0}] for target in targets]}
serialized = json.dumps(workflow, ensure_ascii=False, indent=2) + "\n"
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--check", action="store_true")
if parser.parse_args().check:
    if not OUTPUT.exists() or OUTPUT.read_text(encoding="utf-8") != serialized:
        sys.exit("Extraction workflow export is stale. Run make workflow.")
else:
    OUTPUT.write_text(serialized, encoding="utf-8")
