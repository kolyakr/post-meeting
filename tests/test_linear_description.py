import json
from pathlib import Path
import shutil
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from linear_worker import issue_input


class LinearDescriptionTests(unittest.TestCase):
    def setUp(self):
        self.claim = {
            "issue_uuid": "reserved", "team_id": "team", "assignee_id": "assignee",
            "meeting_id": "meeting", "part_id": "part", "title": "Надіслати акти",
            "quote": "Я надішлю акти до п’ятниці.", "start_ms": 252000,
        }

    def test_primary_evidence_uses_minutes_and_seconds(self):
        self.assertEqual(issue_input(self.claim)["description"],
                         "**Source · 04:12**\n> Я надішлю акти до п’ятниці.\n\n"
                         "Transcript `meeting/part`")

    def test_keeps_additional_evidence_and_displays_primary_once(self):
        claim = dict(self.claim, start_ms=3723456)
        evidence = [
            {"cue_id": "3", "start_ms": 3620123, "quote": "До четверга.\nПеревірмо дату."},
            {"cue_id": "4", "start_ms": claim["start_ms"], "quote": claim["quote"]},
        ]
        self.assertEqual(issue_input(claim, evidence)["description"],
                         "**Source · 1:02:03**\n> Я надішлю акти до п’ятниці.\n\n"
                         "**Supporting quotes**\n\n**1:00:20**\n> До четверга.\n"
                         "> Перевірмо дату.\n\nTranscript `meeting/part`")

    @unittest.skipUnless(shutil.which("node"), "requires Node to execute the exported n8n code")
    def test_n8n_sandbox_uses_the_same_description(self):
        path = ROOT / "n8n" / "workflows" / "delivery-sandbox.json"
        workflow = json.loads(path.read_text(encoding="utf-8"))
        node = next(node for node in workflow["nodes"] if node["name"] == "Prepare delivery")
        task = dict(self.claim, id="missing-documents", owner_id="olena", description=self.claim["title"])
        preview = {"meeting_id": self.claim["meeting_id"], "part_id": self.claim["part_id"],
                   "tasks": [task], "decisions": [], "pending_reviews": 0}
        config = {"team_id": "team", "channel_id": "channel", "assignable_users": {"olena": "assignee"}}
        source = "const $json = " + json.dumps({"preview": preview, "config": config}) + ";\n"
        source += "const output = (() => {\n" + node["parameters"]["jsCode"] + "\n})();\n"
        source += "process.stdout.write(output[0].json.create_request.variables.input.description);"
        result = subprocess.run(["node"], input=source, check=True, capture_output=True,
                                encoding="utf-8")
        self.assertEqual(result.stdout, "**Source · 04:12**\n> Я надішлю акти до п’ятниці.\n\n"
                                       "Transcript `meeting/part`")
