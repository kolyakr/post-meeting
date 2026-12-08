import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from evaluate import main, score_meeting, summarize, timing_report


def action(action_id, **overrides):
    return dict({"id": action_id, "cue_id": "1", "description": "Send invoice",
                 "owner_id": "ana", "assignee_id": "sandbox-ana", "due_on": None,
                 "quote": "Ana will send the invoice.", "start_ms": 0,
                 "evidence_cue_ids": ["1"], "status": "approved"}, **overrides)


class ScoringTests(unittest.TestCase):
    def setUp(self):
        self.meeting = {
            "meeting_id": "test",
            "roster": {"ana": "Ana", "ben": "Ben"},
            "cues": [
                {"id": "1", "text": "Ana will send the invoice.", "start_ms": 0},
                {"id": "2", "text": "Ben will file the report.", "start_ms": 2000},
            ],
        }
        self.gold = [
            {"cue_id": "1", "action": "Send invoice", "owner": "ana", "due_on": None},
            {"cue_id": "2", "action": "File report", "owner": "ben", "due_on": "2026-12-09"},
        ]
        self.verified = {"ana": "sandbox-ana", "ben": "sandbox-ben"}

    def score(self, actions, matches):
        return score_meeting(self.meeting, self.gold, actions, matches, self.verified)

    def test_duplicate_is_false_positive_and_unclaimed_label_is_missed(self):
        report = self.score([action("a"), action("b")], {"a": "1", "b": "1"})
        self.assertEqual(report["counts"], {"tp": 1, "fp": 1, "fn": 1,
                                           "owner_correct": 1, "date_correct": 1,
                                           "auto_assigned": 2, "auto_verified": 2})
        self.assertEqual(report["missed_actions"], [self.gold[1]])
        self.assertEqual(report["errors"][0]["kind"], "duplicate")

    def test_task_matching_is_independent_of_citation_and_owner_date_errors(self):
        candidate = action("a", owner_id="ben", assignee_id="sandbox-ben",
                           due_on="2026-12-09", quote="Edited quote")
        report = self.score([candidate], {"a": "1"})
        self.assertEqual(report["counts"]["tp"], 1)
        self.assertEqual(report["counts"]["owner_correct"], 0)
        self.assertEqual(report["counts"]["date_correct"], 0)
        self.assertEqual(report["counts"]["auto_verified"], 0)
        self.assertEqual({error["kind"] for error in report["errors"]},
                         {"owner", "date", "automatic_assignment"})

    def test_review_candidates_count_without_being_automatic_assignments(self):
        candidate = action("a", owner_id=None, assignee_id=None, status="needs_review")
        report = self.score([candidate], {"a": "1"})
        self.assertEqual(report["counts"]["tp"], 1)
        self.assertEqual(report["counts"]["auto_assigned"], 0)
        self.assertEqual(report["counts"]["owner_correct"], 0)

    def test_a_valid_cue_and_roster_map_cannot_verify_an_unmatched_action(self):
        report = self.score([action("a")], {"a": None})
        self.assertEqual(report["counts"]["fp"], 1)
        self.assertEqual(report["counts"]["auto_verified"], 0)

    def test_all_automatic_assignments_need_a_verified_destination_and_all_cues(self):
        for candidate in (action("a", assignee_id="wrong"),
                          action("a", evidence_cue_ids=["1", "unknown"]),
                          action("a", cue_id="2", quote=self.meeting["cues"][1]["text"],
                                 start_ms=2000, evidence_cue_ids=["2"])):
            with self.subTest(candidate=candidate):
                report = self.score([candidate], {"a": "1"})
                self.assertEqual(report["counts"]["auto_verified"], 0)

    def test_missing_adjudication_is_an_input_error(self):
        with self.assertRaisesRegex(ValueError, "adjudication"):
            self.score([action("a")], {})

    def test_aggregates_use_raw_counts_and_inclusive_targets(self):
        counts = dict(tp=9, fp=1, fn=2, owner_correct=8, date_correct=7,
                      auto_assigned=2, auto_verified=2)
        report = summarize([{"counts": counts}])
        self.assertEqual(report["counts"], counts)
        self.assertEqual(report["precision"], .9)
        self.assertEqual(report["recall"], 9 / 11)
        self.assertTrue(report["checks"]["precision_target"])
        self.assertTrue(report["checks"]["recall_target"])
        self.assertTrue(report["checks"]["verified_assignments"])


def timing_pairs():
    return {
        key: {
            "order": ["manual", "automated"] if key != "H02" else ["automated", "manual"],
            "manual": {"operator": "chair-a", "familiarity": "unseen",
                       "tuned_prompt": False, "elapsed_seconds": 300, "active_chair_seconds": 120},
            "automated": {"operator": "chair-b", "familiarity": "seen_once",
                          "execution_id": key, "elapsed_seconds": 90, "active_chair_seconds": 20},
        } for key in ("H01", "H02", "H03")
    }


class TimingTests(unittest.TestCase):
    def test_separate_timings_with_order_and_familiarity(self):
        pairs = timing_pairs()
        report = timing_report(pairs, {key: key for key in pairs})
        self.assertEqual(report["totals"]["manual"], {"elapsed_seconds": 900, "active_chair_seconds": 360})
        self.assertEqual(report["totals"]["automated"], {"elapsed_seconds": 270, "active_chair_seconds": 60})
        self.assertEqual(report["pairs"], pairs)

    def test_invalid_timing_pairs(self):
        for field, value in (("tuned_prompt", True), ("active_chair_seconds", 301),
                             ("elapsed_seconds", float("nan")), ("familiarity", "")):
            with self.subTest(field=field):
                pairs = timing_pairs()
                pairs["H01"]["manual"][field] = value
                with self.assertRaises(ValueError):
                    timing_report(pairs, {key: key for key in pairs})
        with self.assertRaises(ValueError):
            timing_report(timing_pairs(), {"H01": "wrong", "H02": "H02", "H03": "H03"})
        with self.assertRaises(ValueError):
            timing_report({}, {})


class CommandTests(unittest.TestCase):
    def check_bundle_without_timings(self, split, prefix, *flags):
        def run(*args):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                main(["--split", split, *args])
            return json.loads(output.getvalue())

        data = {"freeze": run("--freeze"), "meetings": {}}
        for number in range(1, 7):
            code = f"{prefix}{number:02}"
            meeting = run("--transcript", code)
            self.assertTrue(meeting["cues"])
            self.assertNotIn("commitments", meeting)
            self.assertNotIn("actions", meeting)
            data["meetings"][code] = {
                "meeting_id": meeting["meeting_id"], "part_id": meeting["part_id"],
                "execution_id": code, "actions": [], "matches": {}, "verified_users": {},
            }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bundle.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            result = run("--input", str(path), *flags)
        self.assertEqual(set(result["meetings"]), set(data["meetings"]))
        self.assertIsNone(result["aggregate"]["precision"])
        self.assertEqual(result["aggregate"]["recall"], 0)
        self.assertGreater(result["aggregate"]["counts"]["fn"], 0)
        self.assertIsNone(result["timing"])

    def test_full_dev_bundle_and_transcript_export(self):
        self.check_bundle_without_timings("dev", "D")

    def test_held_out_can_explicitly_skip_timing_without_skipping_scores(self):
        self.check_bundle_without_timings("held-out", "H", "--skip-timing")

    def test_default_held_out_report_still_requires_timings(self):
        with self.assertRaisesRegex(ValueError, "timing pairs"):
            self.check_bundle_without_timings("held-out", "H")

    def test_freeze_and_reject_missing_or_wrong_run_data(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            main(["--split", "held-out", "--freeze"])
        freeze = json.loads(output.getvalue())
        self.assertEqual(freeze["split"], "held-out")
        self.assertEqual(len(freeze["sha256"]["prompt"]), 64)
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data.json"
            data.write_text(json.dumps({"freeze": freeze, "meetings": {}}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "exactly"):
                main(["--split", "held-out", "--input", str(data)])
            freeze["sha256"]["prompt"] = "wrong"
            data.write_text(json.dumps({"freeze": freeze, "meetings": {}}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "freeze"):
                main(["--split", "held-out", "--input", str(data)])
