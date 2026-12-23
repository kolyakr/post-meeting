import json
import sys
import unittest
from unittest.mock import patch
from pathlib import Path
import subprocess
import tempfile
import os
import shutil

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from extraction import build_request, extract, groq_provider, validate_response
from fixture import reference_payload
from replay import query, replay


class ExtractionTests(unittest.TestCase):
    def setUp(self):
        self.cues = [{"id": "1", "speaker": "Олена", "text": "Я надішлю звіт завтра.", "start_ms": 42},
                     {"id": "2", "speaker": "Ігор", "text": "Можна провести зустріч.", "start_ms": 50},
                     {"id": "3", "speaker": "Олена", "text": "Звітуємо щотижня.", "start_ms": 60}]
        self.response = {"actions": [{"id": "a", "description": "Надіслати звіт", "cue_id": "1", "owner_wording": "Я", "deadline_wording": "завтра", "quote": "вигадана цитата"}],
                         "decisions": [{"cue_id": "3", "text": "Звітуємо щотижня."}]}

    def test_reconstructs_evidence_instead_of_trusting_model_quote(self):
        result = validate_response(json.dumps(self.response), self.cues)
        self.assertEqual(result["actions"][0]["quote"], self.cues[0]["text"])
        self.assertEqual(result["actions"][0]["start_ms"], 42)

    def test_model_cannot_set_delivery_fields(self):
        self.response["actions"][0].update(status="approved", owner_id="other")
        action = validate_response(json.dumps(self.response), self.cues)["actions"][0]
        self.assertNotIn("status", action)
        self.assertNotIn("owner_id", action)
        self.assertNotIn("supersedes", action)

    def test_correction_hint_must_reference_an_earlier_action(self):
        self.cues.append({'id': '4', 'speaker': 'Олена', 'text': 'Ні, у п’ятницю.', 'start_ms': 70})
        correction = dict(self.response['actions'][0], id='b', cue_id='4',
                          deadline_wording='п’ятницю', supersedes='a')
        self.response['actions'].append(correction)
        result = validate_response(json.dumps(self.response), self.cues)
        self.assertEqual(result['actions'][1]['supersedes'], 'a')
        for invalid in ('missing', 'b', 1, ''):
            correction['supersedes'] = invalid
            with self.subTest(value=invalid), self.assertRaises(ValueError):
                validate_response(json.dumps(self.response), self.cues)

    def test_empty_is_valid(self):
        self.assertEqual(validate_response('{"actions": [], "decisions": []}', self.cues), {"actions": [], "decisions": []})

    def test_malformed_or_unknown_evidence_rejected(self):
        with self.assertRaises(ValueError):
            validate_response("not json", self.cues)
        self.response["actions"][0]["cue_id"] = "999"
        with self.assertRaises(ValueError):
            validate_response(json.dumps(self.response), self.cues)

    def test_invalid_shapes_rejected(self):
        for response in ({"actions": [None], "decisions": []}, {"actions": [], "decisions": {}},
                         {"actions": [{"cue_id": "1"}], "decisions": []}):
            with self.subTest(response=response), self.assertRaises(ValueError):
                validate_response(json.dumps(response), self.cues)

    def test_prompt_instructs_distinguishing_suggestions_and_decisions(self):
        request = build_request({"started_at": "2026-11-23T10:00:00+02:00", "timezone": "Europe/Kyiv", "roster": {"olena": "Олена"}, "cues": self.cues})
        instructions = request["messages"][0]["content"].lower()
        self.assertIn("suggestion", instructions)
        self.assertIn("decision", instructions)
        self.assertIn("commitment", instructions)
        self.assertIn("json", instructions)

    def test_request_and_workflow_use_available_model_and_verbatim_owner_wording(self):
        meeting = {"started_at": "2026-11-23T10:00:00+02:00", "timezone": "Europe/Kyiv", "roster": {}, "cues": self.cues}
        request = build_request(meeting)
        self.assertEqual(request['model'], 'openai/gpt-oss-120b')
        self.assertIn('exact words', request['messages'][0]['content'].lower())
        workflow = json.loads((Path(__file__).resolve().parents[1] / 'n8n/workflows/extraction.json').read_text())
        prepare = next(node for node in workflow['nodes'] if node['name'] == 'Prepare extraction')
        self.assertIn("model: 'openai/gpt-oss-120b'", prepare['parameters']['jsCode'])

    def test_fixed_response_adapter_validates_before_return(self):
        meeting = {"started_at": "2026-11-23T10:00:00+02:00", "timezone": "Europe/Kyiv", "roster": {}, "cues": self.cues}
        result = extract(meeting, lambda request: json.dumps(self.response))
        self.assertEqual(result["actions"][0]["quote"], self.cues[0]["text"])
        with self.assertRaises(ValueError):
            extract(meeting, lambda request: "invalid")

    @patch("extraction.urllib.request.urlopen")
    def test_groq_adapter_sends_request_and_returns_model_content(self, urlopen):
        response = {"choices": [{"message": {"content": "{}"}}]}
        urlopen.return_value.__enter__.return_value.read.return_value = json.dumps(response).encode()
        provider = groq_provider("test-key")
        self.assertEqual(provider({"model": "test"}), "{}")
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.groq.com/openai/v1/chat/completions")
        self.assertEqual(json.loads(request.data), {"model": "test"})

    @patch("extraction.urllib.request.urlopen")
    def test_groq_adapter_rejects_invalid_envelope(self, urlopen):
        urlopen.return_value.__enter__.return_value.read.return_value = b'{}'
        with self.assertRaises(ValueError):
            groq_provider("test-key")({"model": "test"})

    def test_workflow_validator_uses_stored_evidence_and_rejects_unknown_cues(self):
        if not shutil.which("node"):
            self.skipTest("requires Node.js to exercise the n8n JavaScript validator")
        source = Path(__file__).resolve().parents[1] / "n8n/extraction_validator.js"
        runner = """
const fs = require('fs');
const arg = JSON.parse(fs.readFileSync(0, 'utf8'));
try {
 const fn = new Function('$input', '$', fs.readFileSync(arg.path, 'utf8'));
 const input = {first: () => ({json: {choices: [{message: {content: JSON.stringify(arg.response)}}]}})};
 const prior = () => ({first: () => ({json: {meeting: {cues: arg.cues}}})});
 console.log(JSON.stringify(fn(input, prior)[0].json));
} catch (e) { process.exit(3); }
"""
        def run(response):
            return subprocess.run(["node", "-e", runner], input=json.dumps({"path": str(source), "cues": self.cues, "response": response}),
                                  capture_output=True, text=True)
        result = run(self.response)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout)["actions"][0]["quote"], self.cues[0]["text"])
        self.response["actions"][0]["status"] = "approved"
        self.assertNotIn("status", json.loads(run(self.response).stdout)["actions"][0])
        self.cues.append({'id': '4', 'speaker': 'Олена', 'text': 'Ні, у п’ятницю.', 'start_ms': 70})
        correction = dict(self.response['actions'][0], id='b', cue_id='4', supersedes='a')
        self.response['actions'].append(correction)
        self.assertEqual(json.loads(run(self.response).stdout)['actions'][1]['supersedes'], 'a')
        correction['supersedes'] = 'missing'
        self.assertNotEqual(run(self.response).returncode, 0)
        self.response['actions'].pop()
        self.assertEqual(run({"actions": [], "decisions": []}).returncode, 0)
        self.response["actions"][0]["cue_id"] = "unknown"
        self.assertNotEqual(run(self.response).returncode, 0)

    def test_speaker_name_is_replaced_by_the_spoken_pronoun_only_when_it_was_said(self):
        cues = [{'id': '1', 'speaker': 'Марта', 'text': 'Зможу. Я проведу тестування.', 'start_ms': 0},
                {'id': '2', 'speaker': 'Марта', 'text': 'Додам, моя черга.', 'start_ms': 1},
                {'id': '3', 'speaker': 'Марта', 'text': 'Я чула, Ігор це зробить.', 'start_ms': 2}]
        response = {'decisions': [], 'actions': [
            {'id': c, 'description': 'x', 'cue_id': c, 'owner_wording': who, 'deadline_wording': None}
            for c, who in (('1', 'Марта'), ('2', 'Марта'), ('3', 'Ігор'))]}
        expected = ['Я', 'Марта', 'Ігор']
        found = validate_response(json.dumps(response), cues)['actions']
        self.assertEqual([a['owner_wording'] for a in found], expected)
        if not shutil.which('node'):
            self.skipTest('requires Node.js to exercise the n8n JavaScript validator')
        source = Path(__file__).resolve().parents[1] / 'n8n/extraction_validator.js'
        runner = """const fs = require('fs'), arg = JSON.parse(fs.readFileSync(0, 'utf8'));
const fn = new Function('$input', '$', fs.readFileSync(arg.path, 'utf8'));
console.log(JSON.stringify(fn({first: () => ({json: {choices: [{message: {content: JSON.stringify(arg.response)}}]}})},
  () => ({first: () => ({json: {meeting: {cues: arg.cues}}})}))[0].json));"""
        result = subprocess.run(['node', '-e', runner], input=json.dumps({'path': str(source), 'cues': cues, 'response': response}),
                                capture_output=True, text=True, check=True)
        self.assertEqual([a['owner_wording'] for a in json.loads(result.stdout)['actions']], expected)

    def test_extraction_workflow_export_is_current_and_validates_before_output(self):
        root = Path(__file__).resolve().parents[1]
        subprocess.run([sys.executable, str(root / "n8n/build_extraction.py"), "--check"], check=True)
        workflow = json.loads((root / "n8n/workflows/extraction.json").read_text(encoding="utf-8"))
        self.assertIn("Validate evidence", [node["name"] for node in workflow["nodes"]])
        self.assertEqual(workflow["connections"]["Groq extraction"]["main"][0][0]["node"], "Validate evidence")
        self.assertEqual(workflow["connections"]["Receive transcript"]["main"][0][0]["node"], "Load stored evidence")

    def test_workflow_loads_original_cues_from_database(self):
        try:
            query("SELECT 1;")
        except (OSError, subprocess.CalledProcessError):
            self.skipTest("requires local database")
        fixture = reference_payload()
        replay(fixture)
        root = Path(__file__).resolve().parents[1]
        workflow = json.loads((root / "n8n/workflows/extraction.json").read_text(encoding="utf-8"))
        node = next(node for node in workflow["nodes"] if node["name"] == "Load stored evidence")
        sql = node["parameters"]["query"].replace("$1", ":'mid'").replace("$2", ":'pid'")
        result = json.loads(query(sql, "-v", "mid=" + fixture["meeting_id"], "-v", "pid=" + fixture["part_id"]))
        self.assertEqual(result["cues"], sorted(fixture["cues"], key=lambda cue: (cue["start_ms"], cue["id"])))
        self.assertEqual(result["roster"], fixture["roster"])

    def test_workflow_can_import_without_configured_provider_key(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / "n8n"
            log = Path(directory) / "calls"
            executable.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$TEST_CALLS"\n', encoding="utf-8")
            executable.chmod(0o700)
            env = dict(os.environ, PATH=directory + os.pathsep + os.environ["PATH"], TEST_CALLS=str(log), GROQ_API_KEY="")
            subprocess.run(["sh", str(root / "n8n/import_extraction.sh")], env=env, check=True, capture_output=True)
            calls = log.read_text(encoding="utf-8")
            self.assertIn("import:workflow", calls)
            self.assertNotIn("import:credentials", calls)


if __name__ == "__main__":
    unittest.main()
