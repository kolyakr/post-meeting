import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from intake import merge_tracks, parse_vtt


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


if __name__ == "__main__":
    unittest.main()
