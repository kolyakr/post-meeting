from pathlib import Path
import sys
import tempfile
import unittest

try:
    import numpy as np
except ImportError:
    raise unittest.SkipTest('requires numpy')

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import voices
from intake import process_recording

ROSTER = {"olena": "Олена", "taras": "Тарас"}
TONES = {"olena": 200.0, "taras": 800.0}


def tone(speaker, seconds):
    return (0.3 * np.sin(2 * np.pi * TONES[speaker] * np.arange(int(seconds * voices.RATE)) / voices.RATE)).astype(np.float32)


def embed(samples):
    """A stand-in voice model: how much of each test tone the samples contain."""
    time = np.arange(len(samples)) / voices.RATE
    vector = np.array([abs(np.exp(-2j * np.pi * f * time) @ samples) for f in TONES.values()]) + 1e-9
    return vector / np.linalg.norm(vector)


KNOWN = {name: embed(tone(name, 2)) for name in TONES}


class VoiceTests(unittest.TestCase):
    def names(self, *pieces):
        samples = np.concatenate(pieces)
        return voices.name_segments(samples, [{"start": 0, "end": len(samples) / voices.RATE}], KNOWN, embed)

    def test_phrase_with_silence_gets_the_right_name(self):
        silence = np.zeros(4 * voices.RATE, np.float32)
        self.assertEqual(self.names(silence, tone("taras", 1), silence), ["taras"])

    def test_unclear_voice_stays_unknown(self):
        self.assertEqual(self.names(tone("olena", 2) + tone("taras", 2)), ["unknown"])
        self.assertEqual(self.names(tone("olena", 0.1)), ["unknown"])
        self.assertEqual(voices.name_segments(tone("olena", 2), [{"start": 0, "end": 2}], {}, embed), ["unknown"])

    def test_two_people_in_one_phrase_stay_unknown(self):
        self.assertEqual(self.names(tone("olena", 3), tone("taras", 1.5)), ["unknown"])

    def test_samples_are_matched_by_roster_name_and_strangers_are_ignored(self):
        with tempfile.TemporaryDirectory() as folder:
            for name in ("Олена.wav", "taras.m4a", "guest.wav", ".gitkeep"):
                Path(folder, name).write_bytes(b"x")
            known = voices.load_samples(folder, ROSTER, embed, lambda _: tone("olena", 1))
        self.assertEqual(sorted(known), ["olena", "taras"])

    def test_one_recording_of_the_whole_meeting_gets_a_speaker_per_phrase(self):
        segments = [{"start": 0, "end": 1, "text": "Я надішлю акт.", "no_speech_prob": 0.1},
                    {"start": 2, "end": 3, "text": "Дякую.", "no_speech_prob": 0.1},
                    {"start": 4, "end": 5, "text": "Угу.", "no_speech_prob": 0.1}]
        metadata = {"started_at": "2026-11-23T10:00:00+02:00", "timezone": "Europe/Kyiv", "roster": ROSTER}

        def run(speaker, identify):
            return [cue["speaker"] for cue in process_recording(
                metadata, [{"speaker": speaker, "content": b"audio"}], lambda _: None, lambda c: c,
                lambda _: {"segments": segments}, lambda *_: None, 100, 0.6, identify)["cues"]]
        identify = lambda content, found, roster: ["olena", "taras", "unknown"]
        self.assertEqual(run("unknown", identify), ["Олена", "Тарас", "unknown"])
        self.assertEqual(run("unknown", None), ["unknown"] * 3)
        self.assertEqual(run("olena", identify), ["Олена"] * 3)


if __name__ == "__main__":
    unittest.main()
