import sys
import unittest
import json
import subprocess
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from resolution import resolve_actions
from resolution_service import process_request


class ResolutionTests(unittest.TestCase):
    def setUp(self):
        self.meeting = {"started_at": "2026-11-23T23:30:00-05:00", "timezone": "Europe/Kyiv",
                        "roster": {"olena": "Олена", "ihor": "Ігор"},
                        "cues": [{"id": "1", "speaker": "Олена", "text": "Я зроблю завтра.", "start_ms": 10}]}
        self.action = {"id": "a", "description": "Зробити", "cue_id": "1",
                       "owner_wording": "Я", "deadline_wording": "завтра"}
        self.users = {"olena": "linear-1", "ihor": "linear-2"}

    def resolve(self, actions=None):
        return resolve_actions(self.meeting, actions or [self.action], self.users)

    def test_first_person_and_local_relative_date(self):
        result = self.resolve()[0]
        self.assertEqual((result["status"], result["owner_id"], result["due_on"]),
                         ("approved", "olena", "2026-11-25"))
        self.assertEqual(result["quote"], "Я зроблю завтра.")

    def test_utc_z_suffix_is_accepted_with_python_39(self):
        self.meeting["started_at"] = "2026-11-23T22:30:00Z"
        self.assertEqual(self.resolve()[0]["due_on"], "2026-11-25")

    def test_named_owner_and_no_deadline(self):
        self.action.update(owner_wording="Ігор", deadline_wording=None)
        self.meeting["cues"][0]["text"] = "Ігор зробить це."
        result = self.resolve()[0]
        self.assertEqual((result["owner_id"], result["due_on"], result["status"]), ("ihor", None, "approved"))

    def test_roster_alias_must_resolve_uniquely(self):
        self.meeting["roster"]["olena"] = {"name": "Олена", "aliases": ["Лено"]}
        self.meeting["cues"][0]["text"] = "Лено, зроби завтра."
        self.action["owner_wording"] = "Лено"
        self.assertEqual(self.resolve()[0]["owner_id"], "olena")
        self.assertEqual(self.resolve()[0]["status"], "approved")
        self.meeting["roster"]["other"] = {"name": "Інша", "aliases": ["Лено"]}
        self.assertEqual(self.resolve()[0]["status"], "needs_review")

    def test_invalid_or_shared_destination_user_mapping_requires_review(self):
        self.users["olena"] = {"id": "linear-1"}
        self.assertEqual(self.resolve()[0]["status"], "needs_review")
        self.users.update(olena="linear-1", ihor="linear-1")
        self.assertEqual(self.resolve()[0]["status"], "needs_review")

    def test_ambiguous_name_conflict_unmapped_and_vague_date(self):
        self.meeting["roster"]["other"] = "Ігор"
        self.action["owner_wording"] = "Ігор"
        self.assertEqual(self.resolve()[0]["status"], "needs_review")
        self.action.update(owner_wording="Я", owner_id="ihor")
        self.assertEqual(self.resolve()[0]["status"], "needs_review")
        self.action.pop("owner_id")
        self.action["deadline_wording"] = "скоро"
        self.assertEqual(self.resolve()[0]["status"], "needs_review")
        self.action["deadline_wording"] = None
        self.users.pop("olena")
        self.assertEqual(self.resolve()[0]["status"], "needs_review")

    def test_friday_without_apostrophe_is_a_date_but_a_misheard_word_is_not(self):
        self.meeting["cues"][0]["text"] = "Я зроблю до пятниці, до татниці."
        self.action["deadline_wording"] = "до пятниці"
        self.assertEqual((self.resolve()[0]["due_on"], self.resolve()[0]["status"]), ("2026-11-27", "approved"))
        self.action["deadline_wording"] = "до татниці"
        self.assertEqual((self.resolve()[0]["due_on"], self.resolve()[0]["status"]), (None, "needs_review"))

    def test_correction_retains_final_evidence(self):
        self.meeting["cues"].append({"id": "2", "speaker": "Олена", "text": "Ні, у п’ятницю.", "start_ms": 30})
        corrected = dict(self.action, id="b", cue_id="2", owner_wording="Олена", deadline_wording="п’ятницю", supersedes="a")
        result = self.resolve([self.action, corrected])
        self.assertEqual(len(result), 1)
        self.assertEqual((result[0]["id"], result[0]["quote"], result[0]["due_on"]), ("b", "Ні, у п’ятницю.", "2026-11-27"))
        self.assertEqual(result[0]["status"], "approved")
        self.assertIn("1", result[0]["evidence_cue_ids"])

    def test_correction_can_inherit_owner_from_verified_earlier_cue(self):
        self.meeting['cues'].append({'id': '2', 'speaker': 'Олена', 'text': 'Ні, у п’ятницю.', 'start_ms': 30})
        correction = dict(self.action, id='b', cue_id='2', owner_wording=None,
                          deadline_wording='п’ятницю', supersedes='a')
        result = self.resolve([self.action, correction])
        self.assertEqual(len(result), 1)
        self.assertEqual((result[0]['status'], result[0]['owner_id'], result[0]['due_on']),
                         ('approved', 'olena', '2026-11-27'))
        self.assertEqual(result[0]['evidence_cue_ids'], ['1', '2'])

    def test_correction_marker_misread_as_owner_retains_prior_evidence(self):
        self.meeting['cues'].append({'id': '2', 'speaker': 'Олена', 'text': 'Ні, у п’ятницю.', 'start_ms': 30})
        correction = dict(self.action, id='b', cue_id='2', owner_wording='Ні',
                          deadline_wording='п’ятницю', supersedes='a')
        result = self.resolve([self.action, correction])
        self.assertEqual(len(result), 1)
        self.assertEqual((result[0]['status'], result[0]['owner_id']), ('approved', 'olena'))
        self.assertEqual(result[0]['evidence_cue_ids'], ['1', '2'])

    def test_pending_correction_preserves_original_and_correction_cues(self):
        self.meeting['cues'].append({'id': '2', 'speaker': 'Олена', 'text': 'Ні, скоро.', 'start_ms': 30})
        correction = dict(self.action, id='b', cue_id='2', owner_wording=None,
                          deadline_wording='скоро', supersedes='a')
        result = self.resolve([self.action, correction])
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['status'], 'needs_review')
        self.assertEqual(result[0]['evidence_cue_ids'], ['1', '2'])

    def test_unsubstantiated_correction_cannot_suppress_a_commitment(self):
        for speaker, text in (("Олена", "Я зроблю у п’ятницю."),
                              ("Ігор", "Ні, у п’ятницю.")):
            with self.subTest(speaker=speaker, text=text):
                meeting = dict(self.meeting, cues=self.meeting['cues'] + [
                    {'id': '2', 'speaker': speaker, 'text': text, 'start_ms': 30}])
                replacement = dict(self.action, id='b', cue_id='2', owner_wording='Олена',
                                   deadline_wording='п’ятницю', supersedes='a')
                result = resolve_actions(meeting, [self.action, replacement], self.users)
                self.assertEqual(len(result), 2)
                self.assertTrue(all(item['status'] == 'needs_review' for item in result))

    def test_correction_with_different_task_remains_for_review(self):
        self.meeting['cues'].append({'id': '2', 'speaker': 'Олена', 'text': 'Ні, у п’ятницю.', 'start_ms': 30})
        replacement = dict(self.action, id='b', cue_id='2', description='Інше завдання', owner_wording='Олена',
                           deadline_wording='п’ятницю', supersedes='a')
        result = self.resolve([self.action, replacement])
        self.assertEqual(len(result), 2)
        self.assertTrue(all(item['status'] == 'needs_review' for item in result))

    def test_multiple_corrections_keep_original_owner_evidence(self):
        self.meeting["cues"].extend([
            {"id": "2", "speaker": "Олена", "text": "Ні, у п’ятницю.", "start_ms": 30},
            {"id": "3", "speaker": "Олена", "text": "Ні, у суботу.", "start_ms": 40}])
        one = dict(self.action, id="b", cue_id="2", owner_wording="Олена", deadline_wording="п’ятницю", supersedes="a")
        two = dict(one, id="c", cue_id="3", deadline_wording="суботу", supersedes="b")
        result = self.resolve([self.action, one, two])[0]
        self.assertEqual(result["status"], "approved")
        self.assertIn("1", result["evidence_cue_ids"])

    def test_missing_cue_and_invalid_correction_do_not_approve(self):
        self.action["cue_id"] = "missing"
        self.assertEqual(self.resolve()[0]["status"], "needs_review")
        self.action["supersedes"] = "missing"
        self.assertEqual(self.resolve()[0]["status"], "needs_review")

    def test_first_person_wording_must_appear_in_evidence(self):
        self.meeting["cues"][0]["text"] = "Це має зробити хтось інший."
        self.assertEqual(self.resolve()[0]["status"], "needs_review")

    def test_named_owner_and_deadline_must_be_in_evidence(self):
        self.action.update(owner_wording="Ігор", deadline_wording="завтра")
        self.assertEqual(self.resolve()[0]["status"], "needs_review")
        self.meeting["cues"][0]["text"] = "Ігор зробить це."
        self.assertEqual(self.resolve()[0]["status"], "needs_review")

    def test_clear_relative_dates_from_development_transcripts(self):
        cases = [("до наступного понеділка", "2026-11-30"),
                 ("до кінця місяця", "2026-11-30"),
                 ("сьогодні до вечора", "2026-11-24")]
        for wording, expected in cases:
            with self.subTest(wording=wording):
                self.action["deadline_wording"] = wording
                self.meeting["cues"][0]["text"] = "Я зроблю " + wording + "."
                result = self.resolve()[0]
                self.assertEqual((result["status"], result["due_on"]), ("approved", expected))

    def test_duplicate_cue_ids_are_rejected_before_resolution(self):
        self.meeting["cues"].append({"id": "1", "speaker": "Ігор", "text": "Я зроблю завтра.", "start_ms": 20})
        with self.assertRaises(ValueError):
            self.resolve()

    def test_out_of_order_correction_requires_review_for_both_actions(self):
        self.meeting["cues"].append({"id": "2", "speaker": "Олена", "text": "Олена зробить завтра.", "start_ms": 5})
        replacement = dict(self.action, id="b", cue_id="2", owner_wording="Олена", supersedes="a")
        result = self.resolve([self.action, replacement])
        self.assertEqual(len(result), 2)
        self.assertTrue(all(item["status"] == "needs_review" for item in result))

    def test_competing_corrections_require_review(self):
        self.meeting["cues"].extend([
            {"id": "2", "speaker": "Олена", "text": "Ні, у п’ятницю.", "start_ms": 30},
            {"id": "3", "speaker": "Олена", "text": "Ні, у суботу.", "start_ms": 40}])
        friday = dict(self.action, id="b", cue_id="2", owner_wording="Олена", deadline_wording="п’ятницю", supersedes="a")
        saturday = dict(friday, id="c", cue_id="3", deadline_wording="суботу")
        result = self.resolve([self.action, friday, saturday])
        self.assertEqual(len(result), 3)
        self.assertTrue(all(item["status"] == "needs_review" for item in result))

    def test_workflow_adapter_preserves_meeting_and_resolves_actions(self):
        request = {"meeting": self.meeting, "actions": [self.action], "assignable_users": self.users}
        output = process_request(request)
        self.assertEqual(output["meeting"], self.meeting)
        self.assertEqual(output["actions"][0]["status"], "approved")
        self.assertNotIn("assignable_users", output)

    def test_workflow_adapter_rejects_missing_configuration(self):
        with self.assertRaises(ValueError):
            process_request({"meeting": self.meeting, "actions": [self.action]})

    def test_resolution_workflow_export_is_current(self):
        root = Path(__file__).resolve().parents[1]
        subprocess.run([sys.executable, str(root / "n8n/build_resolution.py"), "--check"], check=True)
        workflow = json.loads((root / "n8n/workflows/resolution.json").read_text(encoding="utf-8"))
        node = next(n for n in workflow["nodes"] if n["name"] == "Resolve owners and dates")
        self.assertEqual(node["parameters"]["url"], "http://resolution:8080/resolve")
        self.assertEqual(workflow["connections"]["Receive candidates"]["main"][0][0]["node"], "Prepare candidates")


if __name__ == "__main__":
    unittest.main()
