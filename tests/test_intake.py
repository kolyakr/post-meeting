import json
from pathlib import Path
import subprocess
import sys
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from intake import intake_identity, merge_tracks, parse_vtt
from replay import query


class IntakeTests(unittest.TestCase):
    def test_reference_fixture(self):
        cues = parse_vtt((ROOT / "fixtures/onboarding/meeting.vtt").read_text(encoding="utf-8"))
        self.assertEqual(len(cues), 4)
        self.assertEqual((cues[0]["id"], cues[0]["start_ms"], cues[0]["speaker"]), ("1", 252000, "Олена"))

    def test_saved_whisper_tracks_merge_and_roundtrip(self):
        tracks = []
        for filename, speaker in (("flyingyukz-16k.json", "Олена"), ("volodkup-16k.json", "unknown")):
            response = json.loads((ROOT / "fixtures/transcription" / filename).read_text(encoding="utf-8"))
            tracks.append({"speaker": speaker, "response": response})
        vtt, dropped = merge_tracks(tracks, 1.0)
        cues = parse_vtt(vtt)
        self.assertTrue(cues)
        self.assertTrue(any(cue["speaker"] == "unknown" for cue in cues))
        self.assertEqual([c["start_ms"] for c in cues], sorted(c["start_ms"] for c in cues))
        self.assertEqual(dropped, 0)

    def test_overlap_order_and_silence(self):
        tracks = [{"speaker": "А", "response": {"segments": [{"start": 1, "end": 2, "text": "один", "no_speech_prob": 0.1}, {"start": 4, "end": 5, "text": "вигадано", "no_speech_prob": 0.9}]}},
                  {"speaker": "unknown", "response": {"segments": [{"start": 1, "end": 3, "text": "два", "no_speech_prob": 0.1}]}}]
        vtt, dropped = merge_tracks(tracks, 0.8)
        cues = parse_vtt(vtt)
        self.assertEqual([c["text"] for c in cues], ["один", "два"])
        self.assertEqual(dropped, 1)

    def test_saved_hallucination_can_be_filtered_by_configured_threshold(self):
        response = json.loads((ROOT / "fixtures/transcription/flyingyukz-16k.json").read_text(encoding="utf-8"))
        vtt, dropped = merge_tracks([{"speaker": "А", "response": response}], 0.03)
        self.assertGreater(dropped, 0)
        self.assertNotIn("Дякую за перегляд", vtt)

    def test_invalid_responses_are_rejected(self):
        for response in ({}, {"segments": "bad"}, {"segments": [{"start": 2, "end": 1, "text": "x", "no_speech_prob": 0.1}]}):
            with self.subTest(response=response), self.assertRaises(ValueError):
                merge_tracks([{"speaker": "unknown", "response": response}], 0.8)

    def test_identity_is_stable_and_tracks_are_order_independent(self):
        metadata = {"started_at": "2026-11-23T10:00:00+02:00", "timezone": "Europe/Kyiv"}
        tracks = [{"speaker": "olena", "content": b"one"}, {"speaker": "unknown", "content": b"two"}]
        first = intake_identity(metadata, tracks)
        self.assertEqual(first, intake_identity(metadata, list(reversed(tracks))))
        self.assertNotEqual(first, intake_identity(metadata, [tracks[0], {"speaker": "unknown", "content": b"other"}]))

    def test_identity_rejects_empty_tracks(self):
        with self.assertRaises(ValueError):
            intake_identity({"started_at": "2026-11-23T10:00:00+02:00", "timezone": "Europe/Kyiv"}, [])

    def test_upload_is_stored_once_and_conflicting_mapping_rejected(self):
        try:
            query("SELECT 1;")
        except (OSError, subprocess.CalledProcessError):
            self.skipTest("requires local database")
        payload = {"meeting_id": "intake-test-" + uuid.uuid4().hex, "part_id": "part-1",
                   "started_at": "2026-11-23T10:00:00+02:00", "timezone": "Europe/Kyiv",
                   "tracks": [{"speaker": "olena", "data": "b25l"}]}
        def save(value):
            return query("SELECT meeting_app.accept_upload(:'payload'::jsonb);", "-v", "payload=" + json.dumps(value))
        self.assertEqual(json.loads(save(payload))["duplicate"], False)
        self.assertEqual(json.loads(save(payload))["duplicate"], True)
        changed = dict(payload, tracks=[{"speaker": "unknown", "data": "b25l"}])
        with self.assertRaises(subprocess.CalledProcessError):
            save(changed)
        with self.assertRaises(subprocess.CalledProcessError):
            query("SELECT payload FROM meeting_app.intake_uploads LIMIT 1;")
        no_offset = dict(payload, meeting_id=payload["meeting_id"] + "-2", started_at="2026-11-23T10:00:00")
        with self.assertRaises(subprocess.CalledProcessError):
            save(no_offset)


if __name__ == "__main__":
    unittest.main()
