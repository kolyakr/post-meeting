"""Exercise chair review against the local PostgreSQL fixture."""
import json
from pathlib import Path
import subprocess
import sys
import unittest
import uuid
import shutil

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from fixture import reference_payload
from replay import query, replay


def admin(sql, **variables):
    options = []
    for name, value in variables.items():
        options += ["-v", f"{name}={value}"]
    return subprocess.run(["docker", "--context", "orbstack", "compose", "exec", "-T", "postgres",
                           "psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", "meetings", *options],
                          input=sql, text=True, capture_output=True, check=True).stdout.strip()


def sql(statement, **variables):
    options = []
    for name, value in variables.items():
        options += ["-v", f"{name}={value}"]
    return query(statement, *options)


class ReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            query("SELECT 1;")
        except (OSError, subprocess.CalledProcessError):
            raise unittest.SkipTest("requires local database")
        cls.chair = "test-chair-" + uuid.uuid4().hex
        admin("INSERT INTO meeting_app.review_chairs(user_id) VALUES (:'u');", u=cls.chair)

    @classmethod
    def tearDownClass(cls):
        admin("DELETE FROM meeting_app.review_chairs WHERE user_id = :'u';", u=cls.chair)

    def setUp(self):
        self.fixture = reference_payload()
        self.fixture["meeting_id"] = "review-test-" + uuid.uuid4().hex
        replay(self.fixture)
        self.mid, self.pid, self.aid = self.fixture["meeting_id"], self.fixture["part_id"], "reconcile-balances"

    def details(self, actor=None):
        return json.loads(sql("SELECT meeting_app.get_review(:'m', :'p', :'a', :'actor');",
                              m=self.mid, p=self.pid, a=self.aid, actor=actor or self.chair))

    def submit(self, submission, version=0, actor=None, decision="approve", owner="ihor", due="2026-11-30", description="Звірити залишки"):
        return json.loads(sql("SELECT meeting_app.submit_review(:'m', :'p', :'a', :'actor', :'submission'::uuid, :'version'::int, :'decision', :'description', NULLIF(:'owner', ''), NULLIF(:'due', '')::date);",
                              m=self.mid, p=self.pid, a=self.aid, actor=actor or self.chair, submission=submission,
                              version=str(version), decision=decision, description=description, owner=owner, due=due))

    def test_chair_sees_original_evidence_and_can_approve(self):
        before = self.details()
        self.assertEqual(before["version"], 0)
        self.assertEqual(before["owner_id"], None)
        self.assertEqual(before["quote"], self.fixture["cues"][3]["text"])
        result = self.submit(str(uuid.uuid4()))
        self.assertEqual((result["status"], result["owner_id"], result["due_on"]), ("approved", "ihor", "2026-11-30"))
        self.assertEqual(result["version"], 1)

    def test_unauthorized_user_cannot_read_or_approve(self):
        with self.assertRaises(subprocess.CalledProcessError):
            self.details(actor="unprivileged-test-user")
        with self.assertRaises(subprocess.CalledProcessError):
            self.submit(str(uuid.uuid4()), actor="unprivileged-test-user")

    def test_chair_sees_the_stored_resolution_reasons(self):
        if admin("SELECT to_regclass('meeting_app.resolution_outputs') IS NOT NULL;") != 't':
            self.skipTest('requires the integration storage migration')
        reasons = ['owner missing or ambiguous', 'date is ambiguous']
        actions = [{'id': self.aid, 'review_reasons': reasons}]
        admin("INSERT INTO meeting_app.resolution_outputs(meeting_id, part_id, actions, decisions) VALUES (:'m', :'p', :'a'::jsonb, '[]');",
              m=self.mid, p=self.pid, a=json.dumps(actions))
        try:
            self.assertEqual(self.details()['reason'], '; '.join(reasons))
        finally:
            admin("DELETE FROM meeting_app.resolution_outputs WHERE meeting_id=:'m' AND part_id=:'p';", m=self.mid, p=self.pid)

    def test_chair_sees_all_correction_evidence_from_stored_cues(self):
        if admin("SELECT to_regclass('meeting_app.resolution_outputs') IS NOT NULL;") != 't':
            self.skipTest('requires the integration storage migration')
        actions = [{'id': self.aid, 'review_reasons': ['ambiguous'], 'evidence_cue_ids': ['1', '4']}]
        admin("INSERT INTO meeting_app.resolution_outputs(meeting_id, part_id, actions, decisions) VALUES (:'m', :'p', :'a'::jsonb, '[]');",
              m=self.mid, p=self.pid, a=json.dumps(actions))
        try:
            evidence = self.details()['supporting_evidence']
            self.assertEqual([cue['cue_id'] for cue in evidence], ['1', '4'])
            self.assertEqual([cue['quote'] for cue in evidence], [self.fixture['cues'][0]['text'], self.fixture['cues'][3]['text']])
        finally:
            admin("DELETE FROM meeting_app.resolution_outputs WHERE meeting_id=:'m' AND part_id=:'p';", m=self.mid, p=self.pid)

    def test_repeat_is_idempotent_stale_is_rejected_and_audited(self):
        submission = str(uuid.uuid4())
        first = self.submit(submission, due="")
        self.assertIsNone(first["due_on"])
        self.assertEqual(self.submit(submission, due=""), first)
        with self.assertRaises(subprocess.CalledProcessError):
            self.submit(str(uuid.uuid4()), version=0)
        with self.assertRaises(subprocess.CalledProcessError):
            self.submit(submission, due="2026-12-01")
        row = json.loads(admin("SELECT row_to_json(a) FROM meeting_app.review_audit a WHERE meeting_id = :'m';", m=self.mid))
        self.assertEqual(row["actor_id"], self.chair)
        self.assertTrue(row["changed_at"])
        self.assertIsNone(row["before_state"]["owner_id"])
        self.assertEqual(row["after_state"]["owner_id"], "ihor")

    def test_writer_cannot_read_review_administration_tables(self):
        for table in ("review_chairs", "review_submissions", "review_audit"):
            with self.subTest(table=table), self.assertRaises(subprocess.CalledProcessError):
                sql(f"SELECT * FROM meeting_app.{table} LIMIT 1;")
        if admin("SELECT to_regclass('meeting_app.resolution_outputs') IS NOT NULL;") == 't':
            with self.assertRaises(subprocess.CalledProcessError):
                sql("SELECT * FROM meeting_app.resolution_outputs LIMIT 1;")

    def test_reject_invalid_owner_and_dismiss(self):
        with self.assertRaises(subprocess.CalledProcessError):
            self.submit(str(uuid.uuid4()), owner="nobody")
        result = self.submit(str(uuid.uuid4()), decision="dismiss", owner="", due="")
        self.assertEqual(result["status"], "dismissed")

    def test_null_decision_cannot_dismiss_item(self):
        with self.assertRaises(subprocess.CalledProcessError):
            sql("SELECT meeting_app.submit_review(:'m', :'p', :'a', :'actor', :'submission'::uuid, 0, NULL, 'Звірити', NULL, NULL);",
                m=self.mid, p=self.pid, a=self.aid, actor=self.chair, submission=str(uuid.uuid4()))

    def test_review_workflow_uses_authenticated_actor_and_current_export(self):
        subprocess.run([sys.executable, str(ROOT / "n8n/build_review.py"), "--check"], check=True)
        workflow = json.loads((ROOT / "n8n/workflows/chair-review.json").read_text(encoding="utf-8"))
        trigger = next(node for node in workflow["nodes"] if node["type"] == "n8n-nodes-base.formTrigger")
        self.assertEqual(trigger["parameters"]["authentication"], "n8nUserAuth")
        submit = next(node for node in workflow["nodes"] if node["name"] == "Save review")
        parameters = submit["parameters"]["options"]["queryReplacement"]
        self.assertIn("$('Select review').first().json.user.id", parameters)
        self.assertNotIn("$json.user.id", parameters)

    def test_review_form_escapes_source_text_and_offers_roster(self):
        if not shutil.which("node"):
            self.skipTest("requires Node.js")
        source = ROOT / "n8n/prepare_review.js"
        script = """
const fs = require('fs');
const arg = JSON.parse(fs.readFileSync(0, 'utf8'));
const fn = new Function('$input', fs.readFileSync(arg.path, 'utf8'));
console.log(JSON.stringify(fn({first: () => ({json: {item: arg.item}})})[0].json));
"""
        item = self.details()
        item["quote"] = '<script>alert("x")</script>'
        item["reason"] = '<img src=x onerror=alert(1)>'
        result = subprocess.run(["node", "-e", script], input=json.dumps({"path": str(source), "item": item}),
                                capture_output=True, text=True, check=True)
        form = json.loads(result.stdout)
        html = next(field["html"] for field in form["fields"] if field["fieldType"] == "html")
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertNotIn("<img", html)
        self.assertIn("&lt;img", html)
        self.assertIn("ihor", form["owner_by_label"].values())
        item['supporting_evidence'] = [{'quote': 'Original cue', 'start_ms': 1000},
                                       {'quote': '<script>correction</script>', 'start_ms': 2000}]
        result = subprocess.run(['node', '-e', script], input=json.dumps({'path': str(source), 'item': item}),
                                capture_output=True, text=True, check=True)
        html = next(field['html'] for field in json.loads(result.stdout)['fields'] if field['fieldType'] == 'html')
        self.assertIn('Original cue', html)
        self.assertIn('&lt;script&gt;correction&lt;/script&gt;', html)
        self.assertNotIn('<script>', html)

    def test_explicit_chair_provisioning_is_idempotent(self):
        user_id = "test-provision-" + uuid.uuid4().hex
        try:
            for _ in range(2):
                admin("\\i /project/db/set_review_chair.sql", chair_id=user_id)
            count = admin("SELECT count(*) FROM meeting_app.review_chairs WHERE user_id = :'u';", u=user_id)
            self.assertEqual(count, "1")
        finally:
            admin("DELETE FROM meeting_app.review_chairs WHERE user_id = :'u';", u=user_id)


if __name__ == "__main__":
    unittest.main()
