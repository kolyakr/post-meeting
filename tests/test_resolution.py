import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from resolution import resolve_actions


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

    def test_named_owner_and_no_deadline(self):
        self.action.update(owner_wording="Ігор", deadline_wording=None)
        self.meeting["cues"][0]["text"] = "Ігор зробить це."
        result = self.resolve()[0]
        self.assertEqual((result["owner_id"], result["due_on"], result["status"]), ("ihor", None, "approved"))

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

    def test_correction_retains_final_evidence(self):
        self.meeting["cues"].append({"id": "2", "speaker": "Олена", "text": "Ні, у п’ятницю.", "start_ms": 30})
        corrected = dict(self.action, id="b", cue_id="2", owner_wording="Олена", deadline_wording="п’ятницю", supersedes="a")
        result = self.resolve([self.action, corrected])
        self.assertEqual(len(result), 1)
        self.assertEqual((result[0]["id"], result[0]["quote"], result[0]["due_on"]), ("b", "Ні, у п’ятницю.", "2026-11-27"))
        self.assertEqual(result[0]["status"], "approved")
        self.assertIn("1", result[0]["evidence_cue_ids"])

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


if __name__ == "__main__":
    unittest.main()
